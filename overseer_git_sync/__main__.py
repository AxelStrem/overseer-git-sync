"""Run the sync: `python -m overseer_git_sync` loops for as long as the container runs, and
`python -m overseer_git_sync once` makes one pass and says how it went, for a person at a shell.
`python -m overseer_git_sync health` says whether the loop is doing its work, for the container's
health check.

Everything it needs comes from the environment - see README.md."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from . import health
from .sync import TOKEN_VARIABLE, SyncError, redacted, remote_url, sync

log = logging.getLogger("overseer_git_sync")

DEFAULT_MINUTES = 15.0

#: A year. Past some length the system's timers refuse to wait.
MOST_MINUTES = 366 * 24 * 60


@dataclass
class Settings:
    documents: Path
    url: str | None
    branch: str
    minutes: float


def settings(environ: dict[str, str] | os._Environ = os.environ) -> Settings:
    """What the environment asks for, or SyncError saying what is wrong with it."""
    documents = Path(environ.get("SYNC_DOCUMENTS") or "/data")
    if not documents.is_dir():
        raise SyncError(f"{documents} is not a folder: mount Overseer's documents there")
    address = (environ.get("GITHUB_REPO") or "").strip()
    url = remote_url(address) if address else None
    if url and url.startswith("https://") and not environ.get(TOKEN_VARIABLE):
        raise SyncError(f"{TOKEN_VARIABLE} is empty: a token with read and write access to the "
                        f"repository's contents is needed to push to it")
    raw = (environ.get("SYNC_EVERY_MINUTES") or "").strip()
    try:
        minutes = float(raw) if raw else DEFAULT_MINUTES
    except ValueError:
        raise SyncError(f"SYNC_EVERY_MINUTES is {raw!r}, not a number of minutes") from None
    # Written so that `nan`, which compares as false to everything, is refused too.
    if not 0 < minutes <= MOST_MINUTES:
        raise SyncError("SYNC_EVERY_MINUTES must be more than 0, and a year at most")
    return Settings(documents, url, (environ.get("GIT_BRANCH") or "main").strip(), minutes)


def main(argv: list[str]) -> int:
    if argv[1:2] == ["health"]:
        healthy, why = health.judge()
        # One line, though git's words in it may be several, and escaped where it must be: a
        # file's name in it may not be UTF-8.
        print(" ".join(why.split()).encode("ascii", "backslashreplace").decode("ascii"))
        return 0 if healthy else 1

    if argv[1:2] == ["once"] and os.environ.get("RUN_AS") and \
            hasattr(os, "geteuid") and os.geteuid() == 0:
        # `docker exec` starts as root and goes past the entrypoint, which is what changes to the
        # documents' user. A pass made as root would leave files the loop and Overseer cannot
        # write. `RUN_AS` is set in the image; emptied, it asks for root.
        os.execvp("entrypoint.sh", ["entrypoint.sh", "once"])

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        chosen = settings()
    except SyncError as e:
        log.error("%s", redacted(str(e)))
        return 2
    if not chosen.url:
        log.warning("GITHUB_REPO is empty: the documents are kept in a local history only")

    if argv[1:2] == ["once"]:
        # Not taken down for the health check: the loop counts its passes in memory, and would
        # write over what was put in its record here.
        outcome = sync(chosen.documents, chosen.url, chosen.branch)
        return 1 if outcome.trouble else 0

    stopping = threading.Event()
    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stopping.set())
    log.info("syncing %s with %s every %g minutes", chosen.documents,
             redacted(chosen.url or "no remote"), chosen.minutes)
    record = health.start(chosen.minutes)
    while not stopping.is_set():
        # A pass is never cut short by a stop: it ends, and the loop with it.
        outcome = sync(chosen.documents, chosen.url, chosen.branch)
        health.passed(record, outcome.trouble)
        stopping.wait(chosen.minutes * 60)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
