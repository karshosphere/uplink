import subprocess

import pytest

from uplink import devenv


@pytest.fixture
def claude(tmp_path):
    """Stands in for docker exec … claude: logs its arguments, exits with the code given for --continue."""
    log = tmp_path / "calls"
    script = tmp_path / "claude"
    script.write_text(
        f'#!/bin/sh\necho "$*" >> {log}\n'
        'case "$*" in *--continue) exit "$CONTINUE_EXIT" ;; esac\nexit 0\n'
    )
    script.chmod(0o755)
    return script, log


def run_remote(claude, continue_exit):
    script, log = claude
    done = subprocess.run(
        ["/bin/sh", "-c", devenv.REMOTE_SCRIPT, "sh", str(script), "--name", "Bart"],
        env={"CONTINUE_EXIT": str(continue_exit), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    return done, log.read_text().splitlines()


def test_resumes_the_last_session(claude):
    done, calls = run_remote(claude, 0)
    assert done.returncode == 0
    assert calls == ["--name Bart --continue"]


def test_starts_a_new_session_when_there_is_nothing_to_continue(claude):
    done, calls = run_remote(claude, 1)
    assert done.returncode == 0
    assert calls == ["--name Bart --continue", "--name Bart"]
    assert "starting a new session" in done.stderr


def test_a_killed_session_is_not_restarted(claude):
    done, calls = run_remote(claude, 130)
    assert done.returncode == 130
    assert calls == ["--name Bart --continue"]


def test_moves_host_files_out_of_the_project(tmp_path):
    project, env_dir = tmp_path / "Bart", tmp_path / "devenv" / "bart"
    project.mkdir()
    for file in devenv.HOST_FILES:
        (project / file).write_text(file)
    devenv.move_host_files(project, env_dir)
    for file in devenv.HOST_FILES:
        assert not (project / file).exists()
        assert (env_dir / file).read_text() == file
