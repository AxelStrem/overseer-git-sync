"""What the container's health check says of the loop, and what a refused token is told as."""

from __future__ import annotations

import http.server
import json
import logging
import os
import signal
import tempfile
import threading
import time
from pathlib import Path

import pytest

from overseer_git_sync import __main__ as program
from overseer_git_sync import health
from overseer_git_sync.sync import Outcome, sync


@pytest.fixture(autouse=True)
def temporary(tmp_path: Path, monkeypatch) -> Path:
    """A temporary folder of the test's own, as a container has."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def documents(tmp_path: Path) -> Path:
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "a.os").write_text("int answer = 42\n", encoding="utf-8")
    return folder


def aged(record: health.Record, seconds: float) -> None:
    record.seen = time.monotonic() - seconds
    health._write(record)


def test_two_failures_in_a_row_are_healthy_and_three_are_not():
    record = health.start(15)
    health.passed(record, None)
    for _ in range(2):
        health.passed(record, "the token expired")
        assert health.judge()[0]
    health.passed(record, "the token expired")
    healthy, why = health.judge()
    assert not healthy
    assert "3 passes in a row failed" in why and "the token expired" in why
    assert record.succeeded in why


def test_a_good_pass_makes_it_healthy_again():
    record = health.start(15)
    for _ in range(5):
        health.passed(record, "no network")
    assert not health.judge()[0]
    health.passed(record, None)
    assert health.judge()[0]


def test_a_loop_whose_passes_stopped_ending_is_unhealthy():
    record = health.start(60)
    health.passed(record, None)
    aged(record, 179 * 60)
    assert health.judge()[0]
    aged(record, 181 * 60)
    assert not health.judge()[0]


def test_a_first_pass_that_never_ends_is_unhealthy():
    record = health.start(15)
    assert health.judge()[0]
    aged(record, 61 * 60)
    healthy, why = health.judge()
    assert not healthy and "since the sync started" in why


def test_a_short_interval_still_gives_a_pass_an_hour():
    record = health.start(1)
    aged(record, 59 * 60)
    assert health.judge()[0]
    aged(record, 61 * 60)
    assert not health.judge()[0]


@pytest.mark.parametrize("left", [None, "", "{}", "[]", "not json"])
def test_no_readable_record_is_unhealthy(left: str | None):
    if left is not None:
        health.record_file().write_text(left, encoding="ascii")
    assert not health.judge()[0]


def test_the_health_command_needs_no_settings(monkeypatch, capsys):
    monkeypatch.delenv("SYNC_DOCUMENTS", raising=False)
    assert program.main(["", "health"]) == 1
    record = health.start(15)
    assert program.main(["", "health"]) == 0
    for _ in range(3):
        health.passed(record, "cannot read\ncaf\udce9.os")
    capsys.readouterr()
    assert program.main(["", "health"]) == 1
    said = capsys.readouterr().out
    assert "cannot read caf\\udce9.os" in said and said.count("\n") == 1


@pytest.fixture
def looping(documents: Path, monkeypatch):
    """Runs the loop until a number of passes have ended, then stops it as a container is."""
    handlers = {name: signal.getsignal(name) for name in (signal.SIGTERM, signal.SIGINT)}

    def run(passes: int, one_pass) -> int:
        made = []

        def counted(*args):
            made.append(1)
            if len(made) == passes:
                os.kill(os.getpid(), signal.SIGTERM)
            return one_pass(*args)

        monkeypatch.setattr(program, "sync", counted)
        assert program.main([""]) == 0
        return len(made)

    monkeypatch.setenv("SYNC_DOCUMENTS", str(documents))
    monkeypatch.setenv("SYNC_EVERY_MINUTES", "0.001")
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    yield run
    for name, handler in handlers.items():
        signal.signal(name, handler)


def test_the_loop_takes_down_every_pass_outside_the_documents(looping, documents: Path):
    looping(3, lambda *_: Outcome(trouble="no network"))
    assert json.loads(health.record_file().read_text())["failures"] == 3
    assert not health.judge()[0]
    looping(1, sync)
    assert health.judge()[0]
    assert {p.name for p in documents.iterdir()} == {".git", ".gitattributes", ".gitignore",
                                                     "a.os"}


def test_a_record_that_cannot_be_written_does_not_stop_the_loop(looping, temporary: Path, caplog):
    temporary.rmdir()
    assert looping(2, lambda *_: Outcome()) == 2
    assert "could not write the health record" in caplog.text


# -- a refused token -----------------------------------------------------------------------------

class Refusing(http.server.BaseHTTPRequestHandler):
    """Answers as GitHub does, with the status the address begins with."""

    SAID = {401: "Invalid username or token.", 403: "Write access to repository not granted.",
            404: "Repository not found."}

    def do_GET(self):
        status = int(self.path.split("/")[1]) if self.headers.get("Authorization") else 401
        body = self.SAID[status].encode()
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="here"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@pytest.fixture
def refusing():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Refusing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("status, plain, gits", [
    (401, "the remote refuses GITHUB_TOKEN", "Authentication failed"),
    (403, "the remote refuses GITHUB_TOKEN", "returned error: 403"),
    (404, "there is no such repository, or GITHUB_TOKEN may not see it", "not found"),
])
def test_a_refused_token_is_told_in_plain_words_before_gits_own(
        documents: Path, refusing: str, monkeypatch, caplog, status: int, plain: str, gits: str):
    monkeypatch.setenv("GITHUB_TOKEN", "plain-token-without-a-shape")
    caplog.set_level(logging.INFO)
    # As the wrong half of a token pasted into the address would be: in git's words, not in ours.
    trouble = sync(documents, f"{refusing}/{status}/plain-token-without-a-shape.git").trouble
    for told in (trouble, caplog.text):
        assert plain in told and gits in told.split(plain, 1)[1]
        assert "plain-token-without-a-shape" not in told
    health.passed(health.start(15), trouble)
    assert "plain-token-without-a-shape" not in health.record_file().read_text()


def test_an_unreachable_remote_is_not_blamed_on_the_token(documents: Path, tmp_path: Path):
    assert "GITHUB_TOKEN" not in sync(documents, str(tmp_path / "gone.git")).trouble
