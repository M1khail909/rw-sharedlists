from __future__ import annotations

import email.message
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import sync_shared_lists as sync
from tests.sync_fixtures import (
    BASE_ENV,
    DROP_ITEMS,
    DROP_V4,
    DROP_V6,
    PANEL_BODY_SENTINEL,
    FakeOpener,
    ProgressResponse,
    RecordingHandler,
    drop_feed,
    env,
    existing_drop,
    feed,
    feed_opener,
    json_body,
    list_body,
    malformed_panel_bodies,
    missing_list,
    panel_requests,
    request_json,
    sync_requests,
    write_requests,
)

IPSUM_URL_3 = sync.IPSUM_URL_TEMPLATE.format(level=3)
IPSUM_URL_5 = sync.IPSUM_URL_TEMPLATE.format(level=5)


class RetryTests(unittest.TestCase):
    @patch.object(sync.time, "sleep")
    def test_feed_and_panel_get_retry_independently(self, sleep):
        interrupted = ProgressResponse(feed("192.0.2.99"))
        opener = FakeOpener([
            urllib.error.URLError("private"), interrupted, (200, feed("192.0.2.1")),
            (200, feed("192.0.2.2")), DROP_V4, DROP_V6,
            (502, b""), (504, b""), missing_list(), missing_list(), existing_drop(),
        ])
        with patch.object(interrupted, "read1", side_effect=TimeoutError()), redirect_stdout(io.StringIO()):
            self.assertEqual(sync.main(["--dry-run"], environ=env(), opener=opener), 0)
        self.assertTrue(interrupted.closed)
        self.assertEqual([r.full_url for r in opener.requests[:3]], [IPSUM_URL_3] * 3)
        panel = panel_requests(opener)
        self.assertEqual([r.get_method() for r in panel], ["GET"] * 5)
        self.assertEqual([r.full_url for r in panel[:3]], [panel[0].full_url] * 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 1, 2])

    @patch.object(sync.time, "sleep")
    def test_retry_after_seconds_date_cap_and_invalid_fallback(self, sleep):
        for value, expected in (
            ("7", 7), ("0", 0), ("99999", 30), ("bad header", 1),
            ("Thu, 01 Jan 1970 00:16:51 GMT", 11),
            ("Thu, 01 Jan 1970 00:15:00 GMT", 0),
        ):
            with self.subTest(value=value), patch.object(sync.time, "time", return_value=1000):
                sleep.reset_mock()
                headers = email.message.Message()
                headers["Retry-After"] = value
                error = urllib.error.HTTPError(sync.GIST_URL, 429, "", headers, io.BytesIO())
                opener = FakeOpener([error, (200, feed("192.0.2.1"))])
                self.assertEqual(sync._fetch_feed(opener, sync.GIST_URL, "Gist"), ("192.0.2.1",))
                sleep.assert_called_once_with(expected)
                self.assertTrue(error.closed)

    @patch.object(sync.time, "sleep")
    def test_sync_retries_and_continues_after_exhaustion(self, sleep):
        opener = feed_opener([
            (200, list_body(sync.IPSUM_LIST_NAME, ["192.0.2.1"])),
            (200, list_body(sync.GIST_LIST_NAME, ["198.51.100.0/24"])), existing_drop(),
            TimeoutError(), (202, b""), *[(503, b"")] * 3, (202, b""),
        ])
        with self.assertLogs(sync.LOGGER, level="ERROR"):
            self.assertEqual(sync.main([], environ=env(), opener=opener), 1)
        self.assertEqual([request_json(r)["name"] for r in sync_requests(opener)],
                         [sync.IPSUM_LIST_NAME] * 2 + [sync.GIST_LIST_NAME] * 3
                         + [sync.SPAMHAUS_LIST_NAME])
        self.assertEqual(write_requests(opener), [])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 1, 2])

    @patch.object(sync.time, "sleep")
    def test_ambiguous_writes_are_never_retried(self, sleep):
        for method, prior in (("POST", missing_list()),
                              ("PATCH", (200, list_body(sync.IPSUM_LIST_NAME, [])))):
            for reply in (TimeoutError(), (503, b""), (429, b"")):
                with self.subTest(method=method, reply=reply):
                    opener = feed_opener([prior, missing_list(), existing_drop(), reply])
                    with self.assertLogs(sync.LOGGER, level="ERROR"):
                        self.assertEqual(sync.main([], environ=env(), opener=opener), 1)
                    self.assertEqual([r.get_method() for r in panel_requests(opener)],
                                     ["GET"] * 3 + [method])
                    self.assertEqual(sync_requests(opener), [])
                    sleep.assert_not_called()


class ConditionalFeedTests(unittest.TestCase):
    modified = "Wed, 21 Oct 2015 07:28:00 GMT"

    def test_all_text_feeds_revalidate_without_panel_credentials(self):
        ipsum = ProgressResponse(feed("192.0.2.1"))
        ipsum.headers["ETag"] = 'W/"level3"'
        gist = ProgressResponse(feed("192.0.2.2"))
        gist.headers["Last-Modified"] = self.modified
        ssh = ProgressResponse(feed("192.0.2.3"))
        ssh.headers["ETag"] = '"ssh"'
        ssh.headers["Last-Modified"] = self.modified
        panel = [
            (200, list_body(sync.IPSUM_LIST_NAME, ["192.0.2.1"])),
            (200, list_body(sync.GIST_LIST_NAME, ["192.0.2.2"])), existing_drop(),
            (200, list_body(sync.BLOCKLIST_DE_SSH_NAME, ["192.0.2.3"])),
        ]
        first = FakeOpener([ipsum, gist, DROP_V4, DROP_V6, ssh, *panel])
        second = FakeOpener([(304, b"")] * 3 + panel + [(202, b"")] * 4)
        with tempfile.TemporaryDirectory() as directory:
            settings = env(CACHE_DIRECTORY=directory, BLOCKLIST_DE_SSH="on", INVOCATION_ID="test",
                           REMNAWAVE_CADDY_API_KEY="test-key")
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(sync.main(["--dry-run"], environ=settings, opener=first), 0)
            rows = [line for line in output.getvalue().splitlines() if "→" in line]
            self.assertEqual(len(rows), 4)
            self.assertEqual(len({line.index("→") for line in rows}), 1)
            self.assertEqual(sync.main([], environ=settings, opener=second), 0)
        self.assertEqual(write_requests(second), [])
        self.assertEqual(len(sync_requests(second)), 4)
        requests = second.requests[:3]
        self.assertEqual([r.full_url for r in requests],
                         [IPSUM_URL_3, sync.GIST_URL, sync.BLOCKLIST_DE_SSH_URL])
        self.assertEqual([r.get_header("If-none-match") for r in requests],
                         ['W/"level3"', None, '"ssh"'])
        self.assertEqual([r.get_header("If-modified-since") for r in requests],
                         [None, self.modified, self.modified])
        for request in requests:
            self.assertIsNone(request.get_header("Authorization"))
            self.assertIsNone(request.get_header("X-api-key"))
        for request in panel_requests(second):
            self.assertIsNone(request.get_header("If-none-match"))
            self.assertIsNone(request.get_header("If-modified-since"))

    def test_damaged_cache_and_level_change_force_unconditional_get(self):
        with tempfile.TemporaryDirectory() as directory:
            for url in (IPSUM_URL_3, IPSUM_URL_5, IPSUM_URL_3):
                reply = ProgressResponse(feed("192.0.2.1"))
                reply.headers["ETag"] = '"current"'
                opener = FakeOpener([reply])
                sync._fetch_feed(opener, url, "IPsum", cache_directory=directory)
                self.assertIsNone(opener.requests[0].get_header("If-none-match"))
                if url == IPSUM_URL_3:
                    for path in Path(directory).glob("*.feed"):
                        path.write_bytes(path.read_bytes()[:-1] + b"2")

    def test_invalid_cached_feed_on_304_retries_without_conditions(self):
        cached = sync._Response(200, b"invalid", etag='"stale"')
        opener = FakeOpener([(304, b""), (200, feed("192.0.2.7"))])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            sync, "_read_feed_cache", return_value=cached
        ):
            self.assertEqual(sync._fetch_feed(opener, sync.GIST_URL, "Gist",
                                              cache_directory=directory), ("192.0.2.7",))
        self.assertEqual([r.get_header("If-none-match") for r in opener.requests],
                         ['"stale"', None])

    def test_invalid_refresh_does_not_replace_valid_cache(self):
        initial = ProgressResponse(feed("192.0.2.1"))
        initial.headers["ETag"] = '"original"'
        opener = FakeOpener([initial, (200, b"invalid"), (304, b"")])
        with tempfile.TemporaryDirectory() as directory:
            args = (opener, sync.GIST_URL, "Gist")
            sync._fetch_feed(*args, cache_directory=directory)
            with self.assertRaises(sync.SyncError):
                sync._fetch_feed(*args, cache_directory=directory)
            self.assertEqual(sync._fetch_feed(*args, cache_directory=directory), ("192.0.2.1",))
        self.assertEqual(opener.requests[-1].get_header("If-none-match"), '"original"')


class CollapseTests(unittest.TestCase):
    def test_collapse_all_sources_after_ssh_deduplication_and_exclusions(self):
        desired = {
            sync.IPSUM_LIST_NAME: ["192.0.2.0/31", "192.0.2.3"],
            sync.GIST_LIST_NAME: ["192.0.2.0/31", "192.0.2.3", "2001:db8::", "2001:db8::2/127"],
            sync.SPAMHAUS_LIST_NAME: ["2001:db8:2::/48", "203.0.113.0/24"],
            sync.BLOCKLIST_DE_SSH_NAME: ["192.0.2.4/31"],
        }
        opener = FakeOpener([
            (200, feed("192.0.2.0", "192.0.2.1/32", "192.0.2.2/31")),
            (200, feed("192.0.2.0/30", "192.0.2.1", "2001:db8::/127",
                       "2001:db8::2/128", "2001:db8::3", "2001:db8::1")),
            drop_feed("203.0.113.0/25", "203.0.113.128/25"), DROP_V6,
            (200, feed("192.0.2.1", "192.0.2.3", "192.0.2.4", "192.0.2.5")),
            *[missing_list()] * 4,
            *((201, list_body(name, items)) for name, items in desired.items()),
            *[(202, b"")] * 4,
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "exclude")
            path.write_text("192.0.2.2\n2001:db8::1\n")
            code = sync.main(["--exclusions-file", str(path)], environ=env(BLOCKLIST_DE_SSH="on"),
                             opener=opener)
        self.assertEqual(code, 0)
        writes = [request_json(r) for r in write_requests(opener)]
        self.assertEqual([(w["name"], w["config"]["items"]) for w in writes], list(desired.items()))
        self.assertEqual(len(sync_requests(opener)), 4)

    def test_collapse_never_emits_forbidden_zero_prefix(self):
        halves = ("0.0.0.0/1", "128.0.0.0/1")
        self.assertEqual(sync._collapse_entries(halves), halves)


class DeleteFlowTests(unittest.TestCase):
    def test_deletes_only_the_managed_panel_lists_without_fetching_feeds(self):
        opener = FakeOpener([
            (200, list_body("rwp-ipsum", ["192.0.2.1"])),
            (200, list_body("rwp-gist-blacklist", ["2001:db8::/32"])),
            existing_drop(),
            (204, b""),
            (204, b""),
            (204, b""),
        ])
        code = sync.main(
            ["--delete-panel-lists"],
            environ=env(IPSUM_LEVEL="not-used", REMNAWAVE_CADDY_API_KEY="test-key"),
            opener=opener,
        )
        self.assertEqual(code, 0)
        endpoint = "https://panel.example.org/api/node-plugins/shared-lists"
        self.assertEqual(
            [(r.get_method(), r.full_url) for r in opener.requests],
            [
                ("GET", f"{endpoint}/by-name?name=rwp-ipsum"),
                ("GET", f"{endpoint}/by-name?name=rwp-gist-blacklist"),
                ("GET", f"{endpoint}/by-name?name=rwp-spamhaus-drop"),
                ("DELETE", endpoint),
                ("DELETE", endpoint),
                ("DELETE", endpoint),
            ],
        )
        self.assertEqual(
            [request_json(r)["name"] for r in opener.requests[3:]],
            ["rwp-ipsum", "rwp-gist-blacklist", "rwp-spamhaus-drop"],
        )
        for request in opener.requests:
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
            self.assertEqual(request.get_header("X-api-key"), "test-key")

    def test_retries_can_ignore_already_missing_lists(self):
        opener = FakeOpener([
            missing_list(),
            (200, list_body("rwp-gist-blacklist", [])),
            missing_list(),
            missing_list(),  # Removed since the lookup.
        ])
        self.assertEqual(sync.main(["--delete-panel-lists"], environ=env(), opener=opener), 0)
        self.assertEqual([r.get_method() for r in opener.requests], ["GET", "GET", "GET", "DELETE"])
        self.assertEqual(request_json(opener.requests[3]), {"name": "rwp-gist-blacklist"})

    def test_preflights_all_lists_and_rejects_wrong_type_or_route(self):
        for reply in (
            (200, json_body({"response": {"name": "rwp-spamhaus-drop", "config": {"type": "other"}}})),
            (404, b"<html>not found</html>"),
        ):
            with self.subTest(reply=reply):
                opener = FakeOpener([
                    (200, list_body("rwp-ipsum", [])),
                    (200, list_body("rwp-gist-blacklist", [])),
                    reply,
                ])
                with self.assertLogs(sync.LOGGER, level="ERROR"):
                    code = sync.main(["--delete-panel-lists"], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual([r.get_method() for r in opener.requests], ["GET"] * 3)

    def test_delete_error_reports_required_scope_and_exits_unsuccessfully(self):
        opener = FakeOpener([
            (200, list_body("rwp-ipsum", [])),
            (200, list_body("rwp-gist-blacklist", [])),
            existing_drop(),
            (204, b""),
            (403, b"private error"),
        ])
        with self.assertLogs(sync.LOGGER, level="INFO") as logs:
            code = sync.main(["--delete-panel-lists"], environ=env(), opener=opener)
        self.assertEqual(code, 1)
        self.assertIn("rwp-ipsum: удалён из панели", "\n".join(logs.output))
        self.assertIn("shared-lists-delete", "\n".join(logs.output))
        self.assertNotIn("private error", "\n".join(logs.output))
        self.assertEqual(len(opener.requests), 5)


class BlocklistDeSSHTests(unittest.TestCase):
    name = "rwp-blocklist-de-ssh"
    url = "https://lists.blocklist.de/lists/ssh.txt"

    def test_dry_run_uses_only_selected_lists(self):
        for saved, cli, enabled in (
            (None, [], False), ("on", ["--blocklist-de-ssh", "off"], False),
            ("off", ["--blocklist-de-ssh", "on"], True), ("on", [], True),
        ):
            with self.subTest(saved=saved, cli=cli):
                extra = [(200, feed("192.0.2.1"))] if enabled else []
                count = 4 if enabled else 3
                opener = feed_opener([*extra, *[missing_list()] * count])
                with redirect_stdout(io.StringIO()) as output:
                    code = sync.main(["--dry-run", *cli], environ=env(BLOCKLIST_DE_SSH=saved),
                                     opener=opener)
                self.assertEqual(code, 0)
                self.assertEqual(self.name in output.getvalue(), enabled)
                self.assertEqual(self.url in [r.full_url for r in opener.requests], enabled)
                self.assertEqual(len(panel_requests(opener)), count)
                self.assertTrue(all(r.get_method() == "GET" for r in opener.requests))

    def test_bad_setting_stops_before_network(self):
        opener = FakeOpener([])
        with self.assertLogs(sync.LOGGER, level="ERROR"):
            code = sync.main([], environ=env(BLOCKLIST_DE_SSH="yes"), opener=opener)
        self.assertEqual(code, 2)
        self.assertEqual(opener.requests, [])

    def test_separate_list_exclusions_and_sync_even_if_unchanged(self):
        items = ["192.0.2.7", "2001:db8::1"]
        response = list_body(self.name, items)
        for prior, method, status in (
            (missing_list(), "POST", 201),
            ((200, list_body(self.name, ["192.0.2.99"])), "PATCH", 200),
            ((200, response), None, None),
        ):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as directory:
                exclusions = Path(directory) / "exclusions"
                exclusions.write_text("192.0.2.128/25\n2001:db8::2\n", encoding="utf-8")
                opener = feed_opener([
                    (200, feed("2001:0DB8::1", "192.0.2.1", "192.0.2.7", "2001:db8::1",
                               "192.0.2.175", "2001:db8::2")),
                    (200, list_body("rwp-ipsum", ["192.0.2.1"])),
                    (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
                    existing_drop(), prior,
                    *([(status, response)] if method else []),
                    *[(202, b"")] * 4,
                ])
                with self.assertLogs(sync.LOGGER, level="INFO") as logs:
                    code = sync.main(["--exclusions-file", str(exclusions)],
                                     environ=env(BLOCKLIST_DE_SSH="on", REMNAWAVE_CADDY_API_KEY="test-key"),
                                     opener=opener)
                self.assertEqual(code, 0)
                req = opener.requests[4]
                self.assertEqual(req.full_url, self.url)
                self.assertIsNone(req.get_header("Authorization"))
                self.assertIsNone(req.get_header("X-api-key"))
                self.assertEqual([r.get_method() for r in write_requests(opener)],
                                 [method] if method else [])
                if method:
                    self.assertEqual(request_json(write_requests(opener)[0]),
                                     {"name": self.name, "config": {"type": "ipList", "items": items}})
                self.assertEqual([request_json(r)["name"] for r in sync_requests(opener)],
                                 ["rwp-ipsum", "rwp-gist-blacklist", "rwp-spamhaus-drop", self.name])
                self.assertIn(f"RWP-CHANGES {self.name} ", "\n".join(logs.output))

    def test_level_change_moves_hosts_between_lists_in_both_directions(self):
        host = "192.0.2.7"
        common = ["192.0.2.128/25", "2001:db8::1"]
        for level, previous, desired in ((3, [host], []), (5, [], [host])):
            with self.subTest(level=level):
                old_ipsum = common + desired
                new_ipsum = common + previous
                opener = feed_opener([
                    (200, feed(host, "192.0.2.175", "2001:0DB8::1")),
                    (200, list_body("rwp-ipsum", old_ipsum)),
                    (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
                    existing_drop(), (200, list_body(self.name, previous)),
                    (200, list_body("rwp-ipsum", new_ipsum)),
                    (200, list_body(self.name, desired)),
                    *[(202, b"")] * 4,
                ], ipsum=new_ipsum)
                code = sync.main(["--ipsum-level", str(level)],
                                 environ=env(BLOCKLIST_DE_SSH="on"), opener=opener)
                self.assertEqual(code, 0)
                self.assertEqual(opener.requests[0].full_url, sync.IPSUM_URL_TEMPLATE.format(level=level))
                writes = [request_json(r) for r in write_requests(opener)]
                self.assertEqual([(w["name"], w["config"]["items"]) for w in writes],
                                 [("rwp-ipsum", sorted(new_ipsum)), (self.name, desired)])

    @patch.object(sync.time, "sleep")
    def test_invalid_or_incomplete_feed_never_reaches_panel(self, sleep):
        for reply in (
            TimeoutError(), (503, b"error"), (200, b""), (200, b" \n"),
            (200, b"\xff"), (200, b"<html>error</html>"),
            (200, feed("192.0.2.1", "invalid")), (200, feed("192.0.2.0/24")),
            (200, feed("192.0.2.1/32")), (200, feed("fe80::1%eth0")),
            ProgressResponse(b"192.0.2.1\n", length=100),
        ):
            with self.subTest(reply=reply):
                opener = feed_opener([reply] * 3)
                with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                    code = sync.main([], environ=env(BLOCKLIST_DE_SSH="on"), opener=opener)
                self.assertEqual(code, 1)
                self.assertIn("blocklist.de SSH", "\n".join(logs.output))
                self.assertEqual(opener.requests[-1].full_url, self.url)
                self.assertEqual(panel_requests(opener), [])

    def test_delete_uses_confirmed_scope_without_download(self):
        for state in ("off", "on"):
            with self.subTest(state=state):
                extra = [(200, list_body(self.name, [])), (204, b"")] if state == "on" else []
                opener = FakeOpener([missing_list(), missing_list(), missing_list(), *extra])
                code = sync.main(["--blocklist-de-ssh", state, "--delete-panel-lists"],
                                 environ=env(BLOCKLIST_DE_SSH="on"), opener=opener)
                self.assertEqual(code, 0)
                self.assertEqual(opener.requests, panel_requests(opener))
                self.assertEqual(len(opener.requests), 3 + len(extra))
                if extra:
                    self.assertEqual(opener.requests[-1].get_method(), "DELETE")
                    self.assertEqual(request_json(opener.requests[-1]), {"name": self.name})


class CreateFlowTests(unittest.TestCase):
    def test_create_all_lists_with_bearer_only_on_panel(self):
        opener = feed_opener(
            [
                missing_list(),
                missing_list(),
                missing_list(),
                (201, list_body("rwp-ipsum", ["192.0.2.1"])),
                (201, list_body(
                    "rwp-gist-blacklist", ["198.51.100.0/24", "2001:db8::/32"]
                )),
                (201, list_body("rwp-spamhaus-drop", DROP_ITEMS)),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            ipsum=("# comment", "192.0.2.1", "192.0.2.1/32"),
            gist=("198.51.100.0/24", "2001:0DB8::/32"),
        )

        with self.assertLogs(sync.LOGGER, level="INFO") as logs:
            code = sync.main(
                ["--ipsum-level", "5"],
                environ=env(IPSUM_LEVEL="3"),
                opener=opener,
            )

        self.assertEqual(code, 0)
        self.assertIn(
            "Запросы в очереди (HTTP 202)",
            "\n".join(logs.output),
        )
        endpoint = "https://panel.example.org/api/node-plugins/shared-lists"
        names = ["rwp-ipsum", "rwp-gist-blacklist", "rwp-spamhaus-drop"]
        self.assertEqual([row.getMessage() for row in logs.records if row.getMessage().startswith("RWP-QUEUED ")],
                         [f"RWP-QUEUED {name}" for name in names])
        self.assertEqual(opener.timeouts, [30] * 13)
        self.assertEqual(
            [(r.get_method(), r.full_url) for r in opener.requests],
            [
                ("GET", IPSUM_URL_5),
                ("GET", sync.GIST_URL),
                ("GET", "https://www.spamhaus.org/drop/drop_v4.json"),
                ("GET", "https://www.spamhaus.org/drop/drop_v6.json"),
                *(("GET", f"{endpoint}/by-name?name={name}") for name in names),
                *([("POST", endpoint)] * 3),
                *([("POST", f"{endpoint}/actions/sync")] * 3),
            ],
        )
        for request in opener.requests[:4]:
            self.assertIsNone(request.get_header("Authorization"))
        for request in opener.requests[4:]:
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")

        for request in write_requests(opener):
            self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(
            [request_json(r) for r in write_requests(opener)],
            [
                {"name": name, "config": {"type": "ipList", "items": items}}
                for name, items in zip(names, [
                    ["192.0.2.1"], ["198.51.100.0/24", "2001:db8::/32"], DROP_ITEMS,
                ], strict=True)
            ],
        )
        self.assertEqual([request_json(r)["name"] for r in sync_requests(opener)], names)


class ReconcileTests(unittest.TestCase):
    def test_stale_item_is_removed_and_reordered_list_is_unchanged(self):
        opener = feed_opener(
            [
                (200, list_body("rwp-ipsum", ["203.0.113.9", "192.0.2.1"])),
                (200, list_body(
                    "rwp-gist-blacklist", ["2001:0db8::/32", "198.51.100.0/24"]
                )),
                existing_drop(),
                (200, list_body("rwp-ipsum", ["192.0.2.1"])),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            gist=("198.51.100.0/24", "2001:0DB8::/32"),
        )

        code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        methods = [request.get_method() for request in panel_requests(opener)]
        self.assertEqual(methods, ["GET"] * 3 + ["PATCH"] + ["POST"] * 3)
        patch = write_requests(opener)[0]
        self.assertEqual(patch.get_method(), "PATCH")
        self.assertEqual(
            request_json(patch),
            {
                "name": "rwp-ipsum",
                "config": {"type": "ipList", "items": ["192.0.2.1"]},
            },
        )
        self.assertEqual(len(sync_requests(opener)), 3)

    def test_changelog_counts_distinct_added_and_removed_addresses_and_subnets(self):
        desired = ["192.0.2.1", "192.0.2.2", "2001:db8:1::/48"]
        opener = feed_opener(
            [
                (200, list_body(
                    "rwp-ipsum",
                    ["192.0.2.1", "192.0.2.1/32", "2001:db8::1", "203.0.113.0/24"],
                )),
                missing_list(),
                existing_drop(),
                (200, list_body("rwp-ipsum", desired)),
                (201, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            ipsum=(*desired, "192.0.2.2/32"),
        )

        with self.assertLogs(sync.LOGGER, level="INFO") as logs:
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual(
            [record.getMessage() for record in logs.records
             if record.getMessage().startswith("RWP-CHANGES ")],
            [
                "RWP-CHANGES rwp-ipsum 1 1 1 1",
                "RWP-CHANGES rwp-gist-blacklist 0 0 1 0",
                "RWP-CHANGES rwp-spamhaus-drop 0 0 0 0",
            ],
        )

    def test_duplicate_panel_items_force_a_patch(self):
        opener = feed_opener([
            (200, list_body("rwp-ipsum", ["192.0.2.1", "192.0.2.1"])),
            (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
            existing_drop(),
            (200, list_body("rwp-ipsum", ["192.0.2.1"])),
            (202, b""),
            (202, b""),
            (202, b""),
        ])

        code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual(len(write_requests(opener)), 1)
        self.assertEqual(write_requests(opener)[0].get_method(), "PATCH")

    def test_equivalent_panel_spellings_are_unchanged(self):
        opener = feed_opener(
            [
                (200, list_body("rwp-ipsum", ["192.0.2.1/32"])),
                (200, list_body("rwp-gist-blacklist", ["2001:db8::1"])),
                existing_drop(),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            gist=("2001:DB8::1/128",),
        )

        code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual(write_requests(opener), [])
        self.assertEqual(
            [request.get_method() for request in panel_requests(opener)],
            ["GET"] * 3 + ["POST"] * 3,
        )


class ExclusionTests(unittest.TestCase):
    def test_exclusions_remove_existing_ips_and_split_cidrs_in_all_lists(self):
        opener = feed_opener(
            [
                (200, list_body("rwp-ipsum", ["192.0.2.0/30", "198.51.100.9"])),
                missing_list(),
                missing_list(),
                (200, list_body("rwp-ipsum", ["192.0.2.0", "192.0.2.2/31"])),
                (201, list_body("rwp-gist-blacklist", ["2001:db8::/127"])),
                (201, list_body("rwp-spamhaus-drop", ["2001:db8:2::/48"])),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            ipsum=("192.0.2.1", "192.0.2.0/30", "198.51.100.9"),
            gist=("2001:db8::/126", "192.0.2.1", "203.0.113.0/24"),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "exclusions")
            path.write_text(
                "# Our panel and nodes\n192.0.2.1/32  # panel\n198.51.100.0/24\n"
                "2001:0DB8::2/127\n203.0.113.0/25\n203.0.113.128/25\n",
                encoding="utf-8",
            )
            code = sync.main(["--exclusions-file", str(path)], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual([r.get_method() for r in opener.requests],
                         ["GET"] * 7 + ["PATCH"] + ["POST"] * 5)
        self.assertEqual([request_json(r)["config"]["items"] for r in write_requests(opener)],
                         [["192.0.2.0", "192.0.2.2/31"], ["2001:db8::/127"], ["2001:db8:2::/48"]])

    def test_two_exclusions_in_one_subnet_preserve_the_last_address(self):
        expected = ["192.0.2.0", "192.0.2.2/31", "192.0.2.4/31", "192.0.2.7"]
        opener = feed_opener(
            [
                missing_list(),
                (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
                existing_drop(),
                (201, list_body("rwp-ipsum", expected)),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            ipsum=("192.0.2.0/29",),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "exclusions")
            path.write_text("192.0.2.1\n192.0.2.6\n", encoding="utf-8")
            code = sync.main(["--exclusions-file", str(path)], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual([request_json(r) for r in write_requests(opener)], [
            {"name": "rwp-ipsum", "config": {"type": "ipList", "items": expected}},
        ])

    def test_excluding_every_entry_clears_the_existing_list(self):
        opener = feed_opener(
            [
                (200, list_body("rwp-ipsum", ["192.0.2.1"])),
                (200, list_body("rwp-gist-blacklist", ["198.51.100.1"])),
                existing_drop(),
                (200, list_body("rwp-ipsum", [])),
                (202, b""),
                (202, b""),
                (202, b""),
            ],
            gist=("198.51.100.1",),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "exclusions")
            path.write_text("192.0.2.1\n", encoding="utf-8")
            code = sync.main(["--exclusions-file", str(path)], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual([request_json(r)["config"]["items"] for r in write_requests(opener)], [[]])
        self.assertEqual(len(sync_requests(opener)), 3)

    def test_missing_or_invalid_exclusions_fail_before_any_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "exclusions")
            for content in (None, b"192.0.2.1\npanel.example.org\n", b"\xff"):
                with self.subTest(content=content):
                    if content is not None:
                        path.write_bytes(content)
                    opener = FakeOpener([])
                    with self.assertLogs("remnawave-ip-sync", level="ERROR") as logs:
                        code = sync.main(["--exclusions-file", str(path)], environ=env(), opener=opener)
                    self.assertEqual(code, 2)
                    self.assertEqual(opener.requests, [])
                    self.assertIn("файл исключений", logs.output[0])


class DryRunTests(unittest.TestCase):
    def test_dry_run_reads_only_and_prints_plan(self):
        opener = feed_opener(
            [
                missing_list(),
                (200, list_body(
                    "rwp-gist-blacklist", ["198.51.100.0/24", "2001:db8::/32"]
                )),
                existing_drop(),
            ],
            gist=("198.51.100.0/24", "2001:0DB8::/32"),
        )

        output = io.StringIO()
        with redirect_stdout(output), self.assertLogs(sync.LOGGER, level="INFO") as logs:
            code = sync.main(["--dry-run"], environ=env(), opener=opener)
        self.assertNotIn("RWP-CHANGES", "\n".join(logs.output))
        self.assertNotIn("Запросы в очереди", "\n".join(logs.output))

        self.assertEqual(code, 0)
        self.assertEqual(
            [request.get_method() for request in opener.requests], ["GET"] * 7
        )
        self.assertEqual(opener.requests[0].full_url, IPSUM_URL_3)
        self.assertEqual(
            output.getvalue().splitlines(),
            [
                "rwp-ipsum: записей — 1; действие — создание",
                "rwp-gist-blacklist: записей — 2; действие — без изменений",
                "rwp-spamhaus-drop: записей — 2; действие — без изменений",
            ],
        )

    def test_url_path_prefix_and_trailing_slash_are_normalized(self):
        opener = feed_opener([missing_list(), missing_list(), missing_list()])
        output = io.StringIO()
        with redirect_stdout(output):
            code = sync.main(
                ["--dry-run"],
                environ=env(REMNAWAVE_URL="https://panel.example.org/panel/"),
                opener=opener,
            )

        self.assertEqual(code, 0)
        self.assertEqual(
            opener.requests[4].full_url,
            "https://panel.example.org/panel/api/node-plugins/shared-lists/"
            "by-name?name=rwp-ipsum",
        )
        self.assertEqual(
            opener.requests[5].full_url,
            "https://panel.example.org/panel/api/node-plugins/shared-lists/"
            "by-name?name=rwp-gist-blacklist",
        )


class FeedRefusalTests(unittest.TestCase):
    @patch.object(sync.time, "sleep")
    def test_invalid_empty_or_unreachable_gist_makes_no_panel_requests(self, sleep):
        cases = {
            "empty": (200, b""),
            "comments-only": (200, b"# nothing here\n"),
            "invalid": (200, b"not-an-ip\n"),
            "zero-prefix": (200, b"0.0.0.0/0\n"),
            "zone-id": (200, b"fe80::1%eth0\n"),
            "unreachable": urllib.error.URLError("unreachable"),
        }
        for label, reply in cases.items():
            with self.subTest(label=label):
                attempts = 3 if label == "unreachable" else 1
                opener = FakeOpener([(200, feed("192.0.2.1"))] + [reply] * attempts)
                with self.assertLogs("remnawave-ip-sync", level="ERROR"):
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual([r.full_url for r in opener.requests], [IPSUM_URL_3] + [sync.GIST_URL] * attempts)

    def test_oversized_feed_without_content_length_stops_before_eof(self):
        response = ProgressResponse(b"192.0.2.1\n" * 60)
        opener = FakeOpener([response])
        with patch.object(sync, "MAX_BODY_BYTES", 512), self.assertLogs(sync.LOGGER, level="ERROR") as logs:
            code = sync.main([], environ=env(), opener=opener)
        self.assertEqual(code, 1)
        self.assertEqual(len(opener.requests), 1)
        self.assertTrue(response.closed)
        self.assertGreater(response.remaining, 0)
        self.assertIn("превышает предел", "\n".join(logs.output))


class SpamhausTests(unittest.TestCase):
    @patch.object(sync.time, "sleep")
    def test_invalid_or_unreachable_ipv6_drop_stops_before_panel_requests(self, sleep):
        for reply in (
            (503, b""),
            (200, b"<html>not a feed</html>"),
            (200, b'{"cidr":"2001:db8::/32"}'),
            (200, DROP_V6[1].replace(b'"records": 1', b'"records": 2')),
            (200, DROP_V6[1].replace(b'"records": 1', b'"records": true')),
            (200, DROP_V6[1].replace(b'"records": 1', b'"records": 1.0')),
            (200, DROP_V6[1] + b'{"cidr":"2001:db8:3::/48"}\n'),
            (200, b'[]\n' + DROP_V6[1]),
            (200, DROP_V6[1].replace(b"2001:db8:2::/48", b"2001:db8:2::")),
            drop_feed(),
            drop_feed("2000::/8"),
            DROP_V4,
        ):
            with self.subTest(reply=reply):
                opener = FakeOpener([
                    (200, feed("192.0.2.1")), (200, feed("198.51.100.0/24")),
                    DROP_V4, reply, reply, reply,
                ])
                with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual(len(opener.requests), 6 if reply == (503, b"") else 4)
                self.assertEqual(panel_requests(opener), [])
                self.assertIn("Spamhaus DROP IPv6", logs.output[-1])

    def test_drop_canonicalizes_and_deduplicates_before_reconciliation(self):
        _, body = drop_feed("2001:0DB8::/32", "2001:db8::/32", "2001:db8::1/128")
        self.assertEqual(
            sync._parse_spamhaus_feed(body, 6, "Spamhaus DROP IPv6"),
            ("2001:db8::/32", "2001:db8::1"),
        )

    def test_drop_accepts_minimum_prefixes_and_blank_lines(self):
        opener = FakeOpener([
            (200, feed("192.0.2.1")), (200, feed("192.0.2.2")),
            drop_feed("10.0.0.0/8"), (200, b"\r\n" + drop_feed("2001::/16")[1]),
            missing_list(), missing_list(), missing_list(),
        ])
        with redirect_stdout(io.StringIO()):
            code = sync.main(["--dry-run"], environ=env(), opener=opener)
        self.assertEqual(code, 0)
        self.assertEqual([r.get_method() for r in opener.requests], ["GET"] * 7)

    def test_cache_expires_at_exactly_24_hours(self):
        with tempfile.TemporaryDirectory() as directory:
            for version, reply in ((4, DROP_V4), (6, DROP_V6)):
                path = Path(directory, f"drop_v{version}.json")
                sync._write_cached_blob(path, reply[1])
                os.utime(path, (1000, 1000))
            for age in (0, 86399, 86400):
                with self.subTest(age=age), patch.object(sync.time, "time", return_value=1000 + age):
                    opener = FakeOpener([
                        (200, feed("192.0.2.1")), (200, feed("192.0.2.2")),
                        *([DROP_V4, DROP_V6] if age == 86400 else []),
                        missing_list(), missing_list(), missing_list(),
                    ])
                    with redirect_stdout(io.StringIO()):
                        code = sync.main(["--dry-run"], environ=env(CACHE_DIRECTORY=directory),
                                         opener=opener)
                    self.assertEqual(code, 0)
                    self.assertEqual(len(opener.requests), 7 if age == 86400 else 5)

    def test_drop_cache_reuses_cached_feeds_and_rejects_an_invalid_refresh(self):
        lock = Mock()
        mutex = SimpleNamespace(flock=lock, LOCK_EX=2)
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, fcntl=mutex):
            opener = FakeOpener([DROP_V4, DROP_V6])
            self.assertEqual(sync._fetch_spamhaus(opener, directory), tuple(DROP_ITEMS))
            self.assertEqual(len(opener.requests), 2)
            v4_path = Path(directory, "drop_v4.json")
            v6_path = Path(directory, "drop_v6.json")
            initial_v4 = v4_path.read_bytes()
            self.assertEqual(sync._read_cached_blob(v4_path), (b"\n", DROP_V4[1]))
            self.assertEqual(sync._read_cached_blob(v6_path), (b"\n", DROP_V6[1]))

            cached = FakeOpener([])
            self.assertEqual(sync._fetch_spamhaus(cached, directory), tuple(DROP_ITEMS))
            self.assertEqual(cached.requests, [])

            os.utime(v4_path, (0, 0))
            refresh = FakeOpener([drop_feed()])
            with self.assertRaises(sync.SyncError):
                sync._fetch_spamhaus(refresh, directory)
            self.assertEqual(len(refresh.requests), 1)
            self.assertEqual(v4_path.read_bytes(), initial_v4)

            refreshed = FakeOpener([drop_feed("203.0.113.128/25")])
            self.assertEqual(
                sync._fetch_spamhaus(refreshed, directory),
                ("2001:db8:2::/48", "203.0.113.128/25"),
            )
            self.assertEqual(len(refreshed.requests), 1)
            self.assertEqual(lock.call_count, 7)

    def test_corrupted_fresh_drop_cache_refreshes_once_and_replaces_cache(self):
        v4_url = sync.SPAMHAUS_URL_TEMPLATE.format(version=4)
        for label in ("truncated", "bitflip", "invalid-payload", "oversized"):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                v4_path = Path(directory, "drop_v4.json")
                v6_path = Path(directory, "drop_v6.json")
                sync._write_cached_blob(v6_path, DROP_V6[1])
                if label == "truncated":
                    v4_path.write_bytes(b"truncated")
                elif label == "bitflip":
                    sync._write_cached_blob(v4_path, DROP_V4[1])
                    raw = bytearray(v4_path.read_bytes())
                    raw[-1] ^= 0x01
                    v4_path.write_bytes(bytes(raw))
                elif label == "invalid-payload":
                    sync._write_cached_blob(v4_path, b'{"cidr":"not-a-cidr"}\n')
                elif label == "oversized":
                    v4_path.write_bytes(b"x" * 600)

                limit = 512 if label == "oversized" else sync.MAX_BODY_BYTES
                opener = FakeOpener([
                    (200, feed("192.0.2.1")), (200, feed("192.0.2.2")),
                    DROP_V4,
                    missing_list(), missing_list(), missing_list(),
                ])
                with patch.object(sync, "MAX_BODY_BYTES", limit), redirect_stdout(io.StringIO()):
                    code = sync.main(["--dry-run"], environ=env(CACHE_DIRECTORY=directory),
                                     opener=opener)
                self.assertEqual(code, 0)
                self.assertEqual(
                    [r.full_url for r in opener.requests[:3]],
                    [IPSUM_URL_3, sync.GIST_URL, v4_url],
                )
                self.assertEqual(len(panel_requests(opener)), 3)

                follow_up = FakeOpener([
                    (200, feed("192.0.2.1")), (200, feed("192.0.2.2")),
                    missing_list(), missing_list(), missing_list(),
                ])
                with patch.object(sync, "MAX_BODY_BYTES", limit), redirect_stdout(io.StringIO()):
                    code = sync.main(["--dry-run"], environ=env(CACHE_DIRECTORY=directory),
                                     opener=follow_up)
                self.assertEqual(code, 0)
                self.assertEqual(
                    [r.full_url for r in follow_up.requests[:2]],
                    [IPSUM_URL_3, sync.GIST_URL],
                )
                self.assertEqual(len(follow_up.requests), 5)

    @patch.object(sync.time, "sleep")
    def test_corrupted_fresh_drop_cache_failed_refresh_exits_1_without_overwriting(self, sleep):
        v4_url = sync.SPAMHAUS_URL_TEMPLATE.format(version=4)
        for label, replies in (
            ("http-503", [(503, b"")] * 3),
            ("invalid-feed", [drop_feed()]),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                v4_path = Path(directory, "drop_v4.json")
                corrupt = b"corrupt-cache-bytes"
                v4_path.write_bytes(corrupt)
                opener = FakeOpener([
                    (200, feed("192.0.2.1")), (200, feed("192.0.2.2")),
                    *replies,
                ])
                with self.assertLogs(sync.LOGGER, level="ERROR"):
                    code = sync.main([], environ=env(CACHE_DIRECTORY=directory), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual(
                    [r.full_url for r in opener.requests],
                    [IPSUM_URL_3, sync.GIST_URL] + [v4_url] * len(replies),
                )
                self.assertEqual(panel_requests(opener), [])
                self.assertEqual(v4_path.read_bytes(), corrupt)


class StreamingProgressTests(unittest.TestCase):
    def test_response_at_size_limit_is_accepted_for_feeds_and_panel(self):
        limit = 512
        opener = FakeOpener([
            ProgressResponse(b"192.0.2.1\n".ljust(limit), length=limit),
            (200, feed("192.0.2.2")), (200, DROP_V4[1].ljust(limit)), DROP_V6,
            (404, missing_list()[1].ljust(limit)),
            (200, list_body("rwp-gist-blacklist", []).ljust(limit)), existing_drop(),
        ])
        with patch.object(sync, "MAX_BODY_BYTES", limit), redirect_stdout(io.StringIO()):
            code = sync.main(["--dry-run"], environ=env(), opener=opener)
        self.assertEqual(code, 0)
        self.assertEqual([r.get_method() for r in opener.requests], ["GET"] * 7)

    def test_both_sources_report_progress_before_the_download_finishes(self):
        ipsum = ProgressResponse(b"192.0.2.1\n", length=10)
        # Chunked responses can carry an irrelevant Content-Length.
        gist = ProgressResponse(b"198.51.100.0/24\n", length=1, chunked=True)
        opener = FakeOpener([ipsum, gist, DROP_V4, DROP_V6, missing_list(), missing_list(), missing_list()])
        ipsum_log, gist_log = RecordingHandler(ipsum), RecordingHandler(gist)

        with self.assertLogs(sync.LOGGER, level="INFO") as logs, redirect_stdout(io.StringIO()):
            sync.LOGGER.addHandler(ipsum_log)
            sync.LOGGER.addHandler(gist_log)
            code = sync.main(["--dry-run"], environ=env(), opener=opener)

        self.assertEqual(code, 0)
        self.assertEqual([request.get_method() for request in opener.requests], ["GET"] * 7)
        self.assertEqual([request.full_url for request in opener.requests[:2]], [IPSUM_URL_3, sync.GIST_URL])
        self.assertIn(("IPsum, уровень 3: скачано 5 из 10 байт (50%)", 5), ipsum_log.entries)
        self.assertIn(("чёрный список Gist: скачано 5 байт", 11), gist_log.entries)
        output = "\n".join(logs.output)
        self.assertIn("IPsum, уровень 3: загрузка завершена, 10 байт (100%, HTTP 200)", output)
        self.assertIn("чёрный список Gist: загрузка завершена, 16 байт (HTTP 200)", output)
        self.assertNotIn("\r", output)

    def test_only_ascii_decimal_lengths_are_trusted(self):
        for value in ("", " ", "+1", "-1", "1.0", "1_0", "１２"):
            with self.subTest(value=value):
                response = SimpleNamespace(headers={"Content-Length": value})
                self.assertIsNone(sync._content_length(response))
        response = SimpleNamespace(headers={"Content-Length": " 10 "}, chunked=True)
        self.assertIsNone(sync._content_length(response))
        response.chunked = False
        self.assertEqual(sync._content_length(response), 10)

    def test_body_longer_than_declared_is_not_accepted(self):
        for length in (0, 5):
            with self.subTest(length=length):
                response = ProgressResponse(b"192.0.2.1\n", length=length)
                opener = FakeOpener([response])
                with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual([r.full_url for r in opener.requests], [IPSUM_URL_3])
                self.assertIn("Content-Length", logs.output[0])
                self.assertTrue(response.closed)

    def test_truncated_download_reports_the_cause_and_does_not_contact_the_panel(self):
        gist = ProgressResponse(b"198.51.100.0/24\n", length=32)
        opener = FakeOpener([(200, feed("192.0.2.1")), gist])

        with self.assertLogs(sync.LOGGER, level="INFO") as logs:
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 1)
        self.assertEqual([request.full_url for request in opener.requests], [IPSUM_URL_3, sync.GIST_URL])
        output = "\n".join(logs.output)
        self.assertIn("чёрный список Gist: загрузка оборвана: получено 16 из 32 байт", output)
        self.assertNotIn("чёрный список Gist: загрузка завершена", output)
        self.assertTrue(gist.closed)

    def test_declared_size_above_the_limit_fails_before_reading(self):
        ipsum = ProgressResponse(b"192.0.2.1\n", length=17_000_000)
        opener = FakeOpener([ipsum])

        with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 1)
        self.assertEqual([request.full_url for request in opener.requests], [IPSUM_URL_3])
        self.assertIn("превышает предел 16 МиБ", "\n".join(logs.output))
        self.assertEqual(ipsum.read_calls, 0)
        self.assertTrue(ipsum.closed)

    @patch.object(sync.time, "sleep")
    def test_network_error_does_not_print_raw_exception_text(self, sleep):
        opener = FakeOpener([urllib.error.URLError("untrusted exception text")] * 3)

        with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 1)
        self.assertEqual([request.full_url for request in opener.requests], [IPSUM_URL_3] * 3)
        self.assertIn("ошибка сети", "\n".join(logs.output))
        self.assertNotIn("untrusted exception text", "\n".join(logs.output))


class PanelReadRefusalTests(unittest.TestCase):
    def test_short_panel_reply_is_not_trusted_even_if_json_is_complete(self):
        body = list_body("rwp-ipsum", ["192.0.2.1"])
        headers = email.message.Message()
        headers["Content-Length"] = str(len(missing_list()[1]) + 100)
        missing = urllib.error.HTTPError(
            "https://panel.example.org", 404, "missing", headers, io.BytesIO(missing_list()[1])
        )
        for reply in (missing, ProgressResponse(body, length=len(body) + 1)):
            with self.subTest(reply=reply):
                opener = feed_opener([reply, missing_list(), existing_drop()])
                with self.assertLogs(sync.LOGGER):
                    code = sync.main(["--dry-run"], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual([r.get_method() for r in panel_requests(opener)], ["GET"])

    def test_wrong_name_in_the_last_read_reply_fails_before_mutations(self):
        opener = feed_opener([
            missing_list(),
            missing_list(),
            (200, list_body("rwp-other", DROP_ITEMS)),
        ])
        with self.assertLogs(sync.LOGGER, level="ERROR"):
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 1)
        self.assertEqual([r.get_method() for r in opener.requests], ["GET"] * 7)

    def test_only_a_404_a245_reply_means_the_list_is_missing(self):
        for status, body in (
            (403, json_body({"errorCode": "A245"})),
            (404, json_body({"errorCode": "A999", "message": "route not found"})),
        ):
            with self.subTest(status=status):
                opener = feed_opener([(status, body)])
                with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual([r.get_method() for r in panel_requests(opener)], ["GET"])
                self.assertIn(f"HTTP {status}", "\n".join(logs.output))

    def test_truncated_error_body_cannot_authorize_creation(self):
        body = json_body({"errorCode": "A245"}).ljust(1025)
        # The bounded read ends at a valid JSON prefix, not at the end of the body.
        with patch.object(sync, "MAX_BODY_BYTES", len(body) - 1):
            opener = feed_opener([(404, body + b"trailing data")])
            with self.assertLogs(sync.LOGGER, level="ERROR"):
                code = sync.main([], environ=env(), opener=opener)
        self.assertEqual(code, 1)
        self.assertEqual([r.get_method() for r in panel_requests(opener)], ["GET"])

    def test_malformed_json_in_read_replies_fails_without_leaking_or_mutation(self):
        for label, body in malformed_panel_bodies().items():
            for status in (200, 404):
                with self.subTest(payload=label, status=status):
                    opener = feed_opener([(status, body)])
                    with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                        code = sync.main([], environ=env(), opener=opener)
                    self.assertEqual(code, 1)
                    self.assertEqual(write_requests(opener), [])
                    self.assertEqual(sync_requests(opener), [])
                    self.assertNotIn(PANEL_BODY_SENTINEL, "\n".join(logs.output))

    def test_nested_a245_in_a_404_still_means_the_list_is_missing(self):
        opener = feed_opener([
            (404, json_body({"response": {"errorCode": "A245"}})),
            (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
            existing_drop(),
            (201, list_body("rwp-ipsum", ["192.0.2.1"])),
            (202, b""),
            (202, b""),
            (202, b""),
        ])
        self.assertEqual(sync.main([], environ=env(), opener=opener), 0)
        self.assertEqual(
            [request_json(r)["name"] for r in write_requests(opener)],
            ["rwp-ipsum"],
        )
        self.assertEqual(len(sync_requests(opener)), 3)

    def test_wrong_existing_list_type_makes_no_writes(self):
        opener = feed_opener([
            (200, json_body({
                "response": {
                    "name": "rwp-ipsum",
                    "config": {"type": "stringList", "items": []},
                }
            })),
        ])
        with self.assertLogs("remnawave-ip-sync", level="ERROR"):
            code = sync.main([], environ=env(), opener=opener)
        self.assertEqual(code, 1)
        self.assertEqual(write_requests(opener), [])


class WriteFailureTests(unittest.TestCase):
    def test_lost_write_reply_does_not_claim_the_panel_rejected_the_change(self):
        opener = feed_opener([missing_list(), missing_list(), existing_drop(), ConnectionResetError()])
        with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
            code = sync.main([], environ=env(), opener=opener)
        self.assertEqual(code, 1)
        self.assertEqual(len(write_requests(opener)), 1)
        self.assertEqual(sync_requests(opener), [])
        self.assertNotIn("панель не приняла", "\n".join(logs.output))

    def test_413_stops_before_sync_and_mentions_the_limit(self):
        opener = feed_opener([
            missing_list(),
            missing_list(),
            existing_drop(),
            (413, json_body({"message": "Payload Too Large"})),
        ])
        with self.assertLogs("remnawave-ip-sync", level="ERROR") as captured:
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 1)
        self.assertEqual(len(write_requests(opener)), 1)
        self.assertEqual(sync_requests(opener), [])
        output = "\n".join(captured.output)
        self.assertIn("HTTP 413", output)
        self.assertIn("обратном прокси", output)
        self.assertIn("IPsum", output)

    def test_malformed_write_reply_fails_before_sync_or_another_write(self):
        for label, body in malformed_panel_bodies().items():
            with self.subTest(payload=label):
                opener = feed_opener([
                    missing_list(),
                    missing_list(),
                    existing_drop(),
                    (201, body),
                ])
                with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual(len(write_requests(opener)), 1)
                self.assertEqual(sync_requests(opener), [])
                self.assertNotIn(PANEL_BODY_SENTINEL, "\n".join(logs.output))

    def test_create_collision_a246_is_not_overwritten(self):
        collision = {"errorCode": "A246"}
        valid_list = json.loads(list_body("rwp-ipsum", ["192.0.2.1"]))
        for status, reply in (
            (409, collision),
            (409, {"response": collision}),
            (201, {**valid_list, **collision}),
        ):
            with self.subTest(status=status, reply=reply):
                opener = feed_opener([
                    missing_list(), missing_list(), existing_drop(), (status, json_body(reply)),
                ])
                with self.assertLogs(sync.LOGGER, level="INFO") as logs:
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, 1)
                self.assertEqual(len(write_requests(opener)), 1)
                self.assertEqual(sync_requests(opener), [])
                output = "\n".join(logs.output)
                self.assertIn("A246", output)
                self.assertIn("следующий запуск", output)
                self.assertNotIn("принято", output)
                self.assertNotIn("RWP-CHANGES", output)

    def test_write_reply_normalization_accepts_reordering_and_rejects_mismatches(self):
        cases = {
            "reordered-prefixes": (["2001:db8::1/128", "192.0.2.1/32"], 0),
            "duplicate": (["192.0.2.1", "2001:db8::1", "192.0.2.1/32"], 1),
            "wrong-value": (["203.0.113.9", "2001:db8::1"], 1),
        }
        for label, (items, expected) in cases.items():
            with self.subTest(reply=label):
                opener = feed_opener([
                    missing_list(),
                    missing_list(),
                    existing_drop(),
                    (201, list_body("rwp-ipsum", items)),
                    (201, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
                    (202, b""),
                    (202, b""),
                    (202, b""),
                ], ipsum=("192.0.2.1", "2001:DB8::1"))
                with self.assertLogs(sync.LOGGER, level="INFO") as logs:
                    code = sync.main([], environ=env(), opener=opener)
                self.assertEqual(code, expected)
                self.assertEqual(len(write_requests(opener)), 2 if expected == 0 else 1)
                self.assertEqual(len(sync_requests(opener)), 3 if expected == 0 else 0)
                self.assertEqual("не совпадает" in "\n".join(logs.output), expected == 1)

    def test_changelog_does_not_credit_a_failed_write_or_hide_an_accepted_one(self):
        opener = feed_opener([
            missing_list(),
            missing_list(),
            existing_drop(),
            (201, list_body("rwp-ipsum", ["192.0.2.1"])),
            (500, b""),
        ])

        with self.assertLogs(sync.LOGGER, level="INFO") as logs:
            code = sync.main([], environ=env(), opener=opener)

        self.assertEqual(code, 1)
        self.assertEqual(len(write_requests(opener)), 2)
        self.assertEqual(sync_requests(opener), [])
        output = "\n".join(logs.output)
        self.assertIn("RWP-CHANGES rwp-ipsum 1 0 0 0", output)
        self.assertNotIn("RWP-CHANGES rwp-gist-blacklist", output)
        self.assertIn("RWP-RESULT rwp-ipsum create 0 1 0", output)
        self.assertNotIn("RWP-RESULT rwp-gist-blacklist", output)
        self.assertNotIn("RWP-QUEUED", output)


class SyncFailureTests(unittest.TestCase):
    def test_failed_sync_then_next_run_retries_without_writes(self):
        for status in (500, 200):
            with self.subTest(status=status):
                first = feed_opener([
                    missing_list(),
                    missing_list(),
                    existing_drop(),
                    (201, list_body("rwp-ipsum", ["192.0.2.1"])),
                    (201, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
                    (status, b""),
                    (202, b""),
                    (202, b""),
                ])
                with self.assertLogs(sync.LOGGER, level="ERROR") as logs:
                    code = sync.main([], environ=env(), opener=first)
                self.assertEqual(code, 1)
                self.assertIn(f"HTTP {status}", "\n".join(logs.output))
                self.assertEqual(
                    [request_json(r)["name"] for r in sync_requests(first)],
                    ["rwp-ipsum", "rwp-gist-blacklist", "rwp-spamhaus-drop"],
                )

        second = feed_opener([
            (200, list_body("rwp-ipsum", ["192.0.2.1"])),
            (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
            existing_drop(),
            (202, b""),
            (202, b""),
            (202, b""),
        ])
        code = sync.main([], environ=env(), opener=second)
        self.assertEqual(code, 0)
        self.assertEqual(
            [request.get_method() for request in panel_requests(second)],
            ["GET"] * 3 + ["POST"] * 3,
        )
        self.assertEqual(write_requests(second), [])
        self.assertEqual(len(sync_requests(second)), 3)


class SettingsTests(unittest.TestCase):
    def assert_config_error(self, argv=None, environment=None):
        opener = FakeOpener([])
        with self.assertLogs("remnawave-ip-sync", level="ERROR"):
            code = sync.main(
                argv or [],
                environ=BASE_ENV if environment is None else environment,
                opener=opener,
            )
        self.assertEqual(code, 2)
        self.assertEqual(opener.requests, [])

    def test_delete_rejects_each_sync_option_before_contacting_the_panel(self):
        self.assert_config_error(["--delete-panel-lists", "--dry-run"])
        self.assert_config_error(["--delete-panel-lists", "--ipsum-level", "3"])
        self.assert_config_error(["--delete-panel-lists", "--exclusions-file", "/dev/null"])

    def test_invalid_urls_are_rejected(self):
        for url in (
            "",
            "http://panel.example.org",
            "https://user:pass@panel.example.org",
            "https://user@panel.example.org",
            "https://panel.example.org:65536",
            "https://panel.example.org:bad",
            "https:///panel",
            "https://panel.example.org/a b",
            "https://panel.example.org/путь",
            "https://panel.example.org/\x01",
            "https://panel.example.org/api",
            "https://panel.example.org/api/",
            "https://panel.example.org/?x=1",
            "https://panel.example.org/#frag",
            "/relative",
        ):
            with self.subTest(url=url):
                self.assert_config_error(environment=env(REMNAWAVE_URL=url))

    def test_invalid_tokens_are_rejected(self):
        self.assert_config_error(environment=env(REMNAWAVE_TOKEN=""))
        self.assert_config_error(environment=env(REMNAWAVE_TOKEN="bad token"))
        self.assert_config_error(environment=env(REMNAWAVE_TOKEN="bad\x7f"))
        self.assert_config_error(environment=env(REMNAWAVE_TOKEN=None))

    def test_invalid_levels_are_rejected(self):
        for level in ("0", "9", "x", ""):
            with self.subTest(level=level):
                self.assert_config_error(environment=env(IPSUM_LEVEL=level))
        self.assert_config_error(["--ipsum-level", "9"])
        self.assert_config_error(["--ipsum-level", "nope"])

    def test_token_is_read_from_credentials_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "remnawave-token").write_text(
                "  file-token\n", encoding="utf-8"
            )
            opener = feed_opener([missing_list(), missing_list(), missing_list()])
            output = io.StringIO()
            with redirect_stdout(output):
                code = sync.main(
                    ["--dry-run"],
                    environ=env(
                        REMNAWAVE_TOKEN=None, CREDENTIALS_DIRECTORY=directory
                    ),
                    opener=opener,
                )
        self.assertEqual(code, 0)
        self.assertIsNone(opener.requests[0].headers.get("Authorization"))
        self.assertEqual(
            opener.requests[4].headers.get("Authorization"), "Bearer file-token"
        )

    def test_invalid_token_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "remnawave-token").write_text(
                "bad token\n", encoding="utf-8"
            )
            self.assert_config_error(
                environment=env(
                    REMNAWAVE_TOKEN=None, CREDENTIALS_DIRECTORY=directory
                )
            )

    def test_invalid_environment_credentials_do_not_fall_back_to_files(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, filename in (
                ("REMNAWAVE_TOKEN", "remnawave-token"),
                ("REMNAWAVE_CADDY_API_KEY", "remnawave-caddy-api-key"),
            ):
                Path(directory, filename).write_text("file-value\n", encoding="utf-8")
                for value in ("", "bad secret"):
                    with self.subTest(name=name, value=value):
                        self.assert_config_error(
                            environment=env(CREDENTIALS_DIRECTORY=directory, **{name: value})
                        )


class CaddyAuthTests(unittest.TestCase):
    def test_credentials_are_sent_together_only_to_panel(self):
        opener = feed_opener([
            missing_list(),
            (200, list_body("rwp-gist-blacklist", [])),
            existing_drop(),
            (201, list_body("rwp-ipsum", ["192.0.2.1"])),
            (200, list_body("rwp-gist-blacklist", ["198.51.100.0/24"])),
            (202, b""),
            (202, b""),
            (202, b""),
        ])
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "remnawave-caddy-api-key").write_text(" gateway-key\n")
            code = sync.main([], environ=env(CREDENTIALS_DIRECTORY=directory), opener=opener)
        self.assertEqual(code, 0)
        for request in opener.requests[:4]:
            self.assertIsNone(request.get_header("Authorization"))
            self.assertIsNone(request.get_header("X-api-key"))
        for request in panel_requests(opener):
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
            self.assertEqual(request.get_header("X-api-key"), "gateway-key")

    def test_key_env_overrides_file_and_plain_mode_omits_header(self):
        for override, expected in ((" env-key ", "env-key"), (None, None)):
            with self.subTest(override=override), tempfile.TemporaryDirectory() as directory:
                if override is not None:
                    Path(directory, "remnawave-caddy-api-key").write_text("file-key")
                opener = feed_opener([
                    missing_list(), missing_list(), missing_list(),
                ])
                with redirect_stdout(io.StringIO()):
                    code = sync.main(
                        ["--dry-run"],
                        environ=env(CREDENTIALS_DIRECTORY=directory, REMNAWAVE_CADDY_API_KEY=override),
                        opener=opener,
                    )
                self.assertEqual(code, 0)
                self.assertEqual(opener.requests[4].get_header("X-api-key"), expected)

    def test_invalid_key_fails_before_fetch_without_echoing_secret(self):
        for key in ("", "bad secret", "bad\x00secret", "секрет"):
            with self.subTest(key=key), self.assertLogs("remnawave-ip-sync") as logs:
                opener = FakeOpener([])
                self.assertEqual(sync.main(
                    [], environ=env(REMNAWAVE_CADDY_API_KEY=key), opener=opener,
                ), 2)
                self.assertEqual(opener.requests, [])
                self.assertNotIn("secret", " ".join(logs.output))


class RedirectTests(unittest.TestCase):
    def test_redirect_handler_refuses_to_build_a_follow_up_request(self):
        handler: urllib.request.HTTPRedirectHandler = sync._NoRedirectHandler()
        request = urllib.request.Request(
            "https://panel.example.org/api/node-plugins/shared-lists"
        )
        self.assertIsNone(
            handler.redirect_request(
                request,
                io.BytesIO(b""),
                302,
                "Found",
                http.client.HTTPMessage(),
                "https://attacker.example/",
            )
        )
        headers = http.client.HTTPMessage()
        headers["location"] = "https://attacker.example/"
        self.assertIsNone(
            handler.http_error_302(
                request,
                io.BytesIO(b""),
                302,
                "Found",
                headers,
            )
        )

    def test_built_opener_contains_the_no_redirect_handler(self):
        opener = sync._build_opener()
        self.assertTrue(
            any(isinstance(handler, sync._NoRedirectHandler) for handler in vars(opener)["handlers"])
        )


if __name__ == "__main__":
    unittest.main()
