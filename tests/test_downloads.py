from __future__ import annotations

import contextlib
import hashlib
import json
import socket
import os
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ai_svg.downloads import DownloadError, SetupPaused, download_file, fetch_json

PAYLOAD = bytes(range(256)) * 2048
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


@contextlib.contextmanager
def server(*behaviors, payload=PAYLOAD):
    calls = []
    # Hold a stalled response until a second HTTP request actually arrives.
    # A fixed sleep can elapse while Windows is still flushing checkpoint
    # metadata, so the client may never observe a socket timeout at all.
    release_stall = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(dict(self.headers))
            if len(calls) > 1:
                release_stall.set()
            behavior = behaviors[min(len(calls) - 1, len(behaviors) - 1)] if behaviors else "normal"
            start = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
            tag = '"v2"' if behavior == "changed" else '"v1"'
            if behavior in ("503", "429", "404"):
                self.send_response(int(behavior))
                self.send_header("Content-Length", "0")
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            if behavior == "force416" or start >= len(payload):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(payload)}")
                self.send_header("Content-Length", "0")
                self.send_header("ETag", tag)
                self.end_headers()
                return
            if behavior in ("ignore", "corrupt", "missing-length"):
                start = 0
            code = 206 if self.headers.get("Range") and behavior != "ignore" else 200
            self.send_response(code)
            if code == 206:
                header_start = start + 1 if behavior == "bad-range" else start
                self.send_header("Content-Range", f"bytes {header_start}-{len(payload)-1}/{len(payload)}")
            if behavior != "missing-length":
                self.send_header("Content-Length", str(len(payload) - start))
            else:
                self.send_header("Connection", "close")
            self.send_header("ETag", tag)
            self.end_headers()
            body = payload[start:]
            if behavior in ("short", "reset"):
                body = body[:len(body)//3]
            if behavior == "corrupt":
                body = b"!" * len(body)
            try:
                if behavior == "stall":
                    self.wfile.write(body[:4096])
                    self.wfile.flush()
                    if not release_stall.wait(timeout=15):
                        # Bounded test-fixture cleanup, not a success path.
                        self.close_connection = True
                        return
                    body = body[4096:]
                self.wfile.write(body)
                self.wfile.flush()
                if behavior == "reset":
                    self.close_connection = True
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                               struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
                    self.connection.close()
                if behavior in ("short", "missing-length"):
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_WR)
            except (ConnectionError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/model.bin", calls
    finally:
        release_stall.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def seed(destination, url, data, *, etag='"v1"', size=len(PAYLOAD), digest=DIGEST):
    destination.with_name(destination.name + ".part").write_bytes(data)
    destination.with_name(destination.name + ".part.json").write_text(json.dumps(
        {"url": url, "sha256": digest, "size": size, "etag": etag, "total": size}), encoding="utf-8")


def transfer(url, destination, **kwargs):
    return download_file(url, destination, expected_sha256=DIGEST, expected_size=len(PAYLOAD),
                         backoff=0, timeout=1, **kwargs)


def test_disconnect_resumes_and_uses_if_range(tmp_path):
    with server("short", "normal") as (url, calls):
        target = transfer(url, tmp_path / "weight")
    assert target.read_bytes() == PAYLOAD
    assert len(calls) == 2
    assert int(calls[1]["Range"].split("=")[1][:-1]) > 0
    assert calls[1]["If-Range"] == '"v1"'
    assert not target.with_name("weight.part").exists()
    assert not target.with_name("weight.part.json").exists()


def test_server_ignores_range_resets_without_appending(tmp_path):
    with server("ignore") as (url, calls):
        destination = tmp_path / "weight"
        seed(destination, url, PAYLOAD[:99])
        transfer(url, destination)
    assert destination.read_bytes() == PAYLOAD
    assert calls[0]["Range"] == "bytes=99-"


@pytest.mark.parametrize("behavior", ["bad-range", "changed"])
def test_bad_range_or_changed_etag_restarts(tmp_path, behavior):
    with server(behavior, "normal") as (url, calls):
        destination = tmp_path / "weight"
        seed(destination, url, PAYLOAD[:123])
        transfer(url, destination)
    assert destination.read_bytes() == PAYLOAD
    assert "Range" not in calls[1]


def test_416_completed_part_is_verified_and_published(tmp_path):
    with server() as (url, calls):
        destination = tmp_path / "weight"
        seed(destination, url, PAYLOAD)
        transfer(url, destination)
    assert len(calls) == 1
    assert destination.read_bytes() == PAYLOAD


def test_416_incomplete_part_restarts(tmp_path):
    with server("force416", "normal") as (url, calls):
        destination = tmp_path / "weight"
        seed(destination, url, PAYLOAD[:35])
        transfer(url, destination)
    assert "Range" not in calls[1]
    assert destination.read_bytes() == PAYLOAD


def test_checksum_failure_resets_and_retries(tmp_path):
    with server("corrupt", "normal") as (url, calls):
        destination = tmp_path / "weight"
        transfer(url, destination)
    assert len(calls) == 2
    assert "Range" not in calls[1]
    assert destination.read_bytes() == PAYLOAD


def test_failed_checksum_never_replaces_previous_destination(tmp_path):
    destination = tmp_path / "weight"
    destination.write_bytes(b"existing-old-version")
    with server("corrupt") as (url, calls), pytest.raises(DownloadError, match="重试已用尽"):
        transfer(url, destination, max_retries=1)
    assert len(calls) == 2
    assert destination.read_bytes() == b"existing-old-version"
    assert not destination.with_name("weight.part").exists()


@pytest.mark.parametrize("code", ["429", "503"])
def test_transient_http_status_retries(tmp_path, code):
    events = []
    with server(code, "normal") as (url, calls):
        transfer(url, tmp_path / "weight", progress=events.append)
    assert len(calls) == 2
    assert any(e["phase"] == "retry" and e["retry"] == 1 for e in events)
    assert all({"phase", "message", "filename", "downloaded", "total", "speed", "eta"} <= e.keys()
               for e in events)


def test_fatal_http_status_does_not_retry(tmp_path):
    with server("404") as (url, calls), pytest.raises(DownloadError, match="HTTP 404"):
        transfer(url, tmp_path / "weight")
    assert len(calls) == 1


def test_pause_retains_partial_and_restart_resumes(tmp_path):
    event = threading.Event()

    def progress(state):
        if state["phase"] == "download" and state["downloaded"] > 0:
            event.set()

    with server() as (url, calls):
        destination = tmp_path / "weight"
        with pytest.raises(SetupPaused):
            transfer(url, destination, cancel_event=event, progress=progress, chunk_size=1024)
        assert not destination.exists()
        part_size = destination.with_name("weight.part").stat().st_size
        assert 0 < part_size < len(PAYLOAD)
        transfer(url, destination)
    assert calls[1]["Range"] == f"bytes={part_size}-"
    assert destination.read_bytes() == PAYLOAD


def test_pause_and_resume_across_real_process_restart(tmp_path):
    code = """
import sys, threading
from pathlib import Path
from ai_svg.downloads import download_file, SetupPaused
event = threading.Event()
def progress(state):
    if state['phase']=='download' and state['downloaded'] > 0: event.set()
try:
    download_file(sys.argv[1], Path(sys.argv[2]), expected_sha256=sys.argv[3],
                  expected_size=int(sys.argv[4]), cancel_event=event, progress=progress, chunk_size=1024)
except SetupPaused:
    raise SystemExit(73)
"""
    with server() as (url, calls):
        destination = tmp_path / "weight"
        result = subprocess.run([sys.executable, "-c", code, url, str(destination), DIGEST, str(len(PAYLOAD))],
                                capture_output=True, text=True, timeout=20,
                                cwd=Path(__file__).resolve().parents[1])
        assert result.returncode == 73, result.stdout + result.stderr
        size = destination.with_name("weight.part").stat().st_size
        transfer(url, destination)
    assert calls[1]["Range"] == f"bytes={size}-"
    assert destination.read_bytes() == PAYLOAD


def test_pause_interrupts_backoff(tmp_path):
    event = threading.Event()

    def progress(state):
        if state["phase"] == "retry":
            event.set()

    with server("503") as (url, calls), pytest.raises(SetupPaused):
        download_file(url, tmp_path / "weight", cancel_event=event, progress=progress, backoff=30)
    assert len(calls) == 1


def test_valid_complete_file_skips_network(tmp_path):
    destination = tmp_path / "weight"
    destination.write_bytes(PAYLOAD)
    with server("404") as (url, calls):
        transfer(url, destination)
    assert not calls


def test_missing_or_wrong_metadata_does_not_reuse_partial(tmp_path):
    with server() as (url, calls):
        destination = tmp_path / "weight"
        seed(destination, url + "?old", PAYLOAD[:80])
        transfer(url, destination)
    assert "Range" not in calls[0]


def test_unknown_content_length_download_and_hash(tmp_path):
    with server("missing-length") as (url, calls):
        transfer(url, tmp_path / "weight")
    assert len(calls) == 1


def test_metadata_bounded_and_json(tmp_path):
    with server(payload=b'{"sha":"test"}') as (url, _):
        assert fetch_json(url)["sha"] == "test"
    with server(payload=b"x" * 64) as (url, _), pytest.raises(DownloadError, match="长度限制"):
        fetch_json(url, max_bytes=32)


def test_git_blob_checksum_failure_retries_from_zero(tmp_path):
    expected = hashlib.sha1(b"blob " + str(len(PAYLOAD)).encode() + b"\0" + PAYLOAD).hexdigest()
    with server("corrupt", "normal") as (url, calls):
        target = tmp_path / "code.py"
        download_file(url, target, expected_git_sha1=expected, expected_size=len(PAYLOAD), backoff=0)
    assert len(calls) == 2
    assert "Range" not in calls[1]
    assert target.read_bytes() == PAYLOAD


def test_network_retry_exhaustion_keeps_restart_checkpoint(tmp_path):
    with server("short") as (url, calls):
        destination = tmp_path / "weight"
        with pytest.raises(DownloadError):
            transfer(url, destination, max_retries=0)
        size = destination.with_name("weight.part").stat().st_size
        assert 0 < size < len(PAYLOAD)
        assert destination.with_name("weight.part.json").is_file()
        assert not destination.exists()


def test_pause_before_network_leaves_destination_untouched(tmp_path):
    event = threading.Event()
    event.set()
    with server() as (url, calls), pytest.raises(SetupPaused):
        transfer(url, tmp_path / "weight", cancel_event=event)
    assert not calls


@pytest.mark.parametrize(("behavior", "slow_checkpoint"), [
    pytest.param("reset", False, id="reset"),
    pytest.param("stall", False, id="stall"),
    pytest.param("stall", True, id="stall_slow_checkpoint"),
])
def test_connection_reset_or_read_timeout_retries_retained_range(tmp_path, monkeypatch, behavior, slow_checkpoint):
    if slow_checkpoint:
        from ai_svg import downloads
        original_write = downloads._atomic_json
        first = True

        def delayed_checkpoint(*args, **kwargs):
            nonlocal first
            original_write(*args, **kwargs)
            if first:
                first = False
                # Deliberately exceed the OLD fixture's 0.2-second stall before
                # the client starts reading. The new handshake must still force
                # an actual read timeout and Range retry regardless of this delay.
                time.sleep(0.35)

        monkeypatch.setattr(downloads, "_atomic_json", delayed_checkpoint)

    events = []
    with server(behavior, "normal") as (url, calls):
        target = tmp_path / "weight"
        # RST may discard bytes already queued in the OS; a previous durable
        # checkpoint must still survive even if no new response byte arrives.
        if behavior == "reset":
            seed(target, url, PAYLOAD[:123])
        download_file(url, target, expected_size=len(PAYLOAD), expected_sha256=DIGEST,
                      timeout=1.0, backoff=0, progress=events.append)
    assert target.read_bytes() == PAYLOAD
    assert len(calls) == 2
    assert "Range" in calls[1]
    assert int(calls[1]["Range"].split("=")[1][:-1]) > 0
    assert calls[1]["If-Range"] == '"v1"'
    retries = [event for event in events if event["phase"] == "retry"]
    assert len(retries) == 1
    assert retries[0]["retry"] == 1
    if behavior == "stall":
        assert "timed out" in retries[0]["message"].lower()
