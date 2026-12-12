"""Where an OTLP/HTTP exporter sends one signal, and with which headers, from the standard OpenTelemetry variables.

spackler's internal/otlpenv in Python. petstore.trace and petstore.metrics
each read their own signal through it, so the two agree on what a setting
means.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable

TRACES = "traces"
METRICS = "metrics"

# A percent sign not starting an escape, which Go's url.PathUnescape refuses.
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


def parse_headers(text: str) -> dict[str, str]:
    """Read an OTLP header list: key=value pairs split by commas, each part trimmed and percent-decoded, a + kept.

    A pair with no =, an empty key, or a bad escape is skipped.
    """
    headers: dict[str, str] = {}
    for pair in text.split(","):
        key, sep, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if sep and key and not _BAD_ESCAPE.search(key) and not _BAD_ESCAPE.search(value):
            headers[unquote(key)] = unquote(value)
    return headers


def endpoint_refused(endpoint: str) -> str | None:
    """Say why an endpoint cannot be sent to, or None when it is an http or https URL with a host."""
    try:
        parts = urlsplit(endpoint)
        host = parts.hostname
    except ValueError:
        host = None
        parts = None
    if parts is None or parts.scheme not in {"http", "https"} or not host:
        return f"an OTLP endpoint must be an http or https URL with a host: {endpoint!r}"
    return None


def settings(getenv: Callable[[str], str | None], signal: str) -> tuple[str, dict[str, str]] | None:
    """Return where signal is sent and its headers, or None when no endpoint is set.

    The endpoint is OTEL_EXPORTER_OTLP_<SIGNAL>_ENDPOINT as it is, or else
    OTEL_EXPORTER_OTLP_ENDPOINT with /v1/<signal> appended; the headers come
    from the _HEADERS variable matching the endpoint used.
    """
    prefix = "OTEL_EXPORTER_OTLP_" + signal.upper()
    endpoint = getenv(prefix + "_ENDPOINT") or ""
    headers = prefix + "_HEADERS"
    if not endpoint:
        base = getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or ""
        if not base:
            return None
        endpoint, headers = base.removesuffix("/") + "/v1/" + signal, "OTEL_EXPORTER_OTLP_HEADERS"
    return endpoint, parse_headers(getenv(headers) or "")
