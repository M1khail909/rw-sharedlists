from __future__ import annotations

import email.message
import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import lib.sync_feeds as sync_feeds
import sync_shared_lists as sync
from tests.sync_fixtures import (
    DROP_ITEMS,
    DROP_V6,
    PANEL_BODY_SENTINEL,
    FakeOpener,
    ProgressResponse,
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
        with patch.object(sync_feeds, "MAX_BODY_BYTES", len(body) - 1):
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


if __name__ == "__main__":
    unittest.main()
