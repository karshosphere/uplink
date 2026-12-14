from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from uplink import devenv
from uplink.config import Config
from uplink.errors import UplinkError
from uplink.projects import env_value, project_for_env, slugify, valid_project_name
from uplink.trust import TrustError, trust_folder

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
# the same rule agent-base's copier.yml applies to the character answer
CHARACTER = re.compile(r"[A-Za-z][A-Za-z .'-]{0,39}")
SOUL_LIMIT = 64 * 1024
OUTPUT_LIMIT = 64 * 1024
JOBS_KEPT = 100
GH_TIMEOUT_SECONDS = 60
# GitHub makes a fork's git objects available a little after the fork itself
FORK_WAIT_ATTEMPTS = 12
FORK_WAIT_SECONDS = 5
FORK_CHECK_TIMEOUT_SECONDS = 10


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def character_slug(character: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", character.lower()).strip("-")


@dataclass
class Job:
    id: str
    project: str
    repo: str | None = None
    state: str = "queued"
    step: str | None = None
    output: str = ""
    created_at: str = field(default_factory=_now)
    finished_at: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Request:
    name: str
    repo: str | None
    upstream: str | None
    character: str
    soul: str


class Creation:
    """Creates projects from agent-base, one at a time, as background jobs."""

    def __init__(self, config: Config, executor: Executor | None = None):
        self.config = config
        # one worker, so two creations never race for the same name or character
        self._executor = executor or ThreadPoolExecutor(max_workers=1)
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._pending: dict[str, Request] = {}
        self._lock = threading.Lock()

    def characters(self) -> list[dict]:
        found = []
        envs = self.config.envs_dir
        if not envs.is_dir():
            return found
        for env_dir in sorted(envs.iterdir()):
            if env_dir.is_symlink():
                continue
            project = project_for_env(env_dir, self.config)
            if project is not None:
                found.append(
                    {
                        "project": project,
                        "character": env_value(env_dir, "CHARACTER") or None,
                    }
                )
        return found

    def _allowed_owner(self, owner: str) -> bool:
        return owner.lower() in {o.lower() for o in self.config.allowed_repo_owners}

    def _check_repo(
        self, fork: str | None, repo: str | None, upstream: str | None
    ) -> tuple[str | None, str | None]:
        given = [r for r in (fork, repo, upstream) if r is not None]
        if len(given) != 1:
            raise UplinkError(
                400, "invalid_repo", "give exactly one of fork, repo or upstream"
            )
        chosen = given[0]
        owner, _, name = chosen.partition("/")
        if not REPO.fullmatch(chosen) or name in {".", ".."}:
            raise UplinkError(
                400, "invalid_repo", f"not an owner/repo name: {chosen!r}"
            )
        if upstream is not None:
            allowed = {o.lower() for o in self.config.allowed_upstream_owners}
            if "*" not in allowed and owner.lower() not in allowed:
                raise UplinkError(
                    403,
                    "owner_not_allowed",
                    f"forking {owner}'s repositories is not allowed",
                )
            return None, upstream
        if not self._allowed_owner(owner):
            raise UplinkError(
                403, "owner_not_allowed", f"repositories of {owner} are not allowed"
            )
        return chosen, None

    def _check_unused(self, name: str, character: str) -> None:
        target = self.config.projects_dir / name
        env_dir = self.config.envs_dir / slugify(name)
        if target.exists() or target.is_symlink() or env_dir.exists():
            raise UplinkError(409, "already_exists", f"{name} already exists")
        wanted = character_slug(character)
        for taken in self.characters():
            if taken["character"] and character_slug(taken["character"]) == wanted:
                raise UplinkError(
                    409,
                    "character_taken",
                    f"{taken['project']} already plays {taken['character']}",
                )
        for pending in self._pending.values():
            if slugify(pending.name) == slugify(name):
                raise UplinkError(409, "already_exists", f"{name} is being created")
            if character_slug(pending.character) == wanted:
                raise UplinkError(
                    409, "character_taken", f"{pending.name} is taking {character}"
                )

    def _read_soul(self, name: str) -> str:
        soul_dir = self.config.soul_dir
        path = soul_dir / f"{name}_soul.md"
        if soul_dir.is_symlink():
            raise UplinkError(400, "invalid_soul", f"{soul_dir} is a symlink")
        try:
            # never followed, and never waited on as a FIFO: the folder belongs to an agent
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            raise UplinkError(404, "soul_not_found", f"no soul at {path}") from None
        except OSError as e:
            raise UplinkError(400, "invalid_soul", f"{path}: {e.strerror}") from None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise UplinkError(400, "invalid_soul", f"{path} is not a regular file")
        with os.fdopen(fd, "rb") as f:
            data = f.read(SOUL_LIMIT + 1)
        if len(data) > SOUL_LIMIT:
            raise UplinkError(400, "invalid_soul", f"{path} is over 64 KiB")
        try:
            return data.decode()
        except UnicodeDecodeError:
            raise UplinkError(400, "invalid_soul", f"{path} is not UTF-8") from None

    def submit(
        self,
        name: str,
        fork: str | None,
        repo: str | None,
        upstream: str | None,
        character: str,
    ) -> Job:
        if not valid_project_name(name):
            raise UplinkError(400, "invalid_name", f"not a project name: {name!r}")
        repo, upstream = self._check_repo(fork, repo, upstream)
        if not CHARACTER.fullmatch(character):
            raise UplinkError(
                400, "invalid_character", f"not a character name: {character!r}"
            )
        copier = _which(self.config.copier_command, "copier_unavailable")
        gh = _which(self.config.gh_command, "gh_unavailable") if upstream else None
        soul = self._read_soul(name)
        with self._lock:
            self._check_unused(name, character)
            job = Job(id=uuid.uuid4().hex, project=name, repo=repo)
            self._jobs[job.id] = job
            while len(self._jobs) > JOBS_KEPT:
                self._jobs.popitem(last=False)
            self._pending[job.id] = Request(name, repo, upstream, character, soul)
        self._executor.submit(self._run, job, copier, gh)
        return job

    def get(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise UplinkError(404, "job_not_found", f"no job {job_id!r}")
        return job

    def _log(self, job: Job, text: str) -> None:
        job.output = (job.output + text)[-OUTPUT_LIMIT:]

    def _env(self) -> dict[str, str]:
        return {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}

    def _step(self, job: Job, step: str, command: list[str], cwd: Path) -> bool:
        job.step = step
        try:
            done = subprocess.run(
                command,
                cwd=cwd,
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=self.config.command_timeout_seconds,
            )
        except subprocess.TimeoutExpired as e:
            self._log(job, _text(e.stdout) + f"\n{step} timed out\n")
            return False
        self._log(job, done.stdout)
        return done.returncode == 0

    def _gh(self, job: Job, command: list[str]) -> str | None:
        try:
            done = subprocess.run(
                command,
                env=self._env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=GH_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            self._log(job, f"{' '.join(command[1:])} timed out\n")
            return None
        if done.returncode != 0:
            self._log(job, done.stderr)
            return None
        return done.stdout.strip()

    def _fork(self, job: Job, gh: str, upstream: str) -> str | None:
        job.step = "fork"
        login = self._gh(job, [gh, "api", "user", "--jq", ".login"])
        if login is None:
            return None
        wanted = self.config.fork_prefix + upstream.partition("/")[2]
        # another project may already be working in a fork by that name
        if not self._absent(job, gh, f"{login}/{wanted}"):
            return None
        forked = self._gh(
            job,
            [
                gh,
                "api",
                "--method",
                "POST",
                f"repos/{upstream}/forks",
                "-f",
                f"name={wanted}",
                "--jq",
                ".full_name",
            ],
        )
        if forked is None:
            return None
        # GitHub hands back an earlier fork of the same upstream under its old name
        if forked.lower() != f"{login}/{wanted}".lower():
            self._log(job, f"wanted {login}/{wanted}, GitHub gave {forked!r}\n")
            return None
        job.repo = forked
        self._log(job, f"forked {upstream} as {forked}\n")
        self._wait_for_fork(job, gh, forked)
        return forked

    def _absent(self, job: Job, gh: str, repo: str) -> bool:
        try:
            done = subprocess.run(
                [gh, "api", f"repos/{repo}", "--silent"],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=GH_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            self._log(job, f"checking for {repo} timed out\n")
            return False
        if done.returncode == 0:
            self._log(job, f"{repo} already exists; it is not reused\n")
            return False
        if "HTTP 404" not in done.stderr:
            self._log(job, done.stderr)
            return False
        return True

    def _wait_for_fork(self, job: Job, gh: str, forked: str) -> None:
        check = [gh, "api", f"repos/{forked}/commits?per_page=1", "--silent"]
        for _ in range(FORK_WAIT_ATTEMPTS):
            try:
                done = subprocess.run(
                    check,
                    env=self._env(),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=FORK_CHECK_TIMEOUT_SECONDS,
                )
                if done.returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                pass
            time.sleep(FORK_WAIT_SECONDS)
        self._log(job, f"{forked} still has no commits to clone; trying anyway\n")

    def _run(self, job: Job, copier: str, gh: str | None) -> None:
        request = self._pending[job.id]
        job.state = "running"
        try:
            ok = self._create(job, copier, gh, request)
        except Exception as e:
            self._log(job, f"\n{type(e).__name__}: {e}\n")
            ok = False
        finally:
            with self._lock:
                self._pending.pop(job.id, None)
        job.state = "done" if ok else "failed"
        if ok:
            job.step = None
        job.finished_at = _now()

    def _init(self, job: Job, copier: str, request: Request, repo: str) -> bool:
        projects_dir = self.config.projects_dir
        command = [
            copier,
            "copy",
            "--trust",
            "--defaults",
            "--data",
            f"projects_dir={projects_dir}",
            "--data",
            f"project_name={request.name}",
            "--data",
            f"project_slug={slugify(request.name)}",
            "--data",
            f"fork_url={repo}",
            "--data",
            f"character={request.character}",
            self.config.template,
            str(projects_dir / request.name),
        ]
        return self._step(job, "init", command, projects_dir)

    def _place_env(self, job: Job, request: Request) -> bool:
        envs_dir = self.config.envs_dir
        slug = slugify(request.name)
        project = self.config.projects_dir / request.name
        job.step = "env"
        try:
            devenv.move_host_files(project, envs_dir / slug)
            devenv.ensure_claude_dirs()
        except OSError as e:
            self._log(job, f"{e}\n")
            return False
        # every container definition lives in one repository, created on first use
        if not (envs_dir / ".git").exists():
            if not self._step(job, "env", ["git", "init", "-q"], envs_dir):
                return False
        return self._step(
            job, "env", ["git", "add", "--", slug], envs_dir
        ) and self._step(
            job,
            "env",
            [
                "git",
                "commit",
                "-q",
                "-m",
                f"{slug}: compose file and environment for {project}",
                "--",
                slug,
            ],
            envs_dir,
        )

    def _create(self, job: Job, copier: str, gh: str | None, request: Request) -> bool:
        repo = request.repo
        if request.upstream is not None:
            repo = self._fork(job, gh, request.upstream)
            if repo is None:
                return False
        if not self._init(job, copier, request, repo):
            return False
        if not self._place_env(job, request):
            return False
        project = self.config.projects_dir / request.name
        return self._soul(job, request, project) and self._trust(job, request.name)

    def _soul(self, job: Job, request: Request, project: Path) -> bool:
        job.step = "soul"
        shard = project / ".shard"
        if shard.is_symlink() or not shard.is_dir():
            self._log(job, f"{shard} is missing or a symlink\n")
            return False
        soul = shard / "soul.md"
        if soul.is_file() and soul.read_text() == request.soul:
            return True
        soul.write_text(request.soul)
        return self._step(
            job,
            "commit",
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "commit",
                "-q",
                "-m",
                f"Soul for {request.character}",
                "--",
                ".shard/soul.md",
            ],
            project,
        )

    def _trust(self, job: Job, name: str) -> bool:
        # only here, never on start or restart: creating the project is the deliberate act
        job.step = "trust"
        # resolved as Projects.resolve does, so the entry names the folder remote control runs in
        project = self.config.projects_dir.resolve() / name
        try:
            trust_folder(devenv.claude_dir(), project)
        except (OSError, TrustError) as e:
            self._log(job, f"{e}\n")
            return False
        self._log(job, f"trusted {project} for Claude Code\n")
        return True


def _which(command: str, code: str) -> str:
    found = shutil.which(command)
    if found is None:
        raise UplinkError(503, code, f"{command} is not on the PATH")
    return found


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""
