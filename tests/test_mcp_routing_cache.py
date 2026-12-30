"""Modern routing-header validation and configurable result cache metadata."""

from __future__ import annotations

import base64
import json
import unittest

import test_mcp_protocol as base

from mcp_protocol import parse_cache_config

LIST_METHODS = ("tools/list", "prompts/list", "resources/list", "resources/templates/list")
CACHE_METHODS = (*LIST_METHODS, "resources/read")
URI = "test://café"


def encoded(value: str) -> str:
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


class RoutingAndCacheTests(base.ProtocolAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = base.IsolatedServer(authenticated=True, fixtures=True)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def ok(self, response):
        status, _, body = response
        self.assertEqual(status, 200, body)
        self.assertNotIn("error", body)
        return body["result"]

    def cache_request(self, method, *, modern=True, **params):
        if method == "resources/read":
            params["uri"] = URI
        if modern:
            headers = {"Mcp-Name": encoded(URI)} if method == "resources/read" else {}
            return self.post(base.envelope(method, **params), headers=headers)
        return self.post(base.legacy(method, **params), version="2025-11-25")

    def test_matching_method_and_name_headers(self):
        for method in LIST_METHODS:
            with self.subTest(method=method):
                self.ok(self.post(base.envelope(method), headers={"Mcp-Method": method}))
        self.ok(self.post(
            base.envelope("tools/call", name="system_info", arguments={}),
            headers={"Mcp-Method": "tools/call", "Mcp-Name": "system_info"},
        ))
        self.ok(self.post(
            base.envelope("tools/call", name="system_info", arguments={}),
            headers={"Mcp-Name": encoded("system_info")},
        ))
        self.ok(self.post(
            base.envelope("prompts/get", name="fixture-prompt"),
            headers={"Mcp-Name": "fixture-prompt"},
        ))
        result = self.ok(self.cache_request("resources/read"))
        self.assertEqual(result["contents"][0]["text"], "fixture content")

    def test_required_and_conflicting_routing_headers(self):
        target = self.srv.home / "routing-must-not-write.txt"
        call = base.envelope(
            "tools/call", name="write_file",
            arguments={"path": str(target), "content": "unexpected"},
        )
        for headers in (
            {"Mcp-Method": None, "Mcp-Name": None},
            {"Mcp-Method": None},
            {"Mcp-Method": ""},
            {"Mcp-Method": "TOOLS/CALL"},
            {"Mcp-Method": "tools/list"},
            {"Mcp-Name": None},
            {"Mcp-Name": ""},
            {"Mcp-Name": "read_file"},
            {"Mcp-Name": "=?base64?!!!?="},
        ):
            with self.subTest(headers=headers):
                self.assert_rpc_error(self.post(call, headers=headers), -32020)
        self.assertFalse(target.exists())

        for method, params in (
            ("prompts/get", {"name": "fixture-prompt"}),
            ("resources/read", {"uri": URI}),
        ):
            for value in (None, "different"):
                with self.subTest(method=method, value=value):
                    error = self.assert_rpc_error(
                        self.post(base.envelope(method, **params), headers={"Mcp-Name": value}), -32020
                    )
                    self.assertIn("mcp-name", error["message"].lower())
        self.assert_rpc_error(
            self.post(base.envelope("tools/call", arguments={}), headers={"Mcp-Name": "system_info"}),
            -32020,
        )

    def test_duplicate_and_inapplicable_headers(self):
        call = base.envelope("tools/call", name="system_info", arguments={})
        for name, value in (
            ("Mcp-Method", "tools/call"),
            ("mcp-method", "tools/list"),
            ("Mcp-Name", "system_info"),
            ("mcp-name", "write_file"),
        ):
            with self.subTest(name=name, value=value):
                self.assert_rpc_error(self.post(call, extra_headers=[(name, value)]), -32020)
        for method in (*LIST_METHODS, "server/discover"):
            for value in ("", "system_info"):
                with self.subTest(method=method, value=value):
                    error = self.assert_rpc_error(
                        self.post(base.envelope(method, name="system_info"), headers={"Mcp-Name": value}),
                        -32020,
                    )
                    self.assertIn("not applicable", error["message"])

    def test_batches_and_notifications(self):
        for headers in ({}, {"Mcp-Method": "tools/list"}, {"Mcp-Method": "tools/list", "Mcp-Name": "x"}):
            self.assert_rpc_error(
                self.post([base.envelope("tools/list")], headers=headers), -32600, request_id=None
            )
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        for headers in ({}, {"Mcp-Method": None}, {"Mcp-Method": "notifications/initialized"}):
            status, _, body = self.post(notification, headers=headers)
            self.assertEqual(status, 202, body)
        for headers in (
            {"Mcp-Method": "tools/list"},
            {"Mcp-Name": "x"},
            {"Mcp-Method": None, "Mcp-Name": "x"},
        ):
            with self.subTest(headers=headers):
                self.assert_rpc_error(self.post(notification, headers=headers), -32020, request_id=None)
        self.assert_rpc_error(
            self.post(notification, extra_headers=[("Mcp-Method", "notifications/initialized")]),
            -32020, request_id=None,
        )

    def test_legacy_routing_headers_and_results_are_unchanged(self):
        expected = self.post(base.legacy(), version="2025-11-25")
        self.ok(expected)
        for version in (None, *base.LEGACY):
            with self.subTest(version=version):
                baseline = self.ok(self.post(base.legacy(), version=version))
                actual = self.ok(self.post(
                    base.legacy(), version=version,
                    headers={"Mcp-Method": "different", "Mcp-Name": "different"},
                ))
                self.assertEqual(actual, baseline)
                for method in CACHE_METHODS:
                    params = {"uri": URI} if method == "resources/read" else {}
                    result = self.ok(self.post(base.legacy(method, **params), version=version))
                    self.assertNotIn("ttlMs", result)
                    self.assertNotIn("cacheScope", result)

    def test_authentication_precedes_routing_validation(self):
        payloads = [
            base.envelope("tools/list"),
            [base.envelope("tools/list")],
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ]
        for payload in payloads:
            for credentials in ({}, {"Authorization": "Bearer invalid"}):
                status, headers, body = self.post(
                    payload,
                    auth=credentials,
                    headers={"Mcp-Method": None, "Mcp-Name": "private-target"},
                )
                self.assertEqual(status, 401, body)
                self.assertIn("Bearer", headers.get("www-authenticate", ""))
                text = json.dumps(body).lower()
                for secret in ("mcp-name", "mcp-method", "private-target", "ttlms", "cachescope"):
                    self.assertNotIn(secret, text)

    def test_default_cache_metadata_and_noncacheable_results(self):
        for method in CACHE_METHODS:
            with self.subTest(method=method):
                response = self.cache_request(method)
                result = self.ok(response)
                self.assertIs(type(result["ttlMs"]), int)
                self.assertEqual(result["ttlMs"], 0)
                self.assertEqual(result["cacheScope"], "private")
                self.assertGreater(int(response[1]["content-length"]), 0)
        call = self.ok(self.post(base.envelope("tools/call", name="system_info", arguments={})))
        self.assertNotIn("ttlMs", call)
        self.assertNotIn("cacheScope", call)
        status, _, body = self.post(
            base.envelope("resources/read", uri="test://missing"),
            headers={"Mcp-Name": "test://missing"},
        )
        self.assertEqual(status, 200, body)
        self.assertIn("error", body)
        self.assertNotIn("result", body)


class ConfiguredCacheTests(base.ProtocolAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = base.IsolatedServer(
            authenticated=True,
            fixtures=True,
            cache={
                "ttlMs": 1500,
                "cacheScope": "private",
                "methods": {
                    "tools/list": {"ttlMs": 5000, "cacheScope": "public"},
                    "resources/read": {"ttlMs": 250},
                },
            },
        )

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def test_configured_values_override_sdk_defaults(self):
        for method in CACHE_METHODS:
            with self.subTest(method=method):
                params = {"uri": URI} if method == "resources/read" else {}
                headers = {"Mcp-Name": encoded(URI)} if method == "resources/read" else {}
                status, response_headers, body = self.post(base.envelope(method, **params), headers=headers)
                self.assertEqual(status, 200, body)
                result = body["result"]
                expected_ttl = {"tools/list": 5000, "resources/read": 250}.get(method, 1500)
                self.assertEqual(result["ttlMs"], expected_ttl)
                self.assertEqual(result["cacheScope"], "public" if method == "tools/list" else "private")
                wire = json.dumps(body, separators=(",", ":")).encode()
                self.assertEqual(int(response_headers["content-length"]), len(wire))

                status, _, old = self.post(base.legacy(method, **params), version="2025-11-25")
                self.assertEqual(status, 200, old)
                self.assertNotIn("ttlMs", old["result"])
                self.assertNotIn("cacheScope", old["result"])

    def test_multi_round_trip_retry_is_not_cached(self):
        status, _, body = self.post(
            base.envelope("resources/read", uri=URI, inputResponses={}),
            headers={"Mcp-Name": encoded(URI)},
        )
        self.assertEqual(status, 200, body)
        self.assertNotIn("error", body)
        self.assertEqual(body["result"]["ttlMs"], 0)
        self.assertEqual(body["result"]["cacheScope"], "private")


class CacheConfigurationTests(unittest.TestCase):
    def test_defaults_and_global_public_opt_in(self):
        defaults = parse_cache_config({})
        self.assertEqual(set(defaults), set(CACHE_METHODS))
        for value in defaults.values():
            self.assertEqual(value, {"ttlMs": 0, "cacheScope": "private"})
        for value in parse_cache_config({"ttlMs": 10, "cacheScope": "public"}).values():
            self.assertEqual(value, {"ttlMs": 10, "cacheScope": "public"})

    def test_invalid_configuration_is_rejected(self):
        invalid = [
            None, [], "cache",
            {"ttlMs": -1}, {"ttlMs": 1.5}, {"ttlMs": True}, {"ttlMs": "10"}, {"ttlMs": None},
            {"cacheScope": "shared"}, {"cacheScope": "user"}, {"cacheScope": []},
            {"ttl": 10}, {"methods": []},
            {"methods": {"tools/call": {"ttlMs": 1}}},
            {"methods": {"tools/list": None}},
            {"methods": {"tools/list": {"ttlMs": -2}}},
        ]
        for config in invalid:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    parse_cache_config(config)

    def test_invalid_configuration_prevents_server_startup(self):
        server = None
        try:
            with self.assertRaisesRegex(RuntimeError, "cache.ttlMs must be a non-negative integer"):
                server = base.IsolatedServer(authenticated=True, cache={"ttlMs": -1})
        finally:
            if server is not None:
                server.close()


if __name__ == "__main__":
    unittest.main()
