"""HTTP doubles and shared fixtures for synchronizer tests."""
from __future__ import annotations

import email.message
import io
import json
import logging
import urllib.error
import urllib.request


BASE_ENV = {
    "REMNAWAVE_URL": "https://panel.example.org",
    "REMNAWAVE_TOKEN": "test-token",
    "IPSUM_LEVEL": "3",
}


def env(**overrides) -> dict[str, str]:
    result = dict(BASE_ENV)
    for key, value in overrides.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = value
    return result


PANEL_BODY_SENTINEL = "panel-body-must-not-be-logged"


def malformed_panel_bodies() -> dict[str, bytes]:
    """Panel JSON that must not escape as a traceback or reach the logs."""
    marker = PANEL_BODY_SENTINEL.encode()
    return {
        "deeply-nested": b"[" * 10_000 + b'"' + marker + b'"' + b"]" * 10_000,
        "oversized-integer": (
            b'{"marker": "' + marker + b'", "value": ' + b"9" * 5000 + b"}"
        ),
    }


class FakeResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            data, self._body = self._body, b""
        else:
            data, self._body = self._body[:amount], self._body[amount:]
        return data

    def close(self) -> None:
        pass


class FakeOpener:
    """Return prepared responses and record every Request object."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[int | None] = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if not self._responses:
            raise AssertionError(
                f"unexpected request: {request.get_method()} {request.full_url}"
            )
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, FakeResponse):
            return item

        status, body = item
        if status >= 300:
            raise urllib.error.HTTPError(
                request.full_url, status, "error", email.message.Message(), io.BytesIO(body)
            )
        return FakeResponse(status, body)


class ProgressResponse(FakeResponse):
    """A feed that makes small blocks available before the entire body."""

    def __init__(self, body: bytes, *, length: int | None = None, chunked: bool = False):
        super().__init__(200, body)
        self.headers = email.message.Message()
        if length is not None:
            self.headers["Content-Length"] = str(length)
        if chunked:
            self.headers["Transfer-Encoding"] = "chunked"
        self.read_calls = 0
        self.closed = False

    @property
    def remaining(self) -> int:
        return len(self._body)

    def read(self, amount: int = -1) -> bytes:
        self.read_calls += 1
        return super().read(amount)

    def read1(self, amount: int = -1) -> bytes:
        return self.read(min(amount, 5))

    def close(self) -> None:
        self.closed = True


class RecordingHandler(logging.Handler):
    """Record each message together with how much of the body was unread."""

    def __init__(self, response: ProgressResponse):
        super().__init__()
        self.response = response
        self.entries: list[tuple[str, int]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.entries.append((record.getMessage(), self.response.remaining))


def feed(*lines: str) -> bytes:
    return "\n".join(lines).encode("utf-8")


def json_body(payload) -> bytes:
    return json.dumps(payload).encode("utf-8")


def request_json(request: urllib.request.Request) -> dict:
    data = request.data
    if not isinstance(data, bytes):
        raise TypeError(f"Expected bytes for {request.get_method()} {request.full_url}")
    return json.loads(data)


def drop_feed(*cidrs: str) -> tuple[int, bytes]:
    return 200, b"\n".join([
        *(json_body({"cidr": cidr, "sblid": "SBL123"}) for cidr in cidrs),
        json_body({"type": "metadata", "records": len(cidrs), "timestamp": 1733241600,
                   "copyright": "The Spamhaus Project"}),
    ]) + b"\n"


DROP_V4 = drop_feed("203.0.113.0/25")
DROP_V6 = drop_feed("2001:db8:2::/48")
DROP_ITEMS = ["2001:db8:2::/48", "203.0.113.0/25"]


def list_body(name: str, items: list[str]) -> bytes:
    return json_body(
        {"response": {"name": name, "config": {"type": "ipList", "items": items}}}
    )


def existing_drop() -> tuple[int, bytes]:
    return 200, list_body("rwp-spamhaus-drop", DROP_ITEMS)


def missing_list() -> tuple[int, bytes]:
    return 404, json_body({"errorCode": "A245", "message": "Shared list not found"})


def feed_opener(panel, *, ipsum=("192.0.2.1",), gist=("198.51.100.0/24",)):
    """Four valid feeds followed by the supplied panel replies, in request order."""
    return FakeOpener([
        (200, feed(*ipsum)),
        (200, feed(*gist)),
        DROP_V4,
        DROP_V6,
        *panel,
    ])


def panel_requests(opener: FakeOpener):
    return [r for r in opener.requests if "/api/" in r.full_url]


def write_requests(opener: FakeOpener):
    return [
        request
        for request in panel_requests(opener)
        if request.get_method() in ("POST", "PATCH")
        and not request.full_url.endswith("/actions/sync")
    ]


def sync_requests(opener: FakeOpener):
    return [
        r
        for r in panel_requests(opener)
        if r.full_url.endswith("/api/node-plugins/shared-lists/actions/sync")
    ]
