"""Keep credentials out of the logs."""

from __future__ import annotations

import logging
import re

_URL_CREDENTIALS = re.compile(r"(://)[^/\s'\"@]+:[^/\s'\"@]+@")


def redact(text: str) -> str:
    """Mask ``user:password@`` in any URL, such as a proxy in a request error."""
    return _URL_CREDENTIALS.sub(r"\1***@", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))
