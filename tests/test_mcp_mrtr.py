"""Multi Round-Trip Requests (MCP 2026-07-28) through the ask_user tool."""

from __future__ import annotations

import copy
import types
import unittest

import test_mcp_protocol as base

import api_auth
import mcp_mrtr

CAPS = {"elicitation": {}, "roots": {}}
QUESTION = "Which environment should I deploy to?"
CHOICES = ["staging", "production"]


def ask(arguments, *, caps=CAPS, request_id="req-1", **params):
    payload = base.envelope("tools/call", name="ask_user", arguments=arguments)
    payload["id"] = request_id
    payload["params"]["_meta"][base.CAPS_KEY] = copy.deepcopy(caps)
    payload["params"].update(params)
    return payload


def accept(answer):
    return {"action": "accept", "content": {"answer": answer}}


class MrtrTests(base.ProtocolAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = base.IsolatedServer(authenticated=True, extra_keys=1)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def result(self, response):
        status, headers, body = response
        self.assertEqual(status, 200, body)
        self.assertNotIn("error", body)
        self.assertNotIn("mcp-session-id", headers)
        return body["result"]

    def input_required(self, response, keys):
        result = self.result(response)
        self.assertEqual(result["resultType"], "input_required", result)
        self.assertEqual(set(result["inputRequests"]), set(keys))
        self.assertIsInstance(result["requestState"], str)
        self.assertNotIn("content", result)
        self.assertNotIn("ttlMs", result)
        self.assertNotIn("cacheScope", result)
        return result

    def complete(self, response):
        result = self.result(response)
        self.assertEqual(result["resultType"], "complete", result)
        self.assertFalse(result["isError"])
        return result["structuredContent"]

    def start(self, arguments, keys=("answer",)):
        return self.input_required(self.post(ask(arguments)), keys)

    def retry(self, arguments, state, responses, request_id="req-2", **kwargs):
        return self.post(
            ask(arguments, request_id=request_id, requestState=state, inputResponses=responses, **kwargs)
        )

    def test_tool_is_listed_for_modern_clients(self):
        tools = self.result(self.post(base.envelope("tools/list")))["tools"]
        tool = next(t for t in tools if t["name"] == "ask_user")
        self.assertEqual(tool["inputSchema"]["required"], ["question"])
        self.assertTrue({"question", "choices", "include_roots"} <= set(tool["inputSchema"]["properties"]))

    def test_elicitation_round_trip(self):
        args = {"question": QUESTION, "choices": CHOICES}
        first = self.start(args)
        request = first["inputRequests"]["answer"]
        self.assertEqual(request["method"], "elicitation/create")
        self.assertEqual(request["params"]["mode"], "form")
        self.assertEqual(request["params"]["message"], QUESTION)
        schema = request["params"]["requestedSchema"]
        self.assertEqual(schema["required"], ["answer"])
        self.assertEqual(schema["properties"]["answer"]["enum"], CHOICES)
        # requestState is sealed: opaque, versioned, and does not reveal the question.
        state = first["requestState"]
        self.assertTrue(state.startswith("v1."))
        self.assertNotIn("deploy", state)
        self.assertNotIn("answer", state)

        done = self.complete(self.retry(args, state, {"answer": accept("staging")}))
        self.assertEqual(done, {"ok": True, "action": "accept", "answer": "staging", "rounds": 2})

    def test_multiple_requests_partial_answers_and_unknown_keys(self):
        args = {"question": QUESTION, "include_roots": True}
        first = self.start(args, keys=("answer", "roots"))
        self.assertEqual(first["inputRequests"]["roots"], {"method": "roots/list", "params": {}})
        self.assertNotIn("enum", first["inputRequests"]["answer"]["params"]["requestedSchema"]["properties"]["answer"])

        # A partial answer is kept in the sealed state; only the missing input is asked again.
        second = self.input_required(
            self.retry(args, first["requestState"], {"answer": accept("free text")}), ("roots",)
        )
        self.assertNotEqual(second["requestState"], first["requestState"])

        # Keys the server did not ask for are ignored, as the spec requires.
        done = self.complete(self.retry(
            args, second["requestState"],
            {"roots": {"roots": [{"uri": "file:///work", "name": "work"}]}, "surprise": {"action": "cancel"}},
            request_id="req-3",
        ))
        self.assertEqual(done, {
            "ok": True, "action": "accept", "answer": "free text",
            "roots": [{"uri": "file:///work", "name": "work"}], "rounds": 3,
        })

    def test_decline_and_cancel_complete_without_answer(self):
        args = {"question": QUESTION, "include_roots": True}
        for action in ("decline", "cancel"):
            with self.subTest(action=action):
                first = self.start(args, keys=("answer", "roots"))
                done = self.complete(self.retry(args, first["requestState"], {"answer": {"action": action}}))
                self.assertEqual(done, {"ok": True, "action": action, "rounds": 2})

    def test_missing_responses_are_requested_again_up_to_limit(self):
        args = {"question": QUESTION}
        state = self.start(args)["requestState"]
        for round_ in range(2, mcp_mrtr.MAX_ROUNDS + 1):
            again = self.input_required(self.retry(args, state, {}, request_id=f"req-{round_}"), ("answer",))
            state = again["requestState"]
        final = self.complete(self.retry(args, state, {}, request_id="req-last"))
        self.assertFalse(final["ok"])
        self.assertIn("not provided", final["error"])

    def test_malformed_input_responses_are_invalid_params(self):
        args = {"question": QUESTION, "choices": CHOICES}
        state = self.start(args)["requestState"]
        sdk_rejected = ("not-an-object", ["answer"], {"answer": 5}, {"answer": None},
                        {"answer": {"action": "maybe"}},
                        {"answer": {"action": "accept", "content": {"answer": {"nested": 1}}}})
        for responses in sdk_rejected:
            with self.subTest(responses=responses):
                self.assert_rpc_error(self.retry(args, state, responses, request_id="req-1"), -32602, status=200)
        server_rejected = (
            ({"answer": {"roots": []}}, "expected an ElicitResult"),
            ({"answer": {"action": "accept"}}, "content.answer"),
            ({"answer": {"action": "accept", "content": {}}}, "content.answer"),
            ({"answer": accept(42)}, "must be a string"),
            ({"answer": accept("qa")}, "offered choices"),
            ({"answer": accept("x" * (mcp_mrtr.MAX_ANSWER_CHARS + 1))}, "at most"),
        )
        for responses, detail in server_rejected:
            with self.subTest(responses=str(responses)[:80]):
                error = self.assert_rpc_error(self.retry(args, state, responses, request_id="req-1"), -32602, status=200)
                self.assertEqual(error["message"], "Invalid inputResponses")
                self.assertEqual(error["data"]["reason"], "invalid_input_responses")
                self.assertEqual(error["data"]["key"], "answer")
                self.assertIn(detail, error["data"]["detail"])
        roots_args = {"question": QUESTION, "include_roots": True}
        roots_state = self.start(roots_args, keys=("answer", "roots"))["requestState"]
        error = self.assert_rpc_error(
            self.retry(roots_args, roots_state, {"roots": accept("x")}, request_id="req-1"), -32602, status=200
        )
        self.assertEqual(error["data"]["key"], "roots")
        # The state stays usable after a rejected retry.
        self.complete(self.retry(args, state, {"answer": accept("production")}))

    def test_request_state_is_integrity_protected_and_bound(self):
        args = {"question": QUESTION}
        state = self.start(args)["requestState"]
        tampered = state[:-4] + ("AAAA" if not state.endswith("AAAA") else "BBBB")
        cases = (
            ("tampered", ask(args, requestState=tampered, inputResponses={"answer": accept("x")})),
            ("garbage", ask(args, requestState="not-a-token", inputResponses={})),
            ("other arguments", ask({"question": "Different?"}, requestState=state, inputResponses={})),
            ("other tool", self._other_tool_with_state(state)),
        )
        for label, payload in cases:
            with self.subTest(case=label):
                error = self.assert_rpc_error(self.post(payload), -32602, status=200)
                self.assertEqual(error["message"], "Invalid or expired requestState")

    def test_request_state_is_bound_to_the_api_key(self):
        args = {"question": QUESTION}
        state = self.start(args)["requestState"]
        retry = ask(args, request_id="req-2", requestState=state, inputResponses={"answer": accept("x")})
        other = {"Authorization": f"Bearer {self.srv.extra_keys[0]}"}
        error = self.assert_rpc_error(self.post(retry, auth=other), -32602, status=200, request_id="req-2")
        self.assertEqual(error["message"], "Invalid or expired requestState")
        # The X-API-Key form of the same key is the same principal.
        done = self.complete(self.post(retry, auth={"X-API-Key": self.srv.key}))
        self.assertEqual(done["answer"], "x")

    def _other_tool_with_state(self, state):
        payload = base.envelope("tools/call", name="system_info", arguments={}, requestState=state)
        return payload

    def test_input_responses_without_state_start_a_new_round(self):
        args = {"question": QUESTION}
        self.input_required(self.post(ask(args, inputResponses={"answer": accept("forged")})), ("answer",))

    def test_capabilities_are_required_before_asking(self):
        cases = (
            ({}, {"question": QUESTION}, "elicitation"),
            ({"elicitation": {"url": {}}}, {"question": QUESTION}, "elicitation"),
            ({"elicitation": {}}, {"question": QUESTION, "include_roots": True}, "roots"),
        )
        for caps, args, word in cases:
            with self.subTest(caps=caps, args=args):
                result = self.complete(self.post(ask(args, caps=caps)))
                self.assertFalse(result["ok"])
                self.assertIn(word, result["error"])
        form_only = self.input_required(self.post(ask({"question": QUESTION}, caps={"elicitation": {"form": {}}})), ("answer",))
        self.assertIn("answer", form_only["inputRequests"])

    def test_invalid_arguments_are_tool_errors(self):
        for args in ({"question": ""}, {"question": QUESTION, "choices": []},
                     {"question": QUESTION, "choices": ["a", "a"]}, {"question": "x" * 5000}):
            with self.subTest(args=str(args)[:60]):
                result = self.complete(self.post(ask(args)))
                self.assertFalse(result["ok"])

    def test_non_mrtr_tools_ignore_input_responses(self):
        payload = base.envelope("tools/call", name="system_info", arguments={}, inputResponses={"x": accept("y")})
        result = self.result(self.post(payload))
        self.assertEqual(result["resultType"], "complete")
        self.assertFalse(result["isError"])

    def test_retries_keep_routing_header_validation(self):
        args = {"question": QUESTION}
        state = self.start(args)["requestState"]
        response = self.post(
            ask(args, requestState=state, inputResponses={"answer": accept("x")}),
            headers={"Mcp-Name": "system_info"},
        )
        self.assert_rpc_error(response, -32020)

    def test_legacy_clients_are_unchanged(self):
        status, _, body = self.post(base.legacy("tools/call", name="ask_user", arguments={"question": QUESTION}),
                                    version="2025-11-25")
        self.assertEqual(status, 200, body)
        result = body["result"]
        self.assertNotIn("resultType", result)
        self.assertNotIn("inputRequests", result)
        self.assertFalse(result["structuredContent"]["ok"])
        self.assertIn("2026-07-28", result["structuredContent"]["error"])
        # Modern-only inputResponses on a legacy request are ignored, as before.
        status, _, body = self.post(
            base.legacy("tools/call", name="system_info", arguments={}, inputResponses={"answer": accept("x")}),
            version="2025-11-25",
        )
        self.assertEqual(status, 200, body)
        self.assertNotIn("resultType", body["result"])
        self.assertTrue(body["result"]["structuredContent"]["ok"])
        # The SDK's request-state boundary verifies any requestState on every era;
        # this was already the case before MRTR was wired into a tool.
        self.assert_rpc_error(
            self.post(base.legacy("tools/call", name="system_info", arguments={}, requestState="v1.whatever"),
                      version="2025-11-25"),
            -32602, status=200, request_id=2,
        )

    def test_authentication_still_required(self):
        args = {"question": QUESTION}
        state = self.start(args)["requestState"]
        for payload in (ask(args), ask(args, requestState=state, inputResponses={"answer": accept("x")})):
            status, headers, _ = self.srv.request(payload)
            self.assertEqual(status, 401)
            self.assertIn("www-authenticate", headers)


class PrincipalBindingTests(unittest.TestCase):
    def ctx(self, headers):
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return types.SimpleNamespace(request=types.SimpleNamespace(headers=types.SimpleNamespace(raw=raw)))

    def test_state_is_bound_to_the_presented_api_key(self):
        a = mcp_mrtr.api_key_principal(self.ctx({"Authorization": "Bearer " + "a" * 43}))
        b = mcp_mrtr.api_key_principal(self.ctx({"Authorization": "Bearer " + "b" * 43}))
        x = mcp_mrtr.api_key_principal(self.ctx({"X-API-Key": "a" * 43}))
        self.assertEqual(a, "api-key:" + api_auth.hash_api_key("a" * 43))
        self.assertNotEqual(a, b)
        self.assertEqual(a, x)
        self.assertNotIn("a" * 43, a)
        self.assertIsNone(mcp_mrtr.api_key_principal(self.ctx({})))
        self.assertIsNone(mcp_mrtr.api_key_principal(types.SimpleNamespace(request=None)))

    def test_era_gate(self):
        self.assertTrue(mcp_mrtr.is_modern("2026-07-28"))
        for version in (*base.LEGACY, None):
            self.assertFalse(mcp_mrtr.is_modern(version))

    def test_state_decoder_rejects_foreign_shapes(self):
        good = mcp_mrtr.encode_state("ask_user", 1, ["answer"], {})
        self.assertEqual(mcp_mrtr.decode_state(good, "ask_user")["round"], 1)
        for bad in ("[]", "{", mcp_mrtr.encode_state("other", 1, ["answer"], {}),
                    mcp_mrtr.encode_state("ask_user", 0, ["answer"], {}),
                    mcp_mrtr.encode_state("ask_user", 1, ["sampling"], {}),
                    mcp_mrtr.encode_state("ask_user", 1, [], {})):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception) as cm:
                    mcp_mrtr.decode_state(bad, "ask_user")
                self.assertEqual(cm.exception.error.code, -32602)


if __name__ == "__main__":
    unittest.main()
