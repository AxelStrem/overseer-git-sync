"""Whether the sync is doing its work, for the container's health check to show.

The loop writes a small record after every pass, and `python -m overseer_git_sync health` judges
it from beside the loop. The record lives in the container's temporary folder: among the documents
it would be committed, and change with every pass."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger("overseer_git_sync")

#: How many passes in a row must fail before it is more than a network that was briefly gone.
FAILURES_TOLD = 3

#: How many intervals without a pass ending mean that the loop is stuck.
INTERVALS_WAITED = 3

#: The least time given to a pass before it is called stuck, in seconds: packing a large history
#: and pushing it may rightly take many minutes, however short the interval is.
LEAST_WAIT = 3600.0


def record_file() -> Path:
    return Path(tempfile.gettempdir()) / "overseer-git-sync-health.json"


@dataclass
class Record:
    """What the loop did so far. `seen` is on the monotonic clock, which a host that slept or had
    its time set does not move; the other times are for a person to read."""

    minutes: float
    started: str
    seen: float
    ended: str | None = None
    succeeded: str | None = None
    failures: int = 0
    trouble: str | None = None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def start(minutes: float) -> Record:
    """The record of a loop that starts now, written over any that was left by one before it."""
    record = Record(minutes=minutes, started=_now(), seen=time.monotonic())
    _write(record)
    return record


def passed(record: Record, trouble: str | None) -> None:
    """Take down a pass that ended, with what went wrong in it, already redacted."""
    record.seen = time.monotonic()
    record.ended = _now()
    record.trouble = trouble
    if trouble:
        record.failures += 1
    else:
        record.failures = 0
        record.succeeded = record.ended
    _write(record)


def _write(record: Record) -> None:
    """Never a reason to stop the sync: a record that cannot be written is only a warning."""
    file = record_file()
    fresh = file.with_name(f"{file.name}.tmp")
    try:
        # ASCII, as json writes by default: a file's name in the trouble may not be UTF-8.
        fresh.write_text(json.dumps(asdict(record)), encoding="ascii")
        os.replace(fresh, file)
    except OSError as e:
        log.warning("could not write the health record, so the container's health will be wrong: "
                    "%s", e)


def judge() -> tuple[bool, str]:
    """Whether the sync is healthy, and a line saying why."""
    try:
        record = Record(**json.loads(record_file().read_text(encoding="ascii")))
    except (OSError, ValueError, TypeError):
        return False, "there is no record of the sync running"
    waited = time.monotonic() - record.seen
    if waited > max(INTERVALS_WAITED * record.minutes * 60, LEAST_WAIT):
        since = f"the last one at {record.ended}" if record.ended else \
            f"none since the sync started at {record.started}"
        return False, f"no pass has ended for {waited / 60:.0f} minutes, {since}"
    good = f"the last good one at {record.succeeded}" if record.succeeded else \
        f"none was good since the sync started at {record.started}"
    if record.failures >= FAILURES_TOLD:
        return False, f"{record.failures} passes in a row failed, {good}: {record.trouble}"
    if record.failures:
        return True, f"the last pass failed, {good}: {record.trouble}"
    if not record.ended:
        return True, "the first pass is running"
    return True, f"the last pass went well, at {record.ended}"
