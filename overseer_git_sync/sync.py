"""Keeping the documents folder of an Overseer server in step with a Git remote.

The folder is the one Overseer serves from: one folder per person, and the server's own files
beside them. Each pass records what changed in it, takes in what was changed on the remote - a
document edited on a laptop and pushed - and sends the history back. Overseer notices a file
changed under it within a couple of seconds, so a pull into the folder needs nothing more.

The rules every pass keeps:

- No document in the folder is ever thrown away. A first start in a folder full of documents commits
  them; a merge is worked out beside the folder, which takes only a finished one, and only while
  no document it changes was written meanwhile.
- The token never touches the disk. Git asks for it through a credential helper that reads it
  from the environment, and every message git writes is redacted before it is logged.
- The history is packed as it grows, so it never fills the disk the documents live on, and with
  little memory, since the server runs beside it.
- A pass stopped at any point - killed, the disk full - leaves nothing the next cannot go on from.
- A history the sync starts is SHA-1, the one format every host takes. A history in another
  format than the remote says it takes never reached it and never can, so it is deleted and a
  new one started from the documents as they stand; the documents are untouched. Where the
  remote does not say, a push that fails for it is told so in plain words with what to do.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # Windows, where the tests may run though the image does not.
    fcntl = None

log = logging.getLogger("overseer_git_sync")

#: The name the remote has in the folder's repository.
REMOTE = "upstream"

#: The environment variable the token is read from, by git's credential helper as well as here.
TOKEN_VARIABLE = "GITHUB_TOKEN"

#: The journal of what the server wrote. Append-only, and written on both sides of any sync, so an
#: ordinary merge conflicts on it every time two histories diverge.
JOURNAL = "overseer-writes.jsonl"

#: `union` is git's own answer for a file that is only ever appended to: both sides' lines are
#: kept. A pattern without a slash matches at any depth.
ATTRIBUTES = f"{JOURNAL} merge=union\n"

#: What never belongs in the history: files Overseer is halfway through writing - a document goes
#: through `<name>.<n>-<n>.writing`, an icon through `.<name>.keeping` - and its disk cache, should
#: a host put it inside the folder. Its undo store hides itself.
IGNORED = "*.tmp\n*.part\n*.lock\n*.writing\n.*.keeping\noverseer-cache/\n"

#: Names the commit the folder is being moved on to, for as long as that takes.
TAKING_IN = "refs/overseer-git-sync/taking-in"

#: What moving the folder on may take, in seconds.
TAKING_IN_TIMEOUT = 120.0

#: What git says when it changed nothing, as a file was written that it would have changed.
_REFUSED = re.compile(r"would be (overwritten|removed) by merge|would lose untracked files")

#: How often a pass works a merge out again because a document was written meanwhile. The server's
#: journal is in most merges and grows with every write, so on a busy server this is common.
TRIES = 3

#: The largest file GitHub takes. One past it anywhere in the history refuses the whole push, even
#: when a later commit has put the file right.
REMOTE_FILE_MOST_BYTES = 100 * 1024 * 1024

#: What packing the history, or cleaning up after a fold, may take.
PRUNE_TIMEOUT = 500.0

#: How much of the history may lie loose before a pass packs it. Git's own `gc --auto` counts
#: objects, not bytes - 6700 of them - and every commit here stores whole documents of hundreds of
#: KB, so it waits for gigabytes: on a 5 GB volume that was the history filling it, and every
#: write the server made then failed.
LOOSE_MOST_BYTES = 64 * 1024 * 1024

#: How many packs the small ones may become before a pass folds them all into one.
PACKS_MOST = 20

#: What every git command runs with. Packing takes memory for each thread and each document in its
#: window, and by default it is a thread a core and no limit: hundreds of MB, beside the server.
#: One thread and a small window pack documents as tightly. `gc.auto` is off because
#: `pack_history` does that work, and git's own would go on in the background after the pass.
SPARING = ("-c", "pack.threads=1", "-c", "pack.windowMemory=32m",
           "-c", "pack.deltaCacheSize=16m", "-c", "gc.auto=0")

#: How long a pass waits for another to finish, and when a lock left behind is taken as dead.
WAIT_FOR_ANOTHER_PASS = 120.0
LOCK_ABANDONED_AFTER = 600.0

#: How long git has to clean up after itself once it is told to stop.
STOPPING_TIMEOUT = 5.0

#: The file a pass holds the folder by where the system cannot lock the folder itself.
LOCK_NAME = "overseer-git-sync.lock"

#: In `.git` while a history is being deleted and started over; its text is the format to start
#: it in. A pass that finds it finishes the job.
STARTING_OVER = "overseer-git-sync.starting-over"

#: Long enough that no line of a document starts with one, so a marker is never taken for text.
MARKER_SIZE = 32


class SyncError(Exception):
    pass


class Busy(Exception):
    """Another pass is holding the history."""


#: What a step of a pass can fail with: git, the disk, or a name that cannot be decoded.
TROUBLE = (SyncError, OSError, ValueError)


# -- the remote and its credentials ------------------------------------------------------------

#: Tokens as GitHub writes them, for the times one appears outside a url.
_TOKEN_SHAPES = re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+")

#: `owner/repo`, as GitHub names a repository.
_OWNER_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def redacted(text: str) -> str:
    """Anything that looks like credentials taken out: in a url, everything up to its `@`, and
    the token itself wherever it is."""
    text = re.sub(r"://[^@\s/]+@", "://***@", text)
    text = _TOKEN_SHAPES.sub("***", text)
    token = os.environ.get(TOKEN_VARIABLE)
    if token and len(token) >= 8:
        text = text.replace(token, "***")
    return text


def remote_url(address: str) -> str:
    """The url to fetch from and push to, from what was typed into the template: `owner/repo`,
    a repository's page or its clone url, or any other remote git speaks to.

    Credentials in it are refused. Git would write them into the folder's `.git/config`, on the
    same share as the documents; the token goes in `GITHUB_TOKEN` instead."""
    address = address.strip()
    if not address:
        raise SyncError("GITHUB_REPO is empty: give the repository as owner/repo")
    if re.match(r"^(?:www\.)?github\.com/", address, re.IGNORECASE):
        address = f"https://{address}"
    if _OWNER_REPO.match(address) and not Path(address).is_absolute():
        address = f"https://github.com/{address}"
    ssh = re.match(r"^git@github\.com:(.+)$", address)
    if ssh:
        address = f"https://github.com/{ssh.group(1)}"
    parts = urlsplit(address)
    if parts.scheme in ("http", "https"):
        if "@" in parts.netloc:
            raise SyncError("GITHUB_REPO carries credentials: give the repository alone, and the "
                            "token in GITHUB_TOKEN")
        url = address.rstrip("/")
        if parts.netloc.lower() == "github.com" and not url.endswith(".git"):
            url += ".git"
        return url
    return address


def credential_arguments() -> list[str]:
    """Git's configuration for one command that hands it the token from the environment when a
    remote asks, and from nowhere else: the helpers git would otherwise ask are cleared first.

    The helper is the name of the variable, not its value, so the token is on no command line and
    in no file."""
    helper = (f'!f() {{ test "$1" = get || return 0; '
              f'echo "username=${{GIT_USERNAME:-x-access-token}}"; '
              f'echo "password=${TOKEN_VARIABLE}"; }}; f')
    return ["-c", "credential.helper=", "-c", f"credential.helper={helper}"]


# -- git ---------------------------------------------------------------------------------------

def _run(command: list[str], directory: Path, timeout: float, input: bytes | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run git to its end, or stop it and everything it started. Only stopping git itself would
    leave the packing it started going on, beside the next pass."""
    started = time.time()
    with subprocess.Popen(command, cwd=directory, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True,
                          stdin=subprocess.DEVNULL if input is None else subprocess.PIPE) as git:
        try:
            out, err = git.communicate(input, timeout)
        except BaseException:
            _stop(git)
            _remove_leftovers(directory, "objects/pack/tmp_*", since=started)
            raise
    return subprocess.CompletedProcess(command, git.returncode, out, err)


def _stop(process: subprocess.Popen) -> None:
    """End a process and all it started: asked first, so git removes its locks, then made to."""
    if not hasattr(os, "killpg"):
        process.kill()
        return
    group = process.pid  # It was started as the leader of a group of its own.
    deadline = time.monotonic() + STOPPING_TIMEOUT
    try:
        os.killpg(group, signal.SIGTERM)
        while time.monotonic() < deadline:
            process.poll()
            try:
                # In a container this is process 1, which orphans are handed to when they end.
                os.waitpid(-group, os.WNOHANG)
            except ChildProcessError:
                pass
            os.killpg(group, 0)
            time.sleep(0.05)
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # Nothing is left of it.


def _remove_leftovers(directory: Path, pattern: str, since: float | None = None,
                      before: float | None = None) -> list[str]:
    """Remove files in `.git` that a git which was stopped left behind, by when they were last
    written. Answers with their names."""
    history = Path(directory) / ".git"
    removed = []
    for file in history.glob(pattern) if history.is_dir() else ():
        try:
            written = file.stat().st_mtime
            if (since is None or written >= since - 1) and (before is None or written < before):
                file.unlink()
                removed.append(file.relative_to(history).as_posix())
        except OSError:
            continue
    return removed


def _git(directory: Path, *args: str, check: bool = True, input: str | None = None,
         timeout: float = 120, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    # `safe.directory` because the folder is a mounted volume, which often belongs to another user
    # than the one this runs as, and git then refuses the repository in words that lead nowhere.
    try:
        result = _run(
            ["git", "-c", f"safe.directory={Path(directory).resolve()}",
             "-c", "core.quotepath=false", *SPARING, *credential_arguments(), *args],
            directory, timeout,
            None if input is None else input.encode("utf-8", "surrogateescape"),
            {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        )
    except subprocess.TimeoutExpired:
        raise SyncError(f"git {args[0]} took longer than {timeout:.0f} s") from None
    # A file's name is whatever bytes it was given, so not every one of them is UTF-8.
    result.stdout = result.stdout.decode("utf-8", "surrogateescape")
    result.stderr = result.stderr.decode("utf-8", "surrogateescape")
    if check and result.returncode != 0:
        raise SyncError(f"git {args[0]} failed: {_in_plain_words(result.stderr)}"
                        f"{redacted(result.stderr).strip()[:300]}")
    return result


#: What git and GitHub say when the token is not taken. A push that a rule of the branch refuses
#: says none of these.
_TOKEN_REFUSED = re.compile(r"Authentication failed|Invalid username or token|returned error: 403"
                            r"|Write access to repository not granted|Permission to \S+ denied")

#: GitHub answers so for a private repository the token does not cover, too.
_NO_REPOSITORY = re.compile(r"Repository not found|repository 'https?://\S+' not found")


def _in_plain_words(said: str) -> str:
    """What to put before git's own words where they do not say what to do about it."""
    if _TOKEN_REFUSED.search(said):
        return (f"the remote refuses {TOKEN_VARIABLE}: it may have expired, or lack Contents: "
                f"Read and write. Git says: ")
    if _NO_REPOSITORY.search(said):
        return f"there is no such repository, or {TOKEN_VARIABLE} may not see it. Git says: "
    return ""


def _blob(directory: Path, spec: str) -> bytes | None:
    """A file as git holds it, by its blob or as `<commit>:<path>`, or None."""
    try:
        result = _run(["git", "-c", f"safe.directory={Path(directory).resolve()}", "show", spec],
                      directory, 120)
    except subprocess.TimeoutExpired:
        raise SyncError("git show took longer than 120 s") from None
    return result.stdout if result.returncode == 0 else None


def _paths(listed: str) -> list[str]:
    """The paths git lists with `-z`: without it, git quotes a name that holds a `"`."""
    return [p for p in listed.split("\0") if p]


def _head(directory: Path, name: str = "HEAD") -> str | None:
    found = _git(directory, "rev-parse", "--verify", "--quiet", name, check=False).stdout.strip()
    return found or None


def _object_format(directory: Path) -> str:
    """The history's object format, `sha1` or `sha256`; `sha1` when git cannot say."""
    found = _git(directory, "rev-parse", "--show-object-format", check=False).stdout.strip()
    return found or "sha1"


#: The format a remote advertises, as git's packet trace shows it arriving: `ls-remote< ...` from
#: a local remote, `git< ...` over HTTPS.
_ADVERTISED_FORMAT = re.compile(r"<\s*object-format=(sha1|sha256)\b")


def _remote_object_format(directory: Path, url: str) -> str | None:
    """The object format the remote takes, as it says itself in protocol v2 - an empty remote
    too - or None when it cannot be reached or does not say.

    The trace is read here and never logged: it is the whole conversation with the remote."""
    try:
        found = _git(directory, "-c", "protocol.version=2", "ls-remote", "--heads", url,
                     check=False, env={"GIT_TRACE_PACKET": "1"})
    except SyncError:
        return None
    advertised = _ADVERTISED_FORMAT.search(found.stderr)
    return advertised.group(1) if advertised else None


def _changed_between(directory: Path, before: str | None, after: str) -> list[str]:
    """The files that differ between two commits; everything there is, when there was nothing."""
    if before is None:
        out = _git(directory, "ls-tree", "-r", "-z", "--name-only", after, check=False).stdout
    else:
        out = _git(directory, "diff", "-z", "--name-only", before, after, check=False).stdout
    return _paths(out)


# -- the folder's own history --------------------------------------------------------------------

def ensure_repository(directory: Path, branch: str = "main", name: str = "Overseer sync",
                      email: str = "overseer-git-sync@localhost") -> bool:
    """Make the folder a git repository if it is not one. Returns whether it was made now.

    Starting one changes no file in it but two of its own, `.gitattributes` and `.gitignore`,
    each only added to. A start that was cut short is finished here, so everything a history
    needs is looked at on every pass, not only on the first."""
    directory = Path(directory)
    history = directory / ".git"
    # A `.git` without a HEAD is one git was stopped while making. One that is a file points to a
    # history kept elsewhere.
    started = not (history / "HEAD").exists() and not history.is_file()
    if (history / STARTING_OVER).exists():
        _start_over(directory, branch)
        started = True
    elif started:
        # Never a second history inside another: the documents would go into the inner one, and
        # the outer one would go on tracking a folder it can no longer see into.
        for parent in directory.resolve().parents:
            if (parent / ".git").exists():
                raise SyncError(f"{directory} is inside the repository at {parent}; mount the "
                                f"documents folder itself, or that one")
        _start_history(directory, branch)
    for key, value in (("user.name", name), ("user.email", email)):
        if not _git(directory, "config", key, check=False).stdout.strip():
            _git(directory, "config", key, value)
    _add_missing_lines(directory / ".gitattributes", ATTRIBUTES)
    _add_missing_lines(directory / ".gitignore", IGNORED)
    return started


def _start_history(directory: Path, branch: str, object_format: str = "sha1") -> None:
    # SHA-1 unless the remote says otherwise: GitHub and most hosts take nothing else, and a
    # history in another format can never be pushed to them, so neither the host's git settings
    # nor a later git's default may choose it.
    _git(directory, "init", "--quiet", f"--object-format={object_format}",
         f"--initial-branch={branch}")
    log.info("started keeping a history of %s", directory)


def _start_over(directory: Path, branch: str) -> None:
    """Delete the history and start one in the format `STARTING_OVER` names. That file goes last,
    so a pass stopped anywhere in here is taken up again by the next."""
    marker = directory / ".git" / STARTING_OVER
    object_format = marker.read_text(encoding="utf-8").strip() or "sha1"
    # Everything but a pass's own lock, so no other pass starts while the history is rebuilt.
    for entry in (directory / ".git").iterdir():
        if entry.name not in (LOCK_NAME, STARTING_OVER):
            _delete(entry)
    _start_history(directory, branch, object_format)
    marker.unlink()


def match_remote_format(directory: Path, url: str, branch: str = "main") -> bool:
    """Start the history over in the remote's format when it is in another. Returns whether it
    was started over.

    Nothing in such a history ever reached the remote, and nothing can, so nothing there depends
    on it; the documents are files in the folder and stay as they are. The next pass records them
    into the new history and merges in what the remote holds, as on a first start. A remote that
    cannot be reached, or does not say its format, leaves the history alone."""
    directory = Path(directory)
    if not (directory / ".git").is_dir():
        return False
    ours = _object_format(directory)
    theirs = _remote_object_format(directory, url)
    if theirs is None or theirs == ours:
        return False
    log.warning("the folder's history is %s and the remote takes only %s, so it could never be "
                "pushed; deleting it and starting a %s history from the documents as they stand",
                ours, theirs, theirs)
    name = _git(directory, "config", "user.name", check=False).stdout.strip()
    email = _git(directory, "config", "user.email", check=False).stdout.strip()
    # Under another name first: a marker cut short would not say which format to start in.
    fresh = directory / ".git" / f"{STARTING_OVER}.tmp"
    fresh.write_text(theirs, encoding="utf-8")
    fresh.replace(directory / ".git" / STARTING_OVER)
    _start_over(directory, branch)
    for key, value in (("user.name", name), ("user.email", email)):
        if value:
            _git(directory, "config", key, value)
    return True


def _delete(path: Path) -> None:
    """A file or a folder and all in it. Git makes its objects read-only, which stops their
    deletion on some systems, so each is made writable first."""
    if path.is_dir() and not path.is_symlink():
        for inner, _, files in os.walk(path):
            for name in files:
                os.chmod(os.path.join(inner, name), stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(path)
    else:
        if not path.is_symlink():
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink()


def _add_missing_lines(file: Path, text: str) -> None:
    """Add to a file those lines of `text` it does not hold yet. Only ever appended to, and in
    bytes, so what is there stays as it is and the line endings are the ones written here."""
    try:
        existing = file.read_bytes() if file.exists() else b""
        held = {line.strip() for line in existing.splitlines()}
        missing = [line for line in text.encode("utf-8").splitlines() if line not in held]
        if not missing:
            return
        with open(file, "ab") as out:
            out.write((b"\n" if existing and not existing.endswith(b"\n") else b"")
                      + b"".join(line + b"\n" for line in missing))
    except OSError as e:
        log.warning("could not write %s: %s", file.name, e)


def commit(directory: Path, message: str | None = None,
           branch: str = "main") -> tuple[bool, list[str]]:
    """Record the folder as it is. Returns whether there was anything to record, and what git
    said of the files it could not read: one of those must not keep the rest from the history."""
    ensure_repository(directory, branch)
    added = _git(directory, "add", "--all", "--ignore-errors", check=False)
    if added.returncode not in (0, 1):
        raise SyncError(f"git add failed: {redacted(added.stderr).strip()[:300]}")
    left_out = [redacted(line).removeprefix("error: ") for line in added.stderr.splitlines()
                if line.startswith("error: ") or line.endswith("Permission denied")]
    if added.returncode and not left_out:
        raise SyncError(f"git add failed: {redacted(added.stderr).strip()[:300]}")
    if not _git(directory, "diff", "--cached", "--quiet", check=False).returncode:
        return False, left_out
    for entry in _paths(_git(directory, "ls-files", "--stage", "-z").stdout):
        if entry.startswith("160000 "):
            log.warning("%s has a git history of its own, so its files are not in this one: move "
                        "its .git away to have them kept", entry.split("\t", 1)[1])
    when = datetime.now().strftime("%Y-%m-%d %H:%M")
    _git(directory, "commit", "--quiet", "--no-verify", "-m", message or f"documents at {when}")
    return True, left_out


def _clear_what_was_abandoned(directory: Path) -> None:
    """Remove the locks and half-made packs of a git that was killed. Git never removes them
    itself, and one lock on the index stops every pass after it."""
    before = time.time() - LOCK_ABANDONED_AFTER
    for pattern in ("*.lock", "refs/**/*.lock", "objects/*.lock", "objects/info/**/*.lock",
                    "objects/pack/*.lock", "objects/pack/tmp_*"):
        for name in _remove_leftovers(directory, pattern, before=before):
            log.warning("removed .git/%s, left by a git that was stopped", name)


def pack_history(directory: Path) -> None:
    """Pack what lies loose once it is worth it, and fold the packs into one once there are many.

    Before the commit, so a disk nearly full is given room back before anything is written.
    Failing costs only space, so it is said and passed over."""
    try:
        counted = dict(line.split(": ", 1)
                       for line in _git(directory, "count-objects", "-v").stdout.splitlines()
                       if ": " in line)
        if int(counted.get("packs", 0)) >= PACKS_MOST:
            _git(directory, "gc", "--quiet", timeout=PRUNE_TIMEOUT)
        elif int(counted.get("size", 0)) * 1024 >= LOOSE_MOST_BYTES:
            # Only what is loose, into one new pack: the packs made already are left as they are.
            _git(directory, "repack", "-d", "-l", "-q", timeout=PRUNE_TIMEOUT)
    except (SyncError, ValueError) as e:
        log.warning("could not pack the history: %s", redacted(str(e))[:200])


# -- the remote ----------------------------------------------------------------------------------

def _remember_remote(directory: Path, url: str) -> None:
    if REMOTE in _git(directory, "remote", check=False).stdout.split():
        _git(directory, "remote", "set-url", REMOTE, url)
    else:
        _git(directory, "remote", "add", REMOTE, url)


def _fetch(directory: Path, url: str, branch: str) -> str | None:
    """The remote's branch, fetched, or None when it has none yet. A remote that cannot be
    reached is an error: taken for an empty one, a pass would push over what it holds."""
    _remember_remote(directory, url)
    listed = _git(directory, "ls-remote", "--heads", REMOTE, f"refs/heads/{branch}").stdout.strip()
    if not listed:
        return None
    _git(directory, "fetch", "--quiet", REMOTE,
         f"+refs/heads/{branch}:refs/remotes/{REMOTE}/{branch}")
    return _head(directory, f"{REMOTE}/{branch}")


def seed_from_remote(directory: Path, url: str, branch: str = "main") -> bool:
    """Fill an empty folder from the remote. Returns whether anything was taken.

    Only where there is no history and no file at all - a journal or an image is as much the
    server's as a document: anywhere else this could overwrite one, so there the folder is
    recorded first and the two are merged."""
    directory = Path(directory)
    if (directory / ".git").exists() or any(
            not p.is_dir() for p in directory.rglob("*") if p.name != LOCK_NAME):
        return False
    ensure_repository(directory, branch)
    if _fetch(directory, url, branch) is None:
        return False
    _git(directory, "update-ref", TAKING_IN, f"{REMOTE}/{branch}")
    _git(directory, "checkout", "-f", "-B", branch, f"{REMOTE}/{branch}")
    _git(directory, "update-ref", "-d", TAKING_IN)
    log.info("took the documents from the remote")
    return True


@dataclass
class Overruled:
    """A document both sides changed in the same lines, where the server's lines were kept.

    `places` is how many such places there were, or None when the merged file would not have read
    correctly and the server's whole copy was kept instead."""

    path: str
    places: int | None


def _pull(directory: Path, url: str, branch: str) -> list[Overruled]:
    """Take in what was changed on the remote. Returns the documents where something of the
    remote's was not taken.

    The merge is worked out beside the documents, in git's own store, and the folder takes only
    the finished result: nobody ever reads a document with a conflict's markers in it, and a pass
    killed while working it out has changed nothing. Git refuses the result when a file it would change was
    written meanwhile; that write is then recorded and the merge worked out again."""
    remote_head = _fetch(directory, url, branch)
    if not remote_head:
        return []
    for _ in range(TRIES):
        if _is_in(directory, remote_head, "HEAD"):
            return []
        merged, settled, overruled = _merge(directory, remote_head, branch)
        refused = _take_in(directory, merged)
        if refused is None:
            if settled:
                log.info("merged the remote's changes, settling %s", ", ".join(settled))
            else:
                log.info("took in changes from the remote")
            for o in overruled:
                log.warning("kept the server's %s of %s over the remote's",
                            "copy" if o.places is None else f"lines in {o.places} places", o.path)
            return overruled
        changed, _ = commit(directory, branch=branch)
        if not changed:
            # Nothing was written, so trying again would end the same: a file `.gitignore` leaves
            # out of the history is in the way of one the remote has, say.
            raise SyncError(f"the remote's changes could not be put into the folder: {refused}")
    raise SyncError("the documents were being written while the remote's changes were taken in; "
                    "the next pass tries again")


def _is_in(directory: Path, commit: str, other: str) -> bool:
    """Whether a commit is part of another's history."""
    return not _git(directory, "merge-base", "--is-ancestor", commit, other,
                    check=False).returncode


def _merge(directory: Path, remote_head: str,
           branch: str) -> tuple[str, list[str], list[Overruled]]:
    """Work out the folder's history merged with the remote's, touching no file in the folder.
    Returns the commit, the paths whose conflicts were settled, and the documents where something
    of the remote's was not taken."""
    head = _head(directory)
    if head is None or _is_in(directory, head, remote_head):
        return remote_head, [], []
    # Unrelated histories on a first start beside a remote that already holds documents.
    worked_out = _git(directory, "merge-tree", "--write-tree", "-z", "--allow-unrelated-histories",
                      head, remote_head, check=False)
    if worked_out.returncode not in (0, 1):
        raise SyncError(f"git merge-tree failed: {redacted(worked_out.stderr).strip()[:300]}")
    # The tree, then a line for each side of each conflict, then nothing, then words.
    tree, *rest = worked_out.stdout.split("\0")
    settled: list[str] = []
    overruled: list[Overruled] = []
    if worked_out.returncode:
        conflicts: dict[str, dict[int, tuple[str, str]]] = {}
        for line in rest[:rest.index("")]:
            about, path = line.split("\t", 1)
            mode, blob, stage = about.split(" ")
            conflicts.setdefault(path, {})[int(stage)] = (mode, blob)
        tree, overruled = _settle_conflicts(directory, tree, conflicts)
        settled = list(conflicts)
    merged = _git(directory, "commit-tree", tree, "-p", head, "-p", remote_head, "-m",
                  f"Merge {REMOTE}/{branch}").stdout.strip()
    return merged, settled, overruled


def _settle_conflicts(directory: Path, tree: str, conflicts: dict[str, dict[int, tuple[str, str]]],
                      ) -> tuple[str, list[Overruled]]:
    """Decide a conflicted merge by what each file is. Takes the tree git made of it, and the mode
    and blob of each side of each conflict, by git's numbers: 1 the common ancestor, 2 the
    server's, 3 the remote's. Returns the tree with the conflicts settled, and the documents
    where something of the remote's was not taken.

      documents  - merged place by place (`_merge_by_hunks`); where both sides changed the same
                   lines, the server's win: it holds records nothing else has.
      the rest   - the remote's copy wins: it was changed deliberately and sent here.

    A file whose winning side deleted it cannot be decided: that one needs a person."""
    overruled: list[Overruled] = []
    entries: list[str] = []
    undecided: list[str] = []
    for path, sides in conflicts.items():
        document = path.endswith(".os")
        winner = sides.get(2 if document else 3)
        if winner is None:
            undecided.append(path)
            continue
        mode, blob = winner
        if document:
            merged = None
            if len(sides) == 3:
                merged = _merge_by_hunks(directory, path, *(sides[n][1] for n in (2, 1, 3)))
            if merged is None:
                overruled.append(Overruled(path, None))
            else:
                text, places = merged
                blob = _store(directory, text)
                if places:
                    overruled.append(Overruled(path, places))
        entries.append(f"{mode} {blob} 0\t{path}\0")
    if undecided:
        raise SyncError("changes on the remote conflict with the server's documents, so they were "
                        "left alone. Pull the history, resolve it, and push. Changed on one side "
                        "and deleted, moved or replaced on the other: "
                        + redacted(", ".join(undecided))[:300])
    with tempfile.TemporaryDirectory() as scratch:
        # An index of its own: the folder's says what is in the folder, which is not changed yet.
        aside = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        _git(directory, "read-tree", tree, env=aside)
        _git(directory, "update-index", "-z", "--index-info", input="".join(entries), env=aside)
        return _git(directory, "write-tree", env=aside).stdout.strip(), overruled


def _take_in(directory: Path, commit: str) -> str | None:
    """Move the folder on to a commit its own history is part of. Returns None, or git's words
    when it refused, having changed nothing: a file the commit changes was written meanwhile.

    The commit is noted down first, so that what a kill or a full disk leaves half done is made
    good (`_finish_taking_in`), by this pass or by the next."""
    _git(directory, "update-ref", TAKING_IN, commit)
    taken = _git(directory, "merge", "--ff-only", "--no-overwrite-ignore", "--quiet", commit,
                 check=False, timeout=TAKING_IN_TIMEOUT, env={"LC_ALL": "C"})
    if taken.returncode:
        if not _REFUSED.search(taken.stderr) and _content_changed(directory):
            # Git looks at every file before it touches one, so this came in the middle.
            _finish_taking_in(directory)
            return None
        _git(directory, "update-ref", "-d", TAKING_IN)
        return redacted(taken.stderr or taken.stdout).strip()[:300]
    _git(directory, "update-ref", "-d", TAKING_IN)
    return None


def _finish_taking_in(directory: Path) -> None:
    """Finish putting a commit into the folder where git was stopped at it.

    Git writes the files one by one, and only then moves the history on. Recorded like that, a
    file cut short would be passed on as a change made here, and what the remote added would be
    taken for the server's own and merged in a second time. So the rest of the commit's files are
    written, and the history moved on to it. A document the server wrote since keeps that: it is
    merged with the commit's, unless it was written on top of it."""
    commit = _head(directory, TAKING_IN)
    if not commit:
        return
    head = _head(directory)
    if head != commit and (head is None or _is_in(directory, head, commit)):
        try:
            noted = (directory / ".git" / TAKING_IN).stat().st_mtime
        except OSError:
            noted = None
        had = _files_in(directory, head) if head else {}
        has = _files_in(directory, commit)
        # What goes comes first: a folder may be where the commit has a file, or the reverse.
        for path in had.keys() - has.keys():
            file = directory / path
            if had[path][0].startswith("100") and _content(file) == _blob(directory, had[path][1]):
                file.unlink()
                _remove_empty_folders(file.parent, directory)
        for path, (mode, blob) in has.items():
            if had.get(path) != (mode, blob):
                _finish_file(directory, path, mode, blob, had.get(path), noted, first=head is None)
        _git(directory, "update-ref", "HEAD", commit)
        log.warning("finished taking in changes that a stopped pass left half done")
    _git(directory, "update-ref", "-d", TAKING_IN)


def _finish_file(directory: Path, path: str, mode: str, blob: str, before: tuple[str, str] | None,
                 noted: float | None, first: bool) -> None:
    """Bring one file to what the commit being taken in has. `before` is the file as it was,
    `noted` when git began, and `first` whether the folder is being filled for the first time."""
    file = directory / path
    if not mode.startswith("100"):
        if mode == "120000":
            _git(directory, "checkout", TAKING_IN, "--", path)
        return
    whole = _blob(directory, blob)
    if whole is None:
        raise SyncError(f"git cannot read {path} as the remote has it")
    found = _content(file)
    if found == whole:
        return
    old = _blob(directory, before[1]) if before else None
    if not (found is None or found == old or _cut_short(file, found, whole, noted)
            or first and path in (".gitattributes", ".gitignore")):  # Those the sync made itself.
        # The server wrote it, on top of the old one or of the new: whichever is nearer.
        if old is None or _lines_apart(found, whole) < _lines_apart(found, old):
            return
        written = _store(directory, found)
        merged = _merge_by_hunks(directory, path, written, before[1], blob)
        if merged is None or merged[0] == found:
            return
        whole = merged[0]
    _replace(file, whole, 0o755 if mode == "100755" else 0o644)


def _cut_short(file: Path, found: bytes, whole: bytes, noted: float | None) -> bool:
    """Whether a file is one git was stopped in the middle of writing. One written long after git
    was stopped is not: there someone took out the last lines."""
    return whole.startswith(found) and not (
        noted and file.stat().st_mtime > noted + TAKING_IN_TIMEOUT + 1)


def _lines_apart(one: bytes, other: bytes) -> int:
    """How many lines are in one text and not in the other."""
    a, b = Counter(one.split(b"\n")), Counter(other.split(b"\n"))
    return sum(((a - b) + (b - a)).values())


def _content(file: Path) -> bytes | None:
    """What an ordinary file holds, or None where there is none."""
    return file.read_bytes() if file.is_file() and not file.is_symlink() else None


def _remove_empty_folders(folder: Path, top: Path) -> None:
    """Remove a folder git would not keep, and those above it, up to the documents' own."""
    while folder != top:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def _store(directory: Path, content: bytes) -> str:
    """Put a file's content into git's store. Returns its blob."""
    return _git(directory, "hash-object", "-w", "--stdin",
                input=content.decode("utf-8", "surrogateescape")).stdout.strip()


def _content_changed(directory: Path) -> bool:
    """Whether any file in the folder differs from what was last recorded."""
    return bool(_git(directory, "status", "--porcelain").stdout.strip())


def _files_in(directory: Path, commit: str) -> dict[str, tuple[str, str]]:
    """The mode and blob of every file in a commit."""
    found = {}
    for line in _paths(_git(directory, "ls-tree", "-r", "-z", commit).stdout):
        about, path = line.split("\t", 1)
        mode, _, blob = about.split(" ")
        found[path] = (mode, blob)
    return found


def _replace(file: Path, content: bytes, mode: int) -> None:
    """Write a file so that whoever reads it finds the old one or the new, whole. The name it goes
    through is one `.gitignore` leaves out."""
    file.parent.mkdir(parents=True, exist_ok=True)
    fresh = file.with_name(f"{file.name}.sync.writing")
    try:
        fresh.write_bytes(content)
        fresh.chmod(mode)
        os.replace(fresh, file)
    except OSError:
        fresh.unlink(missing_ok=True)
        raise


def _leave_old_merge(directory: Path) -> None:
    """Get a folder out of the middle of a merge. Older versions merged in the folder itself, and
    one that was killed left the conflicts' markers in the documents, for the next pass to record.

    The server's side of each is kept, and all that is outside them, which may have been written
    since. What the remote changed comes back with this pass's own merge."""
    if not _head(directory, "MERGE_HEAD"):
        return
    log.warning("the folder was left in the middle of a merge; taking it out of it")
    for path in _paths(_git(directory, "diff", "--name-only", "-z", "HEAD").stdout):
        file = directory / path
        if file.is_symlink() or not file.is_file():
            continue
        found = file.read_bytes()
        cleared = _without_markers(found)
        if cleared is None:
            cleared = _blob(directory, f"HEAD:{path}")
        if cleared is not None and cleared != found:
            _replace(file, cleared, stat.S_IMODE(file.stat().st_mode))
            log.warning("took the markers of an unfinished merge out of %s", path)
    _git(directory, "merge", "--quit")


def _without_markers(text: bytes) -> bytes | None:
    """A file git left conflict markers in, with the server's side of each; None when they do not
    pair up. A line that only looks like the middle of a conflict is left where it is."""
    out: list[bytes] = []
    part: str | None = None
    for line in re.findall(rb"[^\n]*\n|[^\n]+", text):
        bare = line.rstrip(b"\r\n")
        if bare == b"<<<<<<< HEAD":
            if part:
                return None
            part = "server"
        elif bare.startswith(b">>>>>>> " + REMOTE.encode() + b"/"):
            if part != "remote":
                return None
            part = None
        elif part == "server" and bare.startswith(b"||||||| "):
            part = "base"
        elif part in ("server", "base") and bare == b"=======":
            part = "remote"
        elif part in (None, "server"):
            out.append(line)
    return None if part else b"".join(out)


def _merge_by_hunks(directory: Path, path: str, server: str, base: str,
                    remote: str) -> tuple[bytes, int] | None:
    """A conflicted document merged place by place, from the blobs of its three sides: the merged
    text and how many places kept the server's lines over the remote's, or None if it cannot be
    merged this way.

    Where both sides only added lines at the same spot - an entry at the end of the same list on
    each side - both are kept, the server's first; but only once where the server's already hold
    the remote's. Where both changed the same lines, the server's are kept. None when the result's
    blocks would not balance."""
    sides = [_blob(directory, blob) for blob in (server, base, remote)]
    if any(side is None for side in sides):
        return None
    with tempfile.TemporaryDirectory() as scratch:
        files = []
        for name, content in zip(("server", "base", "remote"), sides):
            (Path(scratch) / name).write_bytes(content)
            files.append(str(Path(scratch) / name))
        try:
            result = _run(
                ["git", "merge-file", "-p", "--diff3", f"--marker-size={MARKER_SIZE}",
                 "-L", "server", "-L", "base", "-L", "remote", *files], directory, 120)
        except subprocess.TimeoutExpired:
            raise SyncError(f"merging {path} took longer than 120 s") from None
    # The exit code is the number of conflicts; a negative one, or one past 127, is a failure.
    if result.returncode < 0 or result.returncode > 127:
        return None

    out: list[str] = []
    sections: dict[str, list[str]] = {}
    part: str | None = None
    places = 0
    for line in re.findall(r"[^\n]*\n|[^\n]+", result.stdout.decode("utf-8", "surrogateescape")):
        bare = line.rstrip("\r\n")
        if bare.startswith("<" * MARKER_SIZE + " "):
            part, sections = "server", {"server": [], "base": [], "remote": []}
        elif part == "server" and bare.startswith("|" * MARKER_SIZE + " "):
            part = "base"
        elif part == "base" and bare == "=" * MARKER_SIZE:
            part = "remote"
        elif part == "remote" and bare.startswith(">" * MARKER_SIZE + " "):
            if any(l.strip() for l in sections["base"]):
                out += sections["server"]
                places += 1
            else:
                out += sections["server"]
                if not _holds(sections["server"], sections["remote"]):
                    out += sections["remote"]
            part = None
        elif part:
            sections[part].append(line)
        else:
            out.append(line)
    if part is not None:
        return None
    text = "".join(out)
    if not blocks_balance(text):
        return None
    return text.encode("utf-8", "surrogateescape"), places


def _holds(lines: list[str], run: list[str]) -> bool:
    """Whether some lines are among others, together and in order."""
    return any(lines[i:i + len(run)] == run for i in range(len(lines) - len(run) + 1))


def blocks_balance(text: str) -> bool:
    """Whether every block a document opens is closed, and nothing closes what was not opened -
    braces counted outside strings and comments, as Overseer's parser reads them."""
    depth, i, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            if i >= n:
                return False
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                return False
            i = end + 2
            continue
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0


def _too_large_to_send(directory: Path, listed: str) -> list[str]:
    """The paths in `rev-list --objects` output whose blob the remote would refuse."""
    sizes = _git(directory, "cat-file", "--batch-check=%(objecttype) %(objectsize) %(rest)",
                 input=listed).stdout
    found = set()
    for line in sizes.splitlines():
        kind, size, *path = line.split(" ", 2)
        if kind == "blob" and path and int(size) > REMOTE_FILE_MOST_BYTES:
            found.add(path[0])
    return sorted(found)


def _fold_what_cannot_be_sent(directory: Path, sent: str | None, branch: str) -> list[str]:
    """Fold the commits the remote lacks into one, if a file among them is why it refuses them.
    Answers with those files, or nothing if a push failed for another reason.

    A file still too large in the documents as they stand cannot be folded away: that is for a
    person. What stays is the tree at `HEAD`; what goes is the states in between."""
    listed = _git(directory, "rev-list", "--objects", f"{sent}..HEAD" if sent else "HEAD").stdout
    too_large = _too_large_to_send(directory, listed)
    if not too_large:
        return []
    tree = _git(directory, "rev-list", "--objects", "HEAD", "--no-walk").stdout
    still = _too_large_to_send(directory, tree)
    if still:
        raise SyncError(f"{', '.join(still)} is larger than the remote takes, and still is in "
                        f"the documents, so it has to be made smaller")
    when = datetime.now().strftime("%Y-%m-%d %H:%M")
    message = f"documents at {when}, folded: too large to send {', '.join(too_large)}"
    if sent:
        _git(directory, "reset", "--quiet", "--soft", sent)
        commit(directory, message, branch)
    else:
        # Nothing on the remote yet: the whole history becomes one commit of the tree as it is.
        tree_id = _git(directory, "rev-parse", "HEAD^{tree}").stdout.strip()
        fresh = _git(directory, "commit-tree", tree_id, "-m", message).stdout.strip()
        _git(directory, "reset", "--quiet", "--soft", fresh)
    log.info("folded the unsent history, which held %s", ", ".join(too_large))
    return too_large


def _forget_what_was_folded(directory: Path) -> None:
    """Take the folded commits off the disk. Sent already, so failing here costs only space."""
    try:
        _git(directory, "reflog", "expire", "--expire=now", "--all")
        _git(directory, "gc", "--quiet", "--prune=now", timeout=PRUNE_TIMEOUT)
    except SyncError as e:
        log.warning("the folded history is still on the disk: %s", redacted(str(e))[:200])


# -- one pass ------------------------------------------------------------------------------------

@dataclass
class Outcome:
    """What one pass came to. `failed_at` says which step went wrong: `record`, `pull`, `push`, or
    `busy` when another pass held the history. `left_out` is what git said of files it could not
    record; the pass goes on without them, and that is `record` too."""

    changed: bool = False
    pushed: bool = False
    seeded: bool = False
    trouble: str | None = None
    failed_at: str | None = None
    took_in: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    overruled: list[Overruled] = field(default_factory=list)
    folded: list[str] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)


@contextmanager
def _one_pass_at_a_time(directory: Path, wait: float = WAIT_FOR_ANOTHER_PASS):
    """Hold the folder for one pass: the loop's, or one asked for by hand beside it.

    The system's own lock on the folder, which ends with the process however that ends, and
    leaves no file behind. Where there is none to be had, a file."""
    folder = None
    deadline = time.monotonic() + wait
    if fcntl:
        folder = os.open(directory, os.O_RDONLY)
        try:
            while True:
                try:
                    fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise Busy() from None
                    time.sleep(min(0.5, wait))
        except OSError:
            os.close(folder)
            folder = None  # A share that has no locks.
        except BaseException:
            os.close(folder)
            raise
    if folder is None:
        with _lock_file(directory, deadline):
            yield
        return
    try:
        yield
    finally:
        os.close(folder)


@contextmanager
def _lock_file(directory: Path, deadline: float):
    """Hold the folder by a file made only if it is not there already, which every system makes
    atomic. One older than `LOCK_ABANDONED_AFTER` is taken as left by a pass that was killed."""
    lock = (directory / ".git" if (directory / ".git").is_dir() else directory) / LOCK_NAME
    while True:
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > LOCK_ABANDONED_AFTER:
                log.warning("taking over a sync lock left %.0f s ago", age)
                lock.unlink(missing_ok=True)
                continue
            if time.monotonic() >= deadline:
                raise Busy() from None
            time.sleep(0.5)
            continue
        break
    ours = f"{os.getpid()} {time.time_ns()}".encode()
    try:
        try:
            os.write(handle, ours)
        finally:
            os.close(handle)
        yield
    finally:
        # Another pass may have taken it over from a pass this slow; then it is that one's.
        try:
            if lock.read_bytes() in (ours, b""):
                lock.unlink()
        except OSError:
            pass


def sync(directory: Path, url: str | None, branch: str = "main",
         wait: float | None = None) -> Outcome:
    """One pass: pack, record, take in, send. Failure is reported in the outcome, never raised:
    a remote that cannot be reached is a reason to try again later, not to stop."""
    directory = Path(directory)
    try:
        with _one_pass_at_a_time(directory, WAIT_FOR_ANOTHER_PASS if wait is None else wait):
            return _one_pass(directory, url, branch)
    except Busy:
        log.info("another pass is holding the history; this one is skipped")
        return Outcome(trouble="another pass was still running", failed_at="busy")
    except TROUBLE as e:
        log.error("could not work on the documents folder: %s", redacted(str(e))[:500])
        return Outcome(trouble=f"could not work on the documents folder: "
                               f"{redacted(str(e))[:500]}", failed_at="record")


def _one_pass(directory: Path, url: str | None, branch: str) -> Outcome:
    seeded = False
    _clear_what_was_abandoned(directory)
    if url and not (directory / ".git").exists():
        try:
            seeded = seed_from_remote(directory, url, branch)
        except TROUBLE as e:
            # Not reached now, then merged in by a later pass: a fresh folder takes everything.
            log.error("could not take the documents from the remote: %s", redacted(str(e))[:500])
    try:
        if (directory / ".git").exists():
            ensure_repository(directory, branch)  # What a pass cut short left to finish.
            _finish_taking_in(directory)
            _leave_old_merge(directory)
        if url and not seeded:
            match_remote_format(directory, url, branch)
        if (directory / ".git").exists():
            pack_history(directory)
        changed, left_out = commit(directory, branch=branch)
        if changed:
            log.info("recorded a change to the documents")
    except TROUBLE as e:
        log.error("could not record the documents: %s", redacted(str(e))[:500])
        return Outcome(seeded=seeded, trouble=f"could not record the documents: "
                                              f"{redacted(str(e))[:500]}", failed_at="record")
    trouble: str | None = None
    failed_at: str | None = None
    if left_out:
        trouble = f"some files could not be recorded: {'; '.join(left_out)[:300]}"
        failed_at = "record"
        log.error("%s", trouble)
    if not url:
        return Outcome(changed=changed, seeded=seeded, trouble=trouble, failed_at=failed_at,
                       left_out=left_out)

    # The documents are in the history before anything from outside is merged into them, so the
    # worst a bad pull can do is fail.
    overruled: list[Overruled] = []
    before = _head(directory)
    try:
        overruled = _pull(directory, url, branch)
    except TROUBLE as e:
        log.error("could not take in changes from the remote: %s", redacted(str(e))[:500])
        trouble = f"could not take in changes from the remote: {redacted(str(e))[:500]}"
        failed_at = "pull"
    took_in = _changed_between(directory, before, "HEAD") if before else []
    had = _head(directory, f"{REMOTE}/{branch}")
    if failed_at != "pull" and _head(directory) is None:
        return Outcome(seeded=seeded, trouble=trouble, failed_at=failed_at,
                       left_out=left_out)  # Nothing in the folder and nothing on the remote yet.
    folded: list[str] = []
    target = f"HEAD:refs/heads/{branch}"
    try:
        if failed_at == "pull":
            raise SyncError(trouble or "")
        try:
            _git(directory, "push", "--quiet", REMOTE, target, timeout=PRUNE_TIMEOUT)
        except SyncError:
            folded = _fold_what_cannot_be_sent(directory, had, branch)
            if not folded:
                raise
            _git(directory, "push", "--quiet", REMOTE, target, timeout=PRUNE_TIMEOUT)
            _forget_what_was_folded(directory)
    except TROUBLE as e:
        if failed_at != "pull":
            fmt = _object_format(directory)
            if fmt != "sha1":
                # Git's own words for this vary with the transport and never say what to do.
                e = SyncError(f"the folder's history is {fmt}, and most hosts, GitHub among "
                              f"them, take only SHA-1, so it cannot be pushed. Stop the sync, "
                              f"move its .git out of the documents folder, and start it again: "
                              f"it starts a SHA-1 history from the documents and pushes them. "
                              f"{e}")
            log.error("recorded the documents, but could not push them: %s", redacted(str(e))[:500])
            failed_at = "push"
            trouble = f"the history is not reaching the remote: {redacted(str(e))[:500]}"
        return Outcome(changed=changed, seeded=seeded, took_in=took_in, overruled=overruled,
                       folded=folded, failed_at=failed_at, trouble=trouble, left_out=left_out)
    sent = _changed_between(directory, had, "HEAD")
    if sent:
        log.info("pushed %d changed file%s", len(sent), "" if len(sent) == 1 else "s")
    return Outcome(changed=changed, pushed=True, seeded=seeded, took_in=took_in, sent=sent,
                   overruled=overruled, folded=folded, trouble=trouble, failed_at=failed_at,
                   left_out=left_out)
