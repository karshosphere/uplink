from pathlib import Path

import pytest

from uplink.config import Config, ConfigError, load_config


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body)
    return path


def test_missing_file_gives_defaults(tmp_path):
    assert load_config(tmp_path / "nope.toml") == Config()


def test_missing_default_file_gives_defaults(monkeypatch):
    monkeypatch.delenv("UPLINK_CONFIG", raising=False)
    assert load_config() == Config()


def test_missing_file_named_in_the_environment_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLINK_CONFIG", str(tmp_path / "nope.toml"))
    with pytest.raises(ConfigError, match="nope.toml"):
        load_config()


def test_defaults_live_under_home():
    config = Config()
    assert config.projects_dir == Path.home() / "Blackwall"
    assert config.envs_dir == Path.home() / ".local/blackice/devenv"
    assert config.soul_dir == Path.home() / "Blackwall/Judy/flush"
    assert config.allowed_repo_owners == ("karshPrime",)
    assert config.allowed_upstream_owners == ("*",)
    assert config.protected == ("judy",)
    assert config.protected_projects == ("Judy",)
    assert config.command_timeout_seconds == 900
    assert config.fork_prefix == "agent-"


def test_reads_every_key(tmp_path):
    path = write(
        tmp_path,
        """
projects_dir = "/srv/projects"
envs_dir = "/srv/devenv"
soul_dir = "/srv/souls"
allowed_repo_owners = ["karshPrime", "karshosphere"]
allowed_upstream_owners = ["someone"]
socket_path = "/run/uplink.sock"
token_file = "/etc/uplink/token"
audit_log = "/var/log/uplink.log"
protected = ["judy", "db"]
protected_projects = ["Judy", "infra"]
disk_mounts = ["/"]
command_timeout_seconds = 60
copier_command = "/home/me/.local/bin/copier"
template = "gh:me/agent-base"
gh_command = "/usr/local/bin/gh"
fork_prefix = "bot-"
""",
    )
    config = load_config(path)
    assert config.projects_dir == Path("/srv/projects")
    assert config.envs_dir == Path("/srv/devenv")
    assert config.soul_dir == Path("/srv/souls")
    assert config.allowed_repo_owners == ("karshPrime", "karshosphere")
    assert config.allowed_upstream_owners == ("someone",)
    assert config.socket_path == Path("/run/uplink.sock")
    assert config.token_file == Path("/etc/uplink/token")
    assert config.audit_log == Path("/var/log/uplink.log")
    assert config.protected == ("judy", "db")
    assert config.protected_projects == ("Judy", "infra")
    assert config.disk_mounts == ("/",)
    assert config.command_timeout_seconds == 60
    assert config.copier_command == "/home/me/.local/bin/copier"
    assert config.template == "gh:me/agent-base"
    assert config.gh_command == "/usr/local/bin/gh"
    assert config.fork_prefix == "bot-"


def test_expands_tilde(tmp_path):
    config = load_config(write(tmp_path, 'projects_dir = "~/elsewhere"'))
    assert config.projects_dir == Path.home() / "elsewhere"


def test_env_var_picks_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "UPLINK_CONFIG", str(write(tmp_path, "command_timeout_seconds = 5"))
    )
    assert load_config().command_timeout_seconds == 5


@pytest.mark.parametrize(
    "body",
    [
        'colour = "blue"',
        "projects_dir = 3",
        'protected = "judy"',
        "protected = [1]",
        "command_timeout_seconds = 0",
        "command_timeout_seconds = true",
        'copier_command = ""',
        'template = ""',
        'fork_prefix = "a/b"',
        "fork_prefix = 1",
        "not toml at all",
    ],
)
def test_rejects_bad_config(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, body))


def test_ignores_d_command_from_earlier_releases(tmp_path):
    config = load_config(write(tmp_path, 'd_command = "/home/me/.local/bin/devenv"'))
    assert config == Config()
