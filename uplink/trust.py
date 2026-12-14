"""Reads and records Claude Code's folder trust for the projects Uplink runs."""

import json
import os
import stat
import tempfile
from pathlib import Path

STATE_FILE = ".claude.json"
BACKUP_SUFFIX = ".uplink-backup"
STATE_LIMIT = 16 * 1024 * 1024


class TrustError(Exception):
    pass


def trust_folder(claude_dir: Path, folder: Path) -> None:
    """Accept Claude Code's trust prompt for a folder, leaving the rest of its state alone."""
    if claude_dir.is_symlink() or not claude_dir.is_dir():
        raise TrustError(f"{claude_dir} is missing or a symlink")
    path = claude_dir / STATE_FILE
    # running sessions write the file too, so a change between read and write gets one retry
    for _ in range(2):
        before = _read(path)
        state = _parse(path, before)
        projects = state.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise TrustError(f"{path}: projects is not an object")
        entry = projects.setdefault(str(folder), {})
        if not isinstance(entry, dict):
            raise TrustError(f"{path}: the entry for {folder} is not an object")
        entry["hasTrustDialogAccepted"] = True
        if _read(path) != before:
            continue
        if before is not None:
            _write(path.with_name(STATE_FILE + BACKUP_SUFFIX), before)
        _write(path, (json.dumps(state, indent=2) + "\n").encode())
        return
    raise TrustError(f"{path} kept changing while it was being updated")


def trusted_folders(claude_dir: Path) -> set[str]:
    """The folders whose trust prompt Claude Code has recorded as accepted."""
    if claude_dir.is_symlink():
        raise TrustError(f"{claude_dir} is a symlink")
    path = claude_dir / STATE_FILE
    projects = _parse(path, _read(path)).get("projects")
    if not isinstance(projects, dict):
        return set()
    return {
        folder
        for folder, entry in projects.items()
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True
    }


def _read(path: Path) -> bytes | None:
    try:
        # never followed or waited on: every container can write this folder
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise TrustError(f"{path}: {e.strerror}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise TrustError(f"{path} is not a regular file")
    with os.fdopen(fd, "rb") as f:
        data = f.read(STATE_LIMIT + 1)
    if len(data) > STATE_LIMIT:
        raise TrustError(f"{path} is over 16 MiB")
    return data


def _parse(path: Path, data: bytes | None) -> dict:
    if data is None:
        return {}
    try:
        state = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise TrustError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(state, dict):
        raise TrustError(f"{path} is not a JSON object")
    return state


def _write(path: Path, data: bytes) -> None:
    # replaced rather than written in place, so a symlink planted at the path is never followed
    fd, staged = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(staged, path)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise
