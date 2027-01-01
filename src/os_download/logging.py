import logging
import re
import sys
from pathlib import Path

# HTTP errors can include either an absolute URL or a path with its query string.
_LOG_URL = re.compile(
    r'(?P<absolute>(?:https?:)?//[^\s<>"\\]+)|'
    r'(?<![\w:/])/(?!/)[^\s<>"\\?#]*[?#][^\s<>"\\]*',
    re.IGNORECASE,
)


def redact_urls(message: str) -> str:
    def redact(match: re.Match[str]) -> str:
        url = re.split(r"[?#]", match[0], maxsplit=1)[0]
        if not match["absolute"]:
            return url
        scheme, host_path = url.split("//", 1)
        authority, slash, path = host_path.partition("/")
        return f"{scheme}//{authority.rsplit('@', 1)[-1]}{slash}{path}"

    return _LOG_URL.sub(redact, message)


def _redact_log(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    redacted = redact_urls(message)
    if redacted != message:
        record.msg = redacted
        record.args = ()
    if record.exc_info:
        record.exc_text = redact_urls(logging.Formatter().formatException(record.exc_info))
        record.exc_info = None
    return True


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.addFilter(_redact_log)
    return logger


def setup_file_logger(logger: logging.Logger, log_file: str) -> None:
    log_path = Path(log_file)
    target = str(log_path.resolve())
    if any(
        isinstance(handler, logging.FileHandler)
        and getattr(handler, "baseFilename", None) == target
        for handler in logger.handlers
    ):
        return

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_path, encoding="utf-8")
    except OSError as exc:
        print(f"Warning: File logging disabled for {log_path}: {exc}", file=sys.stderr)
        return

    fh.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s"))
    logger.setLevel(logging.DEBUG)
    logger.addHandler(fh)
