"""Keeping the documents folder of an Overseer server in step with a Git remote.

The folder is the one Overseer serves from: one folder per person, and the server's own files
beside them. Each pass records what changed in it, takes in what was changed on the remote - a
document edited on a laptop and pushed - and sends the history back. Overseer notices a file
changed under it within a couple of seconds, so a pull into the folder needs nothing more.

The rules every pass keeps:

- No document in the folder is ever thrown away. A first start in a folder full of documents commits
  them; a merge either settles into documents the server can read or is undone.
- The token never touches the disk. Git asks for it through a credential helper that reads it
  from the environment, and every message git writes is redacted before it is logged.
- The history is packed as it grows, so it never fills the disk the documents live on.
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
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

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

#: What never belongs in the history: files Overseer is halfway through writing, and its disk
#: cache, should a host put it inside the folder. Its undo store hides itself.
IGNORED = "*.tmp\n*.part\n*.lock\noverseer-cache/\n"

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

#: How long a pass waits for another to finish, and when a lock left behind is taken as dead.
WAIT_FOR_ANOTHER_PASS = 120.0
LOCK_ABANDONED_AFTER = 600.0

#: The file a pass holds the history by, in `.git` once there is one.
LOCK_NAME = "overseer-git-sync.lock"

#: Long enough that no line of a document starts with one, so a marker is never taken for text.
MARKER_SIZE = 32


class SyncError(Exception):
    pass


class Busy(Exception):
    """Another pass is holding the history."""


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

def _git(directory: Path, *args: str, check: bool = True, input: str | None = None,
         timeout: float = 120, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    # `safe.directory` because the folder is a mounted volume, which often belongs to another user
    # than the one this runs as, and git then refuses the repository in words that lead nowhere.
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={Path(directory).resolve()}",
             "-c", "core.quotepath=false", *credential_arguments(), *args],
            cwd=directory,
            capture_output=True,
            text=True,
            input=input,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        )
    except subprocess.TimeoutExpired:
        raise SyncError(f"git {args[0]} took longer than {timeout:.0f} s") from None
    if check and result.returncode != 0:
        raise SyncError(f"git {args[0]} failed: {redacted(result.stderr).strip()[:300]}")
    return result


def _blob(directory: Path, spec: str) -> bytes | None:
    """A file as git holds it - `:2:path` is the server's side of a conflict - or None."""
    result = subprocess.run(
        ["git", "-c", f"safe.directory={Path(directory).resolve()}", "show", spec],
        cwd=directory, capture_output=True, timeout=120,
    )
    return result.stdout if result.returncode == 0 else None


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
        out = _git(directory, "ls-tree", "-r", "--name-only", after, check=False).stdout
    else:
        out = _git(directory, "diff", "--name-only", before, after, check=False).stdout
    return [p for p in out.split("\n") if p.strip()]


# -- the folder's own history --------------------------------------------------------------------

def ensure_repository(directory: Path, branch: str = "main", name: str = "Overseer sync",
                      email: str = "overseer-git-sync@localhost") -> bool:
    """Make the folder a git repository if it is not one. Returns whether it was made now.

    Starting one changes no file in it but two of its own, `.gitattributes` and `.gitignore`,
    each only added to."""
    directory = Path(directory)
    if (directory / ".git").exists():
        _write_once(directory / ".gitattributes", ATTRIBUTES, "merge=union")
        return False
    # Never a second history inside another: the documents would go into the inner one, and the
    # outer one would go on tracking a folder it can no longer see into.
    for parent in directory.resolve().parents:
        if (parent / ".git").exists():
            raise SyncError(f"{directory} is inside the repository at {parent}; mount the "
                            f"documents folder itself, or that one")
    _start_history(directory, branch, name, email)
    return True


def _start_history(directory: Path, branch: str, name: str, email: str,
                   object_format: str = "sha1") -> None:
    # SHA-1 unless the remote says otherwise: GitHub and most hosts take nothing else, and a
    # history in another format can never be pushed to them, so neither the host's git settings
    # nor a later git's default may choose it.
    _git(directory, "init", "--quiet", f"--object-format={object_format}")
    _git(directory, "config", "user.name", name)
    _git(directory, "config", "user.email", email)
    _git(directory, "checkout", "-q", "-B", branch)
    _write_once(directory / ".gitattributes", ATTRIBUTES, "merge=union")
    _write_once(directory / ".gitignore", IGNORED, "overseer-cache/")
    log.info("started keeping a history of %s", directory)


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
    name = _git(directory, "config", "user.name", check=False).stdout.strip() or "Overseer sync"
    email = (_git(directory, "config", "user.email", check=False).stdout.strip()
             or "overseer-git-sync@localhost")
    # Everything but this pass's own lock, so no other pass starts while the history is rebuilt.
    for entry in (directory / ".git").iterdir():
        if entry.name == LOCK_NAME:
            continue
        _delete(entry)
    _start_history(directory, branch, name, email, theirs)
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


def _write_once(file: Path, text: str, said_by: str) -> None:
    """Add `text` to a file unless `said_by` shows it is there. Bytes, so the line endings are
    the ones written here."""
    try:
        existing = file.read_bytes() if file.exists() else b""
        if said_by.encode("utf-8") in existing:
            return
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        file.write_bytes(existing + text.encode("utf-8"))
    except OSError as e:
        log.warning("could not write %s: %s", file.name, e)


def commit(directory: Path, message: str | None = None, branch: str = "main") -> bool:
    """Record the folder as it is. Returns whether there was anything to record."""
    ensure_repository(directory, branch)
    _git(directory, "add", "--all")
    if not _git(directory, "diff", "--cached", "--quiet", check=False).returncode:
        return False
    when = datetime.now().strftime("%Y-%m-%d %H:%M")
    _git(directory, "commit", "--quiet", "--no-verify", "-m", message or f"documents at {when}")
    return True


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
    listed = _git(directory, "ls-remote", "--heads", REMOTE, branch).stdout.strip()
    if not listed:
        return None
    _git(directory, "fetch", "--quiet", REMOTE, branch)
    return _head(directory, f"{REMOTE}/{branch}")


def seed_from_remote(directory: Path, url: str, branch: str = "main") -> bool:
    """Fill a folder with no documents from the remote. Returns whether anything was taken.

    Only where there is no history and no document: anywhere else this could lose what was
    written since the last push."""
    directory = Path(directory)
    if (directory / ".git").exists() or any(directory.rglob("*.os")):
        return False
    ensure_repository(directory, branch)
    if _fetch(directory, url, branch) is None:
        return False
    _git(directory, "checkout", "-f", "-B", branch, f"{REMOTE}/{branch}")
    log.info("took the documents from the remote")
    return True


@dataclass
class Overruled:
    """A document both sides changed in the same lines, where the server's lines were kept.

    `places` is how many such places there were, or None when the merged file would not have read
    correctly and the server's whole copy was kept instead."""

    path: str
    places: int | None


def _pull(directory: Path, url: str, branch: str) -> tuple[bool, list[Overruled]]:
    """Take in what was changed on the remote. Returns whether anything arrived, and the
    documents where something of the remote's was not taken.

    The folder is never left in a state the server cannot read: a conflict is settled - see
    `_settle_conflicts` - or the merge is undone."""
    remote_head = _fetch(directory, url, branch)
    if not remote_head:
        return False, []
    if not _git(directory, "merge-base", "--is-ancestor", remote_head, "HEAD",
                check=False).returncode:
        return False, []
    # Unrelated histories on a first start beside a remote that already holds documents.
    merged = _git(directory, "merge", "--no-edit", "--no-verify", "--allow-unrelated-histories",
                  f"{REMOTE}/{branch}", check=False)
    overruled: list[Overruled] = []
    if merged.returncode:
        settled, left, overruled = _settle_conflicts(directory)
        # A merge can fail with nothing conflicted - an incoming file that would overwrite an
        # untracked one - and settling nothing must not read as settling everything.
        if left or not settled:
            _git(directory, "merge", "--abort", check=False)
            raise SyncError("changes on the remote conflict with the server's documents, so "
                            "they were left alone. Pull the history, resolve it, and push: "
                            + redacted(merged.stdout + merged.stderr).strip()[:200])
        _git(directory, "commit", "--no-edit", "--no-verify", "--quiet", check=False)
        log.info("merged the remote's changes, settling %s", ", ".join(settled))
        for o in overruled:
            log.warning("kept the server's %s of %s over the remote's",
                        "copy" if o.places is None else f"lines in {o.places} places", o.path)
    else:
        log.info("took in changes from the remote")
    return True, overruled


def _settle_conflicts(directory: Path) -> tuple[list[str], list[str], list[Overruled]]:
    """Decide a conflicted merge by what each file is. Returns what was settled, what is still
    unresolved, and the documents where something of the remote's was not taken.

      documents  - merged place by place (`_merge_by_hunks`); where both sides changed the same
                   lines, the server's win: it holds records nothing else has.
      the rest   - the remote's copy wins: it was changed deliberately and sent here.

    A file deleted on one side and changed on the other is left unresolved, for the merge to be
    undone over: that one needs a person."""
    def unresolved() -> list[str]:
        out = _git(directory, "diff", "--name-only", "--diff-filter=U", check=False)
        return [p for p in out.stdout.split("\n") if p.strip()]

    settled: list[str] = []
    overruled: list[Overruled] = []
    for path in unresolved():
        if path.endswith(".os"):
            merged = _merge_by_hunks(directory, path)
            if merged is not None:
                text, places = merged
                (directory / path).write_bytes(text)
                if places:
                    overruled.append(Overruled(path, places))
            elif _git(directory, "checkout", "--ours", "--", path, check=False).returncode:
                continue
            else:
                overruled.append(Overruled(path, None))
        elif _git(directory, "checkout", "--theirs", "--", path, check=False).returncode:
            continue
        _git(directory, "add", "--", path, check=False)
        settled.append(path)
    return settled, unresolved(), overruled


def _merge_by_hunks(directory: Path, path: str) -> tuple[bytes, int] | None:
    """A conflicted document merged place by place: the merged text and how many places kept the
    server's lines over the remote's, or None if it cannot be merged this way.

    Where both sides only added lines at the same spot - an entry at the end of the same list on
    each side - both are kept, the server's first. Where both changed the same lines, the server's
    are kept. None with no common ancestor, or when the result's blocks would not balance."""
    sides = [_blob(directory, f":{stage}:{path}") for stage in (2, 1, 3)]
    if any(side is None for side in sides):
        return None
    with tempfile.TemporaryDirectory() as scratch:
        files = []
        for name, content in zip(("server", "base", "remote"), sides):
            (Path(scratch) / name).write_bytes(content)
            files.append(str(Path(scratch) / name))
        result = subprocess.run(
            ["git", "merge-file", "-p", "--diff3", f"--marker-size={MARKER_SIZE}",
             "-L", "server", "-L", "base", "-L", "remote", *files],
            capture_output=True, timeout=120,
        )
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
                out += sections["server"] + sections["remote"]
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
    """What one pass came to. `failed_at` says which step went wrong: `record`, `remote`, `pull`,
    `push`, or `busy` when another pass held the history."""

    changed: bool = False
    pushed: bool = False
    seeded: bool = False
    trouble: str | None = None
    failed_at: str | None = None
    took_in: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    overruled: list[Overruled] = field(default_factory=list)
    folded: list[str] = field(default_factory=list)


@contextmanager
def _one_pass_at_a_time(directory: Path, wait: float = WAIT_FOR_ANOTHER_PASS):
    """Hold the history for one pass: the loop's, or one asked for by hand beside it. A file made
    only if it is not there already, which every system makes atomic."""
    lock = (directory / ".git" if (directory / ".git").is_dir() else directory) / LOCK_NAME
    deadline = time.monotonic() + wait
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
                raise Busy()
            time.sleep(0.5)
            continue
        os.write(handle, str(os.getpid()).encode())
        os.close(handle)
        break
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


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


def _one_pass(directory: Path, url: str | None, branch: str) -> Outcome:
    seeded = False
    if url and not (directory / ".git").exists():
        try:
            seeded = seed_from_remote(directory, url, branch)
        except SyncError as e:
            # Not reached now, then merged in by a later pass: a fresh folder takes everything.
            log.error("could not take the documents from the remote: %s", redacted(str(e))[:300])
    try:
        if url and not seeded:
            match_remote_format(directory, url, branch)
        if (directory / ".git").exists():
            pack_history(directory)
        changed = commit(directory, branch=branch)
        if changed:
            log.info("recorded a change to the documents")
    except (SyncError, OSError) as e:
        log.error("could not record the documents: %s", redacted(str(e))[:300])
        return Outcome(seeded=seeded, trouble=f"could not record the documents: "
                                              f"{redacted(str(e))[:200]}", failed_at="record")
    if not url:
        return Outcome(changed=changed, seeded=seeded)

    # The documents are in the history before anything from outside is merged into them, so the
    # worst a bad pull can do is fail.
    trouble: str | None = None
    failed_at: str | None = None
    overruled: list[Overruled] = []
    before = _head(directory)
    try:
        _, overruled = _pull(directory, url, branch)
    except SyncError as e:
        log.error("could not take in changes from the remote: %s", redacted(str(e))[:300])
        trouble = f"could not take in changes from the remote: {redacted(str(e))[:200]}"
        failed_at = "pull"
    took_in = _changed_between(directory, before, "HEAD") if before else []
    had = _head(directory, f"{REMOTE}/{branch}")
    if not failed_at and _head(directory) is None:
        return Outcome(seeded=seeded)  # Nothing in the folder and nothing on the remote yet.
    folded: list[str] = []
    try:
        if failed_at:
            raise SyncError(trouble or "")
        try:
            _git(directory, "push", "--quiet", REMOTE, f"HEAD:{branch}", timeout=PRUNE_TIMEOUT)
        except SyncError:
            folded = _fold_what_cannot_be_sent(directory, had, branch)
            if not folded:
                raise
            _git(directory, "push", "--quiet", REMOTE, f"HEAD:{branch}", timeout=PRUNE_TIMEOUT)
            _forget_what_was_folded(directory)
    except SyncError as e:
        if not failed_at:
            fmt = _object_format(directory)
            if fmt != "sha1":
                # Git's own words for this vary with the transport and never say what to do.
                e = SyncError(f"the folder's history is {fmt}, and most hosts, GitHub among "
                              f"them, take only SHA-1, so it cannot be pushed. Stop the sync, "
                              f"move its .git out of the documents folder, and start it again: "
                              f"it starts a SHA-1 history from the documents and pushes them. "
                              f"{e}")
            log.error("recorded the documents, but could not push them: %s", redacted(str(e))[:500])
        return Outcome(changed=changed, seeded=seeded, took_in=took_in, overruled=overruled,
                       folded=folded, failed_at=failed_at or "push",
                       trouble=trouble or f"the history is not reaching the remote: "
                                          f"{redacted(str(e))[:500]}")
    sent = _changed_between(directory, had, "HEAD")
    if sent:
        log.info("pushed %d changed file%s", len(sent), "" if len(sent) == 1 else "s")
    return Outcome(changed=changed, pushed=True, seeded=seeded, took_in=took_in, sent=sent,
                   overruled=overruled, folded=folded)
