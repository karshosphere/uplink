import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.devenv import make_env, make_project
from tests.fake_docker import FakeDocker
from uplink import devenv
from uplink import projects as projects_module
from uplink.docker_ops import Containers
from uplink.errors import UplinkError
from uplink.projects import Projects

# taken before the fixtures replace subprocess.run with a fake
real_run = subprocess.run


@pytest.fixture
def root(config):
    return config.projects_dir


@pytest.fixture
def fake(app, config, root):
    make_project(config, "blog")
    make_project(config, "shop")
    make_project(config, "notes", compose=False)
    make_project(config, "Judy")
    make_env(config, "gone", project_root=root / "gone")
    (root / "README.md").write_text("not a project")

    envs = config.envs_dir
    fake = FakeDocker()
    fake.add("judy", "running", str(envs))
    fake.add("judy-devcontainer", "running", str(envs / "judy"))
    fake.add("blog-devcontainer", "running", str(envs / "blog"))
    fake.add("blog-db", "running", str(envs / "blog"))
    fake.add("shop-devcontainer", "exited", str(envs / "shop"))
    app.state.containers = Containers(lambda: fake, config)
    app.state.projects = Projects(config, app.state.containers)
    return fake


def claude_state(projects: dict) -> Path:
    state = devenv.claude_dir() / ".claude.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"projects": projects}))
    return state


@pytest.fixture
def trusted(root):
    """Every project trusted, as creation leaves it."""
    return claude_state(
        {
            str((root / name).resolve()): {"hasTrustDialogAccepted": True}
            for name in ("blog", "shop", "Judy")
        }
    )


@pytest.fixture
def active_units():
    """Remote control units the fake systemd reports as running."""
    return set()


@pytest.fixture
def runs(monkeypatch, active_units):
    calls = []

    def run(command, cwd=None, timeout=None, **kwargs):
        calls.append({"command": command, "cwd": cwd, "timeout": timeout, **kwargs})
        if command[1:3] == ["--user", "is-active"]:
            return SimpleNamespace(
                returncode=0 if command[-1] in active_units else 3,
                stdout="",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="started\n", stderr="")

    monkeypatch.setattr(
        projects_module.shutil, "which", lambda name: f"/usr/local/bin/{name}"
    )
    monkeypatch.setattr(projects_module.subprocess, "run", run)
    return calls


def test_needs_token(client, fake, runs):
    assert client.get("/projects").status_code == 401
    assert client.post("/projects/blog/up").status_code == 401
    assert runs == []


def test_lists_projects_with_containers(client, auth, fake, root):
    listed = client.get("/projects", headers=auth).json()["projects"]
    assert [p["name"] for p in listed] == ["Judy", "blog", "shop"]
    judy, blog, shop = listed
    assert judy["protected"] is True
    assert blog["protected"] is False
    assert blog["path"] == str((root / "blog").resolve())
    assert sorted(c["name"] for c in blog["containers"]) == [
        "blog-db",
        "blog-devcontainer",
    ]
    assert shop["containers"] == [
        {"name": "shop-devcontainer", "state": "exited", "status": "Exited (0)"}
    ]


def test_lists_nothing_without_projects_dir(client, auth, fake, root):
    fake.by_name.clear()
    for child in sorted(root.rglob("*"), reverse=True):
        child.rmdir() if child.is_dir() else child.unlink()
    root.rmdir()
    assert client.get("/projects", headers=auth).json() == {"projects": []}


def compose(config, project, *args):
    env_dir = config.envs_dir.resolve() / project
    return [
        "/usr/local/bin/docker",
        "compose",
        "--project-directory",
        str(env_dir),
        "-f",
        str(env_dir / "compose.yaml"),
        *args,
    ]


@pytest.mark.parametrize("action, args", [("up", ["up", "-d"]), ("down", ["stop"])])
def test_runs_compose_for_the_project(
    client, auth, fake, runs, root, config, monkeypatch, action, args
):
    monkeypatch.setenv("PROJECT_ROOT", "/somewhere/else")
    response = client.post(f"/projects/blog/{action}", headers=auth)
    assert response.status_code == 200
    assert response.json() == {
        "command": compose(config, "blog", *args),
        "exit_code": 0,
        "timed_out": False,
        "stdout": "started\n",
        "stderr": "",
    }
    (call,) = runs
    assert call["cwd"] == (root / "blog").resolve()
    assert call["timeout"] == config.command_timeout_seconds
    assert call["stdin"] == subprocess.DEVNULL
    assert "PROJECT_ROOT" not in call["env"]


def test_up_makes_the_folders_claude_mounts(client, auth, fake, runs, home):
    client.post("/projects/blog/up", headers=auth)
    blackice = home / ".local/blackice"
    assert (blackice / "claude").is_dir()
    assert (blackice / "configs/vim").is_file()
    settings = (blackice / "claude-managed/managed-settings.json").read_text()
    assert '"allowManagedHooksOnly": true' in settings


def test_up_keeps_existing_managed_settings(client, auth, fake, runs, home):
    settings = home / ".local/blackice/claude-managed/managed-settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}\n")
    client.post("/projects/blog/up", headers=auth)
    assert settings.read_text() == "{}\n"


def test_up_reports_folders_it_cannot_make(client, auth, fake, runs, home):
    (home / ".local").write_text("in the way")
    response = client.post("/projects/blog/up", headers=auth)
    assert response.status_code == 500
    assert response.json()["error"] == "setup_failed"
    assert runs == []


def test_up_keeps_output_that_is_not_utf8(client, auth, fake, runs, monkeypatch):
    def latin1(command, **kwargs):
        script = "import sys; sys.stdout.buffer.write(b'caf\\xe9\\n')"
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(projects_module.subprocess, "run", latin1)
    response = client.post("/projects/blog/up", headers=auth)
    assert response.status_code == 200
    assert response.json()["stdout"] == "caf\ufffd\n"


@pytest.mark.parametrize("action", ["up", "down"])
def test_refuses_protected_projects(client, auth, fake, runs, action):
    response = client.post(f"/projects/Judy/{action}", headers=auth)
    assert response.status_code == 403
    assert response.json()["error"] == "protected"
    assert runs == []


def test_reports_failures(client, auth, fake, monkeypatch, runs):
    monkeypatch.setattr(
        projects_module.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=1, stdout="", stderr="no such service\n"
        ),
    )
    body = client.post("/projects/blog/up", headers=auth).json()
    assert body["exit_code"] == 1
    assert body["stderr"] == "no such service\n"


def test_reports_timeouts(client, auth, fake, monkeypatch, runs):
    def slow(command, timeout, **kwargs):
        raise subprocess.TimeoutExpired(
            command, timeout, output=b"building...", stderr=None
        )

    monkeypatch.setattr(projects_module.subprocess, "run", slow)
    body = client.post("/projects/blog/up", headers=auth).json()
    assert body["timed_out"] is True
    assert body["exit_code"] is None
    assert body["stdout"] == "building..."


def test_trims_long_output(client, auth, fake, monkeypatch, runs):
    monkeypatch.setattr(
        projects_module.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="x" * 100_000 + "end", stderr=""
        ),
    )
    stdout = client.post("/projects/blog/up", headers=auth).json()["stdout"]
    assert len(stdout) == projects_module.OUTPUT_LIMIT
    assert stdout.endswith("end")


def test_refuses_a_second_action_while_one_runs(client, auth, fake, runs, app):
    lock = app.state.projects._locks["blog"]
    lock.acquire()
    try:
        response = client.post("/projects/blog/down", headers=auth)
    finally:
        lock.release()
    assert response.status_code == 409
    assert response.json()["error"] == "busy"
    assert runs == []


def test_missing_docker(client, auth, fake, monkeypatch, runs):
    monkeypatch.setattr(devenv.shutil, "which", lambda name: None)
    response = client.post("/projects/blog/up", headers=auth)
    assert response.status_code == 503
    assert response.json()["error"] == "docker_unavailable"


def test_audits_compose(client, auth, fake, runs, config):
    client.post("/projects/blog/up", headers=auth)
    record = json.loads(config.audit_log.read_text().splitlines()[-1])
    assert record["project"] == "blog"
    assert record["command"] == compose(config, "blog", "up", "-d")
    assert record["exit_code"] == 0


def commands(runs):
    return [call["command"] for call in runs]


SYSTEMD_RUN_BLOG = [
    "/usr/local/bin/systemd-run",
    "--user",
    "--unit=uplink-remote-blog",
    "--collect",
    "--quiet",
]


def remote_control(path, container, name):
    return [
        "--",
        "/bin/sh",
        "-c",
        devenv.REMOTE_SCRIPT,
        "sh",
        "/usr/local/bin/docker",
        "exec",
        "-w",
        str(path),
        container,
        "claude",
        "remote-control",
        "--permission-mode",
        "auto",
        "--name",
        name,
    ]


def test_restart_restarts_then_starts_remote_control(
    client, auth, fake, runs, root, config, trusted
):
    response = client.post("/projects/blog/restart", headers=auth)
    assert response.status_code == 200
    body = response.json()
    assert body["exit_code"] == 0
    assert body["remote"] == {"unit": "uplink-remote-blog", "status": "started"}
    stop, restart, remote = commands(runs)
    assert stop == ["/usr/local/bin/systemctl", "--user", "stop", "uplink-remote-blog"]
    assert restart == compose(config, "blog", "restart")
    assert runs[1]["cwd"] == (root / "blog").resolve()
    assert remote[:5] == SYSTEMD_RUN_BLOG
    path = (root / "blog").resolve()
    assert remote[5] == f"--working-directory={path}"
    assert remote[6:] == remote_control(path, "blog", "blog")


def test_remote_control_goes_by_the_character_in_the_named_container(
    client, auth, fake, runs, root, config, trusted
):
    env = config.envs_dir / "blog" / ".env"
    env.write_text(
        f"PROJECT_SLUG=blog-dev\nPROJECT_ROOT={root / 'blog'}\nCHARACTER=Alt Cunningham\n"
    )
    client.post("/projects/blog/restart", headers=auth)
    remote = commands(runs)[-1]
    assert remote[6:] == remote_control(
        (root / "blog").resolve(), "blog-dev", "Alt Cunningham"
    )


def test_restart_skips_remote_control_when_restart_fails(
    client, auth, fake, monkeypatch, runs
):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        return SimpleNamespace(returncode=1, stdout="", stderr="no such service\n")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/blog/restart", headers=auth).json()
    assert body["exit_code"] == 1
    assert body["remote"] is None
    assert not any("systemd-run" in c[0] for c in commands(runs))


def test_restart_treats_an_unloaded_unit_as_stopped(
    client, auth, fake, monkeypatch, runs, trusted
):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        if command[1:3] == ["--user", "stop"]:
            return SimpleNamespace(returncode=5, stdout="", stderr="not loaded\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/blog/restart", headers=auth).json()
    assert body["remote"] == {"unit": "uplink-remote-blog", "status": "started"}


def test_restart_reports_a_remote_session_that_will_not_stop(
    client, auth, fake, monkeypatch, runs
):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        if command[1:3] == ["--user", "stop"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="access denied\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/blog/restart", headers=auth).json()
    assert body["exit_code"] == 0
    assert body["remote"] == {
        "unit": "uplink-remote-blog",
        "status": "failed",
        "detail": "access denied\n",
    }
    assert not any("systemd-run" in c[0] for c in commands(runs))


def test_restart_reports_a_stop_that_hangs(client, auth, fake, monkeypatch, runs):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        if command[1:3] == ["--user", "stop"]:
            raise projects_module.subprocess.TimeoutExpired(command, 30)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/blog/restart", headers=auth).json()
    assert body["remote"] == {
        "unit": "uplink-remote-blog",
        "status": "failed",
        "detail": "systemctl stop timed out",
    }
    assert not any("systemd-run" in c[0] for c in commands(runs))


def test_ensure_running_starts_a_stopped_project(
    client, auth, fake, runs, config, trusted
):
    body = client.post("/projects/shop/ensure-running", headers=auth).json()
    assert body["started"] is True
    assert body["up"]["command"] == compose(config, "shop", "up", "-d")
    assert body["up"]["exit_code"] == 0
    assert body["remote"] == {"unit": "uplink-remote-shop", "status": "started"}
    assert [c[:3] for c in commands(runs)] == [
        compose(config, "shop")[:3],
        ["/usr/local/bin/systemctl", "--user", "is-active"],
        ["/usr/local/bin/systemd-run", "--user", "--unit=uplink-remote-shop"],
    ]


def test_ensure_running_leaves_a_running_project_up(client, auth, fake, runs, trusted):
    body = client.post("/projects/blog/ensure-running", headers=auth).json()
    assert body["started"] is False
    assert body["up"] is None
    assert body["remote"]["status"] == "started"
    assert not any(c[1] == "compose" for c in commands(runs))


def test_ensure_running_keeps_a_running_remote_session(
    client, auth, fake, runs, active_units
):
    active_units.add("uplink-remote-blog")
    body = client.post("/projects/blog/ensure-running", headers=auth).json()
    assert body["remote"] == {"unit": "uplink-remote-blog", "status": "already_running"}
    assert not any("systemd-run" in c[0] for c in commands(runs))


def test_ensure_running_stops_when_up_fails(
    client, auth, fake, monkeypatch, runs, config
):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        return SimpleNamespace(returncode=1, stdout="", stderr="build failed\n")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/shop/ensure-running", headers=auth).json()
    assert body["up"]["exit_code"] == 1
    assert body["remote"] is None
    assert commands(runs) == [compose(config, "shop", "up", "-d")]


def test_remote_control_that_fails_to_start_is_reported(
    client, auth, fake, monkeypatch, runs, trusted
):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        if command[0].endswith("systemd-run"):
            return SimpleNamespace(returncode=1, stdout="", stderr="unit exists\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/blog/restart", headers=auth).json()
    assert body["remote"] == {
        "unit": "uplink-remote-blog",
        "status": "failed",
        "detail": "unit exists\n",
    }


def test_remote_control_that_hangs_is_reported(
    client, auth, fake, monkeypatch, runs, trusted
):
    def run(command, **kwargs):
        runs.append({"command": command, **kwargs})
        if command[0].startswith("/usr/local/bin/systemd") or command[0].endswith(
            "systemctl"
        ):
            raise projects_module.subprocess.TimeoutExpired(command, 30)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(projects_module.subprocess, "run", run)
    body = client.post("/projects/blog/ensure-running", headers=auth).json()
    assert body["remote"] == {
        "unit": "uplink-remote-blog",
        "status": "failed",
        "detail": "systemd-run timed out",
    }


@pytest.mark.parametrize("action", ["restart", "ensure-running"])
def test_new_actions_never_trust_folders(client, auth, fake, runs, config, action):
    state = claude_state({})
    client.post(f"/projects/shop/{action}", headers=auth)
    assert state.read_text() == '{"projects": {}}'
    assert list(state.parent.iterdir()) == [state]


@pytest.mark.parametrize("action", ["restart", "ensure-running"])
def test_new_actions_start_no_session_in_an_untrusted_folder(
    client, auth, fake, runs, root, action
):
    claude_state({str((root / "shop").resolve()): {"hasTrustDialogAccepted": False}})
    response = client.post(f"/projects/shop/{action}", headers=auth)
    assert response.status_code == 200
    path = (root / "shop").resolve()
    assert response.json()["remote"] == {
        "unit": "uplink-remote-shop",
        "status": "untrusted",
        "detail": f"{path} is not trusted; POST /projects/shop/trust first",
    }
    assert not any("systemd-run" in c[0] for c in commands(runs))


def test_new_actions_fail_when_trust_cannot_be_read(client, auth, fake, runs, trusted):
    trusted.write_text("not json")
    response = client.post("/projects/shop/ensure-running", headers=auth)
    remote = response.json()["remote"]
    assert remote["status"] == "failed"
    assert "not valid JSON" in remote["detail"]
    assert not any("systemd-run" in c[0] for c in commands(runs))
    assert trusted.read_text() == "not json"


def test_trust_trusts_an_existing_project(client, auth, fake, runs, root):
    state = claude_state({"/elsewhere": {"allowedTools": ["Bash"]}})
    response = client.post("/projects/shop/trust", headers=auth)
    assert response.status_code == 200
    path = str((root / "shop").resolve())
    assert response.json() == {
        "project": "shop",
        "path": path,
        "trusted": True,
        "changed": True,
    }
    assert json.loads(state.read_text())["projects"] == {
        "/elsewhere": {"allowedTools": ["Bash"]},
        path: {"hasTrustDialogAccepted": True},
    }
    assert runs == []


def test_trust_leaves_a_trusted_project_alone(client, auth, fake, runs, trusted):
    before = trusted.read_text()
    response = client.post("/projects/shop/trust", headers=auth)
    assert response.json()["changed"] is False
    assert trusted.read_text() == before
    assert list(trusted.parent.iterdir()) == [trusted]


@pytest.mark.parametrize(
    ("name", "status", "error"),
    [
        ("Judy", 403, "protected"),
        ("ghost", 404, "project_not_found"),
        ("link", 403, "outside_projects"),
    ],
)
def test_trust_refuses_before_reading_the_state(
    client, auth, fake, runs, root, monkeypatch, name, status, error
):
    (root / "link").symlink_to(root / "blog")

    def unread(claude_dir):
        raise AssertionError("read the state")

    monkeypatch.setattr(projects_module, "trusted_folders", unread)
    response = client.post(f"/projects/{name}/trust", headers=auth)
    assert response.status_code == status
    assert response.json()["error"] == error


def test_trust_reports_an_unusable_state(client, auth, fake, runs, trusted):
    trusted.write_text("not json")
    response = client.post("/projects/shop/trust", headers=auth)
    assert response.status_code == 500
    assert response.json()["error"] == "trust_failed"
    assert "not valid JSON" in response.json()["detail"]
    assert trusted.read_text() == "not json"


def test_trust_waits_its_turn(client, auth, fake, runs, app):
    with app.state.projects._busy("shop"):
        response = client.post("/projects/shop/trust", headers=auth)
    assert response.status_code == 409


def test_trust_is_audited(client, auth, fake, runs, config):
    claude_state({})
    client.post("/projects/shop/trust", headers=auth)
    record = json.loads(config.audit_log.read_text().splitlines()[-1])
    assert record["action"] == "trust"
    assert record["project"] == "shop"
    assert record["changed"] is True


def test_lists_whether_projects_are_trusted(client, auth, fake, root):
    claude_state({str((root / "blog").resolve()): {"hasTrustDialogAccepted": True}})
    listed = {
        p["name"]: p for p in client.get("/projects", headers=auth).json()["projects"]
    }
    assert listed["blog"]["trusted"] is True
    assert listed["shop"]["trusted"] is False


def test_lists_unknown_trust_when_the_state_cannot_be_read(client, auth, fake, trusted):
    trusted.write_text("not json")
    listed = client.get("/projects", headers=auth).json()["projects"]
    assert {p["trusted"] for p in listed} == {None}


@pytest.mark.parametrize("action", ["restart", "ensure-running"])
def test_new_actions_refuse_protected_projects(client, auth, fake, runs, action):
    response = client.post(f"/projects/Judy/{action}", headers=auth)
    assert response.status_code == 403
    assert response.json()["error"] == "protected"
    assert runs == []


@pytest.mark.parametrize("action", ["restart", "ensure-running"])
def test_new_actions_need_systemd(client, auth, fake, monkeypatch, runs, action):
    monkeypatch.setattr(
        projects_module.shutil,
        "which",
        lambda name: None if name == "systemd-run" else f"/usr/local/bin/{name}",
    )
    response = client.post(f"/projects/blog/{action}", headers=auth)
    assert response.status_code == 503
    assert response.json()["error"] == "systemd_unavailable"
    assert runs == []


@pytest.mark.parametrize("action", ["restart", "ensure-running"])
def test_new_actions_wait_their_turn(client, auth, fake, runs, app, action):
    lock = app.state.projects._locks["blog"]
    lock.acquire()
    try:
        response = client.post(f"/projects/blog/{action}", headers=auth)
    finally:
        lock.release()
    assert response.status_code == 409
    assert response.json()["error"] == "busy"
    assert runs == []


def test_new_actions_are_audited(client, auth, fake, runs, config, trusted):
    client.post("/projects/blog/restart", headers=auth)
    client.post("/projects/shop/ensure-running", headers=auth)
    restart, ensure = [
        json.loads(line) for line in config.audit_log.read_text().splitlines()[-2:]
    ]
    assert (restart["action"], restart["exit_code"], restart["remote"]) == (
        "restart",
        0,
        "started",
    )
    assert (ensure["action"], ensure["started"], ensure["remote"]) == (
        "ensure-running",
        True,
        "started",
    )


@pytest.mark.parametrize(
    "name", [".devcontainer", "-rf", "a b", "a;b", "$(id)", ".hidden"]
)
def test_refuses_invalid_names(client, auth, fake, runs, name):
    response = client.post(f"/projects/{name}/up", headers=auth)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_name"
    assert runs == []


@pytest.mark.parametrize(
    "path",
    [
        "/projects/../up",
        "/projects/%2e%2e/up",
        "/projects/..%2Fetc/up",
        "/projects/%2Fetc/up",
    ],
)
def test_refuses_traversal(client, auth, fake, runs, path):
    response = client.post(path, headers=auth)
    assert response.status_code in {400, 404, 405}
    assert runs == []


def test_unit_refuses_dotdot_and_absolute(app, fake):
    for name in ["..", ".", "/etc", "../blog", "blog/../shop"]:
        with pytest.raises(UplinkError) as e:
            app.state.projects.resolve(name)
        assert e.value.code == "invalid_name"


def test_refuses_symlink_out_of_projects(
    client, auth, fake, runs, root, config, tmp_path
):
    outside = make_project(config, "outside", root=tmp_path)
    (root / "escape").symlink_to(outside)
    response = client.post("/projects/escape/up", headers=auth)
    assert response.status_code == 403
    assert response.json()["error"] == "outside_projects"
    assert runs == []


def test_refuses_symlink_to_another_project(client, auth, fake, runs, root):
    (root / "alias").symlink_to(root / "blog")
    assert (
        client.post("/projects/alias/up", headers=auth).json()["error"]
        == "outside_projects"
    )


def test_refuses_missing_compose_file(client, auth, fake, runs):
    response = client.post("/projects/notes/up", headers=auth)
    assert response.status_code == 404
    assert response.json()["error"] == "project_not_found"
    assert runs == []


def test_refuses_folder_whose_env_names_another(client, auth, fake, runs, config, root):
    (root / "twin" / "main").mkdir(parents=True)
    make_env(config, "twin", project_root=root / "blog")
    response = client.post("/projects/twin/up", headers=auth)
    assert response.status_code == 404
    assert response.json()["error"] == "project_not_found"
    assert runs == []


def test_refuses_folder_without_env(client, auth, fake, runs, root):
    (root / "bare" / "main").mkdir(parents=True)
    assert (
        client.post("/projects/bare/up", headers=auth).json()["error"]
        == "project_not_found"
    )


def protect(app, config, fake, container):
    protected = replace(config, protected=("judy", container))
    app.state.projects = Projects(protected, Containers(lambda: fake, protected))


@pytest.mark.parametrize("container", ["blog", "blog-db"])
@pytest.mark.parametrize("action", ["up", "down", "restart", "ensure-running"])
def test_refuses_projects_whose_container_is_protected(
    client, auth, fake, runs, app, config, container, action
):
    protect(app, config, fake, container)
    response = client.post(f"/projects/blog/{action}", headers=auth)
    assert response.status_code == 403
    assert response.json()["error"] == "protected"
    assert runs == []


def test_lists_projects_whose_container_is_protected(client, auth, fake, app, config):
    protect(app, config, fake, "blog-db")
    listed = {
        p["name"]: p for p in client.get("/projects", headers=auth).json()["projects"]
    }
    assert listed["blog"]["protected"] is True
    assert listed["shop"]["protected"] is False


def test_protection_ignores_case(client, auth, fake, runs, config, root):
    (root / "Judy").rename(root / "judy")
    make_env(config, "judy", project_root=root / "judy")
    response = client.post("/projects/judy/up", headers=auth)
    assert response.status_code == 403
    assert response.json()["error"] == "protected"
    assert runs == []


def test_slugs_match_devenv():
    assert projects_module.slugify("Judy") == "judy"
    assert projects_module.slugify("TokyoBurnNvim") == "tokyoburnnvim"
    assert projects_module.slugify("my.repo") == "my-repo"
    assert projects_module.slugify("a..b__c") == "a-b__c"


def test_unknown_project(client, auth, fake, runs):
    assert (
        client.post("/projects/ghost/up", headers=auth).json()["error"]
        == "project_not_found"
    )
