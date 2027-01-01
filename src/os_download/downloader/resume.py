"""Persist the HTTP representation identity for a resumable local download."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import requests

from os_download.logging import get_logger

logger = get_logger("os_download")

_STRONG_ETAG = re.compile(r'"[!\x23-\x7e\x80-\xff]*"')
_URL_DIGEST = re.compile(r"[0-9a-f]{64}")


def _url_digest(url: str) -> str:
    # Source URLs can contain credentials or signed query parameters.
    return hashlib.sha256(url.encode()).hexdigest()


@dataclass(frozen=True)
class ResumeIdentity:
    source: str
    target: str
    etag: str
    segmented: bool

    @classmethod
    def from_response(
        cls, url: str, response: requests.Response, *, segmented: bool = False
    ) -> "ResumeIdentity | None":
        etag = response.headers.get("ETag", "")
        encoding = response.headers.get("Content-Encoding", "identity")
        if not _STRONG_ETAG.fullmatch(etag) or encoding.lower() != "identity":
            return None
        return cls(_url_digest(url), _url_digest(response.url or url), etag, segmented)

    def matches_target(self, url: str) -> bool:
        return self.target == _url_digest(url)


def resume_path(filepath: Path) -> Path:
    return filepath.with_name(filepath.name + ".resume")


def read_resume(filepath: Path, url: str) -> ResumeIdentity | None:
    try:
        record = json.loads(resume_path(filepath).read_text(encoding="utf-8"))
        identity = ResumeIdentity(**record)
    except (OSError, ValueError, TypeError, RecursionError):
        return None

    if (
        identity.source != _url_digest(url)
        or not isinstance(identity.target, str)
        or not _URL_DIGEST.fullmatch(identity.target)
        or not isinstance(identity.etag, str)
        or not _STRONG_ETAG.fullmatch(identity.etag)
        or type(identity.segmented) is not bool
    ):
        return None
    return identity


def remember_resume(filepath: Path, identity: ResumeIdentity | None) -> None:
    if identity is None:
        return

    try:
        # An incomplete write is read as a cache miss. Exclusive creation also avoids
        # following a sidecar symlink or overwriting a record for a different transfer.
        with resume_path(filepath).open("x", encoding="utf-8") as handle:
            json.dump(asdict(identity), handle)
    except OSError as exc:
        logger.debug("RESUME METADATA WRITE FAILED  %s  -  %s", filepath.name, exc)


def clear_resume(filepath: Path) -> None:
    try:
        resume_path(filepath).unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("RESUME METADATA CLEANUP FAILED  %s  -  %s", filepath.name, exc)
