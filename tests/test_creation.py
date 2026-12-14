import json
import os
import subprocess
import sys
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.devenv import make_env, make_project
from uplink import creation as creation_module
from uplink import devenv
from uplink.creation import Creation
from uplink.projects import slugify

TEMPLATE_SOUL = "# SOUL.md\n\nwritten by the template\n"
SOUL = "# SOUL.md — Bartmoss\n\nA netrunner.\n"

# taken before the fixtures replace subprocess.run with a fake
real_run = subprocess.run


class Inline:
    def submit(self, fn, *args):
        fn(*args)


class Held:
    """Keeps submitted jobs waiting, as a busy worker would."""

    def __init__(self):
        self.waiting = []

    def submit(self, fn, *args):
        self.waiting.append((fn, args))


@pytest.fixture
def init_fails():
    return {"init": False}


@pytest.fixture
def github():
    """What the fake gh answers: the login, the fork made, whether it was there before, and how often it is not ready."""
    return {
        "login": "someone-else",
        "fork": "someone-else/agent-thing",
        "existing": "HTTP 404",
        "not_ready": 0,
    }


def gh(command, github):
    if command[2:] == ["user", "--jq", ".login"]:
        return SimpleNamespace(returncode=0, stdout=github["login"] + "\n", stderr="")
    if command[2:4] == ["--method", "POST"]:
        if github["fork"] is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404\n")
        return SimpleNamespace(returncode=0, stdout=github["fork"] + "\n", stderr="")
    if not command[2].endswith("/commits?per_page=1"):
        if github["existing"] is None:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=1, stdout="", stderr=f"gh: {github['existing']}\n"
        )
    if github["not_ready"]:
        github["not_ready"] -= 1
        return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 409\n")
    return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(creation_module.time, "sleep", slept.append)
    return slept


def render(command):
    """What copier copy leaves from agent-base: the project, with its host files still inside."""
    data = dict(a.split("=", 1) for a in command if "=" in a and not a.startswith("-"))
    project = Path(command[-1])
    (project / ".shard").mkdir(parents=True)
    (project / ".shard" / "soul.md").write_text(TEMPLATE_SOUL)
    (project / "compose.yaml").write_text("services: {}\n")
    (project / ".copier-answers.yml").write_text(
        "_src_path: gh:karshosphere/agent-base\n"
    )
    (project / ".env").write_text(
        f"PROJECT_SLUG={data['project_slug']}\nPROJECT_ROOT={project}\n"
        f"CHARACTER={data['character']}\n"
    )


@pytest.fixture
def runs(monkeypatch, config, init_fails, github, sleeps):
    calls = []

    def run(command, cwd=None, env=None, **kwargs):
        calls.append({"command": command, "cwd": cwd, "env": env})
        if command[1] == "api":
            return gh(command, github)
        if command[1] == "copy":
            if init_fails["init"]:
                return SimpleNamespace(returncode=1, stdout="cloning failed\n")
            render(command)
            return SimpleNamespace(returncode=0, stdout="rendered\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(creation_module.subprocess, "run", run)
    monkeypatch.setattr(
        creation_module.shutil, "which", lambda name: f"/usr/local/bin/{name}"
    )
    return calls


@pytest.fixture
def made(app, config, runs):
    app.state.creation = Creation(config, executor=Inline())
    config.soul_dir.mkdir()
    (config.soul_dir / "Bartmoss_soul.md").write_text(SOUL)
    return app.state.creation


def create(client, auth, **fields):
    body = {
        "name": "Bartmoss",
        "fork": "karshPrime/agent-bartmoss",
        "character": "Bartmoss",
    }
    body.update(fields)
    body = {k: v for k, v in body.items() if v is not None}
    return client.post("/projects", headers=auth, json=body)


def test_needs_token(client, made, runs):
    response = client.post("/projects", json={"name": "x", "character": "X"})
    assert response.status_code == 401
    assert runs == []


def test_creates_a_project(client, auth, made, runs, config, home):
    response = create(client, auth)
    assert response.status_code == 202
    job = response.json()
    assert response.headers["location"] == f"/jobs/{job['id']}"
    assert (job["project"], job["state"], job["step"]) == ("Bartmoss", "done", None)
    copy, git_init, add, env_commit, commit = runs
    project = config.projects_dir / "Bartmoss"
    assert copy["command"] == [
        "/usr/local/bin/copier",
        "copy",
        "--trust",
        "--defaults",
        "--data",
        f"projects_dir={config.projects_dir}",
        "--data",
        "project_name=Bartmoss",
        "--data",
        "project_slug=bartmoss",
        "--data",
        "fork_url=karshPrime/agent-bartmoss",
        "--data",
        "character=Bartmoss",
        "gh:karshosphere/agent-base",
        str(project),
    ]
    assert copy["cwd"] == config.projects_dir
    env_dir = config.envs_dir / "bartmoss"
    for file in ["compose.yaml", ".env", ".copier-answers.yml"]:
        assert (env_dir / file).is_file()
        assert not (project / file).exists()
    assert [c["cwd"] for c in (git_init, add, env_commit)] == [config.envs_dir] * 3
    assert git_init["command"] == ["git", "init", "-q"]
    assert add["command"] == ["git", "add", "--", "bartmoss"]
    assert env_commit["command"][-4:] == [
        "-m",
        f"bartmoss: compose file and environment for {project}",
        "--",
        "bartmoss",
    ]
    assert (home / ".local/blackice/claude-managed/managed-settings.json").exists()
    assert (project / ".shard" / "soul.md").read_text() == SOUL
    assert commit["cwd"] == config.projects_dir / "Bartmoss"
    assert commit["command"][-3:] == ["Soul for Bartmoss", "--", ".shard/soul.md"]
    assert "core.hooksPath=/dev/null" in commit["command"]


def test_creates_from_a_repo_that_is_not_a_fork(client, auth, made, runs):
    response = create(client, auth, fork=None, repo="karshPrime/Bartmoss")
    assert response.status_code == 202
    assert "fork_url=karshPrime/Bartmoss" in runs[0]["command"]


@pytest.mark.parametrize(
    "fields",
    [
        {"fork": None},
        {"repo": "karshPrime/other"},
        {"upstream": "someone/thing"},
    ],
)
def test_needs_exactly_one_repository(client, auth, made, runs, fields):
    response = create(client, auth, **fields)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_repo"
    assert runs == []


@pytest.mark.parametrize(
    "fork",
    [
        "karshPrime",
        "karshPrime/..",
        "karshPrime/agent/x",
        "https://github.com/karshPrime/agent-x",
        "-x/agent",
        "karshPrime/agent x",
        "karshPrime/agent;id",
    ],
)
def test_refuses_bad_repository_names(client, auth, made, runs, fork):
    response = create(client, auth, fork=fork)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_repo"
    assert runs == []


def test_forks_an_upstream_repository_first(client, auth, made, runs, config):
    response = create(client, auth, fork=None, upstream="someone/thing")
    assert response.status_code == 202
    job = response.json()
    assert (job["state"], job["repo"]) == ("done", "someone-else/agent-thing")
    assert "forked someone/thing as someone-else/agent-thing" in job["output"]
    commands = [c["command"] for c in runs]
    assert commands[:4] == [
        ["/usr/local/bin/gh", "api", "user", "--jq", ".login"],
        ["/usr/local/bin/gh", "api", "repos/someone-else/agent-thing", "--silent"],
        [
            "/usr/local/bin/gh",
            "api",
            "--method",
            "POST",
            "repos/someone/thing/forks",
            "-f",
            "name=agent-thing",
            "--jq",
            ".full_name",
        ],
        [
            "/usr/local/bin/gh",
            "api",
            "repos/someone-else/agent-thing/commits?per_page=1",
            "--silent",
        ],
    ]
    assert "fork_url=someone-else/agent-thing" in commands[4]


def test_waits_for_the_fork_to_be_ready(client, auth, made, runs, github, sleeps):
    github["not_ready"] = 2
    job = create(client, auth, fork=None, upstream="someone/thing").json()
    assert job["state"] == "done"
    assert sleeps == [creation_module.FORK_WAIT_SECONDS] * 2


def test_names_the_fork_with_the_configured_prefix(
    client, auth, app, config, runs, github
):
    app.state.creation = Creation(replace(config, fork_prefix="bot."), Inline())
    config.soul_dir.mkdir()
    (config.soul_dir / "Bartmoss_soul.md").write_text(SOUL)
    github["fork"] = "someone-else/bot.thing"
    job = create(client, auth, fork=None, upstream="someone/thing").json()
    assert job["repo"] == "someone-else/bot.thing"
    assert runs[1]["command"][2] == "repos/someone-else/bot.thing"
    assert "name=bot.thing" in runs[2]["command"]


@pytest.mark.parametrize(
    "forked", [None, "someone/agent-thing", "someone-else/thing", "someone-else/a;b"]
)
def test_a_failed_fork_leaves_the_job_failed(client, auth, made, runs, github, forked):
    github["fork"] = forked
    job = create(client, auth, fork=None, upstream="someone/thing").json()
    assert (job["state"], job["step"]) == ("failed", "fork")
    assert [c["command"][1] for c in runs] == ["api", "api", "api"]


@pytest.mark.parametrize("existing", [None, "HTTP 502"])
def test_never_reuses_a_fork_that_already_exists(
    client, auth, made, runs, github, existing
):
    github["existing"] = existing
    job = create(client, auth, fork=None, upstream="someone/thing").json()
    assert (job["state"], job["step"]) == ("failed", "fork")
    assert len(runs) == 2
    if existing is None:
        assert "someone-else/agent-thing already exists" in job["output"]


def test_notes_a_fork_that_never_becomes_ready(
    client, auth, made, runs, github, sleeps
):
    github["not_ready"] = creation_module.FORK_WAIT_ATTEMPTS
    job = create(client, auth, fork=None, upstream="someone/thing").json()
    assert "still has no commits to clone; trying anyway" in job["output"]
    assert len(sleeps) == creation_module.FORK_WAIT_ATTEMPTS
    assert job["state"] == "done"


@pytest.mark.parametrize(
    "owners, allowed",
    [(["*"], True), (["Someone"], True), (["other"], False), ([], False)],
)
def test_upstream_owners_can_be_limited(
    client, auth, app, config, runs, owners, allowed
):
    limited = replace(config, allowed_upstream_owners=tuple(owners))
    app.state.creation = Creation(limited, Inline())
    config.soul_dir.mkdir()
    (config.soul_dir / "Bartmoss_soul.md").write_text(SOUL)
    response = create(client, auth, fork=None, upstream="someone/thing")
    if allowed:
        assert response.status_code == 202
    else:
        assert response.status_code == 403
        assert response.json()["error"] == "owner_not_allowed"
        assert runs == []


@pytest.mark.parametrize("upstream", ["someone", "someone/..", "-x/thing", "a/b c"])
def test_refuses_bad_upstream_names(client, auth, made, runs, upstream):
    response = create(client, auth, fork=None, upstream=upstream)
    assert response.json()["error"] == "invalid_repo"
    assert runs == []


def test_needs_gh_only_to_fork(client, auth, made, runs, monkeypatch):
    monkeypatch.setattr(
        creation_module.shutil,
        "which",
        lambda name: None if name == "gh" else f"/usr/local/bin/{name}",
    )
    response = create(client, auth, fork=None, upstream="someone/thing")
    assert response.status_code == 503
    assert response.json()["error"] == "gh_unavailable"
    assert create(client, auth).status_code == 202


def test_refuses_owners_that_are_not_allowed(client, auth, made, runs):
    response = create(client, auth, fork="someone/agent-bartmoss")
    assert response.status_code == 403
    assert response.json()["error"] == "owner_not_allowed"
    assert runs == []


def test_owner_matches_in_any_case(client, auth, made, runs):
    assert create(client, auth, fork="karshprime/agent-bartmoss").status_code == 202


@pytest.mark.parametrize("name", ["..", ".hidden", "-rf", "a/b", "a b", "$(id)", ""])
def test_refuses_bad_names(client, auth, made, runs, name):
    response = create(client, auth, name=name)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_name"


@pytest.mark.parametrize(
    "character", ["", "1st", "a" * 41, "Bart\n", "--data", "Bart;id"]
)
def test_refuses_bad_characters(client, auth, made, runs, character):
    response = create(client, auth, character=character)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_character"
    assert runs == []


def test_refuses_an_existing_project(client, auth, made, runs, config):
    make_project(config, "Bartmoss")
    response = create(client, auth)
    assert response.status_code == 409
    assert response.json()["error"] == "already_exists"
    assert runs == []


def test_refuses_a_leftover_devenv_folder(client, auth, made, runs, config):
    (config.envs_dir / "bartmoss").mkdir(parents=True)
    assert create(client, auth).json()["error"] == "already_exists"


def test_refuses_a_character_already_played(client, auth, made, runs, config):
    project = config.projects_dir / "Judy"
    (project / "main").mkdir(parents=True)
    make_env(config, "judy", project_root=project, character="Judy")
    (config.soul_dir / "Jude_soul.md").write_text(SOUL)
    response = create(client, auth, name="Jude", character="judy")
    assert response.status_code == 409
    assert response.json()["error"] == "character_taken"
    assert runs == []


def test_refuses_a_name_or_character_already_being_created(
    client, auth, app, config, runs
):
    app.state.creation = Creation(config, executor=Held())
    config.soul_dir.mkdir()
    for name in ["Bartmoss", "Other"]:
        (config.soul_dir / f"{name}_soul.md").write_text(SOUL)
    assert create(client, auth).status_code == 202
    assert create(client, auth).json()["error"] == "already_exists"
    response = create(client, auth, name="Other", fork="karshPrime/agent-other")
    assert response.json()["error"] == "character_taken"


def test_needs_a_soul(client, auth, made, runs, config):
    (config.soul_dir / "Bartmoss_soul.md").unlink()
    response = create(client, auth)
    assert response.status_code == 404
    assert response.json()["error"] == "soul_not_found"


def test_never_follows_a_symlinked_soul(client, auth, made, runs, config, tmp_path):
    secret = tmp_path / "token"
    secret.write_text("the uplink token")
    soul = config.soul_dir / "Bartmoss_soul.md"
    soul.unlink()
    soul.symlink_to(secret)
    response = create(client, auth)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_soul"
    assert runs == []


def test_never_reads_from_a_symlinked_soul_folder(
    client, auth, made, runs, config, tmp_path
):
    real = tmp_path / "elsewhere"
    config.soul_dir.rename(real)
    config.soul_dir.symlink_to(real)
    assert create(client, auth).json()["error"] == "invalid_soul"


@pytest.mark.parametrize("content", [b"x" * (64 * 1024 + 1), b"\xff\xfe not text"])
def test_refuses_souls_that_are_too_big_or_not_text(
    client, auth, made, runs, config, content
):
    (config.soul_dir / "Bartmoss_soul.md").write_bytes(content)
    assert create(client, auth).json()["error"] == "invalid_soul"


def test_refuses_a_soul_that_is_not_a_file(client, auth, made, runs, config):
    soul = config.soul_dir / "Bartmoss_soul.md"
    soul.unlink()
    soul.mkdir()
    assert create(client, auth).json()["error"] == "invalid_soul"


def test_refuses_a_soul_that_is_a_fifo(client, auth, made, runs, config):
    soul = config.soul_dir / "Bartmoss_soul.md"
    soul.unlink()
    os.mkfifo(soul)
    assert create(client, auth).json()["error"] == "invalid_soul"
    assert runs == []


def test_a_failed_init_leaves_the_job_failed(
    client, auth, made, runs, config, init_fails
):
    init_fails["init"] = True
    job = create(client, auth).json()
    assert (job["state"], job["step"]) == ("failed", "init")
    assert "cloning failed" in job["output"]
    assert len(runs) == 1


def test_an_unchanged_soul_is_not_committed(client, auth, made, runs, config):
    (config.soul_dir / "Bartmoss_soul.md").write_text(TEMPLATE_SOUL)
    job = create(client, auth).json()
    assert job["state"] == "done"
    assert [c["command"][1] for c in runs] == ["copy", "init", "add", "commit"]


def test_reuses_the_repository_holding_every_environment(
    client, auth, made, runs, config
):
    (config.envs_dir / ".git").mkdir(parents=True)
    create(client, auth)
    assert [c["command"][1] for c in runs][:3] == ["copy", "add", "commit"]


def test_uses_the_template_the_host_sets(client, auth, app, config, runs):
    app.state.creation = Creation(
        replace(config, template="gh:karshPrime/agent-base"), Inline()
    )
    config.soul_dir.mkdir()
    (config.soul_dir / "Bartmoss_soul.md").write_text(SOUL)
    create(client, auth)
    assert runs[0]["command"][-2] == "gh:karshPrime/agent-base"


def test_a_failed_environment_commit_leaves_the_job_failed(
    client, auth, made, monkeypatch, runs
):
    run = creation_module.subprocess.run

    def failing_commit(command, **kwargs):
        if command[:2] == ["git", "commit"] and "--" in command[-2:]:
            if command[-1] == "bartmoss":
                runs.append({"command": command})
                return SimpleNamespace(returncode=1, stdout="no identity\n")
        return run(command, **kwargs)

    monkeypatch.setattr(creation_module.subprocess, "run", failing_commit)
    job = create(client, auth).json()
    assert (job["state"], job["step"]) == ("failed", "env")
    assert "no identity" in job["output"]


def test_a_step_with_output_that_is_not_utf8_still_succeeds(
    client, auth, made, monkeypatch, runs
):
    run = creation_module.subprocess.run

    def latin1_commit(command, **kwargs):
        if command[:2] == ["git", "commit"]:
            script = "import sys; sys.stdout.buffer.write(b'caf\\xe9\\n')"
            return real_run([sys.executable, "-c", script], **kwargs)
        return run(command, **kwargs)

    monkeypatch.setattr(creation_module.subprocess, "run", latin1_commit)
    job = create(client, auth).json()
    assert job["state"] == "done"
    assert "caf\ufffd" in job["output"]


def claude_state():
    return devenv.claude_dir() / ".claude.json"


def test_trusts_the_new_project_for_claude(client, auth, made, runs, config):
    devenv.claude_dir().mkdir(parents=True)
    others = {
        "numStartups": 12,
        "projects": {"/home/me/Blackwall/Judy": {"hasTrustDialogAccepted": True}},
    }
    claude_state().write_text(json.dumps(others))
    job = create(client, auth).json()
    assert (job["state"], job["step"]) == ("done", None)
    state = json.loads(claude_state().read_text())
    project = str(config.projects_dir / "Bartmoss")
    assert state["projects"][project] == {"hasTrustDialogAccepted": True}
    del state["projects"][project]
    assert state == others
    backup = devenv.claude_dir() / ".claude.json.uplink-backup"
    assert json.loads(backup.read_text()) == others


def test_trust_creates_a_missing_claude_state(client, auth, made, runs, config, home):
    job = create(client, auth).json()
    assert job["state"] == "done"
    assert claude_state() == home / ".local/blackice/claude/.claude.json"
    state = json.loads(claude_state().read_text())
    project = str(config.projects_dir / "Bartmoss")
    assert state == {"projects": {project: {"hasTrustDialogAccepted": True}}}


def test_trusts_even_when_the_soul_is_unchanged(client, auth, made, runs, config):
    (config.soul_dir / "Bartmoss_soul.md").write_text(TEMPLATE_SOUL)
    assert create(client, auth).json()["state"] == "done"
    assert str(config.projects_dir / "Bartmoss") in claude_state().read_text()


def test_trusts_the_resolved_folder_under_a_linked_projects_dir(
    client, auth, made, runs, config, tmp_path
):
    linked = tmp_path / "linked"
    linked.symlink_to(config.projects_dir)
    made.config = replace(config, projects_dir=linked)
    assert create(client, auth).json()["state"] == "done"
    projects = json.loads(claude_state().read_text())["projects"]
    assert list(projects) == [str(config.projects_dir.resolve() / "Bartmoss")]


@pytest.mark.parametrize("body", ["{not json", "[]", '{"projects": []}'])
def test_unusable_claude_state_fails_at_trust(client, auth, made, runs, config, body):
    devenv.claude_dir().mkdir(parents=True)
    claude_state().write_text(body)
    job = create(client, auth).json()
    assert (job["state"], job["step"]) == ("failed", "trust")
    assert ".claude.json" in job["output"]
    assert claude_state().read_text() == body


def test_never_follows_a_symlinked_claude_state(
    client, auth, made, runs, config, tmp_path
):
    secret = tmp_path / "secret.json"
    secret.write_text('{"token": "hunter2"}')
    devenv.claude_dir().mkdir(parents=True)
    claude_state().symlink_to(secret)
    job = create(client, auth).json()
    assert (job["state"], job["step"]) == ("failed", "trust")
    assert claude_state().is_symlink()
    assert secret.read_text() == '{"token": "hunter2"}'


def test_reports_a_job(client, auth, made, runs):
    job = create(client, auth).json()
    response = client.get(f"/jobs/{job['id']}", headers=auth)
    assert response.status_code == 200
    assert response.json()["state"] == "done"


def test_unknown_job(client, auth, made):
    response = client.get("/jobs/nope", headers=auth)
    assert response.status_code == 404
    assert response.json()["error"] == "job_not_found"


def test_needs_copier(client, auth, made, runs, monkeypatch):
    monkeypatch.setattr(creation_module.shutil, "which", lambda name: None)
    response = create(client, auth)
    assert response.status_code == 503
    assert response.json()["error"] == "copier_unavailable"


def test_lists_characters(client, auth, made, config):
    for name, character in [("Judy", "Judy"), ("blog", "")]:
        project = config.projects_dir / name
        (project / "main").mkdir(parents=True)
        make_env(config, slugify(name), project_root=project, character=character)
    (config.envs_dir / "sneaky").symlink_to(config.envs_dir / "judy")
    assert client.get("/characters", headers=auth).json() == {
        "characters": [
            {"project": "blog", "character": None},
            {"project": "Judy", "character": "Judy"},
        ]
    }


def test_characters_need_a_token(client, made):
    assert client.get("/characters").status_code == 401


def test_creation_is_audited(client, auth, made, runs, config):
    job = create(client, auth).json()
    record = json.loads(config.audit_log.read_text().splitlines()[-1])
    assert (record["action"], record["project"], record["outcome"]) == (
        "create",
        "Bartmoss",
        202,
    )
    assert (record["repo"], record["character"], record["job"]) == (
        "karshPrime/agent-bartmoss",
        "Bartmoss",
        job["id"],
    )


def test_upstream_is_audited(client, auth, made, runs, config):
    create(client, auth, fork=None, upstream="someone/thing")
    record = json.loads(config.audit_log.read_text().splitlines()[-1])
    assert record["upstream"] == "someone/thing"
