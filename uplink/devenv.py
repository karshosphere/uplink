"""The parts of agent-base's devenv.sh that Uplink runs itself, so the host needs no devenv."""

import os
import shutil
from pathlib import Path

from uplink.errors import UplinkError

COMPOSE_FILE = "compose.yaml"
# these decide what the host runs, so they never stay where a container can write
HOST_FILES = (COMPOSE_FILE, ".env", ".copier-answers.yml")
# values left in Uplink's environment would override the ones in the project's .env
COMPOSE_UNSET = ("PROJECT_ROOT", "PROJECT_SLUG", "CHARACTER", "CHARACTER_SLUG")
MANAGED_SETTINGS = (
    '{\n  "allowManagedHooksOnly": true,\n  "allowManagedMcpServersOnly": true\n}\n'
)
# --continue fails at once when nothing was recorded here recently; a later failure is a session ending
REMOTE_SCRIPT = """\
started=$(date +%s)
"$@" --continue && exit 0
status=$?
if [ "$status" -gt 128 ] || [ $(( $(date +%s) - started )) -ge 10 ]; then
    exit "$status"
fi
echo "Nothing to continue here, starting a new session" >&2
exec "$@"
"""


def docker() -> str:
    found = shutil.which("docker")
    if found is None:
        raise UplinkError(503, "docker_unavailable", "docker is not on the PATH")
    return found


def compose(docker: str, env_dir: Path, *args: str) -> list[str]:
    return [
        docker,
        "compose",
        "--project-directory",
        str(env_dir),
        "-f",
        str(env_dir / COMPOSE_FILE),
        *args,
    ]


def compose_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in COMPOSE_UNSET}


def blackice() -> Path:
    # agent-base's compose file mounts these folders from a fixed place, so they are not configurable
    return Path.home() / ".local/blackice"


def claude_dir() -> Path:
    return blackice() / "claude"


def ensure_claude_dirs() -> None:
    # made here because docker would create a missing mount source owned by root
    root = blackice()
    managed = root / "claude-managed"
    vimrc = root / "configs/vim"
    for folder in (claude_dir(), managed, vimrc.parent):
        folder.mkdir(parents=True, exist_ok=True)
    vimrc.touch()
    settings = managed / "managed-settings.json"
    if not settings.exists():
        settings.write_text(MANAGED_SETTINGS)


def remote_command(
    docker: str, project_dir: Path, container: str, name: str
) -> list[str]:
    """Claude remote control in the container, resuming its last session when there is one."""
    return [
        "/bin/sh",
        "-c",
        REMOTE_SCRIPT,
        "sh",
        docker,
        "exec",
        "-w",
        str(project_dir),
        container,
        "claude",
        "remote-control",
        "--permission-mode",
        "auto",
        "--name",
        name,
    ]


def move_host_files(project_dir: Path, env_dir: Path) -> None:
    env_dir.mkdir(parents=True, exist_ok=True)
    for file in HOST_FILES:
        os.replace(project_dir / file, env_dir / file)
