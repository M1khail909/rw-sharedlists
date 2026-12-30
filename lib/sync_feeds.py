"""HTTP transport, IP/CIDR normalization, checksummed cache I/O, and feed fetchers."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import tempfile
import time
import urllib.error
import urllib.request
from bisect import bisect_left
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from lib.sync_ui import LOGGER, _error_kind, _size, _stage

IPSUM_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/stamparm/ipsum/master/levels/{level}.txt"
)
GIST_URL = (
    "https://gist.githubusercontent.com/sngvy/"
    "07cee7ac810c9d222fbebddff8c1d1b8/raw/blacklist.txt"
)
BLOCKLIST_DE_SSH_URL = "https://lists.blocklist.de/lists/ssh.txt"
SPAMHAUS_URL_TEMPLATE = "https://www.spamhaus.org/drop/drop_v{version}.json"
SPAMHAUS_CACHE_SECONDS = 24 * 60 * 60
MAX_BODY_BYTES = 16 * 1024 * 1024
HTTP_TIMEOUT = 30
MAX_RETRIES = 2
MAX_RETRY_DELAY = 30
RETRY_STATUSES = {429, 502, 503, 504}
USER_AGENT = "remnawave-ip-sync/1.0"
READ_CHUNK_BYTES = 64 * 1024
PROGRESS_PERCENT_STEP = 10
PROGRESS_UNKNOWN_STEP_BYTES = 1024 * 1024


class SyncError(Exception):
    """A feed, API, or sync failure (exit code 1)."""


class _InvalidEntry(ValueError):
    """An individual feed/list entry failed validation."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so tokens can never be sent to another host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclass(frozen=True)
class _PanelSettings:
    lists_url: str
    token: str
    caddy_api_key: str | None


@dataclass(frozen=True)
class _Response:
    status: int
    body: bytes
    etag: str | None = None
    modified: str | None = None
    retry_after: str | None = None


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _content_length(response: Any) -> int | None:
    """Chunked framing takes precedence over a declared Content-Length."""
    headers = getattr(response, "headers", None)
    get_header = getattr(headers, "get", None)
    if get_header is None or getattr(response, "chunked", False) is True:
        return None
    encoding = get_header("Transfer-Encoding")
    if isinstance(encoding, str) and "chunked" in encoding.lower():
        return None
    raw = get_header("Content-Length")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw.isascii() or not raw.isdecimal():
        return None
    try:
        return int(raw, 10)
    except ValueError:
        return None


def _read_stream(response: Any, *, what: str, status: int) -> bytes:
    """Read a successful feed GET in chunks and report human-readable progress."""
    expected = _content_length(response)
    if expected is not None and expected > MAX_BODY_BYTES:
        raise SyncError(
            f"{what}: объявленный размер ответа {expected} байт превышает "
            f"предел {MAX_BODY_BYTES // (1024 * 1024)} МиБ"
        )
    _stage(f"{what}: скачивание", detail=True)
    started = time.monotonic()
    read1 = getattr(response, "read1", None)
    reader = read1 if callable(read1) else response.read
    body = bytearray()
    next_percent = PROGRESS_PERCENT_STEP
    next_bytes = 0  # Show the first block, then at most one update per MiB.
    while chunk := reader(READ_CHUNK_BYTES):
        body.extend(chunk)
        total = len(body)
        LOGGER.debug("Передача", extra={"transfer": (total, expected, started)})
        if total > MAX_BODY_BYTES:
            raise SyncError(
                f"{what}: тело ответа превышает предел "
                f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
            )
        if expected is None:
            if total >= next_bytes:
                LOGGER.info("%s: скачано %d байт", what, total)
                next_bytes = (
                    total // PROGRESS_UNKNOWN_STEP_BYTES + 1
                ) * PROGRESS_UNKNOWN_STEP_BYTES
        elif total < expected:
            percent = total * 100 // expected
            if percent >= next_percent:
                LOGGER.info("%s: скачано %d из %d байт (%d%%)", what, total, expected, percent)
                next_percent = (percent // PROGRESS_PERCENT_STEP + 1) * PROGRESS_PERCENT_STEP

    total = len(body)
    if expected is None:
        LOGGER.info("%s: загрузка завершена, %d байт (HTTP %d)", what, total, status)
    elif total < expected:
        raise SyncError(
            f"{what}: загрузка оборвана: получено {total} из {expected} байт "
            "(Content-Length не совпал)"
        )
    elif total > expected:
        raise SyncError(
            f"{what}: сервер передал {total} байт, хотя Content-Length указывает {expected}"
        )
    else:
        LOGGER.info("%s: загрузка завершена, %d байт (100%%, HTTP %d)", what, total, status)
    return bytes(body)


def _read_body(response: Any) -> bytes:
    # A bounded read can return a short body without raising IncompleteRead.
    expected = _content_length(response)
    body = response.read(MAX_BODY_BYTES + 1)
    if expected is not None and len(body) <= MAX_BODY_BYTES and len(body) != expected:
        raise http.client.IncompleteRead(body)
    return body


def _read_error_body(response: urllib.error.HTTPError) -> bytes:
    # Keep the HTTP status and hints, but never trust a partial error code.
    try:
        body = _read_body(response)
    except (OSError, http.client.HTTPException, ValueError):
        return b""
    return body if body and len(body) <= MAX_BODY_BYTES else b""


def _retry_delay(value: str | None, attempt: int) -> float:
    if value:
        value = value.strip()
        if value.isascii() and value.isdecimal():
            return min(float(value), MAX_RETRY_DELAY)
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                return min(max(0, date.timestamp() - time.time()), MAX_RETRY_DELAY)
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 2 ** attempt


def _request(
    opener: Any,
    method: str,
    url: str,
    *,
    what: str,
    panel: _PanelSettings | None = None,
    payload: dict[str, object] | None = None,
    accept: str = "application/json",
    cached: _Response | None = None,
) -> _Response:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    data: bytes | None = None
    if payload is not None:
        _stage(f"{what}: подготовка JSON", detail=True)
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            raise SyncError(
                f"{what}: не удалось закодировать JSON-запрос"
            ) from None
        headers["Content-Type"] = "application/json"
    if panel is not None:
        headers["Authorization"] = f"Bearer {panel.token}"
        if panel.caddy_api_key is not None:
            headers["X-Api-Key"] = panel.caddy_api_key
    elif cached is not None:
        if cached.etag:
            headers["If-None-Match"] = cached.etag
        if cached.modified:
            headers["If-Modified-Since"] = cached.modified
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    sending = f"отправка {_size(len(data))}, " if data else "подключение, "
    _stage(f"{what}: {sending}ожидание ответа", detail=panel is not None and method != "DELETE")
    retryable = method == "GET" or (
        method == "POST" and panel is not None and url == f"{panel.lists_url}/actions/sync"
    )
    retries = MAX_RETRIES if retryable else 0
    for attempt in range(retries + 1):
        try:
            result = _request_once(opener, request, what, stream=panel is None and method == "GET")
        except (OSError, http.client.HTTPException) as exc:
            transient = isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))
            if attempt == retries or not transient:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                label = exc if isinstance(reason, str) else reason
                raise SyncError(
                    f"{what}: ошибка сети ({_error_kind(label)}). Проверьте подключение и DNS."
                ) from None
            delay = _retry_delay(None, attempt)
        else:
            if result.status not in RETRY_STATUSES or attempt == retries:
                return result
            delay = _retry_delay(result.retry_after, attempt)
        LOGGER.info("%s: повтор %d из %d через %.1f с", what, attempt + 1, retries, delay)
        time.sleep(delay)
    raise AssertionError("unreachable")


def _request_once(
    opener: Any, request: urllib.request.Request, what: str, *, stream: bool
) -> _Response:
    try:
        response = opener.open(request, timeout=HTTP_TIMEOUT)
    except urllib.error.HTTPError as exc:
        response = exc
    try:
        _stage(f"{what}: чтение ответа", detail=True)
        headers = getattr(response, "headers", None) or {}
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status is None:
            raise SyncError(f"{what}: ответ не содержит HTTP-статус")
        status_code = int(status)
        if status_code == 304:
            # Content-Length on a 304 describes the original representation.
            return _Response(status_code, b"")
        if isinstance(response, urllib.error.HTTPError):
            return _Response(
                status_code, _read_error_body(response), retry_after=headers.get("Retry-After")
            )
        if stream and status_code == 200:
            body = _read_stream(response, what=what, status=status_code)
        else:
            body = _read_body(response)
    except http.client.IncompleteRead:
        raise SyncError(f"{what}: сервер прервал передачу ответа") from None
    finally:
        with suppress(Exception):
            response.close()
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(
            f"{what}: тело ответа превышает предел "
            f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
        )
    return _Response(
        status_code,
        body,
        headers.get("ETag"),
        headers.get("Last-Modified"),
        headers.get("Retry-After"),
    )


def _normalize_entry(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise _InvalidEntry("пустая запись")
    if "%" in text:
        raise _InvalidEntry("zone-id (%eth0) не допускаются")
    try:
        if "/" not in text:
            return str(ipaddress.ip_address(text))
        network = ipaddress.ip_network(text, strict=True)
    except ValueError:
        raise _InvalidEntry("не IP-адрес и не CIDR") from None
    if network.prefixlen == 0:
        raise _InvalidEntry("префикс /0 не допускается")
    if network.prefixlen == network.max_prefixlen:
        return str(network.network_address)
    return str(network)


def _parse_entries(text: str, *, addresses_only: bool = False) -> tuple[str, ...]:
    entries: set[str] = set()
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        if lineno % 8192 == 0:
            _stage(f"Проверка адресов: строк {lineno - 1}/{len(lines)}", detail=True)
        value = line.strip() if addresses_only else line.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            if addresses_only and "/" in value:
                raise _InvalidEntry("ожидался отдельный IP-адрес")
            entries.add(_normalize_entry(value))
        except _InvalidEntry as exc:
            raise _InvalidEntry(
                f"строка {lineno}: недопустимая запись ({exc})"
            ) from None
    return tuple(sorted(entries))


def _summarize_range(
    start: ipaddress.IPv4Address | ipaddress.IPv6Address,
    end: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> Sequence[str]:
    return [
        str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)
        for net in ipaddress.summarize_address_range(start, end)
    ]


def _without_exclusions(
    items: tuple[str, ...], exclusions: tuple[str, ...]
) -> tuple[str, ...]:
    if not exclusions:
        return items

    ipv4: list[ipaddress.IPv4Network] = []
    ipv6: list[ipaddress.IPv6Network] = []
    for entry in exclusions:
        network = ipaddress.ip_network(entry)
        if isinstance(network, ipaddress.IPv4Network):
            ipv4.append(network)
        else:
            ipv6.append(network)
    spans = {
        version: [
            (int(network.network_address), int(network.broadcast_address))
            for network in collapsed
        ]
        for version, collapsed in (
            (4, ipaddress.collapse_addresses(ipv4)),
            (6, ipaddress.collapse_addresses(ipv6)),
        )
    }

    kept: set[str] = set()
    for index_item, item in enumerate(items):
        if index_item and index_item % 8192 == 0:
            _stage(f"Исключения: {index_item}/{len(items)}", detail=True)
        network = ipaddress.ip_network(item)
        start, end = int(network.network_address), int(network.broadcast_address)
        excluded = spans[network.version]
        index = bisect_left(excluded, start, key=lambda span: span[1])
        if index == len(excluded) or excluded[index][0] > end:
            kept.add(item)
            continue

        # Convert only the surviving intervals back to CIDRs; never enumerate IPs.
        address = type(network.network_address)
        while index < len(excluded) and excluded[index][0] <= end:
            low, high = excluded[index]
            if start < low:
                kept.update(_summarize_range(address(start), address(low - 1)))
            start = high + 1
            index += 1
        if start <= end:
            kept.update(_summarize_range(address(start), address(end)))
    return tuple(sorted(kept))


def _collapse_entries(entries: tuple[str, ...]) -> tuple[str, ...]:
    v4: list[ipaddress.IPv4Network] = []
    v6: list[ipaddress.IPv6Network] = []
    for entry in entries:
        net = ipaddress.ip_network(entry)
        if isinstance(net, ipaddress.IPv4Network):
            v4.append(net)
        else:
            v6.append(net)
    result: list[str] = []
    collapsed: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = [
        *ipaddress.collapse_addresses(v4),
        *ipaddress.collapse_addresses(v6),
    ]
    for network in collapsed:
        if network.prefixlen == 0:
            # The panel validator forbids /0 even when both halves are present.
            result.extend(map(str, network.subnets()))
        elif network.prefixlen == network.max_prefixlen:
            result.append(str(network.network_address))
        else:
            result.append(str(network))
    return tuple(sorted(result))


def _download_feed(
    opener: Any, url: str, source: str, accept: str, cached: _Response | None = None
) -> _Response:
    response = _request(opener, "GET", url, what=source, accept=accept, cached=cached)
    if response.status == 304 and cached is not None:
        return cached
    if response.status != 200:
        raise SyncError(
            f"{source}: сервер вернул HTTP {response.status}"
            + ("; превышен лимит запросов" if response.status == 429 else "")
        )
    return response


def _decode_feed(body: bytes, source: str) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SyncError(f"{source}: ответ не является корректным UTF-8") from None


def _valid_validator(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 1024
        and value.isascii()
        and value.isprintable()
    )


def _read_cached_blob(path: Path) -> tuple[bytes, bytes] | None:
    try:
        with path.open("rb") as cached:
            digest = cached.read(32)
            metadata = cached.readline(8192)
            body = cached.read(MAX_BODY_BYTES + 1)
        if (
            len(digest) != 32
            or not body
            or len(body) > MAX_BODY_BYTES
            or not metadata.endswith(b"\n")
        ):
            return None
        checksum = hashlib.sha256(metadata)
        checksum.update(body)
        if checksum.digest() != digest:
            return None
        return metadata, body
    except OSError:
        return None


def _write_cached_blob(path: Path, body: bytes, metadata: bytes = b"\n") -> None:
    checksum = hashlib.sha256(metadata)
    checksum.update(body)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temp = Path(pending.name)
        try:
            pending.write(checksum.digest())
            pending.write(metadata)
            pending.write(body)
            pending.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _read_feed_cache(path: Path) -> _Response | None:
    blob = _read_cached_blob(path)
    if blob is None:
        return None
    metadata, body = blob
    try:
        fields = json.loads(metadata)
    except (ValueError, RecursionError):
        return None
    if not isinstance(fields, list) or len(fields) != 2 or not any(fields):
        return None
    if any(value is not None and not _valid_validator(value) for value in fields):
        return None
    return _Response(200, body, *fields)


def _save_feed_cache(path: Path, response: _Response, source: str) -> None:
    fields = [v if _valid_validator(v) else None for v in (response.etag, response.modified)]
    try:
        if not any(fields):
            path.unlink(missing_ok=True)
            return
        # Publish validators and the validated body together, even across concurrent runs.
        _write_cached_blob(path, response.body, json.dumps(fields).encode() + b"\n")
    except OSError:
        LOGGER.warning("%s: не удалось сохранить кэш", source)


def _fetch_feed(
    opener: Any,
    url: str,
    source: str,
    *,
    addresses_only: bool = False,
    cache_directory: str | None = None,
) -> tuple[str, ...]:
    path = None
    cached = None
    if cache_directory:
        path = Path(cache_directory) / (hashlib.sha256(url.encode()).hexdigest() + ".feed")
        cached = _read_feed_cache(path)
    accept = "text/plain; charset=utf-8"
    response = _download_feed(opener, url, source, accept, cached)
    try:
        entries = _parse_text_feed(response.body, source, addresses_only)
    except SyncError:
        if response is not cached:
            raise
        response = _download_feed(opener, url, source, accept)
        entries = _parse_text_feed(response.body, source, addresses_only)
    if path and response is not cached:
        _save_feed_cache(path, response, source)
    LOGGER.info("Источник: %s · записей: %d", source, len(entries))
    return entries


def _parse_text_feed(body: bytes, source: str, addresses_only: bool) -> tuple[str, ...]:
    try:
        _stage(f"{source}: проверка и сортировка адресов", detail=True)
        entries = _parse_entries(_decode_feed(body, source), addresses_only=addresses_only)
    except _InvalidEntry as exc:
        raise SyncError(f"{source}: {exc}") from None
    if not entries:
        raise SyncError(f"{source}: не найдено ни одной записи")
    return entries


def _parse_spamhaus_feed(body: bytes, version: int, source: str) -> tuple[str, ...]:
    _stage(f"{source}: проверка подсетей", detail=True)
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(f"{source}: превышен допустимый размер списка")
    entries: list[str] = []
    metadata = None
    min_prefix = {4: 8, 6: 16}[version]
    for lineno, line in enumerate(_decode_feed(body, source).splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict) or metadata is not None:
                raise ValueError
            if record.get("type") == "metadata":
                metadata = record
                continue
            cidr = record.get("cidr")
            if not isinstance(cidr, str) or "/" not in cidr:
                raise ValueError
            normalized = _normalize_entry(cidr)
            network = ipaddress.ip_network(normalized)
            if network.version != version or network.prefixlen < min_prefix:
                raise ValueError
            entries.append(normalized)
        except (ValueError, RecursionError):
            raise SyncError(f"{source}: строка {lineno}: некорректная запись DROP") from None
    records = metadata.get("records", len(entries)) if metadata else None
    if not entries or type(records) is not int or records != len(entries):
        raise SyncError(f"{source}: пустой или неполный список DROP")
    return tuple(sorted(set(entries)))


def _cached_spamhaus_feed(
    opener: Any, url: str, source: str, version: int, cache: Path
) -> tuple[str, ...]:
    # Only the Linux systemd units supply this cache directory.
    import fcntl

    _stage(f"{source}: ожидание доступа к кэшу", detail=True)
    path = cache / f"drop_v{version}.json"
    try:
        with path.with_suffix(".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                mtime = None
            if mtime is not None and 0 <= time.time() - mtime < SPAMHAUS_CACHE_SECONDS:
                _stage(f"{source}: чтение из кэша")
                blob = _read_cached_blob(path)
                if blob is not None:
                    try:
                        entries = _parse_spamhaus_feed(blob[1], version, source)
                    except SyncError:
                        pass
                    else:
                        LOGGER.info("Источник: %s · кэш · подсетей: %d", source, len(entries))
                        return entries
                LOGGER.warning("%s: кэш повреждён, повторная загрузка", source)
            body = _download_feed(opener, url, source, "application/json").body
            entries = _parse_spamhaus_feed(body, version, source)
            _stage(f"{source}: сохранение кэша", detail=True)
            _write_cached_blob(path, body)
            LOGGER.info("Источник: %s · подсетей: %d", source, len(entries))
            return entries
    except OSError as exc:
        raise SyncError(f"{source}: ошибка доступа к кэшу ({_error_kind(exc)})") from None


def _fetch_spamhaus(opener: Any, cache_directory: str | None) -> tuple[str, ...]:
    entries: list[str] = []
    for version in (4, 6):
        source = f"Spamhaus DROP IPv{version}"
        url = SPAMHAUS_URL_TEMPLATE.format(version=version)
        if cache_directory:
            networks = _cached_spamhaus_feed(opener, url, source, version, Path(cache_directory))
        else:
            body = _download_feed(opener, url, source, "application/json").body
            networks = _parse_spamhaus_feed(body, version, source)
            LOGGER.info("Источник: %s · подсетей: %d", source, len(networks))
        entries.extend(networks)
    return tuple(sorted(entries))
