"""End-to-end coverage for download_file against a real HTTP server.

Resume, the 416 "already complete" path and the 403 curl fallback are the parts of the
downloader most likely to break, and they only exercise real HTTP semantics.
"""

import hashlib
import logging
import shutil
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from os_download.downloader.manager import DownloadManager
from os_download.downloader.resume import ResumeIdentity, remember_resume
from os_download.downloader.verification import VerifyReport, VerifyStatus

PAYLOAD = bytes(range(256)) * 64  # 16 KiB, deterministic
FIXTURE_ETAG = '"fixture"'
SHA256SUMS = f"{hashlib.sha256(PAYLOAD).hexdigest()}  file.iso\n"


class RangeHandler(BaseHTTPRequestHandler):
    """Serves PAYLOAD at /file.iso with Range support, and 403s /forbidden.iso.

    Deliberately reproduces nginx's behaviour of ignoring Range whenever a content-coding is
    negotiated, which is what silently defeats resume if the client sends the default
    Accept-Encoding of "gzip, deflate".
    """

    served = 0  # bytes of PAYLOAD written, so a test can tell a resume from a refetch
    forbidden_hits: dict[str, int] = {}
    versioned_payload = PAYLOAD
    etag = '"original"'
    interrupt = False
    ignore_if_range = False
    forbid_range = False
    if_ranges: list[str | None] = []

    def log_message(self, *args):
        return

    def _write(self, body: bytes) -> None:
        RangeHandler.served += len(body)
        self.wfile.write(body)

    def _ignores_range(self) -> bool:
        encoding = self.headers.get("Accept-Encoding", "")
        return "gzip" in encoding or "deflate" in encoding

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        # Mirrors the real case the curl fallback exists for: the mirror rejects the
        # library's first request but serves the same file when the curl fallback retries.
        if self.path == "/forbidden.iso":
            RangeHandler.forbidden_hits[self.path] = RangeHandler.forbidden_hits.get(self.path, 0) + 1
            if RangeHandler.forbidden_hits[self.path] == 1:
                self.send_response(403)
                self.send_header("content-length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("content-length", str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD)
            return

        if self.path == "/forbidden-404.iso":
            RangeHandler.forbidden_hits[self.path] = RangeHandler.forbidden_hits.get(self.path, 0) + 1
            if RangeHandler.forbidden_hits[self.path] == 1:
                self.send_response(403)
                self.send_header("content-length", "0")
            else:
                self.send_response(404)
                self.send_header("content-length", "10")
            self.end_headers()
            if RangeHandler.forbidden_hits[self.path] > 1:
                self.wfile.write(b"not an iso")
            return

        if self.path in ("/bad-range.iso", "/malformed-range.iso"):
            if self.headers.get("Range"):
                self.send_response(206)
                self.send_header("content-length", str(len(PAYLOAD)))
                content_range = (
                    f"bytes 0-{len(PAYLOAD) - 1}/{len(PAYLOAD)}"
                    if self.path == "/bad-range.iso"
                    else f"bytes 4096-1000/{len(PAYLOAD)}"
                )
                self.send_header("content-range", content_range)
            else:
                self.send_response(200)
                self.send_header("content-length", str(len(PAYLOAD)))
            self.send_header("ETag", FIXTURE_ETAG)
            self.end_headers()
            self._write(PAYLOAD)
            return

        if self.path == "/SHA256SUMS":
            body = SHA256SUMS.encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/versioned.iso":
            cls = type(self)
            body = cls.versioned_payload
            range_header = self.headers.get("Range")
            if range_header:
                cls.if_ranges.append(self.headers.get("If-Range"))
                if cls.forbid_range:
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            resumable = range_header and (
                cls.ignore_if_range or self.headers.get("If-Range") in (None, cls.etag)
            )
            if resumable:
                start = int(range_header.removeprefix("bytes=").removesuffix("-"))
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
                body = body[start:]
            else:
                self.send_response(200)
            self.send_header("ETag", cls.etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._write(body[:4096] if cls.interrupt else body)
            return

        if self.path != "/file.iso":
            self.send_response(404)
            self.send_header("content-length", "0")
            self.end_headers()
            return

        range_header = self.headers.get("Range")
        if not range_header or self._ignores_range():
            self.send_response(200)
            self.send_header("ETag", FIXTURE_ETAG)
            self.send_header("content-length", str(len(PAYLOAD)))
            self.end_headers()
            self._write(PAYLOAD)
            return

        start = int(range_header.split("=")[1].split("-")[0])
        if start >= len(PAYLOAD):
            self.send_response(416)
            self.send_header("content-range", f"bytes */{len(PAYLOAD)}")
            self.send_header("content-length", "0")
            self.end_headers()
            return

        body = PAYLOAD[start:]
        self.send_response(206)
        self.send_header("ETag", FIXTURE_ETAG)
        self.send_header("content-length", str(len(body)))
        self.send_header("content-range", f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
        self.end_headers()
        self._write(body)

    def do_HEAD(self):  # noqa: N802 - BaseHTTPRequestHandler API
        known = (
            "/file.iso",
            "/forbidden.iso",
            "/forbidden-404.iso",
            "/bad-range.iso",
            "/malformed-range.iso",
        )
        self.send_response(200 if self.path in known else 404)
        self.send_header("ETag", FIXTURE_ETAG)
        self.send_header("content-length", str(len(PAYLOAD)))
        self.end_headers()


@pytest.fixture
def server():
    RangeHandler.served = 0
    RangeHandler.forbidden_hits = {}
    RangeHandler.versioned_payload = PAYLOAD
    RangeHandler.etag = '"original"'
    RangeHandler.interrupt = False
    RangeHandler.ignore_if_range = False
    RangeHandler.forbid_range = False
    RangeHandler.if_ranges = []
    httpd = HTTPServer(("127.0.0.1", 0), RangeHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def track_existing_file(manager: DownloadManager, url: str, path: Path, *, segmented=False):
    with manager.session.head(url) as response:
        identity = ResumeIdentity.from_response(url, response, segmented=segmented)
    assert identity is not None
    remember_resume(path, identity)


def test_download_file_fetches_a_whole_file(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    assert manager.download_file(f"{server}/file.iso", decompress=False)
    assert (tmp_path / "file.iso").read_bytes() == PAYLOAD


def test_download_file_resumes_a_partial_file_without_refetching_it(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    partial = tmp_path / "file.iso"
    partial.write_bytes(PAYLOAD[:4096])

    track_existing_file(manager, f"{server}/file.iso", partial)
    assert manager.download_file(f"{server}/file.iso", resume=True, decompress=False)
    assert partial.read_bytes() == PAYLOAD

    # Only the missing bytes crossed the wire. requests' default Accept-Encoding of
    # "gzip, deflate" makes nginx ignore Range and serve the whole file, which turns every
    # resume into a silent full re-download; this is what catches that regression.
    assert RangeHandler.served == len(PAYLOAD) - 4096


def test_download_file_restarts_when_server_returns_the_wrong_range(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    partial = tmp_path / "bad-range.iso"
    partial.write_bytes(PAYLOAD[:4096])

    track_existing_file(manager, f"{server}/bad-range.iso", partial)
    assert manager.download_file(f"{server}/bad-range.iso", resume=True, decompress=False)
    assert partial.read_bytes() == PAYLOAD
    assert RangeHandler.served == len(PAYLOAD) * 2


def test_download_file_restarts_when_content_range_is_malformed(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    partial = tmp_path / "malformed-range.iso"
    partial.write_bytes(PAYLOAD[:4096])

    track_existing_file(manager, f"{server}/malformed-range.iso", partial)
    assert manager.download_file(f"{server}/malformed-range.iso", resume=True, decompress=False)
    assert partial.read_bytes() == PAYLOAD
    assert RangeHandler.served == len(PAYLOAD) * 2


def test_the_session_does_not_negotiate_a_content_coding(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    assert manager.session.headers["Accept-Encoding"] == "identity"


def test_download_file_restarts_from_scratch_when_resume_is_disabled(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    stale = tmp_path / "file.iso"
    stale.write_bytes(b"stale bytes that must not survive")

    assert manager.download_file(f"{server}/file.iso", resume=False, decompress=False)
    assert stale.read_bytes() == PAYLOAD


def test_download_file_treats_a_416_on_a_complete_file_as_success(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    complete = tmp_path / "file.iso"
    complete.write_bytes(PAYLOAD)

    track_existing_file(manager, f"{server}/file.iso", complete)
    assert manager.download_file(f"{server}/file.iso", resume=True, decompress=False)
    assert complete.read_bytes() == PAYLOAD


def test_download_file_quarantines_a_file_that_fails_verification(
    tmp_path: Path, server: str, monkeypatch
):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    monkeypatch.setattr(
        "os_download.downloader.manager.verify_download",
        lambda session, filepath, url, use_cache=True: VerifyReport(
            VerifyStatus.HASH_MISMATCH, "stubbed"
        ),
    )

    assert not manager.download_file(f"{server}/file.iso", verify=True, decompress=False)
    assert not (tmp_path / "file.iso").exists()
    assert (tmp_path / "file.iso.corrupt").exists()


def test_download_file_verifies_against_a_checksum_the_server_publishes(
    tmp_path: Path, server: str
):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    # The server publishes SHA256SUMS covering file.iso, so this exercises the real
    # resolve-then-hash path end to end; nothing signs it, so it lands as hash-only.
    assert manager.download_file(f"{server}/file.iso", verify=True, decompress=False)
    assert (tmp_path / "file.iso").read_bytes() == PAYLOAD


def test_download_file_rejects_an_unsigned_checksum_under_require_signature(
    tmp_path: Path, server: str
):
    manager = DownloadManager(download_dir=str(tmp_path), require_signature=True, backend="python")

    assert not manager.download_file(f"{server}/file.iso", verify=True, decompress=False)


def test_cached_unsigned_checksum_remains_rejected_under_require_signature(
    tmp_path: Path, server: str
):
    lenient = DownloadManager(download_dir=str(tmp_path), backend="python")
    assert lenient.download_file(f"{server}/file.iso", verify=True, decompress=False)

    strict = DownloadManager(download_dir=str(tmp_path), require_signature=True, backend="python")
    assert not strict.download_file(f"{server}/file.iso", verify=True, decompress=False)


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")
def test_download_file_falls_back_to_curl_on_403(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    assert manager.download_file(f"{server}/forbidden.iso", decompress=False)
    assert (tmp_path / "forbidden.iso").read_bytes() == PAYLOAD


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")
def test_curl_fallback_rejects_http_error_bodies(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python", max_retries=1)

    assert not manager.download_file(f"{server}/forbidden-404.iso", decompress=False)
    output = tmp_path / "forbidden-404.iso"
    assert not output.exists() or output.read_bytes() != b"not an iso"


def test_download_file_rejects_output_paths(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    assert not manager.download_file(f"{server}/file.iso", filename="../escape.iso")
    assert not (tmp_path.parent / "escape.iso").exists()


def test_download_file_refuses_to_overwrite_a_symlink(tmp_path: Path, server: str):
    target = tmp_path / "target.iso"
    target.write_bytes(b"keep me")
    (tmp_path / "output.iso").symlink_to(target)
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    assert not manager.download_file(f"{server}/file.iso", filename="output.iso")
    assert target.read_bytes() == b"keep me"


def test_download_file_closes_a_permanent_error_response(tmp_path: Path, monkeypatch):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python", max_retries=1)

    class Response:
        status_code = 404
        headers = {}
        closed = False

        def close(self):
            self.closed = True

    response = Response()
    monkeypatch.setattr(manager.session, "get", lambda *args, **kwargs: response)

    assert not manager.download_file("https://example.test/missing.iso", verify=False)
    assert response.closed


def test_download_file_closes_a_response_when_streaming_fails(tmp_path: Path, monkeypatch):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python", max_retries=1)

    class Response:
        status_code = 200
        headers = {"content-length": "4"}
        closed = False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            raise RuntimeError("stream failed")

        def close(self):
            self.closed = True

    response = Response()
    monkeypatch.setattr(manager.session, "get", lambda *args, **kwargs: response)

    assert not manager.download_file("https://example.test/image.iso", verify=False)
    assert response.closed


@pytest.mark.skipif(shutil.which("aria2c") is None, reason="aria2c is not installed")
def test_aria2_backend_downloads_the_whole_file(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2", connections=4)

    assert manager.download_file(f"{server}/file.iso", verify=False, decompress=False)
    assert (tmp_path / "file.iso").read_bytes() == PAYLOAD


@pytest.mark.skipif(shutil.which("aria2c") is None, reason="aria2c is not installed")
def test_aria2_backend_resumes_a_partial_download(tmp_path: Path, server: str):
    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2", connections=4)
    partial = tmp_path / "file.iso"
    partial.write_bytes(PAYLOAD[:4096])
    track_existing_file(manager, f"{server}/file.iso", partial, segmented=True)

    assert manager.download_file(f"{server}/file.iso", verify=False, decompress=False)
    assert partial.read_bytes() == PAYLOAD


@pytest.mark.parametrize("changed", [False, True])
def test_resume_is_conditional_on_the_original_etag(tmp_path: Path, server: str, changed: bool):
    url = f"{server}/versioned.iso"
    partial = tmp_path / "versioned.iso"
    RangeHandler.interrupt = True
    first = DownloadManager(
        download_dir=str(tmp_path), backend="python", chunk_size=4096, max_retries=1
    )
    assert not first.download_file(url, decompress=False)
    assert partial.read_bytes() == PAYLOAD[:4096]

    RangeHandler.interrupt = False
    # A new process may resume the transfer after an upstream release replaces the ISO.
    if changed:
        RangeHandler.etag = '"replacement"'
        RangeHandler.versioned_payload = b"Z" * len(PAYLOAD)
        RangeHandler.ignore_if_range = True

    resumed = DownloadManager(download_dir=str(tmp_path), backend="python")
    assert resumed.download_file(url, decompress=False)
    assert partial.read_bytes() == RangeHandler.versioned_payload
    assert RangeHandler.if_ranges == ['"original"']


@pytest.mark.parametrize("existing_size", [4096, len(PAYLOAD)])
def test_untracked_file_is_refetched_instead_of_trusting_its_size(
    tmp_path: Path, server: str, existing_size: int
):
    path = tmp_path / "file.iso"
    path.write_bytes(b"Z" * existing_size)
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")

    assert manager.download_file(f"{server}/file.iso", decompress=False)
    assert path.read_bytes() == PAYLOAD
    assert RangeHandler.served == len(PAYLOAD)


def test_download_logs_omit_url_credentials_and_tokens(tmp_path: Path, server: str, caplog):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python", max_retries=1)
    url = server.replace("://", "://example-user:example-password@")
    caplog.set_level(logging.DEBUG, logger="os_download")

    assert not manager.download_file(f"{url}/missing.iso?token=example-token#example-fragment")

    assert f"{server}/missing.iso" in caplog.text
    for secret in ("example-user", "example-password", "example-token", "example-fragment"):
        assert secret not in caplog.text


def test_weak_etag_does_not_authorize_an_append(tmp_path: Path, server: str):
    url = f"{server}/versioned.iso"
    RangeHandler.etag = 'W/"original"'
    RangeHandler.interrupt = True
    manager = DownloadManager(
        download_dir=str(tmp_path), backend="python", chunk_size=4096, max_retries=1
    )
    assert not manager.download_file(url, decompress=False)

    RangeHandler.interrupt = False
    RangeHandler.versioned_payload = b"Z" * len(PAYLOAD)
    assert manager.download_file(url, decompress=False)
    assert (tmp_path / "versioned.iso").read_bytes() == RangeHandler.versioned_payload
    assert not RangeHandler.if_ranges


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")
def test_curl_fallback_restarts_a_rejected_conditional_resume(tmp_path: Path, server: str):
    url = f"{server}/versioned.iso"
    RangeHandler.interrupt = True
    manager = DownloadManager(
        download_dir=str(tmp_path), backend="python", chunk_size=4096, max_retries=1
    )
    assert not manager.download_file(url, decompress=False)

    RangeHandler.interrupt = False
    RangeHandler.forbid_range = True
    RangeHandler.versioned_payload = b"Z" * len(PAYLOAD)
    assert manager.download_file(url, decompress=False)
    assert (tmp_path / "versioned.iso").read_bytes() == RangeHandler.versioned_payload
    assert RangeHandler.if_ranges == ['"original"']
