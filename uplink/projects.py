from __future__ import annotations

import re
import shutil
import subprocess
import threading
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from uplink import devenv
from uplink.config import Config
from uplink.devenv import COMPOSE_FILE
from uplink.errors import UplinkError
from uplink.trust import TrustError, trust_folder, trusted_folders

if TYPE_CHECKING:
    from uplink.docker_ops import Containers

PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
OUTPUT_LIMIT = 64 * 1024
SYSTEMD_TIMEOUT_SECONDS = 30
REMOTE_UNIT_PREFIX = "uplink-remote-"
SYSTEMCTL_UNIT_NOT_LOADED = 5
COMPOSE_ACTIONS = {"up": ("up", "-d"), "down": ("stop",), "restart": ("restart",)}


def valid_project_name(name: str) -> bool:
    return PROJECT_NAME.fullmatch(name) is not None and name not in {".", ".."}


def slugify(name: str) -> str:
    # matches devenv's slugify, which names each project's folder in envs_dir
    return re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")


def env_value(env_dir: Path, key: str) -> str | None:
    """A value from the .env devenv writes beside each project's compose file."""
    try:
        lines = (env_dir / ".env").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and name == key:
            return value
    return None


def project_for_env(env_dir: Path, config: Config) -> str | None:
    """The project a devenv folder belongs to, when its .env names exactly one."""
    if not (env_dir / COMPOSE_FILE).is_file():
        return None
    value = env_value(env_dir, "PROJECT_ROOT")
    if not value or Path(value).is_symlink():
        return None
    root = Path(value).resolve()
    if root.parent != config.projects_dir.resolve() or not root.is_dir():
        return None
    if not valid_project_name(root.name) or slugify(root.name) != env_dir.name:
        return None
    return root.name


def is_protected_project(name: str, config: Config) -> bool:
    return slugify(name) in {slugify(p) for p in config.protected_projects}


def project_container(name: str, config: Config) -> str:
    env_dir = config.envs_dir.resolve() / slugify(name)
    return env_value(env_dir, "PROJECT_SLUG") or slugify(name)


def is_protected(name: str, owned: Iterable[str], config: Config) -> bool:
    # protecting any of its containers protects the whole project, whichever route reaches it
    containers = {project_container(name, config), *owned}
    return is_protected_project(name, config) or any(
        c in config.protected for c in containers
    )


def _tail(text: str) -> str:
    return text[-OUTPUT_LIMIT:]


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""


class Projects:
    def __init__(self, config: Config, containers: Containers):
        self.config = config
        self.containers = containers
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)

    def resolve(self, name: str) -> Path:
        if not valid_project_name(name):
            raise UplinkError(400, "invalid_name", f"not a project name: {name!r}")
        root = self.config.projects_dir.resolve()
        if (root / name).is_symlink():
            raise UplinkError(403, "outside_projects", f"{name} is a symlink")
        path = (root / name).resolve()
        if path.parent != root:
            raise UplinkError(
                403, "outside_projects", f"{name} resolves outside {root}"
            )
        env_dir = self.config.envs_dir.resolve() / slugify(name)
        if project_for_env(env_dir, self.config) != name:
            raise UplinkError(
                404,
                "project_not_found",
                f"{env_dir} holds no devenv project for {path}",
            )
        return path

    def _actionable(self, name: str) -> Path:
        path = self.resolve(name)
        if is_protected(name, self._owned(name), self.config):
            raise UplinkError(403, "protected", f"{name} is protected")
        return path

    def _owned(self, name: str) -> list[str]:
        return [c["name"] for c in self.containers.list() if c["project"] == name]

    def _names(self) -> list[str]:
        root = self.config.projects_dir
        if not root.is_dir():
            return []
        found = []
        for entry in sorted(root.iterdir()):
            try:
                self.resolve(entry.name)
            except UplinkError:
                continue
            found.append(entry.name)
        return found

    def _trusted(self) -> set[str] | None:
        try:
            return trusted_folders(devenv.claude_dir())
        except OSError, TrustError:
            return None

    def list(self) -> list[dict]:
        trusted = self._trusted()
        by_project = defaultdict(list)
        for container in self.containers.list():
            if container["project"]:
                by_project[container["project"]].append(
                    {
                        "name": container["name"],
                        "state": container["state"],
                        "status": container["status"],
                    }
                )
        return [
            {
                "name": name,
                "path": str(path),
                "protected": is_protected(
                    name, [c["name"] for c in by_project.get(name, [])], self.config
                ),
                # null when Claude Code's state cannot be read, rather than a misleading false
                "trusted": None if trusted is None else str(path) in trusted,
                "containers": by_project.get(name, []),
            }
            for name in self._names()
            for path in [self.resolve(name)]
        ]

    def _env_dir(self, name: str) -> Path:
        return self.config.envs_dir.resolve() / slugify(name)

    def _container(self, name: str) -> str:
        return project_container(name, self.config)

    def _compose(self, name: str, path: Path, docker: str, action: str) -> dict:
        if action == "up":
            try:
                devenv.ensure_claude_dirs()
            except OSError as e:
                raise UplinkError(
                    500, "setup_failed", f"could not create Claude's folders: {e}"
                ) from None
        command = devenv.compose(docker, self._env_dir(name), *COMPOSE_ACTIONS[action])
        return self._run(command, path, devenv.compose_env())

    def _systemd(self) -> tuple[str, str]:
        systemctl, systemd_run = shutil.which("systemctl"), shutil.which("systemd-run")
        if systemctl is None or systemd_run is None:
            raise UplinkError(
                503, "systemd_unavailable", "systemctl and systemd-run are needed"
            )
        return systemctl, systemd_run

    @contextmanager
    def _busy(self, name: str) -> Iterator[None]:
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            raise UplinkError(409, "busy", f"{name} already has an action running")
        try:
            yield
        finally:
            lock.release()

    def _run(self, command: list[str], path: Path, env: dict[str, str]) -> dict:
        try:
            done = subprocess.run(
                command,
                cwd=path,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.config.command_timeout_seconds,
            )
        except subprocess.TimeoutExpired as e:
            return {
                "command": command,
                "exit_code": None,
                "timed_out": True,
                "stdout": _tail(_text(e.stdout)),
                "stderr": _tail(_text(e.stderr)),
            }
        return {
            "command": command,
            "exit_code": done.returncode,
            "timed_out": False,
            "stdout": _tail(done.stdout),
            "stderr": _tail(done.stderr),
        }

    def run_compose(self, name: str, action: str) -> dict:
        path = self._actionable(name)
        docker = devenv.docker()
        with self._busy(name):
            return self._compose(name, path, docker, action)

    def trust(self, name: str) -> dict:
        path = self._actionable(name)
        with self._busy(name):
            try:
                changed = str(path) not in trusted_folders(devenv.claude_dir())
                if changed:
                    trust_folder(devenv.claude_dir(), path)
            except (OSError, TrustError) as e:
                raise UplinkError(500, "trust_failed", str(e)) from None
        return {"project": name, "path": str(path), "trusted": True, "changed": changed}

    def _trust_refusal(self, unit: str, name: str, path: Path) -> dict | None:
        # a session in an untrusted folder only waits on the trust prompt, so none is started
        try:
            if str(path) in trusted_folders(devenv.claude_dir()):
                return None
        except (OSError, TrustError) as e:
            detail = f"could not read Claude Code's trust: {e}"
            return {"unit": unit, "status": "failed", "detail": detail}
        detail = f"{path} is not trusted; POST /projects/{name}/trust first"
        return {"unit": unit, "status": "untrusted", "detail": detail}

    def _systemctl(self, systemctl: str, *args: str) -> int:
        try:
            return subprocess.run(
                [systemctl, "--user", *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=SYSTEMD_TIMEOUT_SECONDS,
            ).returncode
        except subprocess.TimeoutExpired:
            return 124

    def _stop_remote(self, unit: str, systemctl: str) -> dict | None:
        try:
            done = subprocess.run(
                [systemctl, "--user", "stop", unit],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=SYSTEMD_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return {
                "unit": unit,
                "status": "failed",
                "detail": "systemctl stop timed out",
            }
        if done.returncode in (0, SYSTEMCTL_UNIT_NOT_LOADED):
            return None
        return {"unit": unit, "status": "failed", "detail": _tail(done.stderr)}

    def _start_remote(
        self, unit: str, systemd_run: str, docker: str, name: str, path: Path
    ) -> dict:
        refusal = self._trust_refusal(unit, name, path)
        if refusal:
            return refusal
        container = self._container(name)
        character = env_value(self._env_dir(name), "CHARACTER") or container
        # its own unit, so the session outlives a restart of uplink and logs to the journal
        try:
            done = subprocess.run(
                [
                    systemd_run,
                    "--user",
                    f"--unit={unit}",
                    "--collect",
                    "--quiet",
                    f"--working-directory={path}",
                    "--",
                    *devenv.remote_command(docker, path, container, character),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=SYSTEMD_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return {"unit": unit, "status": "failed", "detail": "systemd-run timed out"}
        if done.returncode != 0:
            return {"unit": unit, "status": "failed", "detail": _tail(done.stderr)}
        return {"unit": unit, "status": "started"}

    def restart(self, name: str) -> dict:
        path = self._actionable(name)
        docker = devenv.docker()
        systemctl, systemd_run = self._systemd()
        unit = REMOTE_UNIT_PREFIX + slugify(name)
        with self._busy(name):
            stop_failure = self._stop_remote(unit, systemctl)
            result = self._compose(name, path, docker, "restart")
            if result["exit_code"] != 0:
                result["remote"] = None
            elif stop_failure:
                result["remote"] = stop_failure
            else:
                result["remote"] = self._start_remote(
                    unit, systemd_run, docker, name, path
                )
        return result

    def ensure_running(self, name: str) -> dict:
        path = self._actionable(name)
        docker = devenv.docker()
        systemctl, systemd_run = self._systemd()
        unit = REMOTE_UNIT_PREFIX + slugify(name)
        with self._busy(name):
            running = any(
                c["project"] == name and c["state"] == "running"
                for c in self.containers.list()
            )
            result = {"started": not running, "up": None, "remote": None}
            if not running:
                result["up"] = self._compose(name, path, docker, "up")
                if result["up"]["exit_code"] != 0:
                    return result
            if self._systemctl(systemctl, "is-active", "--quiet", unit) == 0:
                result["remote"] = {"unit": unit, "status": "already_running"}
            else:
                result["remote"] = self._start_remote(
                    unit, systemd_run, docker, name, path
                )
        return result
