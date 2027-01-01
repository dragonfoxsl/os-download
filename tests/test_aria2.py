import io
import logging
from pathlib import Path

import pytest
from requests import Response

from os_download.downloader import aria2, curl
from os_download.downloader import manager as manager_module
from os_download.downloader.aria2 import CONTROL_SUFFIX
from os_download.downloader.manager import DownloadManager
from os_download.downloader.resume import ResumeIdentity, remember_resume
from os_download.http import USER_AGENT


class FinishedProcess:
    returncode = 0
    stderr = io.BytesIO()

    def poll(self):
        return 0


def head_response(url: str, etag: str = '"original"') -> Response:
    response = Response()
    response.url = url
    response.status_code = 200
    response.headers.update({"ETag": etag, "Content-Length": "5"})
    response.raw = io.BytesIO()
    return response


def test_auto_backend_uses_aria2_when_it_is_installed(tmp_path: Path, monkeypatch):
    manager = DownloadManager(download_dir=str(tmp_path), backend="auto")
    monkeypatch.setattr(manager_module, "aria2_available", lambda: True)

    assert manager._use_aria2(tmp_path / "image.iso")


def test_auto_backend_falls_back_when_aria2_is_missing(tmp_path: Path, monkeypatch):
    manager = DownloadManager(download_dir=str(tmp_path), backend="auto")
    monkeypatch.setattr(manager_module, "aria2_available", lambda: False)

    assert not manager._use_aria2(tmp_path / "image.iso")


def test_aria2_stops_parsing_options_before_the_url(tmp_path: Path, monkeypatch):
    captured = {}
    monkeypatch.setattr(aria2, "aria2_available", lambda: True)

    def popen(command, **kwargs):
        captured["command"] = command
        return FinishedProcess()

    monkeypatch.setattr(aria2.subprocess, "Popen", popen)

    assert aria2.download_with_aria2(
        "--enable-rpc=true", tmp_path / "image.iso", 2, None, None, None
    )
    assert captured["command"][-2:] == ["--", "--enable-rpc=true"]


def test_curl_uses_the_common_identity_and_stops_options_before_url(tmp_path: Path, monkeypatch):
    captured = {}

    class Head:
        stdout = "content-length: 12\n"

    def popen(command, **kwargs):
        captured["command"] = command
        return FinishedProcess()

    monkeypatch.setattr(curl.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(curl.subprocess, "run", lambda *args, **kwargs: Head())
    monkeypatch.setattr(curl.subprocess, "Popen", popen)

    assert curl.download_with_curl("--config=bad", tmp_path / "image.iso", None, None, None)
    assert ["--user-agent", USER_AGENT] == captured["command"][1:3]
    assert captured["command"][-2:] == ["--", "--config=bad"]


def test_curl_progress_starts_at_zero(tmp_path: Path, monkeypatch):
    updates = []

    class Head:
        stdout = "content-length: 12\n"

    class Progress:
        def update(self, task_id, **kwargs):
            updates.append(kwargs)

    monkeypatch.setattr(curl.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(curl.subprocess, "run", lambda *args, **kwargs: Head())
    monkeypatch.setattr(curl.subprocess, "Popen", lambda *args, **kwargs: FinishedProcess())

    assert curl.download_with_curl(
        "https://example.test/image.iso", tmp_path / "image.iso", Progress(), 1, None
    )
    assert updates[0] == {"total": 12, "completed": 0}


def test_python_backend_still_finishes_a_partial_aria2_download_with_aria2(
    tmp_path: Path, monkeypatch
):
    # A segmented partial can contain holes. Appending to it from its current length would
    # produce a corrupt image, so aria2 has to be the one to finish it.
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    partial = tmp_path / "image.iso"
    partial.write_bytes(b"segmented")
    (tmp_path / ("image.iso" + CONTROL_SUFFIX)).write_bytes(b"control")

    monkeypatch.setattr(manager_module, "aria2_available", lambda: True)

    assert manager._use_aria2(partial)


def test_no_resume_discards_payload_and_control_file_before_aria2(tmp_path: Path, monkeypatch):
    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2")
    payload = tmp_path / "image.iso"
    payload.write_bytes(b"stale")
    control = tmp_path / ("image.iso" + CONTROL_SUFFIX)
    control.write_bytes(b"control")

    monkeypatch.setattr(manager_module, "aria2_available", lambda: True)
    monkeypatch.setattr(manager.session, "head", lambda url, **kwargs: head_response(url))

    def fake_download(url, filepath, connections, progress, task_id, stop_event, *, etag):
        assert not filepath.exists()
        assert not control.exists()
        filepath.write_bytes(b"fresh")
        return True

    monkeypatch.setattr(manager_module, "download_with_aria2", fake_download)

    assert manager.download_file(
        "https://example.test/image.iso", resume=False, verify=False, decompress=False
    )
    assert payload.read_bytes() == b"fresh"


def test_no_resume_aborts_when_partial_state_cannot_be_removed(tmp_path: Path, monkeypatch):
    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2")
    monkeypatch.setattr(manager, "_discard_partial", lambda filepath: False)
    monkeypatch.setattr(
        manager,
        "_use_aria2",
        lambda filepath: (_ for _ in ()).throw(AssertionError("cleanup must abort first")),
    )

    assert not manager.download_file(
        "https://example.test/image.iso", resume=False, verify=False, decompress=False
    )


def test_a_url_aria2_cannot_fetch_falls_back_to_the_built_in_backend(tmp_path: Path, monkeypatch):
    # Some mirrors reject aria2 outright. Retrying it three times and giving up would fail a
    # file the plain client (and its curl-on-403 fallback) can fetch perfectly well.
    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2")
    monkeypatch.setattr(manager_module, "aria2_available", lambda: True)
    monkeypatch.setattr(
        manager_module,
        "download_with_aria2",
        lambda *args, **kwargs: False,
    )

    class Response:
        status_code = 200
        headers = {"content-length": "4"}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b"good"

    class Session:
        def head(self, url, **kwargs):
            return head_response(url)

        def get(self, url, headers=None, stream=True, timeout=30):
            return Response()

    manager.session = Session()

    assert manager.download_file("https://example.test/image.iso", verify=False, decompress=False)
    assert (tmp_path / "image.iso").read_bytes() == b"good"


def test_aria2_keeps_its_own_partial_rather_than_falling_back(tmp_path: Path, monkeypatch):
    # With a control file present the partial is segmented and may have holes, so the
    # built-in backend must not touch it: only aria2 can finish it.
    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2")
    partial = tmp_path / "image.iso"
    partial.write_bytes(b"segmented")
    (tmp_path / ("image.iso" + CONTROL_SUFFIX)).write_bytes(b"control")

    monkeypatch.setattr(manager_module, "aria2_available", lambda: True)
    monkeypatch.setattr(
        manager_module,
        "download_with_aria2",
        lambda *args, **kwargs: False,
    )

    class Session:
        def head(self, url, **kwargs):
            return head_response(url)

        def get(self, *args, **kwargs):
            raise AssertionError("the built-in backend must not touch a segmented partial")

    manager.session = Session()
    url = "https://example.test/image.iso"
    with head_response(url) as response:
        remember_resume(partial, ResumeIdentity.from_response(url, response, segmented=True))
    monkeypatch.setattr(manager_module.time, "sleep", lambda seconds: None)

    assert not manager.download_file("https://example.test/image.iso", verify=False)
    assert partial.read_bytes() == b"segmented"


def test_a_segmented_partial_is_discarded_rather_than_resumed_when_aria2_is_gone(
    tmp_path: Path, monkeypatch
):
    manager = DownloadManager(download_dir=str(tmp_path), backend="python")
    partial = tmp_path / "image.iso"
    partial.write_bytes(b"segmented with holes")
    control = tmp_path / ("image.iso" + CONTROL_SUFFIX)
    control.write_bytes(b"control")

    monkeypatch.setattr(manager_module, "aria2_available", lambda: False)

    resumed = {}

    class Response:
        status_code = 200
        headers = {"content-length": "4"}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b"good"

    class Session:
        def get(self, url, headers=None, stream=True, timeout=30):
            resumed["headers"] = headers
            return Response()

    manager.session = Session()

    assert manager.download_file("https://example.test/image.iso", verify=False, decompress=False)

    # No Range header: the file was restarted, not appended to.
    assert not resumed["headers"]
    assert partial.read_bytes() == b"good"
    assert not control.exists()


@pytest.mark.parametrize("backend", [aria2, curl])
def test_backend_error_logs_redact_urls_emitted_by_subprocess(tmp_path, monkeypatch, caplog, backend):
    class FailedProcess(FinishedProcess):
        returncode = 1
        stderr = io.BytesIO(b"failed fetching https://user:pass@mirror.test/image.iso?token=stderr-secret")

    monkeypatch.setattr(backend.shutil, "which", lambda name: name)
    monkeypatch.setattr(backend.subprocess, "Popen", lambda *args, **kwargs: FailedProcess())
    monkeypatch.setattr(curl.subprocess, "run", lambda *args, **kwargs: None)
    caplog.set_level(logging.DEBUG, logger="os_download")
    url = "https://source.test/image.iso?token=source-secret"
    path = tmp_path / "image.iso"
    if backend is aria2:
        assert not backend.download_with_aria2(url, path, 2, None, None, None)
    else:
        assert not backend.download_with_curl(url, path, None, None, None)
    assert "https://mirror.test/image.iso" in caplog.text
    for secret in ("user:pass", "stderr-secret", "source-secret"):
        assert secret not in caplog.text


@pytest.mark.parametrize("changed", [False, True])
def test_aria2_only_reuses_partial_bytes_when_the_remote_etag_matches(tmp_path, monkeypatch, changed):
    url = "https://example.test/image.iso"
    payload = tmp_path / "image.iso"
    control = tmp_path / ("image.iso" + CONTROL_SUFFIX)
    remote_etag = '"original"'
    launches = []

    class InterruptedProcess(FinishedProcess):
        returncode = 1

    class Session:
        def head(self, url, **kwargs):
            return head_response(url, remote_etag)

    def popen(command, **kwargs):
        launches.append(command)
        if len(launches) == 1:
            payload.write_bytes(b"old")
            control.write_bytes(b"control")
            return InterruptedProcess()

        assert payload.exists() is not changed
        assert control.exists() is not changed
        payload.write_bytes(b"fresh")
        control.unlink(missing_ok=True)
        return FinishedProcess()

    manager = DownloadManager(download_dir=str(tmp_path), backend="aria2", max_retries=1)
    manager.session = Session()
    monkeypatch.setattr(aria2.shutil, "which", lambda name: name)
    monkeypatch.setattr(aria2.subprocess, "Popen", popen)
    assert not manager.download_file(url, decompress=False)

    if changed:
        remote_etag = '"replacement"'
    assert manager.download_file(url, decompress=False)
    assert f"--header=If-Match: {remote_etag}" in launches[1]
    assert payload.read_bytes() == b"fresh"


def test_aria2_without_a_validator_uses_one_non_resumable_transfer(tmp_path, monkeypatch):
    launches = []

    def popen(command, **kwargs):
        launches.append(command)
        return FinishedProcess()

    monkeypatch.setattr(aria2, "aria2_available", lambda: True)
    monkeypatch.setattr(aria2.subprocess, "Popen", popen)
    assert aria2.download_with_aria2(
        "https://example.test/image.iso", tmp_path / "image.iso", 4, None, None, None
    )
    assert {"--split=1", "--continue=false", "--max-tries=1"} <= set(launches[0])
