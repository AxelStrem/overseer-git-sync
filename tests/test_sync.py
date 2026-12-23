"""Keeping a documents folder in step with a remote.

The remote here is a bare repository on disk: the same git, without a network or a token."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import pytest

from overseer_git_sync import sync as s
from overseer_git_sync.__main__ import DEFAULT_MINUTES, main, settings
from overseer_git_sync.sync import SyncError, credential_arguments, redacted, remote_url, sync

TRACKER = "tab t {\n    list Items (entry=<Item>) {\n        - { - title = \"a\" }\n    }\n}\n"


def git(directory: Path, *args: str, input: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=directory, capture_output=True, text=True,
                          check=True, input=input).stdout


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture
def documents(tmp_path: Path) -> Path:
    """A server's folder as it is before the sync ever ran: a person's documents and the
    server's own files."""
    folder = tmp_path / "data"
    write(folder / "ap31" / "tracker.os", TRACKER)
    write(folder / "ap31" / "images" / "shot.png", "not really a png")
    write(folder / "settings.os", "string zone = \"UTC\"\n")
    write(folder / "overseer-writes.jsonl", '{"operation":"append"}\n')
    return folder


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True)
    return bare


def clone(remote: Path, where: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(remote), str(where)], check=True)
    git(where, "config", "user.name", "laptop")
    git(where, "config", "user.email", "laptop@localhost")
    return where


def files_on(remote: Path) -> set[str]:
    return set(git(remote, "ls-tree", "-r", "--name-only", "main").split())


# -- the first start ---------------------------------------------------------------------------

def test_a_first_start_keeps_every_document_and_pushes_them_to_an_empty_remote(documents: Path,
                                                                               remote: Path):
    before = {p.relative_to(documents): p.read_bytes() for p in documents.rglob("*") if p.is_file()}
    outcome = sync(documents, str(remote))
    assert outcome.pushed and outcome.trouble is None
    for path, content in before.items():
        assert (documents / path).read_bytes() == content, f"{path} was changed"
    assert {"ap31/tracker.os", "ap31/images/shot.png", "settings.os",
            "overseer-writes.jsonl"} <= files_on(remote)


def test_a_first_start_adds_only_to_the_files_git_reads(documents: Path, remote: Path):
    write(documents / ".gitignore", "private/\n")
    sync(documents, str(remote))
    ignored = (documents / ".gitignore").read_text(encoding="utf-8")
    assert ignored.startswith("private/\n") and "*.tmp" in ignored
    assert "merge=union" in (documents / ".gitattributes").read_text(encoding="utf-8")


def test_files_overseer_is_halfway_through_writing_are_not_kept(documents: Path, remote: Path):
    write(documents / "ap31" / "tracker.tmp", "half")
    write(documents / "ap31" / ".undo" / ".gitignore", "*\n")
    write(documents / "ap31" / ".undo" / "tracker.os.1" / "1.undo", "snapshot")
    sync(documents, str(remote))
    assert not any(p.endswith((".tmp", ".undo")) for p in files_on(remote))


def test_an_empty_folder_is_filled_from_the_remote(tmp_path: Path, remote: Path):
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "ap31" / "tracker.os", TRACKER)
    git(laptop, "add", "-A")
    git(laptop, "commit", "-qm", "from the laptop")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    outcome = sync(fresh, str(remote))
    assert outcome.seeded
    assert (fresh / "ap31" / "tracker.os").read_text(encoding="utf-8") == TRACKER


def test_a_folder_with_documents_beside_a_remote_with_others_keeps_both(documents: Path,
                                                                        remote: Path,
                                                                        tmp_path: Path):
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "README.md", "the documents\n")
    git(laptop, "add", "-A")
    git(laptop, "commit", "-qm", "a readme")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert (documents / "README.md").exists()
    assert (documents / "ap31" / "tracker.os").read_text(encoding="utf-8") == TRACKER
    assert {"README.md", "ap31/tracker.os"} <= files_on(remote)


def test_a_folder_with_no_document_but_other_files_keeps_them(documents: Path, remote: Path,
                                                              tmp_path: Path):
    sync(documents, str(remote))
    other = tmp_path / "other"
    write(other / "overseer-writes.jsonl", '{"from":"other"}\n')
    write(other / "ap31" / "images" / "shot.png", "another picture")
    outcome = sync(other, str(remote))
    assert outcome.pushed, outcome.trouble
    assert (other / "ap31" / "tracker.os").read_text(encoding="utf-8") == TRACKER
    assert '"from":"other"' in (other / "overseer-writes.jsonl").read_text(encoding="utf-8")
    assert "another picture" in git(other, "log", "-p", "--all", "--text")


def test_nothing_in_the_folder_and_nothing_on_the_remote_is_no_trouble(tmp_path: Path,
                                                                       remote: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert sync(empty, str(remote)).trouble is None


# -- every pass after -------------------------------------------------------------------------

def test_a_change_on_the_server_reaches_the_remote(documents: Path, remote: Path):
    sync(documents, str(remote))
    write(documents / "ap31" / "tracker.os", TRACKER.replace('"a"', '"b"'))
    outcome = sync(documents, str(remote))
    assert outcome.changed and outcome.sent == ["ap31/tracker.os"]
    assert '"b"' in git(remote, "show", "main:ap31/tracker.os")


def test_a_change_on_the_remote_reaches_the_server(documents: Path, remote: Path, tmp_path: Path):
    sync(documents, str(remote))
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "ap31" / "diary.os", "text today = \"\"\n")
    git(laptop, "add", "-A")
    git(laptop, "commit", "-qm", "a diary")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    outcome = sync(documents, str(remote))
    assert outcome.took_in == ["ap31/diary.os"]
    assert (documents / "ap31" / "diary.os").exists()


def test_both_sides_adding_to_the_same_list_keep_both_entries(documents: Path, remote: Path,
                                                              tmp_path: Path):
    sync(documents, str(remote))
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "ap31" / "tracker.os",
          TRACKER.replace('        - { - title = "a" }\n',
                          '        - { - title = "a" }\n        - { - title = "laptop" }\n'))
    git(laptop, "commit", "-qam", "laptop")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    write(documents / "ap31" / "tracker.os",
          TRACKER.replace('        - { - title = "a" }\n',
                          '        - { - title = "a" }\n        - { - title = "server" }\n'))
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    merged = (documents / "ap31" / "tracker.os").read_text(encoding="utf-8")
    assert '"server"' in merged and '"laptop"' in merged
    assert merged.index('"server"') < merged.index('"laptop"')


def test_the_same_line_changed_on_both_sides_keeps_the_servers(documents: Path, remote: Path,
                                                               tmp_path: Path):
    sync(documents, str(remote))
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "ap31" / "tracker.os", TRACKER.replace('"a"', '"laptop"'))
    git(laptop, "commit", "-qam", "laptop")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    write(documents / "ap31" / "tracker.os", TRACKER.replace('"a"', '"server"'))
    outcome = sync(documents, str(remote))
    assert outcome.pushed
    assert [(o.path, o.places) for o in outcome.overruled] == [("ap31/tracker.os", 1)]
    assert '"server"' in (documents / "ap31" / "tracker.os").read_text(encoding="utf-8")


def test_the_journal_keeps_both_sides_lines(documents: Path, remote: Path, tmp_path: Path):
    sync(documents, str(remote))
    laptop = clone(remote, tmp_path / "laptop")
    with open(laptop / "overseer-writes.jsonl", "ab") as f:
        f.write(b'{"from":"laptop"}\n')
    git(laptop, "commit", "-qam", "laptop")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    with open(documents / "overseer-writes.jsonl", "ab") as f:
        f.write(b'{"from":"server"}\n')
    assert sync(documents, str(remote)).pushed
    journal = (documents / "overseer-writes.jsonl").read_text(encoding="utf-8")
    assert "laptop" in journal and "server" in journal


def test_a_remote_that_cannot_be_reached_still_records_and_says_so(documents: Path,
                                                                   tmp_path: Path):
    outcome = sync(documents, str(tmp_path / "nowhere.git"))
    assert outcome.changed and not outcome.pushed
    assert outcome.trouble
    assert git(documents, "log", "--oneline").strip()


def test_a_history_the_sync_starts_is_sha1_whatever_gits_default(documents: Path, monkeypatch):
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha256")
    sync(documents, None)
    assert git(documents, "rev-parse", "--show-object-format").strip() == "sha1"


def sha256_history(directory: Path) -> None:
    """A history as a git that defaults to SHA-256 makes it, with the documents in it."""
    git(directory, "init", "-q", "--object-format=sha256", "-b", "main")
    git(directory, "-c", "user.name=x", "-c", "user.email=x@localhost", "add", "-A")
    git(directory, "-c", "user.name=x", "-c", "user.email=x@localhost", "commit", "-qm", "old")


def object_format(directory: Path) -> str:
    return git(directory, "rev-parse", "--show-object-format").strip()


def test_a_sha256_history_beside_a_sha1_remote_is_started_over_and_pushes(documents: Path,
                                                                           remote: Path, caplog):
    sha256_history(documents)
    with caplog.at_level(logging.WARNING):
        outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert object_format(documents) == "sha1"
    assert {"ap31/tracker.os", "settings.os", "ap31/images/shot.png"} <= files_on(remote)
    assert (documents / "ap31" / "tracker.os").read_text(encoding="utf-8") == TRACKER
    assert "sha256" in caplog.text and "sha1" in caplog.text
    assert sync(documents, str(remote)).trouble is None


def test_a_sha256_history_beside_a_sha1_remote_with_documents_keeps_both(documents: Path,
                                                                          remote: Path,
                                                                          tmp_path: Path):
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "README.md", "the documents\n")
    git(laptop, "add", "-A")
    git(laptop, "commit", "-qm", "a readme")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    sha256_history(documents)
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert (documents / "README.md").exists()
    assert {"README.md", "ap31/tracker.os"} <= files_on(remote)


def test_a_sha256_history_beside_a_sha256_remote_is_kept(documents: Path, tmp_path: Path):
    bare = tmp_path / "remote256.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", "--object-format=sha256",
                    str(bare)], check=True)
    sha256_history(documents)
    old = git(documents, "rev-parse", "HEAD").strip()
    outcome = sync(documents, str(bare))
    assert outcome.pushed, outcome.trouble
    assert object_format(documents) == "sha256"
    git(documents, "merge-base", "--is-ancestor", old, "HEAD")


def test_a_sha256_history_is_kept_while_the_remote_cannot_be_reached(documents: Path,
                                                                      tmp_path: Path):
    sha256_history(documents)
    old = git(documents, "rev-parse", "HEAD").strip()
    assert not sync(documents, str(tmp_path / "nowhere.git")).pushed
    assert object_format(documents) == "sha256"
    git(documents, "merge-base", "--is-ancestor", old, "HEAD")


def test_a_sha256_history_beside_a_remote_that_does_not_say_its_format_says_so(
        documents: Path, remote: Path, caplog, monkeypatch):
    monkeypatch.setattr(s, "_remote_object_format", lambda directory, url: None)
    sha256_history(documents)
    with caplog.at_level(logging.ERROR):
        outcome = sync(documents, str(remote))
    assert not outcome.pushed
    assert outcome.failed_at == "push"
    for said in (outcome.trouble, caplog.text):
        assert "sha256" in said and "only SHA-1" in said and "move its .git" in said


def test_without_a_remote_the_history_is_kept_locally(documents: Path):
    outcome = sync(documents, None)
    assert outcome.changed and outcome.trouble is None


def test_a_pass_waits_for_another_to_finish(documents: Path, remote: Path):
    with s._one_pass_at_a_time(documents, 0):
        # The first start too, when there is no history yet to hold.
        assert sync(documents, str(remote), wait=0).failed_at == "busy"
    assert sync(documents, str(remote), wait=0).trouble is None


@pytest.fixture
def no_system_locks(monkeypatch):
    monkeypatch.setattr(s, "fcntl", None)


def test_without_system_locks_a_pass_waits_for_another_too(documents: Path, no_system_locks):
    sync(documents, None)
    with s._one_pass_at_a_time(documents, 0):
        assert sync(documents, None, wait=0).failed_at == "busy"
    assert sync(documents, None, wait=0).trouble is None


def test_a_pass_whose_lock_was_taken_over_leaves_the_others_lock(documents: Path,
                                                                 no_system_locks):
    sync(documents, None)
    lock = documents / ".git" / s.LOCK_NAME
    slow = s._one_pass_at_a_time(documents, 0)
    slow.__enter__()
    os.utime(lock, (1, 1))
    with s._one_pass_at_a_time(documents, 0):
        slow.__exit__(None, None, None)
        assert lock.exists()
    assert not lock.exists()


def test_a_folder_inside_another_history_is_refused(tmp_path: Path):
    git(tmp_path, "init", "-q")
    inner = tmp_path / "data"
    write(inner / "a.os", "int x = 1\n")
    outcome = sync(inner, None)
    assert outcome.failed_at == "record"
    assert not (inner / ".git").exists()


# -- a pass that was cut short -------------------------------------------------------------------

def test_a_lock_git_left_when_it_was_killed_does_not_stop_the_sync(documents: Path, remote: Path):
    sync(documents, str(remote))
    locks = [documents / ".git" / name for name in ("index.lock", "refs/heads/main.lock")]
    for lock in locks:
        lock.write_text("")
        os.utime(lock, (1, 1))
    write(documents / "ap31" / "tracker.os", TRACKER.replace('"a"', '"b"'))
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert not any(lock.exists() for lock in locks)


def test_a_lock_a_running_git_holds_is_left_to_it(documents: Path):
    sync(documents, None)
    lock = documents / ".git" / "index.lock"
    lock.write_text("")
    assert sync(documents, None).failed_at == "record"
    assert lock.exists()


@pytest.fixture
def no_identity(monkeypatch, tmp_path: Path):
    """A container's git: no settings of its own."""
    monkeypatch.setenv("HOME", str(tmp_path / "nobody"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nobody"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_a_history_without_a_name_to_record_under_is_given_one(documents: Path, remote: Path,
                                                               no_identity):
    git(documents, "init", "-q")
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble


def test_a_history_git_was_stopped_while_making_is_finished(documents: Path, remote: Path):
    (documents / ".git" / "objects").mkdir(parents=True)
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble


def test_starting_a_history_over_is_finished_by_the_next_pass(documents: Path, remote: Path,
                                                              monkeypatch):
    sha256_history(documents)
    real, deleted = s._delete, []

    def killed_after_two(path: Path) -> None:
        if len(deleted) == 2:
            raise KeyboardInterrupt
        deleted.append(path)
        real(path)

    monkeypatch.setattr(s, "_delete", killed_after_two)
    with pytest.raises(KeyboardInterrupt):
        sync(documents, str(remote))
    monkeypatch.setattr(s, "_delete", real)
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert object_format(documents) == "sha1"
    assert not (documents / ".git" / s.STARTING_OVER).exists()


def test_a_merge_that_fails_halfway_is_undone_and_done_by_the_next_pass(
        documents: Path, remote: Path, tmp_path: Path, monkeypatch):
    sync(documents, str(remote))
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "ap31" / "tracker.os", TRACKER.replace('"a"', '"laptop"'))
    git(laptop, "commit", "-qam", "laptop")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    ours = TRACKER.replace('"a"', '"server"')
    write(documents / "ap31" / "tracker.os", ours)

    def no_space(*_):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(s, "_merge_by_hunks", no_space)
        outcome = sync(documents, str(remote))
    assert outcome.failed_at == "pull" and "No space" in outcome.trouble
    assert (documents / "ap31" / "tracker.os").read_text(encoding="utf-8") == ours
    assert sync(documents, str(remote)).pushed
    assert "<<<<" not in git(remote, "show", "main:ap31/tracker.os")


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_command_that_takes_too_long_is_stopped_with_all_it_started(documents: Path):
    sync(documents, None)
    pack = documents / ".git" / "objects" / "pack" / "tmp_pack_half"
    with pytest.raises(SyncError, match="longer than"):
        s._git(documents, "-c", f"alias.slow=!sleep 20 & echo $! > pid; echo x > {pack}; wait",
               "slow", timeout=0.5)
    pid = int((documents / "pid").read_text())
    state = Path(f"/proc/{pid}/stat")
    if Path("/proc/self").exists():
        # Ended, though whatever adopted it may not have collected it yet.
        assert not state.exists() or state.read_text().rsplit(")", 1)[1].split()[0] == "Z"
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert not pack.exists()


# -- files that are not as expected --------------------------------------------------------------

def test_what_overseer_writes_through_is_not_kept_in_a_folder_set_up_before(documents: Path,
                                                                            remote: Path):
    write(documents / ".gitignore", "*.tmp\n*.part\n*.lock\noverseer-cache/")
    git(documents, "init", "-q")
    write(documents / "ap31" / "tracker.os.7-3.writing", "half")
    write(documents / "ap31" / ".icon.png.keeping", "half")
    sync(documents, str(remote))
    sync(documents, str(remote))
    assert not any(p.endswith((".writing", ".keeping")) for p in files_on(remote))
    lines = (documents / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(set(lines)) and lines[:4] == ["*.tmp", "*.part", "*.lock",
                                                          "overseer-cache/"]


def test_a_name_with_quotes_in_it_is_merged(documents: Path, remote: Path, tmp_path: Path):
    name = 'my "own".os'
    write(documents / "ap31" / name, TRACKER)
    sync(documents, str(remote))
    laptop = clone(remote, tmp_path / "laptop")
    write(laptop / "ap31" / name, TRACKER.replace('"a"', '"laptop"'))
    git(laptop, "commit", "-qam", "laptop")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    write(documents / "ap31" / name, TRACKER.replace('"a"', '"server"'))
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert outcome.sent == [f"ap31/{name}"]


def test_a_name_that_is_not_utf8_is_kept(documents: Path, remote: Path):
    sync(documents, str(remote))
    try:
        write(documents / os.fsdecode(b"ap31/caf\xe9.os"), TRACKER)
    except (OSError, ValueError):
        pytest.skip("this system takes no such name")
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble
    assert len(outcome.sent) == 1


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads anything")
def test_a_file_that_cannot_be_read_does_not_keep_the_rest_from_the_remote(documents: Path,
                                                                           remote: Path):
    write(documents / "ap31" / "closed.os", TRACKER)
    (documents / "ap31" / "closed.os").chmod(0)
    git(documents, "init", "-q", "ap31/started")
    write(documents / "ap31" / "started" / "a.os", TRACKER)
    outcome = sync(documents, str(remote))
    assert outcome.pushed and "ap31/tracker.os" in files_on(remote)
    assert outcome.failed_at == "record"
    assert "ap31/closed.os" in outcome.trouble and "ap31/started" in outcome.trouble


def test_a_folder_with_a_history_of_its_own_is_named_in_the_log(documents: Path, caplog):
    own = documents / "ap31"
    git(own, "init", "-q")
    git(own, "add", "-A")
    git(own, "-c", "user.name=x", "-c", "user.email=x@localhost", "commit", "-qm", "own")
    with caplog.at_level(logging.WARNING):
        sync(documents, None)
    assert "ap31 has a git history of its own" in caplog.text


def test_a_folder_that_is_not_there_is_trouble_and_not_a_crash(tmp_path: Path):
    outcome = sync(tmp_path / "nowhere", None)
    assert outcome.trouble and outcome.failed_at == "record"


def test_a_branch_whose_name_ends_the_same_is_not_taken_for_ours(documents: Path, remote: Path):
    sync(documents, str(remote))
    git(remote, "update-ref", "refs/heads/old/main", "main")
    git(remote, "update-ref", "-d", "refs/heads/main")
    outcome = sync(documents, str(remote))
    assert outcome.pushed, outcome.trouble


# -- packing -----------------------------------------------------------------------------------

def loose_and_packs(directory: Path) -> tuple[int, int]:
    counted = dict(line.split(": ", 1) for line in git(directory, "count-objects", "-v").splitlines())
    return int(counted["count"]), int(counted["packs"])


def test_loose_history_is_packed_once_it_is_large(documents: Path, monkeypatch):
    # `count-objects` rounds a small history down to 0 KiB, so 0 is the only threshold it passes.
    monkeypatch.setattr(s, "LOOSE_MOST_BYTES", 0)
    sync(documents, None)
    write(documents / "ap31" / "tracker.os", TRACKER.replace('"a"', '"b"'))
    assert sync(documents, None).changed
    loose, packs = loose_and_packs(documents)
    assert packs == 1 and loose <= 4  # the commit made after the pack: blob, two trees, commit


def test_small_loose_history_is_left_alone(documents: Path):
    sync(documents, None)
    sync(documents, None)
    assert loose_and_packs(documents)[1] == 0


def test_many_packs_become_one(documents: Path, monkeypatch):
    monkeypatch.setattr(s, "LOOSE_MOST_BYTES", 0)
    monkeypatch.setattr(s, "PACKS_MOST", 3)
    for x in range(5):
        write(documents / "ap31" / "tracker.os", TRACKER.replace('"a"', f'"{x}"'))
        sync(documents, None)
    assert loose_and_packs(documents)[1] < 3
    assert len(git(documents, "log", "--oneline").splitlines()) == 5


def test_git_packs_with_one_thread_and_little_memory(documents: Path):
    sync(documents, None)
    asked = {name: s._git(documents, "config", name).stdout.strip()
             for name in ("pack.threads", "pack.windowMemory", "gc.auto")}
    assert asked == {"pack.threads": "1", "pack.windowMemory": "32m", "gc.auto": "0"}


# -- a file too large for the remote ------------------------------------------------------------

def test_a_file_too_large_once_is_folded_out_of_the_unsent_history(documents: Path, remote: Path,
                                                                   monkeypatch, tmp_path: Path):
    sync(documents, str(remote))
    monkeypatch.setattr(s, "REMOTE_FILE_MOST_BYTES", 1000)
    # A pre-receive hook stands in for GitHub refusing a large file anywhere in what is pushed.
    hook = remote / "hooks" / "pre-receive"
    hook.write_bytes(b"#!/bin/sh\nwhile read old new ref; do\n"
                     b"  git rev-list --objects $old..$new | git cat-file --batch-check='%(objectsize)' "
                     b"| awk '$1 > 1000 {bad=1} END {exit bad}' || exit 1\ndone\n")
    hook.chmod(0o755)
    write(documents / "ap31" / "big.png", "x" * 5000)
    sync(documents, str(remote))
    (documents / "ap31" / "big.png").unlink()
    outcome = sync(documents, str(remote))
    if os.name == "nt" and not outcome.folded:
        pytest.skip("this git does not run the remote's hook here")
    assert outcome.pushed and outcome.folded == ["ap31/big.png"]


# -- the remote's address and its token ----------------------------------------------------------

@pytest.mark.parametrize("typed", ["AxelStrem/docs", "https://github.com/AxelStrem/docs",
                                   "https://github.com/AxelStrem/docs/",
                                   "https://github.com/AxelStrem/docs.git",
                                   "github.com/AxelStrem/docs",
                                   "git@github.com:AxelStrem/docs.git"])
def test_a_repository_is_understood_however_it_is_typed(typed: str):
    assert remote_url(typed).removesuffix(".git") == "https://github.com/AxelStrem/docs"


def test_credentials_in_the_address_are_refused():
    with pytest.raises(SyncError):
        remote_url("https://someone:ghp_abcdefghijklmnop@github.com/AxelStrem/docs.git")


def test_the_token_is_handed_to_git_from_the_environment(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretsecretsecret")
    answer = subprocess.run(["git", *credential_arguments(), "credential", "fill"], cwd=tmp_path,
                            input="protocol=https\nhost=github.com\n\n", capture_output=True,
                            text=True, check=True).stdout
    assert "password=ghp_secretsecretsecret" in answer
    assert "username=x-access-token" in answer
    assert all("ghp_secret" not in argument for argument in credential_arguments())


def test_the_token_is_never_written_into_the_folder(documents: Path, remote: Path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretsecretsecret")
    sync(documents, str(remote))
    assert "ghp_secret" not in (documents / ".git" / "config").read_text(encoding="utf-8")


def test_the_token_never_reaches_a_log(documents: Path, monkeypatch, caplog):
    monkeypatch.setenv("GITHUB_TOKEN", "plain-token-without-a-shape")
    caplog.set_level(logging.INFO)
    sync(documents, "https://127.0.0.1:9/plain-token-without-a-shape.git")
    assert "plain-token-without-a-shape" not in caplog.text
    assert redacted("https://user:anything@host/x") == "https://***@host/x"


# -- settings ----------------------------------------------------------------------------------

def test_settings_default_to_a_quarter_of_an_hour(documents: Path):
    chosen = settings({"SYNC_DOCUMENTS": str(documents), "GITHUB_REPO": "a/b",
                       "GITHUB_TOKEN": "t"})
    assert chosen.minutes == DEFAULT_MINUTES == 15
    assert chosen.url == "https://github.com/a/b.git" and chosen.branch == "main"


def test_a_repository_without_a_token_is_refused(documents: Path):
    with pytest.raises(SyncError, match="GITHUB_TOKEN"):
        settings({"SYNC_DOCUMENTS": str(documents), "GITHUB_REPO": "a/b"})


@pytest.mark.parametrize("minutes", ["0", "-5", "soon", "nan", "inf", "1e9"])
def test_an_interval_that_is_not_a_positive_number_is_refused(documents: Path, minutes: str):
    with pytest.raises(SyncError, match="SYNC_EVERY_MINUTES"):
        settings({"SYNC_DOCUMENTS": str(documents), "SYNC_EVERY_MINUTES": minutes})


# -- a pass made by hand -----------------------------------------------------------------------

class HandedOver(Exception):
    """In place of the process being replaced, which never comes back."""


@pytest.fixture
def by_hand(documents: Path, monkeypatch):
    """Runs `once` as a user, with `RUN_AS` as the image sets it or another way."""
    def hand_over(file: str, arguments: list[str]):
        raise HandedOver(file, arguments)

    def run(user: int, run_as: str | None) -> int:
        monkeypatch.setattr(os, "geteuid", lambda: user, raising=False)
        monkeypatch.setattr(os, "execvp", hand_over)
        if run_as is None:
            monkeypatch.delenv("RUN_AS", raising=False)
        else:
            monkeypatch.setenv("RUN_AS", run_as)
        return main(["", "once"])

    monkeypatch.setenv("SYNC_DOCUMENTS", str(documents))
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    return run


def test_a_pass_made_by_hand_as_root_in_the_image_is_handed_to_the_entrypoint(by_hand,
                                                                              documents: Path):
    with pytest.raises(HandedOver) as handed:
        by_hand(0, "gitsync")
    assert handed.value.args == ("entrypoint.sh", ["entrypoint.sh", "once"])
    assert not (documents / ".git").exists()


@pytest.mark.parametrize("user, run_as", [(99, "gitsync"), (0, ""), (0, None)])
def test_a_pass_made_by_hand_is_made_at_once_where_there_is_no_user_to_change_to(
        by_hand, documents: Path, user: int, run_as: str | None):
    assert by_hand(user, run_as) == 0
    assert (documents / ".git").exists()
