#!/usr/bin/env python3
"""Synchronize IPsum and a Gist blacklist into Remnawave shared lists.

The script targets Remnawave 3.4.0+ and uses only the Python standard library.
It never writes local state: every run discovers the current list contents
through the panel API, then acts only on the two managed lists.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

LOGGER = logging.getLogger("remnawave-ip-sync")

IPSUM_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/stamparm/ipsum/master/levels/{level}.txt"
)
GIST_URL = (
    "https://gist.githubusercontent.com/sngvy/"
    "07cee7ac810c9d222fbebddff8c1d1b8/raw/blacklist.txt"
)
IPSUM_LIST_NAME = "rwp-ipsum"
GIST_LIST_NAME = "rwp-gist-blacklist"
DEFAULT_IPSUM_LEVEL = 3
VALID_IPSUM_LEVELS = tuple(range(1, 9))
MAX_BODY_BYTES = 16 * 1024 * 1024
HTTP_TIMEOUT = 30
TOKEN_FILE_NAME = "remnawave-token"
CADDY_KEY_FILE_NAME = "remnawave-caddy-api-key"
USER_AGENT = "remnawave-ip-sync/1.0"


class SettingsError(Exception):
    """Invalid command line arguments or configuration (exit code 2)."""


class SyncError(Exception):
    """A feed, API, or sync failure (exit code 1)."""


class _UsageError(Exception):
    """Raised instead of letting argparse terminate the process."""


class _InvalidEntry(ValueError):
    """An individual feed/list entry failed validation."""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _UsageError(message)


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
    base_url: str
    token: str
    caddy_api_key: str | None


@dataclass(frozen=True)
class Settings:
    panel: _PanelSettings
    ipsum_level: int
    exclusions: tuple[str, ...]


@dataclass(frozen=True)
class _Response:
    status: int
    body: bytes


@dataclass(frozen=True)
class _ListState:
    name: str
    exists: bool
    items: tuple[str, ...]


@dataclass(frozen=True)
class _Plan:
    state: _ListState
    items: tuple[str, ...]
    action: str


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = _ArgumentParser(
        prog="sync_shared_lists.py",
        description=(
            "Download IPsum and the configured Gist blacklist and reconcile "
            "the rwp-ipsum and rwp-gist-blacklist shared lists in Remnawave."
        ),
    )
    parser.add_argument(
        "--ipsum-level",
        type=int,
        choices=VALID_IPSUM_LEVELS,
        metavar="{1,2,3,4,5,6,7,8}",
        help=(
            "IPsum level (an address appears in at least N source lists). "
            "Overrides IPSUM_LEVEL; the default is 3."
        ),
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and compare, print the plan, and make no changes.",
    )
    action.add_argument(
        "--delete-panel-lists",
        action="store_true",
        help="Delete both managed lists from the panel without downloading feeds.",
    )
    parser.add_argument(
        "--exclusions-file",
        type=Path,
        metavar="PATH",
        help="Exclude IPs and CIDRs in this file from both lists (one per line).",
    )
    args = parser.parse_args(argv)
    if args.delete_panel_lists and (
        args.ipsum_level is not None or args.exclusions_file is not None
    ):
        parser.error("--delete-panel-lists нельзя сочетать с уровнем или исключениями")
    return args


def _resolve_level(cli_level: int | None, environ: Mapping[str, str]) -> int:
    if cli_level is not None:
        return cli_level
    raw = environ.get("IPSUM_LEVEL")
    if raw is None:
        return DEFAULT_IPSUM_LEVEL
    value = raw.strip()
    try:
        level = int(value, 10)
    except ValueError:
        raise SettingsError("IPSUM_LEVEL must be an integer from 1 to 8") from None
    if level not in VALID_IPSUM_LEVELS:
        raise SettingsError("IPSUM_LEVEL must be an integer from 1 to 8")
    return level


def _load_base_url(environ: Mapping[str, str]) -> str:
    raw = environ.get("REMNAWAVE_URL", "")
    if not raw.strip():
        raise SettingsError("REMNAWAVE_URL is not set")
    raw = raw.strip()
    if any(char.isspace() for char in raw):
        raise SettingsError("REMNAWAVE_URL must not contain whitespace")
    try:
        parsed = urllib.parse.urlsplit(raw)
        hostname = parsed.hostname
        parsed.port  # validate a host/port pair
    except ValueError:
        raise SettingsError("REMNAWAVE_URL is not a valid URL") from None
    if parsed.scheme.lower() != "https":
        raise SettingsError("REMNAWAVE_URL must be an absolute https:// URL")
    if not hostname:
        raise SettingsError("REMNAWAVE_URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise SettingsError("REMNAWAVE_URL must not contain user information")
    if parsed.query or parsed.fragment:
        raise SettingsError("REMNAWAVE_URL must not contain a query or fragment")
    path = parsed.path.rstrip("/")
    if path.lower() == "/api" or path.lower().endswith("/api"):
        raise SettingsError("REMNAWAVE_URL must not end with /api")
    return urllib.parse.urlunsplit(("https", parsed.netloc, path, "", ""))


def _load_credential(
    environ: Mapping[str, str], env_name: str, filename: str
) -> str | None:
    value = environ.get(env_name)
    if value is None:
        directory = environ.get("CREDENTIALS_DIRECTORY")
        if directory:
            try:
                value = Path(directory, filename).read_text(encoding="utf-8")
            except FileNotFoundError:
                pass
            except (OSError, UnicodeError):
                raise SettingsError(f"cannot read credential {filename}") from None
        if value is None:
            # The additional Caddy credential is optional.
            return None
    value = value.strip()
    if not value or any(not 33 <= ord(char) <= 126 for char in value):
        raise SettingsError(
            f"{env_name}/{filename} must contain one nonempty ASCII value without whitespace"
        )
    return value


def _load_panel_settings(environ: Mapping[str, str]) -> _PanelSettings:
    token = _load_credential(environ, "REMNAWAVE_TOKEN", TOKEN_FILE_NAME)
    if token is None:
        raise SettingsError(f"set REMNAWAVE_TOKEN or supply credential {TOKEN_FILE_NAME}")
    return _PanelSettings(
        base_url=_load_base_url(environ),
        token=token,
        caddy_api_key=_load_credential(
            environ, "REMNAWAVE_CADDY_API_KEY", CADDY_KEY_FILE_NAME
        ),
    )


def _http_hint(status: int) -> str:
    if status in (401, 403):
        return (
            " (check the API token and the shared-lists-get, shared-lists-create, "
            "shared-lists-update, and shared-lists-sync scopes; for protected Caddy, "
            "also check the Auth Portal X-Api-Key)"
        )
    if 300 <= status < 400:
        return (
            " (redirects are disabled; check the panel URL and, for protected Caddy, "
            "the Auth Portal X-Api-Key)"
        )
    if status == 413:
        return (
            " (request body is too large: raise the reverse proxy request body "
            "limit or choose a higher IPsum level; the list was not truncated)"
        )
    return ""


def _list_http_hint(status: int, scope: str) -> str:
    if status in (401, 403):
        return (
            f" (проверьте API-токен и право {scope}; "
            "если панель защищена Caddy Auth Portal, проверьте X-Api-Key)"
        )
    return "" if status == 413 else _http_hint(status)


def _request(
    opener: Any,
    method: str,
    url: str,
    *,
    what: str,
    panel: _PanelSettings | None = None,
    payload: Any | None = None,
    accept: str = "application/json",
) -> _Response:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    data: bytes | None = None
    if payload is not None:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            raise SyncError(f"{what}: cannot encode the JSON request") from None
        headers["Content-Type"] = "application/json"
    if panel is not None:
        headers["Authorization"] = f"Bearer {panel.token}"
        if panel.caddy_api_key is not None:
            headers["X-Api-Key"] = panel.caddy_api_key
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        response = opener.open(request, timeout=HTTP_TIMEOUT)
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(MAX_BODY_BYTES + 1) or b""
        except Exception:
            body = b""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return _Response(status=int(exc.code), body=body)
    except (OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise SyncError(f"{what}: network error ({type(reason).__name__})") from None
    try:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status is None:
            raise SyncError(f"{what}: the response has no HTTP status")
        body = response.read(MAX_BODY_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise SyncError(f"{what}: cannot read the response ({type(exc).__name__})") from None
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(f"{what}: the response body exceeds 16 MiB")
    return _Response(status=int(status), body=body)


def _decode_json(body: bytes, what: str) -> Any:
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(f"{what}: the response body exceeds 16 MiB")
    try:
        return json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SyncError(f"{what}: the response is not valid UTF-8 JSON") from None


def _error_code(body: bytes) -> str | None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict):
        code = payload.get("errorCode")
        if isinstance(code, str):
            return code
        response = payload.get("response")
        if isinstance(response, dict):
            code = response.get("errorCode")
            if isinstance(code, str):
                return code
    return None


def _normalize_entry(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise _InvalidEntry("empty entry")
    if "%" in text:
        raise _InvalidEntry("zone identifiers are not allowed")
    try:
        if "/" in text:
            network = ipaddress.ip_network(text, strict=True)
            if network.prefixlen == 0:
                raise _InvalidEntry("zero-length prefix (/0) is not allowed")
            if network.prefixlen == network.max_prefixlen:
                return str(network.network_address)
            return str(network)
        return str(ipaddress.ip_address(text))
    except _InvalidEntry:
        raise
    except ValueError:
        raise _InvalidEntry("not a valid IP address or CIDR") from None


def _parse_entries(text: str) -> tuple[str, ...]:
    entries: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        value = line.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            entries.append(_normalize_entry(value))
        except _InvalidEntry as exc:
            raise _InvalidEntry(f"line {lineno}: invalid entry ({exc})") from None
    return tuple(sorted(set(entries)))


def _load_exclusions(path: Path | None) -> tuple[str, ...]:
    if path is None:
        return ()
    try:
        return _parse_entries(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError):
        raise SettingsError("cannot read exclusions file as UTF-8") from None
    except _InvalidEntry as exc:
        raise SettingsError(f"exclusions file: {exc}") from None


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

    networks: dict[int, list[ipaddress.IPv4Network | ipaddress.IPv6Network]] = {4: [], 6: []}
    for entry in exclusions:
        network = ipaddress.ip_network(entry)
        networks[network.version].append(network)
    spans = {
        version: [
            (int(network.network_address), int(network.broadcast_address))
            for network in ipaddress.collapse_addresses(entries)
        ]
        for version, entries in networks.items()
    }

    kept: set[str] = set()
    for item in items:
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


def _parse_feed(text: str, source: str) -> tuple[str, ...]:
    try:
        entries = _parse_entries(text)
    except _InvalidEntry as exc:
        raise SyncError(f"{source}: {exc}") from None
    if not entries:
        raise SyncError(f"{source}: no entries found")
    return entries


def _fetch_feed(opener: Any, url: str, source: str) -> tuple[str, ...]:
    LOGGER.info("fetching %s", source)
    response = _request(
        opener, "GET", url, what=source, accept="text/plain; charset=utf-8"
    )
    if response.status != 200:
        raise SyncError(f"{source}: HTTP {response.status}")
    LOGGER.info("fetched %s: HTTP 200, %d bytes", source, len(response.body))
    try:
        text = response.body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SyncError(f"{source}: the response is not valid UTF-8") from None
    return _parse_feed(text, source)


def _parse_list_config(
    payload: Any, expected_name: str, what: str
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SyncError(f"{what}: unexpected response shape")
    response = payload.get("response")
    if not isinstance(response, dict):
        raise SyncError(f"{what}: the response does not contain a shared list")
    if response.get("name") != expected_name:
        raise SyncError(f"{what}: the response name does not match {expected_name}")
    config = response.get("config")
    if not isinstance(config, dict) or config.get("type") != "ipList":
        raise SyncError(f"{what}: the shared list is not of type ipList")
    return config


def _parse_list_payload(
    payload: Any, expected_name: str, what: str
) -> tuple[str, ...]:
    config = _parse_list_config(payload, expected_name, what)
    items = config.get("items")
    if not isinstance(items, list):
        raise SyncError(f"{what}: config.items is not a list")
    normalized: list[str] = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, str):
            raise SyncError(f"{what}: item {index} is not a string")
        try:
            normalized.append(_normalize_entry(item))
        except _InvalidEntry as exc:
            raise SyncError(f"{what}: item {index} is invalid ({exc})") from None
    return tuple(normalized)


def _read_list(
    opener: Any, settings: _PanelSettings, name: str, *, read_items: bool = True
) -> _ListState:
    query = urllib.parse.urlencode({"name": name})
    url = f"{settings.base_url}/api/node-plugins/shared-lists/by-name?{query}"
    LOGGER.info("reading shared list %s", name)
    response = _request(opener, "GET", url, what=f"shared list {name}", panel=settings)
    LOGGER.info("shared list %s: GET returned HTTP %d", name, response.status)
    if response.status == 404:
        code = _error_code(response.body)
        if code == "A245":
            LOGGER.info("shared list %s: does not exist yet", name)
            return _ListState(name=name, exists=False, items=())
        raise SyncError(
            f"shared list {name}: HTTP 404; "
            "expected A245 for a missing list; check the panel route and proxy"
        )
    if response.status == 200 and not read_items:
        description = f"общий список {name}"
        _parse_list_config(_decode_json(response.body, description), name, description)
        return _ListState(name=name, exists=True, items=())
    if response.status != 200:
        if not read_items:
            raise SyncError(
                f"общий список {name}: HTTP {response.status}"
                f"{_list_http_hint(response.status, 'shared-lists-get')}"
            )
        raise SyncError(
            f"shared list {name}: HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    payload = _decode_json(response.body, f"shared list {name}")
    items = _parse_list_payload(payload, name, f"shared list {name}")
    LOGGER.info("shared list %s: %d existing entries", name, len(items))
    return _ListState(name=name, exists=True, items=items)


def _write_list(
    opener: Any,
    settings: _PanelSettings,
    name: str,
    items: tuple[str, ...],
    action: str,
) -> None:
    method = "POST" if action == "create" else "PATCH"
    expected_status = 201 if action == "create" else 200
    payload = {"name": name, "config": {"type": "ipList", "items": list(items)}}
    LOGGER.info("shared list %s: requesting %s", name, action)
    response = _request(
        opener,
        method,
        f"{settings.base_url}/api/node-plugins/shared-lists",
        what=f"shared list {name}",
        panel=settings,
        payload=payload,
    )
    code = _error_code(response.body)
    if action == "create" and code == "A246":
        raise SyncError(
            f"shared list {name}: create collision (A246); another writer created "
            "this list. Nothing was overwritten in this run; the next run will "
            "read the current state"
        )
    if response.status != expected_status:
        raise SyncError(
            f"shared list {name}: {method} returned HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    returned = _parse_list_payload(
        _decode_json(response.body, f"shared list {name} write"),
        name,
        f"shared list {name} write",
    )
    if sorted(returned) != sorted(items):
        raise SyncError(
            f"shared list {name}: the write response does not match the submitted items"
        )
    LOGGER.info(
        "shared list %s: %s accepted (HTTP %d), %d entries",
        name,
        action,
        response.status,
        len(items),
    )


def _request_sync(opener: Any, settings: _PanelSettings, name: str) -> None:
    LOGGER.info("shared list %s: requesting node sync", name)
    response = _request(
        opener,
        "POST",
        f"{settings.base_url}/api/node-plugins/shared-lists/actions/sync",
        what=f"sync {name}",
        panel=settings,
        payload={"name": name},
    )
    if response.status != 202:
        raise SyncError(
            f"shared list {name}: sync request returned HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    LOGGER.info("shared list %s: sync queued (HTTP 202)", name)


def _delete_panel_lists(opener: Any, panel: _PanelSettings) -> int:
    try:
        # Check both identities before sending any DELETE; never delete another list type.
        names = [
            name for name in (IPSUM_LIST_NAME, GIST_LIST_NAME)
            if _read_list(opener, panel, name, read_items=False).exists
        ]
        for name in names:
            what = f"удаление общего списка {name}"
            response = _request(
                opener,
                "DELETE",
                f"{panel.base_url}/api/node-plugins/shared-lists",
                what=what,
                panel=panel,
                payload={"name": name},
            )
            if response.status == 204:
                LOGGER.info("общий список %s: удалён из панели", name)
            elif response.status == 404 and _error_code(response.body) == "A245":
                LOGGER.info("общий список %s: уже отсутствует", name)
            else:
                raise SyncError(
                    f"{what}: DELETE вернул HTTP {response.status}"
                    f"{_list_http_hint(response.status, 'shared-lists-delete')}"
                )
    except SyncError as exc:
        LOGGER.error("%s", exc)
        return 1
    return 0


def _make_plan(
    state: _ListState, desired: tuple[str, ...]
) -> _Plan:
    if not state.exists:
        action = "create"
    elif sorted(state.items) != list(desired):
        action = "update"
    else:
        action = "unchanged"
    return _Plan(state=state, items=desired, action=action)


def _log_changes(plan: _Plan) -> None:
    # Count distinct entries: removing a duplicate does not unblock an address.
    before = set(plan.state.items)
    after = set(plan.items)
    added = after - before
    removed = before - after
    added_networks = sum("/" in item for item in added)
    removed_networks = sum("/" in item for item in removed)
    # Read by rw-banlist to render the changelog for a manual run.
    LOGGER.info(
        "RWP-CHANGES %s %d %d %d %d",
        plan.state.name,
        len(added) - added_networks,
        len(removed) - removed_networks,
        added_networks,
        removed_networks,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    opener: Any | None = None,
) -> int:
    """Run the synchronizer and return a process exit code.

    ``argv`` excludes the program name (like ``argparse.parse_args``).
    ``environ`` and ``opener`` are injection points for tests.
    """
    if argv is None:
        argv = sys.argv[1:]
    if environ is None:
        environ = os.environ
    try:
        args = _parse_args(argv)
    except _UsageError as exc:
        LOGGER.error("invalid arguments: %s", exc)
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    try:
        panel = _load_panel_settings(environ)
        settings = None
        if not args.delete_panel_lists:
            settings = Settings(
                panel=panel,
                ipsum_level=_resolve_level(args.ipsum_level, environ),
                exclusions=_load_exclusions(args.exclusions_file),
            )
    except SettingsError as exc:
        LOGGER.error("configuration error: %s", exc)
        return 2

    if opener is None:
        opener = _build_opener()
    if settings is None:
        return _delete_panel_lists(opener, panel)

    LOGGER.info("using IPsum level %d", settings.ipsum_level)
    if settings.exclusions:
        LOGGER.info("applying %d configured IP exclusions", len(settings.exclusions))
    try:
        ipsum = _fetch_feed(
            opener,
            IPSUM_URL_TEMPLATE.format(level=settings.ipsum_level),
            f"IPsum level {settings.ipsum_level}",
        )
        gist = _fetch_feed(opener, GIST_URL, "Gist blacklist")
        states = (
            _read_list(opener, settings.panel, IPSUM_LIST_NAME),
            _read_list(opener, settings.panel, GIST_LIST_NAME),
        )
    except SyncError as exc:
        LOGGER.error("%s", exc)
        return 1

    plans = (
        _make_plan(states[0], _without_exclusions(ipsum, settings.exclusions)),
        _make_plan(states[1], _without_exclusions(gist, settings.exclusions)),
    )

    if args.dry_run:
        for plan in plans:
            print(f"{plan.state.name}: {len(plan.items)} entries: {plan.action}")
        return 0

    accepted: list[str] = []
    try:
        for plan in plans:
            if plan.action == "unchanged":
                LOGGER.info(
                    "shared list %s: unchanged, %d entries",
                    plan.state.name,
                    len(plan.items),
                )
            else:
                _write_list(
                    opener,
                    settings.panel,
                    plan.state.name,
                    plan.items,
                    plan.action,
                )
                accepted.append(f"{plan.state.name} ({plan.action})")
            _log_changes(plan)
    except SyncError as exc:
        LOGGER.error("%s", exc)
        if accepted:
            LOGGER.error(
                "changes already accepted by the panel before the failure: %s; "
                "no sync was requested",
                ", ".join(accepted),
            )
        else:
            LOGGER.error("no changes were accepted by the panel; no sync was requested")
        return 1

    failed: list[str] = []
    for plan in plans:
        try:
            _request_sync(
                opener, settings.panel, plan.state.name
            )
        except SyncError as exc:
            LOGGER.error("%s", exc)
            failed.append(plan.state.name)
    if failed:
        LOGGER.error(
            "sync was not queued for: %s; the next run will retry",
            ", ".join(failed),
        )
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
