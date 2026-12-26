"""Exercise the optional MCP session contract and the prepared search source through the shipped client."""
from __future__ import annotations

import copy
import email.message
import http.client
import io
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
import urllib.response

from skills.keenable import keenable_client as client
from skills.keenable import plugin


ROOT = Path(__file__).resolve().parents[1]
# Actual 2026-10-04 keyless InitializeResult, without request/network identifiers.
INITIALIZE = json.loads((ROOT / "tests/fixtures/keenable/initialize-sessionless.json")
                        .read_text(encoding="utf-8"))
# Real 2026-12-26 replies in output_format json, cut short, with invented session, call and request ids.
REPLIES = json.loads((ROOT / "tests/fixtures/keenable/replies-20261226.json").read_text(encoding="utf-8"))


def found(*rows, **fields):
    """The JSON text of a search reply with these rows."""
    return json.dumps({"session_id": "ks_synthetic", "id": "srh_synthetic", **fields, "results": rows},
                      ensure_ascii=False)


class MCPTransport:
    """In-process MCP peer; tool text is synthetic, never copied from a website."""

    def __init__(self, session_id=None):
        self.session_id = session_id
        self.initialize_body = copy.deepcopy(INITIALIZE)
        self.initialize_status = 200
        self.notify_response = (202, {}, "")
        self.tool_responses = []
        self.calls = []

    @property
    def methods(self):
        return [call["payload"]["method"] for call in self.calls]

    def __call__(self, url, body, headers, timeout):
        payload = json.loads(body.decode("utf-8"))
        self.calls.append({"url": url, "payload": payload, "headers": dict(headers), "timeout": timeout})
        method = payload["method"]
        if method == "initialize":
            # Mixed case covers the same normalization as the urllib transport.
            reply_headers = {"Mcp-Session-Id": self.session_id} if self.session_id else {}
            text = self.initialize_body
            if not isinstance(text, str):
                text = json.dumps(text)
            return self.initialize_status, reply_headers, text
        if method == "notifications/initialized":
            return self.notify_response
        if self.tool_responses:
            response = self.tool_responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        source = {"title": "Test source", "url": "https://example.org/"}
        if payload["params"]["name"] == "search_web_pages":
            text = found({**source, "published_at": "2026-10-01T00:00:00Z", "acquired_at": "2026-10-04T08:00:00Z",
                          "snippet": "Synthetic search result."})
        else:
            text = json.dumps({**source, "content": "Synthetic page content."})
        return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                                   "result": {"content": [{"type": "text", "text": text}]}})


class KeenableTransportTests(unittest.TestCase):
    def setUp(self):
        client.reset_session_cache()
        self.addCleanup(client.reset_session_cache)

    def call(self, transport, key=""):
        return client.search({"query": "Synthetic test"}, key=key, transport=transport)

    def test_stateful_and_sessionless_search_fetch_share_initialization(self):
        for session_id in (None, "issued-session"):
            with self.subTest(session_id=session_id):
                client.reset_session_cache()
                peer = MCPTransport(session_id)
                search = self.call(peer)
                fetch = client.fetch({"url": "https://example.org/"}, transport=peer)
                self.assertTrue(search["ok"], search)
                self.assertEqual(search["results"][0]["url"], "https://example.org/")
                self.assertTrue(fetch["ok"], fetch)
                self.assertEqual(fetch["content"], "Synthetic page content.")
                self.assertEqual(peer.methods, ["initialize", "notifications/initialized",
                                                "tools/call", "tools/call"])
                self.assertNotIn("MCP-Protocol-Version", peer.calls[0]["headers"])
                self.assertNotIn("Mcp-Session-Id", peer.calls[0]["headers"])
                for call in peer.calls[1:]:
                    self.assertEqual(call["headers"]["MCP-Protocol-Version"], client.PROTOCOL_VERSION)
                    self.assertEqual(call["headers"].get("Mcp-Session-Id"), session_id)

    def test_key_change_reinitializes_both_modes_without_auth_fallback(self):
        for session_id in (None, "issued-session"):
            with self.subTest(session_id=session_id):
                client.reset_session_cache()
                peer = MCPTransport(session_id)
                for key in ("", "synthetic-key-a", "synthetic-key-a", "synthetic-key-b", ""):
                    before = len(peer.calls)
                    self.assertTrue(self.call(peer, key)["ok"])
                    for call in peer.calls[before:]:
                        self.assertEqual(call["headers"].get("X-API-Key", ""), key)
                self.assertEqual(peer.methods.count("initialize"), 4)
                self.assertEqual(peer.methods.count("tools/call"), 5)

    def test_reset_and_plugin_unload_forget_id_version_and_key(self):
        for session_id in (None, "issued-session"):
            for reset in (client.reset_session_cache, plugin._on_unload):
                with self.subTest(session_id=session_id, reset=reset.__name__):
                    client.reset_session_cache()
                    peer = MCPTransport(session_id)
                    self.assertTrue(self.call(peer, "synthetic-key")["ok"])
                    reset()
                    self.assertTrue(all(value is None for value in client._SESSION.values()))
                    self.assertTrue(self.call(peer, "synthetic-key")["ok"])
                    self.assertEqual(peer.methods.count("initialize"), 2)

    def test_call_uses_its_session_snapshot_after_shared_cache_changes(self):
        peer = MCPTransport("issued-session")
        ensure = client._ensure_session

        def replace_cache(*args, **kwargs):
            snapshot = ensure(*args, **kwargs)
            client.reset_session_cache()
            return snapshot

        with patch.object(client, "_ensure_session", side_effect=replace_cache):
            self.assertTrue(self.call(peer)["ok"])
        self.assertEqual(peer.calls[-1]["headers"]["Mcp-Session-Id"], "issued-session")
        self.assertEqual(peer.calls[-1]["headers"]["MCP-Protocol-Version"], client.PROTOCOL_VERSION)

    def test_expired_stateful_session_recovers_once(self):
        for next_session in (None, "new-session"):
            with self.subTest(next_session=next_session):
                client.reset_session_cache()
                peer = MCPTransport("issued-session")
                peer.tool_responses = [(404, {}, "Session expired")]

                def expire(*args):
                    response = peer(*args)
                    if response[0] == 404:
                        peer.session_id = next_session
                    return response

                self.assertTrue(self.call(expire)["ok"])
                self.assertEqual(peer.methods, ["initialize", "notifications/initialized", "tools/call"] * 2)
                self.assertEqual(peer.calls[2]["headers"]["Mcp-Session-Id"], "issued-session")
                self.assertNotIn("Mcp-Session-Id", peer.calls[3]["headers"])
                self.assertEqual(peer.calls[-1]["headers"].get("Mcp-Session-Id"), next_session)

    def test_repeated_session_loss_stops_after_one_retry(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")] * 2
        response = self.call(peer)
        self.assertEqual(response["error"], "keenable_protocol_error")
        self.assertEqual(peer.methods.count("initialize"), 2)
        self.assertEqual(peer.methods.count("tools/call"), 2)

    def test_stateless_404_and_jsonrpc_errors_do_not_invent_session_recovery(self):
        error = json.dumps({"jsonrpc": "2.0", "id": 2,
                            "error": {"code": -32001, "message": "Not found"}})
        for status, body in ((404, "Endpoint not found"), (200, error)):
            with self.subTest(status=status):
                client.reset_session_cache()
                peer = MCPTransport()
                peer.tool_responses = [(status, {}, body)]
                response = self.call(peer)
                self.assertEqual(response["error"], "keenable_protocol_error")
                self.assertEqual(response["error_class"], "not_read")
                self.assertEqual(peer.methods.count("initialize"), 1)
                self.assertEqual(peer.methods.count("tools/call"), 1)

    def test_stateful_jsonrpc_session_loss_recovers_once(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                               "error": {"code": -32001, "message": "Session expired"}}))]
        self.assertTrue(self.call(peer)["ok"])
        self.assertEqual(peer.methods.count("initialize"), 2)

    def test_invalid_initialize_is_not_cached_or_used_for_a_tool(self):
        invalid = ["", "{", "not JSON", "[]", {}, {**INITIALIZE, "result": {}},
                   {**INITIALIZE, "result": None}, {**INITIALIZE, "id": 2},
                   {**INITIALIZE, "id": True}, {**INITIALIZE, "jsonrpc": "1.0"},
                   {"jsonrpc": "2.0", "id": 1,
                    "error": {"code": -32001, "message": "Initialization failed"}}]
        for field, value in (("protocolVersion", None), ("protocolVersion", "1900-01-01"),
                             ("capabilities", None), ("serverInfo", {})):
            invalid.append({**INITIALIZE, "result": {**INITIALIZE["result"], field: value}})
        for body in invalid:
            with self.subTest(body=body):
                client.reset_session_cache()
                peer = MCPTransport()
                peer.initialize_body = body
                response = self.call(peer)
                self.assertEqual(response["error"], "keenable_protocol_error")
                self.assertEqual(peer.methods, ["initialize"])
                peer.initialize_body = copy.deepcopy(INITIALIZE)
                self.assertTrue(self.call(peer)["ok"])
                self.assertEqual(peer.methods.count("initialize"), 2)

    def test_http_failures_remain_typed_without_retry_or_keyless_fallback(self):
        cases = [(400, "keenable_protocol_error"), (401, "keenable_auth_invalid_key"),
                 (429, "keenable_rate_limited"), (503, "keenable_server_error")]
        for stage in ("initialize", "tools/call"):
            for status, expected in cases:
                with self.subTest(stage=stage, status=status):
                    client.reset_session_cache()
                    peer = MCPTransport("issued-session")
                    if stage == "initialize":
                        peer.initialize_status = status
                    else:
                        peer.tool_responses = [(status, {}, "Synthetic vendor failure")]
                    response = self.call(peer, "synthetic-key")
                    self.assertEqual(response["error"], expected)
                    self.assertEqual(peer.methods.count("initialize"), 1)
                    self.assertEqual(peer.methods.count("tools/call"), int(stage == "tools/call"))
                    self.assertTrue(all(call["headers"].get("X-API-Key") == "synthetic-key"
                                        for call in peer.calls))

    def test_initialize_404_is_not_a_lost_session(self):
        peer = MCPTransport()
        peer.initialize_status = 404
        self.assertEqual(self.call(peer)["error"], "keenable_protocol_error")
        self.assertEqual(peer.methods, ["initialize"])

    def test_keyless_auth_failure_is_distinct(self):
        peer = MCPTransport()
        peer.initialize_status = 401
        self.assertEqual(self.call(peer)["error"], "keenable_auth_required")
        self.assertEqual(peer.methods, ["initialize"])

    def test_transport_and_tool_failures_keep_existing_taxonomy(self):
        cases = [(TimeoutError(), "keenable_timeout"),
                 (urllib.error.URLError("Synthetic offline"), "keenable_transport_error"),
                 (http.client.IncompleteRead(b""), "keenable_transport_error"),
                 (tool_reply("Synthetic extraction failure", isError=True), "keenable_tool_error"),
                 ((200, {}, "{}"), "keenable_protocol_error")]
        for failure, expected in cases:
            with self.subTest(expected=expected):
                client.reset_session_cache()
                peer = MCPTransport()
                peer.tool_responses = [failure]
                self.assertEqual(self.call(peer)["error"], expected)
                self.assertEqual(peer.methods.count("tools/call"), 1)

    def test_key_that_cannot_travel_in_a_header_is_refused_without_quoting_it(self):
        peer = MCPTransport()
        response = self.call(peer, "synthetic\nkey")
        self.assertEqual(response["error"], "keenable_auth_invalid_key")
        self.assertNotIn("synthetic", json.dumps(response))
        self.assertEqual(peer.calls, [])

    def test_notification_failure_still_leaves_tools_usable(self):
        peer = MCPTransport()
        peer.notify_response = (503, {}, "Synthetic notification failure")
        self.assertTrue(self.call(peer)["ok"])
        self.assertTrue(self.call(peer)["ok"])
        self.assertEqual(peer.methods.count("initialize"), 1)

    def test_recovery_spends_the_original_operation_budget(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")]
        clock = Mock(return_value=100.0)
        durations = iter((20, 5, 15, 15, 5, 1))

        def timed_transport(*args):
            response = peer(*args)
            clock.return_value += next(durations)
            return response

        with patch.object(client.time, "monotonic", clock):
            self.assertTrue(self.call(timed_transport)["ok"])
        self.assertEqual([call["timeout"] for call in peer.calls], [45, 10, 45, 40, 10, 20])

    def test_exhausted_budget_does_not_start_another_request(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")]
        clock = Mock(return_value=100.0)

        def slow_transport(*args):
            response = peer(*args)
            if peer.methods[-1] == "tools/call":
                clock.return_value = 179.0
            return response

        with patch.object(client.time, "monotonic", clock):
            self.assertEqual(self.call(slow_transport)["error"], "keenable_timeout")
        self.assertEqual(peer.methods, ["initialize", "notifications/initialized", "tools/call"])

    def test_shipped_envelope_verifier(self):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "skills/keenable/verify_envelope_bounds.py")],
                                capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ALL ENVELOPE BOUNDS HOLD", result.stdout)


def tool_error(code, tail="Fix: Synthetic advice (see the guide). Retry after: 30s Docs: https://docs.example/"):
    """A tool error in the service's own form: its message, its code, then its suffixes."""
    return (f"Error fetching https://example.org/a_(b): Synthetic reason (not a code) ({code}) {tail} "
            "Request: synthetic-request")


#: The service's error codes with the client's code and web_search's reason for each.
SERVICE_ERRORS = [(code, error, reason) for codes, error, reason in (
    (("invalid_parameter", "unknown_parameter", "missing_parameter", "invalid_request", "unknown_tool"),
     "keenable_request_rejected", "provider_response_failed"),
    (("rate_limit_per_second", "public_rate_limit_per_second", "public_rate_limit_hourly",
      "public_rate_limit_domain", "keyless_monthly_budget_exhausted", "rate_limited", "fetch_rate_limited",
      "search_rate_limited"), "keenable_rate_limited", "rate_limited"),
    (("public_domain_requires_api_key",), "keenable_auth_required", "not_configured"),
    (("page_not_found", "target_unreachable", "target_rate_limited", "a_code_added_later"), "keenable_tool_error",
     "provider_response_failed"),
) for code in codes]


class KeenableReplyTests(unittest.TestCase):
    """What both tools send since the service renamed its fields, and how they read its JSON replies."""

    def run_tool(self, tool, reply, arguments):
        client.reset_session_cache()
        self.addCleanup(client.reset_session_cache)
        peer = MCPTransport()
        if reply is not None:
            peer.tool_responses = [reply if isinstance(reply, tuple) else tool_reply(json.dumps(reply))]
        result = tool(arguments, transport=peer)
        self.sent, self.methods = peer.calls[-1]["payload"]["params"], peer.methods
        return result

    def fetch(self, reply=None, **arguments):
        return self.run_tool(client.fetch, reply, {"url": "https://example.org/", **arguments})

    def search(self, reply=None, **arguments):
        return self.run_tool(client.search, reply, {"query": "Synthetic test", **arguments})

    def test_the_arguments_are_the_ones_the_service_takes(self):
        base = {"urls": ["https://example.org/"], "max_chars": 8000, "output_format": "json"}
        for arguments, expected in (({}, base), ({"live": False}, base), ({"live": True}, {**base, "max_age_hours": 0}),
                                    ({"prompt": "Which one?", "max_chars": 50}, {**base, "prompt": "Which one?",
                                                                                 "max_chars": 50})):
            with self.subTest(arguments=arguments):
                result = self.fetch(**arguments)
                self.assertEqual(self.sent, {"name": "fetch_page_content", "arguments": expected})
                self.assertEqual((result["url"], result["extraction_prompt"]),
                                 ("https://example.org/", arguments.get("prompt", "")))
        result = self.search(site="example.org", published_after="2026-01-01")
        echoed = {"site": "example.org", "published_after": "2026-01-01", "snippet_max_length": 400}
        self.assertEqual(self.sent, {"name": "search_web_pages", "arguments": {
            "query": "Synthetic test", **echoed, "output_format": "json"}})
        self.assertEqual(result["filters_requested"], echoed)

    def test_an_ordinary_search_keeps_its_links_and_dates(self):
        rows = REPLIES["search"]["results"]
        result = self.search(REPLIES["search"], published_after="2026-12-10")
        self.assertEqual(result["results"], [
            {"title": row["title"], "url": row["url"], "published": row["published_at"][:10],
             "acquired": row["acquired_at"][:10], "snippet": row["snippet"]} for row in rows])
        self.assertEqual((result["parse_status"], result["blocks_total"], result["records_recognized"]),
                         ("records", 2, 2))
        self.assertEqual(result["filter_observations"]["published_after"]["conclusion"], "observed_conflict")
        self.assertEqual(result["index_freshness"]["newest_acquired_observed"], "2026-12-24")
        self.assertNotIn("synthetic-call", json.dumps(result))
        self.assertLessEqual({"raw", "service_warnings"} & set(result), set())
        self.assertIn("synthetic-call", self.search(REPLIES["search"], include_raw=True)["raw"])

    def test_a_row_without_an_address_stays_but_the_reply_is_partial(self):
        whole, bare = {"title": "Whole", "url": "https://example.org/a"}, {"title": "Title only", "url": None}
        for rows in ([whole, bare], [bare]):
            with self.subTest(rows=len(rows)):
                result = self.search({"results": rows})
                self.assertEqual([(row["title"], row["url"]) for row in result["results"]],
                                 [(row["title"], row["url"] or "") for row in rows])
                self.assertEqual((result["parse_status"], json.loads(result.get("raw", "null"))),
                                 ("partial", {"results": rows}))

    def test_a_search_warning_and_a_missing_date_are_reported(self):
        result = self.search(REPLIES["search_warning"])
        self.assertEqual(result["service_warnings"], [{"code": "", "message": REPLIES["search_warning"]["warning"]}])
        self.assertEqual(result["results"][0]["published"], "")
        self.assertEqual(plugin._notes(result), [f"Keenable: {REPLIES['search_warning']['warning']}"])
        listed = {"code": "deprecated_parameter", "path": "/mode", "message": "Synthetic deprecation"}
        warnings = [listed, "not an entry", {"path": "/x"}, *[{"code": "other", "message": "m" * 400}] * 5]
        result = self.search({"warning": "First", "warnings": warnings, "results": []})
        kept = result["service_warnings"]
        self.assertEqual(kept[:2], [{"code": "", "message": "First"},
                                    {"code": "deprecated_parameter", "message": "Synthetic deprecation"}])
        self.assertEqual((len(kept), result["service_warnings_omitted"]), (client.MAX_SERVICE_WARNINGS, 3))
        self.assertEqual((len(kept[-1]["message"]), kept[-1]["message_chars_total"]),
                         (client.WARNING_MESSAGE_LIMIT, 400))

    def test_a_page_is_its_content_and_its_address_comes_from_the_service(self):
        page = REPLIES["page"]
        result = self.fetch(page, url="http://www.arxiv.org/abs/1706.03762")
        self.assertEqual(result["content"], page["content"])
        self.assertEqual(result["served"], {"served_title": page["title"], "served_url": page["url"],
                                            "published": "2017-06-12"})
        self.assertEqual((result["content_chars_total"], result["measured"]["content_chars"], result["total_chars"]),
                         (len(page["content"]),) * 3)
        self.assertIs(result["measured"]["served_url_matches_request"], True)
        self.assertNotIn("service_warnings", result)
        moved = self.fetch(REPLIES["page_live_cut"], url="https://docs.python.org/library/pathlib.html", live=True)
        self.assertEqual(moved["content_incompleteness_indicators"],
                         ["served_url_differs_from_request", "at_effective_cap", client.SHORT_BODY_INDICATOR])
        self.assertEqual((moved["cache"]["live"], moved["total_chars"]), (True, 67224))

    def test_an_empty_page_was_read_and_a_page_without_text_was_not(self):
        empty = self.fetch({"url": "https://example.org/", "content": "", "status": "a status added later"})
        self.assertEqual((empty["ok"], empty["content"], empty["served"]),
                         (True, "", {"served_title": "", "served_url": "https://example.org/"}))
        self.assertIn(client.SHORT_BODY_INDICATOR, empty["content_incompleteness_indicators"])
        self.assertIsNone(empty["total_chars"])
        self.assertNotIn("service_warnings", empty)
        for reply, named in (({"id": "x", "pages": [], "content": None}, "Fields received: id, pages, content"),
                             ({"id": "x", "text": "Page"}, "Fields received: id, text"),
                             ({f"{n}{'f' * 90}": 1 for n in range(20)}, " and 8 more"),
                             ([], "not a JSON object"), (tool_reply("Title: Old text reply"), "not a JSON object")):
            with self.subTest(named=named):
                failed = self.fetch(reply)
                self.assertEqual((failed["ok"], failed["error"], failed["error_class"]),
                                 (False, "keenable_protocol_error", "not_read"))
                self.assertIn(named, failed["message"])
                self.assertLess(len(failed["message"]), 700)

    def test_an_explicit_failure_is_not_a_page_whatever_text_comes_with_it(self):
        error = {"code": "target_timeout", "message": "Synthetic timeout"}
        for reply, named in ((tool_reply('{"content": "Page"}', error=error), "Synthetic timeout"),
                             ({"content": "Page", "status": "ok", "error": error}, "Synthetic timeout"),
                             ({"content": "", "status": "failed", "error": error}, "Synthetic timeout"),
                             ({"content": "", "status": "failed"}, "failed"), ({"content": "", "status": "error"}, "error"),
                             ({"content": "", "status": "no_content"}, "no_content"),
                             ({"content": "", "status": "invalid_url"}, "invalid_url")):
            with self.subTest(reply=reply):
                failed = self.fetch(reply)
                self.assertEqual((failed["ok"], failed.get("error"), failed.get("error_class")),
                                 (False, "keenable_protocol_error", "not_read"))
                self.assertIn(named, failed["message"])
        for error in (None, "", {}):  # an empty ``error`` reports nothing
            with self.subTest(error=error):
                self.assertTrue(self.fetch({"content": "", "status": "ok", "error": error})["ok"])

    def test_the_cap_indicator_follows_the_service(self):
        for text, truncated, prompt, at_cap in (
                ("x" * 600, True, None, True), ("x" * 600, False, None, False), ("x" * 600, None, None, True),
                ("x" * 599, None, None, False), ("x" * 599, True, None, True),
                ("x" * 600, None, "Why?", False), ("x" * 600, True, "Why?", True)):
            with self.subTest(chars=len(text), truncated=truncated, prompt=prompt):
                reply = {"content": text, **({} if truncated is None else {"truncated": truncated})}
                result = self.fetch(reply, max_chars=600, **({"prompt": prompt} if prompt else {}))
                self.assertEqual(result["content_incompleteness_indicators"], ["at_effective_cap"] if at_cap else [])

    def test_a_cut_answer_gets_other_advice_than_a_cut_page(self):
        reply = {"content": "x" * 600, "truncated": True, "total_chars": 915}
        for sent, words in ((reply, ("600", "915")), ({**reply, "total_chars": 91500}, ("600", "91,500")),
                            ({**reply, "total_chars": None}, ("may continue",)),
                            ({**reply, "total_chars": 600}, ("may continue",))):
            with self.subTest(total_chars=sent["total_chars"]):
                [page] = plugin._notes(self.fetch(sent))
                [answer] = plugin._notes(self.fetch(sent, prompt="Why?"))
                for word in words:
                    self.assertIn(word, page)
                    self.assertIn(word, answer)
                self.assertIn("Ask a focused question", page)
                self.assertIn("Raise the page text limit", answer)

    def test_freshness_is_what_the_reply_confirms(self):
        old = client.STALE_INDICATOR
        for live, stale, expected in ((True, True, False), (True, False, True), (True, None, None),
                                      (True, "no", None), (False, None, False), (False, True, False)):
            with self.subTest(live=live, stale=stale):
                result = self.fetch({"content": "x" * 600, **({} if stale is None else {"stale": stale})}, live=live)
                self.assertIs(result["cache"]["live"], expected)
                self.assertEqual(result["content_incompleteness_indicators"], [old] if live and stale is True else [])

    def test_a_prompt_answer_says_when_it_covers_less_than_the_page(self):
        reply = REPLIES["page_prompt_warning"]
        result = self.fetch(reply, prompt="How does the book end?", url=reply["url"])
        [warning] = reply["warnings"]
        self.assertEqual(result["service_warnings"], [{"code": warning["code"], "message": warning["message"]}])
        self.assertEqual(result["content_incompleteness_indicators"], ["prompt_input_truncated"])
        self.assertEqual(result["served"]["served_title"], "")
        self.assertEqual(plugin._notes(result), [f"Keenable: {warning['message']}"])
        cut = {"code": "prompt_answer_truncated", "path": "/prompt", "message": "Synthetic answer limit"}
        result = self.fetch({**reply, "warnings": [cut, warning]}, prompt="Why?", url=reply["url"])
        self.assertEqual(result["content_incompleteness_indicators"],
                         ["prompt_input_truncated", "prompt_answer_truncated"])

    def test_the_services_code_decides_what_an_error_means(self):
        for tool in (self.fetch, self.search):
            for code, error, _ in SERVICE_ERRORS:
                with self.subTest(tool=tool.__name__, code=code):
                    text = tool_error(code)
                    result = tool(tool_reply("", isError=True, content=[
                        {"type": "text", "text": text}, {"type": "text", "text": "session_id: ks_synthetic"}]))
                    self.assertEqual((result["error"], result["message"], result["http_status"]), (error, text, None))
                    self.assertEqual(result["error_class"], "auth" if code.startswith("public_domain") else "not_read")
        for name, error in (("error_page_not_found", "keenable_tool_error"),
                            ("error_invalid_parameter", "keenable_request_rejected"),
                            ("error_replaced_parameter", "keenable_request_rejected"),
                            ("error_unknown_parameter", "keenable_request_rejected")):
            with self.subTest(fixture=name):
                blocks = [{"type": "text", "text": text} for text in REPLIES[name]]
                result = self.fetch(tool_reply("", isError=True, content=blocks))
                self.assertEqual((result["error"], result["message"]), (error, REPLIES[name][0]))

    def test_an_error_code_stands_right_before_the_services_first_suffix(self):
        for tail in ("Fix: Advice", "Retry after: 30s", "Docs: https://docs.example/", ""):
            with self.subTest(tail=tail):  # "" leaves only Request:
                result = self.fetch(tool_reply(tool_error("public_rate_limit_hourly", tail), isError=True))
                self.assertEqual(result["error"], "keenable_rate_limited")
        named = "Synthetic reason, see Docs: above (invalid_parameter) Fix: Advice"
        self.assertEqual(self.fetch(tool_reply(named, isError=True))["error"], "keenable_request_rejected")
        for text in ("Synthetic reason without a code", "Synthetic reason (invalid_parameter)",
                     "Synthetic reason (invalid_parameter) and more. Fix: Advice",
                     "Synthetic (page_not_found) Fix: Correct it (invalid_parameter) Docs: https://docs.example/", ""):
            with self.subTest(text=text):
                self.assertEqual(self.fetch(tool_reply(text, isError=True))["error"], "keenable_tool_error")

    def test_a_long_address_leaves_room_for_the_reason_and_the_fix(self):
        address = f"https://example.org/{'a' * 3000}"
        text = REPLIES["error_invalid_parameter"][0].replace("not a url", address)
        result = self.fetch(tool_reply(text, isError=True), url=address)
        self.assertEqual((result["error"], result["message_truncated"], result["message_chars_total"]),
                         ("keenable_request_rejected", True, len(text)))
        self.assertTrue(result["message"].startswith("Error fetching https://example.org/aaa"))
        self.assertTrue(result["message"].endswith(text.split(address, 1)[1]), result["message"][-300:])
        self.assertLessEqual(len(result["message"]), client.ERROR_MESSAGE_LIMIT)

    def test_guidance_for_a_refused_site_does_not_claim_the_whole_service_needs_a_key(self):
        view = plugin._present(self.fetch(tool_reply(tool_error("public_domain_requires_api_key"), isError=True)))
        self.assertIn("others may still work without one", view["ui_guidance"])
        self.assertIn("Synthetic reason", view["message"])

    def test_an_http_rate_limit_says_how_long_to_wait(self):
        limited = {"code": "public_rate_limit_hourly", "retry_after_seconds": 1800}
        coded = ("public_rate_limit_hourly", "1800s", "Quota")  # the service's code, its wait and its words
        for headers, text, expected in (
                ({"Retry-After": "17"}, "Quota", ("17s", "Quota")),
                ({}, json.dumps({"message": "Quota", **limited}), coded),
                ({}, "", ("not given",)),
                ({}, json.dumps({"error": {"message": ["Quota"], "data": {"code": 7}}}), ("not given", "Quota")),
                ({"Retry-After": "9" * 5000}, json.dumps({"message": "Quota" * 900, "code": "c" * 5000}),
                 ("ccc", "999", "Quota"))):
            with self.subTest(expected=expected):
                result = self.search((429, headers, text))
                self.assertEqual((result["error"], result["http_status"]), ("keenable_rate_limited", 429))
                for part in expected:
                    self.assertIn(part, result["message"])
                self.assertLess(len(result["message"]), 700)
                self.assertEqual(self.methods, LEGS)  # sent once
        # Outside tools/call the service answers with the JSON-RPC error of the request itself.
        client.reset_session_cache()
        peer = MCPTransport()
        peer.initialize_status = 429
        peer.initialize_body = {"jsonrpc": "2.0", "id": 1,
                                "error": {"code": -32000, "message": "Quota", "data": limited}}
        result = client.search({"query": "Synthetic test"}, transport=peer)
        self.assertEqual((result["error"], peer.methods), ("keenable_rate_limited", ["initialize"]))
        for part in coded:
            self.assertIn(part, result["message"])


KEYLESS = {"status": "ok", "values": {}, "missing": ["KEENABLE_API_KEY"]}
SAVED = {"status": "ok", "values": {"KEENABLE_API_KEY": "synthetic-key"}, "missing": []}
LEGS = ["initialize", "notifications/initialized", "tools/call"]


class SourceHost:
    """The two PluginAPI reads web_search makes; ``stop_at`` counts the asks from one. ``events`` keeps their order.

    ``stop`` is the status answered at ``stop_at``, or what that ask does instead: an exception is raised, any other
    value is returned as the whole answer.
    """

    def __init__(self, settings=KEYLESS, stop_at=None, stop="stop"):
        self.settings = settings
        self.stop_at = stop_at
        self.stop = stop
        self.reads = []
        self.asks = 0
        self.events = []

    def get_settings_state(self, keys):
        self.events.append("settings")
        self.reads.append(keys)
        return self.settings

    def get_stop_state(self):
        self.events.append("stop")
        self.asks += 1
        if self.asks != self.stop_at:
            return {"status": "continue", "reason": "synthetic", "note": ""}
        if isinstance(self.stop, Exception):
            raise self.stop
        if not isinstance(self.stop, str):
            return self.stop
        return {"status": self.stop, "reason": "synthetic", "note": "Stop state of this test"}


class Body(io.BytesIO):
    """A reply body that counts the bytes read from it."""

    consumed = 0

    def read(self, *args):
        data = super().read(*args)
        self.consumed += len(data)
        return data


def tool_reply(text, **result):
    return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                                "result": {"content": [{"type": "text", "text": text}], **result}})


class KeenableSourceTests(unittest.TestCase):
    """web_search: the same search in the format Ouroboros's search sources share."""

    def setUp(self):
        self.addCleanup(client.reset_session_cache)
        self.bodies = []

    def search(self, peer, host=None, query="Synthetic test", fresh=True):
        """One search through the shipped transport: ``peer`` stands in for the HTTPS exchange alone.

        Its calls keep the headers as urllib opened them (``X-api-key``). ``self.bodies`` gets each reply body and
        ``host.events`` each step that prepares or sends a request. ``fresh=False`` keeps the session that earlier
        calls left cached.
        """
        host = host or SourceHost()

        def step(name, make):
            def run(*args, **kwargs):
                host.events.append(name)
                return make(*args, **kwargs)
            return run

        def https_open(_handler, request):
            status, headers, text = peer(request.full_url, request.data, dict(request.header_items()), request.timeout)
            fields = email.message.Message()
            for name, value in headers.items():
                fields[name] = value
            self.bodies.append(Body(text.encode("utf-8")))
            response = urllib.response.addinfourl(self.bodies[-1], fields, request.full_url, status)
            response.msg = "Synthetic"
            return response

        if fresh:
            client.reset_session_cache()
        with patch.object(urllib.request.HTTPSHandler, "https_open", step("sent", https_open)), \
                patch.object(urllib.request, "Request", step("prepared", urllib.request.Request)), \
                patch.object(urllib.request, "build_opener", step("prepared", urllib.request.build_opener)), \
                patch.object(urllib.request, "getproxies", dict):
            return plugin.web_search(host, query)

    def assertRefused(self, result, reason_code, status="error"):
        self.assertEqual({**result, "error": ""},
                         {"status": status, "results": [], "error": "", "reason_code": reason_code})
        self.assertTrue(result["error"])

    def test_returns_the_shared_object_with_and_without_a_key(self):
        query = "  погода в Казани завтра\n"
        for settings, key in ((KEYLESS, None), (SAVED, "synthetic-key")):
            with self.subTest(key=key):
                peer, host = MCPTransport(), SourceHost(settings)
                self.assertEqual(self.search(peer, host, query), {"status": "ok", "results": [
                    {"title": "Test source", "url": "https://example.org/", "snippet": "Synthetic search result."}]})
                self.assertEqual(peer.methods, LEGS)
                self.assertEqual(peer.calls[-1]["payload"]["params"]["arguments"]["query"], query)
                self.assertEqual({(call["url"], call["headers"].get("X-api-key")) for call in peer.calls},
                                 {(client.MCP_URL, key)})
                self.assertEqual(host.reads, [["KEENABLE_API_KEY"]])

    def test_a_real_search_reply_keeps_its_links(self):
        peer = MCPTransport()
        peer.tool_responses = [tool_reply(json.dumps(REPLIES["search"]))]
        self.assertEqual(self.search(peer), {"status": "ok", "results": [
            {name: row[name] for name in ("title", "url", "snippet")} for row in REPLIES["search"]["results"]]})
        self.assertEqual(peer.calls[-1]["payload"]["params"]["arguments"],
                         {"query": "Synthetic test", "snippet_max_length": 400, "output_format": "json"})
        peer.tool_responses = [tool_reply(json.dumps(REPLIES["search_empty"]))]
        self.assertEqual(self.search(peer), {"status": "empty", "results": []})

    def test_a_tool_error_keeps_its_cause_without_an_invented_http_status(self):
        for code, _, reason_code in SERVICE_ERRORS:
            with self.subTest(code=code):
                peer = MCPTransport()
                peer.tool_responses = [tool_reply(tool_error(code), isError=True)]
                result = self.search(peer)
                self.assertRefused(result, reason_code)
                self.assertNotIn("HTTP", result["error"])
                self.assertNotIn("Synthetic", result["error"])
                self.assertEqual(peer.methods, LEGS)

    def test_the_manifest_binds_one_fixed_address_and_requires_no_key(self):
        manifest = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
        # A top-level key: an app without search sources ignores it and installs the skill as before.
        block = re.search(r"^web_search_provider:\n((?:  .*\n)+)", manifest, re.MULTILINE)[1]
        # No ``setting`` and no ``required_settings``: the address cannot be configured, and the key is optional.
        self.assertEqual(block, "  title: Keenable\n  version: 1\n  tool: web_search_provider\n"
                                f"  endpoint:\n    url: {client.MCP_URL}\n")
        self.assertNotIn("\ncontributes:", manifest)
        self.assertIn('\nplugin_api: "2.0"\n', manifest)
        self.assertIn("\nenv_from_settings: [KEENABLE_API_KEY]\n", manifest)
        permissions = re.search(r"^permissions: \[(.*)\]$", manifest, re.MULTILINE)[1].split(", ")
        self.assertLessEqual({"net", "tool", "read_settings"}, set(permissions))

    def test_only_the_internal_query_declares_a_read(self):
        manifest = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
        block = re.search(r"^tools:\n((?:  .*\n)+)", manifest, re.MULTILINE)
        self.assertIsNotNone(block)
        self.assertEqual(block[1], "  - {name: web_search_provider, effect: read}\n")

    def test_requests_name_the_release_that_sends_them(self):
        skill = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8")
        version = re.search(r"^version: (\S+)$", skill.split("---", 2)[1], re.MULTILINE)[1]
        self.assertEqual(client.CLIENT_VERSION, version)
        self.assertIn(f"\n- **{version}:**", skill.split("\n## Changes\n", 1)[1])
        peer = MCPTransport()
        self.assertEqual(self.search(peer)["status"], "ok")
        self.assertEqual(peer.calls[0]["payload"]["params"]["clientInfo"],
                         {"name": client.CLIENT_NAME, "version": version})
        self.assertEqual({call["headers"]["User-agent"] for call in peer.calls}, {f"{client.CLIENT_NAME}/{version}"})

    def test_a_refused_settings_read_ends_the_search_before_any_request(self):
        """The host raises when the settings differ from the ones it approved; nothing here may absorb that."""
        peer, host = MCPTransport(), SourceHost()
        with patch.object(host, "get_settings_state", side_effect=ValueError("Synthetic change")), \
                self.assertRaises(ValueError):
            self.search(peer, host)
        self.assertEqual((host.asks, peer.calls), (0, []))

    def test_a_key_that_cannot_be_used_never_becomes_a_keyless_search(self):
        closed = {"values": {}, "missing": []}
        cases = [({"status": "unknown", **closed}, "settings_unknown"),
                 ({"status": "access_closed", **closed}, "access_closed"),
                 # In neither list: saved, but the owner has not granted it to the skill.
                 ({"status": "ok", **closed}, "missing_grants"),
                 ({**SAVED, "values": {"KEENABLE_API_KEY": "synthetic\nkey"}}, "auth_rejected")]
        # Listed as readable, yet not a key: neither the text "None" nor a search without one may follow.
        cases += [({**SAVED, "values": {"KEENABLE_API_KEY": value}}, "settings_unknown") for value in (None, "  ", 7)]
        for settings, reason_code in cases:
            with self.subTest(settings=settings):
                peer = MCPTransport()
                result = self.search(peer, SourceHost(settings))
                self.assertRefused(result, reason_code)
                self.assertNotIn("synthetic", result["error"])
                self.assertEqual(peer.calls, [])

    def test_a_status_that_settles_the_answer_ends_the_search_with_its_body_unread(self):
        """On every leg, the notification included: the client lets that one fail, and a redirect, a key refusal or a
        rate limit is more than protocol noise. A refusal without a key differs from a refused key, and neither is
        tried the other way."""
        cases = [(302, KEYLESS, "redirect_refused"), (307, SAVED, "redirect_refused"),
                 (401, SAVED, "auth_rejected"), (403, SAVED, "auth_rejected"),
                 (401, KEYLESS, "not_configured"), (403, KEYLESS, "not_configured"),
                 (429, KEYLESS, "rate_limited"), (429, SAVED, "rate_limited")]
        for stage in LEGS:
            for status, settings, reason_code in cases:
                with self.subTest(stage=stage, status=status, keyed=settings is SAVED):
                    peer, self.bodies = MCPTransport(), []
                    reply = (status, {"Location": "https://elsewhere.test/mcp"}, "synthetic-provider-detail")
                    if stage == "initialize":
                        peer.initialize_status = status
                    elif stage == "notifications/initialized":
                        peer.notify_response = reply
                    else:
                        peer.tool_responses = [reply]
                    result = self.search(peer, SourceHost(settings))
                    self.assertRefused(result, reason_code)
                    self.assertNotIn("synthetic-provider-detail", result["error"])
                    self.assertEqual(peer.methods, LEGS[:LEGS.index(stage) + 1])
                    self.assertEqual({(call["url"], call["headers"].get("X-api-key")) for call in peer.calls},
                                     {(client.MCP_URL, settings["values"].get("KEENABLE_API_KEY"))})
                    self.assertEqual((self.bodies[-1].consumed, self.bodies[-1].closed), (0, True))

    def test_the_notification_keeps_its_202_and_its_other_failures_stay_advisory(self):
        for reply in ((202, {}, ""), (202, {"Content-Length": "0"}, ""), (400, {}, "Synthetic refusal"),
                      (503, {}, "Synthetic outage")):
            with self.subTest(status=reply[0], headers=reply[1]):
                peer = MCPTransport()
                peer.notify_response = reply
                self.assertEqual(self.search(peer)["status"], "ok")
                self.assertEqual(peer.methods, LEGS)

    def test_stop_is_asked_before_every_request(self):
        """Last before each one: its Request and its opener are ready by then, and only the opening follows."""
        leg = ["prepared", "prepared", "stop", "sent"]
        for stop_at in range(1, 5):
            with self.subTest(stop_at=stop_at):
                peer, host = MCPTransport("issued-session"), SourceHost(SAVED, stop_at=stop_at)
                result = self.search(peer, host)
                self.assertEqual(host.events, ["settings", *leg * 3][:4 * stop_at])
                if stop_at < 4:
                    self.assertRefused(result, "stopped")
                else:
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual({(call["url"], call["headers"]["X-api-key"]) for call in peer.calls},
                                     {(client.MCP_URL, "synthetic-key")})
        host = SourceHost(stop_at=1, stop="unbound")
        self.assertRefused(self.search(MCPTransport(), host), "stopped")
        self.assertNotIn("sent", host.events)

    def test_a_stop_check_that_fails_sends_nothing_and_is_not_the_providers_failure(self):
        """Also before the query itself, where a failure of the request would leave the outcome unknown."""
        failures = (OSError("Synthetic host failure"), TimeoutError(), RuntimeError("Synthetic host failure"),
                    None, {}, {"reason": "synthetic", "note": ""}, {"status": None})
        for failure in failures:
            for stop_at in (1, 2, 3):
                with self.subTest(failure=repr(failure), stop_at=stop_at):
                    peer, host = MCPTransport(), SourceHost(stop_at=stop_at, stop=failure)
                    result = self.search(peer, host)
                    self.assertRefused(result, "stopped")
                    self.assertIn("was not sent", result["error"])
                    self.assertNotIn("Synthetic", result["error"])
                    self.assertEqual((host.events.count("sent"), peer.methods), (stop_at - 1, LEGS[:stop_at - 1]))

    def test_a_lost_session_ends_the_search_and_only_the_next_one_initializes(self):
        """The server may have accepted the query before it reported the loss, so the query is not sent again."""
        error = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32001, "message": "Session expired"}})
        for reply in ((404, {}, "Session expired"), (200, {}, error)):
            for cached in (False, True):
                with self.subTest(status=reply[0], cached=cached):
                    client.reset_session_cache()
                    peer, host = MCPTransport("issued-session"), SourceHost(SAVED)
                    if cached:
                        self.assertEqual(self.search(peer, host, fresh=False)["status"], "ok")
                        peer.calls.clear()
                    peer.tool_responses = [reply]
                    self.assertRefused(self.search(peer, host, fresh=False), "provider_outcome_unknown")
                    lost = ["tools/call"] if cached else LEGS
                    self.assertEqual(peer.methods, lost)
                    peer.session_id = "new-session"
                    self.assertEqual(self.search(peer, host, fresh=False)["status"], "ok")
                    self.assertEqual(peer.methods, lost + LEGS)
                    self.assertEqual(peer.calls[-1]["headers"]["Mcp-session-id"], "new-session")
                    self.assertEqual({(call["url"], call["headers"]["X-api-key"]) for call in peer.calls},
                                     {(client.MCP_URL, "synthetic-key")})

    def test_a_lost_session_leaves_the_one_an_overlapping_call_opened(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")]

        def overlapped(*args):
            reply = peer(*args)
            if reply[0] == 404:  # before this reply is read, another call replaces the expired session
                client.reset_session_cache()
                peer.session_id = "newer-session"
                self.assertTrue(client.search({"query": "Overlapping test"}, transport=peer)["ok"])
                peer.calls.clear()
            return reply

        self.assertRefused(self.search(overlapped), "provider_outcome_unknown")
        self.assertEqual(self.search(peer, fresh=False)["status"], "ok")
        self.assertEqual([(call["payload"]["method"], call["headers"]["Mcp-session-id"]) for call in peer.calls],
                         [("tools/call", "newer-session")])

    def test_only_a_query_that_may_have_left_has_an_unknown_outcome(self):
        dropped = ssl.SSLEOFError(8, "Synthetic end of stream")
        dropped.reason = None  # as the ssl module raises it when OpenSSL names no reason
        lost = [TimeoutError(), urllib.error.URLError(TimeoutError("Synthetic timeout")),
                http.client.RemoteDisconnected("Synthetic disconnect"), http.client.IncompleteRead(b""), dropped]
        unsent = [urllib.error.URLError(reason) for reason in (
            socket.gaierror(8, "Synthetic name failure"), ConnectionRefusedError(61, "Synthetic refusal"),
            ssl.SSLCertVerificationError(1, "Synthetic certificate failure"))]
        for failures, reason_code in ((lost, "provider_outcome_unknown"), (unsent, "provider_unreachable")):
            for failure in failures:
                with self.subTest(leg="tools/call", failure=repr(failure)):
                    peer = MCPTransport()
                    peer.tool_responses = [failure]
                    result = self.search(peer)
                    self.assertRefused(result, reason_code)
                    self.assertNotIn("None", result["error"])
                    self.assertEqual(peer.methods, LEGS)
        for failure in lost:
            with self.subTest(leg="initialize", failure=repr(failure)):
                peer = Mock(side_effect=failure)
                self.assertRefused(self.search(peer), "provider_unreachable")
                peer.assert_called_once()

    def test_a_reply_shorter_than_it_declares_is_never_parsed(self):
        """urllib hands such a body over as if it were whole. After the query left, its outcome is unknown."""
        whole = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
            {"type": "text", "text": found({"title": "Тест", "url": "https://example.org/"})}]}}, ensure_ascii=False)
        size = len(whole.encode("utf-8"))
        self.assertGreater(size, len(whole))  # the declared length counts bytes
        peer = MCPTransport()
        peer.tool_responses = [(200, {"Content-Length": str(size)}, whole)]
        self.assertEqual(self.search(peer)["status"], "ok")
        # Readable JSON, broken JSON and nothing at all: the declaration decides before any of them is parsed.
        for body in (whole, whole[:40], ""):
            with self.subTest(leg="tools/call", body=body[:12]):
                peer = MCPTransport()
                peer.tool_responses = [(200, {"Content-Length": str(size + 1)}, body)]
                self.assertRefused(self.search(peer), "provider_outcome_unknown")
                self.assertEqual(peer.methods, LEGS)
        peer = MCPTransport()

        def short_initialize(*args):
            status, headers, text = peer(*args)
            return status, {**headers, "Content-Length": str(len(text.encode("utf-8")) + 1)}, text

        self.assertRefused(self.search(short_initialize), "provider_unreachable")
        self.assertEqual(peer.methods, ["initialize"])
        # A failure status keeps its own meaning whatever length it declares.
        peer = MCPTransport()
        peer.tool_responses = [(503, {"Content-Length": "999"}, "Synthetic outage")]
        self.assertRefused(self.search(peer), "provider_response_failed")

    def test_a_reply_to_another_request_is_not_this_answer(self):
        text = found({"title": "Good", "url": "https://example.org/a"}, content="Page")  # readable as either answer
        result = {"content": [{"type": "text", "text": text}]}
        for envelope in ({"jsonrpc": "2.0", "id": 3}, {"jsonrpc": "2.0", "id": "2"}, {"jsonrpc": "2.0", "id": True},
                         {"jsonrpc": "2.0", "id": None}, {"jsonrpc": "2.0"}, {"jsonrpc": "1.0", "id": 2}, {"id": 2}):
            with self.subTest(envelope=envelope):
                reply = (200, {}, json.dumps({**envelope, "result": result}))
                peer = MCPTransport()
                peer.tool_responses = [reply]
                self.assertRefused(self.search(peer), "provider_response_failed")
                self.assertEqual(peer.methods, LEGS)
                for tool, arguments in ((client.search, {"query": "Synthetic test"}),
                                        (client.fetch, {"url": "https://example.org/a"})):
                    peer.tool_responses = [reply]
                    self.assertEqual(tool(arguments, transport=peer).get("error"), "keenable_protocol_error")

    def test_refusals_keep_their_cause(self):
        error = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "Synthetic refusal"}})
        for response, reason_code in (((302, {"location": "https://elsewhere.test/"}, ""), "redirect_refused"),
                                      ((429, {}, "Synthetic quota"), "rate_limited"),
                                      ((503, {}, "Synthetic outage"), "provider_response_failed"),
                                      ((200, {}, error), "provider_response_failed"),
                                      (tool_reply(""), "provider_response_failed"),
                                      (tool_reply("Synthetic failure", isError=True), "provider_response_failed")):
            with self.subTest(response=response):
                peer = MCPTransport()
                peer.tool_responses = [response]
                self.assertRefused(self.search(peer), reason_code)
                self.assertEqual(peer.methods.count("tools/call"), 1)

    def test_status_follows_the_links_that_can_be_used(self):
        good = {"title": "Good", "url": "https://example.org/a", "snippet": "Text"}
        unusable = [{"title": "No address"}, {"title": "FTP", "url": "ftp://example.org/a"},
                    {"title": "Cut address", "url": f"https://example.org/{'a' * client.FIELD_CHAR_LIMIT}"}]
        broken = [{}, {"url": 7}, {"snippet": "Neither address nor title"}, "not a row", None]

        def answer(*rows):
            peer = MCPTransport()
            peer.tool_responses = [tool_reply(found(*rows))]
            return self.search(peer)

        for row in (*unusable, *broken):
            with self.subTest(beside_a_good_row=str(row)[:40]):
                self.assertEqual(answer(good, row), {"status": "partial", "results": [good]})
        self.assertEqual(answer(*([good] * (client.MAX_RESULTS + 1))),
                         {"status": "partial", "results": [good] * client.MAX_RESULTS})
        # Rows without one usable link are a reply this source could not read.
        for row in (*unusable, *broken):
            with self.subTest(alone=str(row)[:40]):
                self.assertRefused(answer(row), "provider_response_failed", status="unparsed")

    def test_only_the_first_text_block_is_read_and_any_other_makes_the_reply_partial(self):
        first = {"title": "First", "url": "https://example.org/first", "snippet": "First snippet"}
        good = {"type": "text", "text": found(first)}
        others = (
            {"type": "text", "text": found({"title": "Second", "url": "https://example.org/second"})},
            {"type": "text", "text": "Provider notice"},
            {"type": "text", "text": ""},
            {"type": "text", "text": {"unexpected": "not text"}},
            {"type": "resource", "resource": {"uri": "https://example.org/note"}},
        )
        for other in others:
            with self.subTest(other=other):
                peer = MCPTransport()
                peer.tool_responses = [tool_reply("", content=[good, other])]
                self.assertEqual(self.search(peer), {"status": "partial", "results": [first]})
                self.assertEqual(peer.methods, LEGS)
        peer = MCPTransport()
        peer.tool_responses = [tool_reply("", content=[others[1], good])]
        self.assertRefused(self.search(peer), "provider_response_failed", status="unparsed")

    def test_source_link_eligibility_precedes_result_count_limit(self):
        rejected = ({"title": "No address"}, {"title": "Not HTTP", "url": "ftp://example.org/a"},
                    {"title": "Over field limit", "url": f"https://example.org/{'a' * client.FIELD_CHAR_LIMIT}"})
        rows = [{"title": title, "url": f"https://example.org/{title}", "snippet": ""}
                for title in ("First", "Second")]
        for row in rejected:
            with self.subTest(row=row["title"]):
                peer = MCPTransport()
                peer.tool_responses = [tool_reply(found(*[row] * client.MAX_RESULTS, *rows))]
                self.assertEqual(self.search(peer), {"status": "partial", "results": rows})
                self.assertEqual(peer.methods, LEGS)

    def test_source_skips_a_link_that_would_be_shortened_by_remaining_budget(self):
        first = {"title": "", "url": "https://example.org/first", "snippet": "x" * 250}
        last = {"title": "Last", "url": "https://example.org/last", "snippet": ""}
        oversized = "https://example.org/" + "a" * 250  # valid and under the per-field limit
        peer = MCPTransport()
        peer.tool_responses = [tool_reply(found(first, {"url": oversized}, last))]
        with patch.object(client, "RESULTS_TEXT_BUDGET", 500):
            self.assertEqual(self.search(peer), {"status": "partial", "results": [first, last]})
        self.assertEqual(peer.methods, LEGS)

    def test_only_the_confirmed_empty_list_is_empty(self):
        empty = {"type": "text", "text": found()}
        good = {"title": "Good", "url": "https://example.org/", "snippet": "Text"}

        def run(content, reply=(), **metadata):
            peer = MCPTransport()
            response = (200, {}, json.dumps({"jsonrpc": "2.0", "id": 2, **dict(reply),
                                             "result": {"content": content, **metadata}}))
            peer.tool_responses = [response]
            result = self.search(peer)
            self.assertEqual(peer.methods, LEGS)
            client.reset_session_cache()
            peer.tool_responses = [response]
            return result, client.search({"query": "Synthetic test"}, transport=peer)

        for metadata in ({}, {"isError": False}, {"error": None}):
            result, tool = run([empty], **metadata)
            self.assertEqual(result, {"status": "empty", "results": []})
            self.assertEqual((tool["parse_status"], tool["count"], tool["blocks_unrecognized"]), ("no_records", 0, 0))
            self.assertNotIn("raw", tool)
        for text in ("No results found.", "Search temporarily unavailable", "[]", '{"matches": []}',
                     '{"results": null}', '{"results": {}}'):
            with self.subTest(text=text):
                result, tool = run([{"type": "text", "text": text}])
                self.assertRefused(result, "provider_response_failed", status="unparsed")
                self.assertEqual((tool["parse_status"], tool["count"], tool["raw"]), ("unparsed", 0, text))
        for content, reply, metadata in (
            ([empty, {"type": "resource", "resource": {"uri": "https://example.org/"}}], {}, {}),
            ([empty, {"type": "text", "text": ""}], {}, {}),
            ([empty], {}, {"structuredContent": {"results": [{}]}}),
            ([empty], {}, {"isError": 0}),
            ([empty], {"error": "Synthetic notice"}, {}),
            ([empty], {"error": None}, {}),  # a JSON-RPC result has no ``error`` beside it, not even null
            ([empty], {}, {"error": {"message": "Synthetic notice"}}),
            ([{"type": "text", "text": found(error="Synthetic notice")}], {}, {}),
        ):
            with self.subTest(content=content, reply=reply, metadata=metadata):
                result, tool = run(content, reply, **metadata)
                self.assertRefused(result, "provider_response_failed", status="unparsed")
                self.assertEqual((tool["parse_status"], tool["raw"]), ("unparsed", content[0]["text"]))
        self.assertRefused(run([empty], isError=True)[0], "provider_response_failed")
        # The same signs beside a found row: an error makes the list partial, anything else leaves it whole.
        for text, reply, metadata, status, parsed in (
            (found(good), {"error": "Synthetic notice"}, {}, "partial", "partial"),
            (found(good), {}, {"error": {"message": "Synthetic notice"}}, "partial", "partial"),
            (found(good, error="Synthetic notice"), {}, {}, "partial", "partial"),
            (found(good), {}, {"error": None}, "ok", "records"),
            (found(good), {}, {"structuredContent": {"other": "beside a row"}}, "ok", "records"),
        ):
            with self.subTest(text=text, reply=reply, metadata=metadata):
                result, tool = run([{"type": "text", "text": text}], reply, **metadata)
                self.assertEqual(result, {"status": status, "results": [good]})
                self.assertEqual((tool["parse_status"], [row["url"] for row in tool["results"]], tool.get("raw")),
                                 (parsed, [good["url"]], text if parsed == "partial" else None))

    def test_source_reports_a_clipped_snippet_and_omits_remote_error_text(self):
        peer = MCPTransport()
        peer.tool_responses = [tool_reply(found({"title": "Example", "url": "https://example.org/",
                                                 "snippet": "x" * (client.SNIPPET_CHAR_LIMIT + 1)}))]
        result = self.search(peer)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["results"][0]["url"], "https://example.org/")
        peer = MCPTransport()
        peer.tool_responses = [(503, {}, "synthetic-provider-detail")]
        refusal = self.search(peer, SourceHost(SAVED))
        self.assertRefused(refusal, "provider_response_failed")
        self.assertNotIn("synthetic-provider-detail", refusal["error"])

    def test_query_is_checked_before_the_host_is_asked(self):
        for query in ("", " \n", None, 7, "я" * 2001):
            with self.subTest(query=str(query)[:10]):
                peer, host = MCPTransport(), SourceHost()
                self.assertRefused(self.search(peer, host, query), "query_limit")
                self.assertEqual((host.reads, host.asks, peer.calls), ([], 0, []))
        self.assertEqual(self.search(MCPTransport(), query="я" * 2000)["status"], "ok")

    def test_redirect_is_reported_and_not_followed(self):
        for location in ("https://elsewhere.test/mcp", "http://[broken"):
            with self.subTest(location=location):
                peer = Mock(return_value=(302, {"Location": location}, ""))
                self.assertRefused(self.search(peer), "redirect_refused")
                self.assertEqual([call.args[0] for call in peer.call_args_list], [client.MCP_URL])


if __name__ == "__main__":
    unittest.main()
