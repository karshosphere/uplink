import json

import pytest

from uplink import trust
from uplink.trust import TrustError, trust_folder, trusted_folders


@pytest.fixture
def claude_dir(tmp_path):
    path = tmp_path / "claude"
    path.mkdir()
    return path


def state(claude_dir):
    return json.loads((claude_dir / ".claude.json").read_text())


def test_keeps_an_existing_entry_s_other_keys(claude_dir, tmp_path):
    folder = tmp_path / "Bartmoss"
    entry = {"allowedTools": ["Bash"], "hasTrustDialogAccepted": False}
    (claude_dir / ".claude.json").write_text(
        json.dumps({"projects": {str(folder): entry}})
    )
    trust_folder(claude_dir, folder)
    assert state(claude_dir)["projects"][str(folder)] == {
        "allowedTools": ["Bash"],
        "hasTrustDialogAccepted": True,
    }


def test_retries_once_when_the_file_changes(claude_dir, tmp_path, monkeypatch):
    path = claude_dir / ".claude.json"
    path.write_text('{"numStartups": 1}')
    read = trust._read
    reads = []

    def racing(target):
        reads.append(target)
        if len(reads) == 2:
            path.write_text('{"numStartups": 2}')
        return read(target)

    monkeypatch.setattr(trust, "_read", racing)
    trust_folder(claude_dir, tmp_path / "Bartmoss")
    assert len(reads) == 4
    assert state(claude_dir)["numStartups"] == 2


def test_gives_up_when_the_file_keeps_changing(claude_dir, tmp_path, monkeypatch):
    path = claude_dir / ".claude.json"
    path.write_text("{}")
    read = trust._read
    count = iter(range(100))

    def racing(target):
        path.write_text(json.dumps({"n": next(count)}))
        return read(target)

    monkeypatch.setattr(trust, "_read", racing)
    with pytest.raises(TrustError, match="kept changing"):
        trust_folder(claude_dir, tmp_path / "Bartmoss")
    assert "projects" not in state(claude_dir)


def test_refuses_a_symlinked_claude_dir(claude_dir, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(claude_dir)
    with pytest.raises(TrustError, match="symlink"):
        trust_folder(link, tmp_path / "Bartmoss")
    assert not (claude_dir / ".claude.json").exists()


def test_never_follows_a_symlink_at_the_backup(claude_dir, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("untouched")
    (claude_dir / ".claude.json").write_text("{}")
    (claude_dir / ".claude.json.uplink-backup").symlink_to(target)
    trust_folder(claude_dir, tmp_path / "Bartmoss")
    assert target.read_text() == "untouched"
    assert (claude_dir / ".claude.json.uplink-backup").read_text() == "{}"


def test_refuses_a_state_that_is_not_a_file(claude_dir, tmp_path):
    (claude_dir / ".claude.json").mkdir()
    with pytest.raises(TrustError, match="not a regular file"):
        trust_folder(claude_dir, tmp_path / "Bartmoss")


def test_leaves_no_staged_files_behind(claude_dir, tmp_path):
    trust_folder(claude_dir, tmp_path / "Bartmoss")
    assert [p.name for p in claude_dir.iterdir()] == [".claude.json"]


def test_reads_only_accepted_folders(claude_dir):
    (claude_dir / ".claude.json").write_text(
        json.dumps(
            {
                "projects": {
                    "/yes": {"hasTrustDialogAccepted": True},
                    "/no": {"hasTrustDialogAccepted": False},
                    "/truthy": {"hasTrustDialogAccepted": "yes"},
                    "/odd": [],
                }
            }
        )
    )
    assert trusted_folders(claude_dir) == {"/yes"}


def test_trusts_nothing_without_a_state(claude_dir, tmp_path):
    assert trusted_folders(claude_dir) == set()
    assert trusted_folders(tmp_path / "missing") == set()


def test_reading_refuses_a_symlinked_claude_dir(claude_dir, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(claude_dir)
    with pytest.raises(TrustError, match="symlink"):
        trusted_folders(link)


def test_reading_never_follows_a_symlinked_state(claude_dir, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(
        json.dumps({"projects": {"/x": {"hasTrustDialogAccepted": True}}})
    )
    (claude_dir / ".claude.json").symlink_to(target)
    with pytest.raises(TrustError):
        trusted_folders(claude_dir)
