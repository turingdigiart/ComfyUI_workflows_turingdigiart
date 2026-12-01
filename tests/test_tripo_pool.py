"""Run with ComfyUI's Python and COMFYUI_ROOT set. All network traffic is mocked."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "nodes" / "tt-tripo"
sys.path.insert(0, os.environ["COMFYUI_ROOT"])
spec = importlib.util.spec_from_file_location("test_tripo_plugin", PLUGIN / "__init__.py")
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
with patch.object(sys, "argv", [sys.argv[0], "--cpu"]):
    spec.loader.exec_module(plugin)
nodes = sys.modules[spec.name + ".nodes"]
pool = sys.modules[spec.name + ".key_pool"]

BASE = "https://openapi.tripo3d.ai/v3"
TASK = "00000000-0000-0000-0000-000000000001"
CHILD = "00000000-0000-0000-0000-000000000002"
REFUSAL = {"code": 2010, "message": "Insufficient balance"}


def response(status, body):
    result = Mock(status_code=status)
    result.json.return_value = body
    return result


def accepted(task_id=TASK):
    return response(200, {"code": 0, "data": {"task_id": task_id}})


class TripoPoolTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "pool.json"
        self.local = self.root / "tripo.local.json"
        self.local.write_text(json.dumps({"api_key": "first", "key_pool_file": str(self.file)}))
        self.save_pool({"old-copy": "first", "second-alias": "second", "third-alias": "third"})
        self.enterContext(patch.dict(os.environ, {"TRIPO_API_KEY": "", "TRIPO_BASE_URL": "", "TRIPO_KEY_POOL_FILE": ""}))
        self.enterContext(patch.object(nodes, "PLUGIN_DIR", str(self.root)))
        self.enterContext(patch.object(nodes, "_tripo_outdir", return_value=str(self.root)))
        self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("live network blocked")))
        self.post = self.enterContext(patch.object(nodes.requests, "post"))
        self.get = self.enterContext(patch.object(nodes.requests, "get"))

    def save_pool(self, keys):
        self.file.write_text(json.dumps({"base_url": BASE, "keys": keys}))

    def submit(self, prompt="test"):
        return nodes.TTTripoSubmit().run(True, prompt, "v3.1", "", 10000, True, True, 0)

    def sent_keys(self, mock):
        return [call.kwargs["headers"]["Authorization"].split(" ", 1)[1] for call in mock.call_args_list]

    def test_fallback_and_sticky_current(self):
        self.post.side_effect = [response(403, REFUSAL), accepted(), accepted(CHILD)]
        self.assertEqual(self.submit()[0], TASK)
        self.assertEqual(self.submit()[0], CHILD)
        self.assertEqual(self.sent_keys(self.post), ["first", "second", "second"])
        self.assertTrue(all(call.kwargs["allow_redirects"] is False for call in self.post.call_args_list))

    def test_all_insufficient_is_task_specific_and_can_recover(self):
        self.post.side_effect = [response(403, REFUSAL)] * 3 + [accepted()]
        self.assertIn("TRIPO_POOL_INSUFFICIENT", self.submit()[0])
        self.assertEqual(self.sent_keys(self.post), ["first", "second", "third"])
        self.assertEqual(self.submit()[0], TASK)

    def test_exhaustion_reaches_workflow_output_without_more_requests(self):
        self.post.side_effect = [response(403, REFUSAL)] * 3
        error, _ = self.submit()
        chained, _ = nodes.TTTripoConvert().run(error, True, "FBX", False, 10000, 4096)
        fetched = nodes.TTTripoFetch().run(chained, 10, 1, 0)
        self.assertIn("TRIPO_POOL_INSUFFICIENT", fetched["ui"]["text"][0])
        self.assertEqual(self.post.call_count, 3)
        self.get.assert_not_called()

    def test_non_credit_errors_and_uncertain_outcomes_never_retry(self):
        for failure in [response(401, {"code": 2}), response(403, {"code": 4}),
                        response(429, {"code": 2010}), response(500, REFUSAL),
                        response(403, {**REFUSAL, "data": {"task_id": TASK}}),
                        response(307, {}), response(200, {"code": 3}),
                        response(200, {"code": 0}), nodes.requests.Timeout("timeout")]:
            with self.subTest(failure=failure):
                self.post.reset_mock()
                self.post.side_effect = [failure]
                result = self.submit()[0]
                self.assertTrue(result.startswith("ERROR:"))
                self.assertNotIn("TRIPO_POOL_INSUFFICIENT", result)
                self.assertEqual(self.post.call_count, 1)

    def test_explicit_override_and_monitor(self):
        with patch.dict(os.environ, {"TRIPO_API_KEY": "selected"}):
            self.assertEqual(nodes._load_config()["credentials"], {"override": "selected"})
            self.assertEqual(list(pool.load_settings(self.root, honor_override=False)["credentials"].values()),
                             ["first", "second", "third"])
            self.post.side_effect = [response(403, REFUSAL)]
            self.assertIn("TRIPO_OVERRIDE_INSUFFICIENT", self.submit()[0])
            self.assertEqual(self.sent_keys(self.post), ["selected"])

    def test_foreign_region_and_custom_base_do_not_receive_synced_keys(self):
        for base in ("https://other.invalid/v3", "https://openapi.tripo3d.com/v3"):
            with patch.dict(os.environ, {"TRIPO_BASE_URL": base}):
                self.assertEqual(nodes._load_config()["credentials"], {"default": "first"})
                with self.assertRaises(ValueError):
                    pool.load_settings(self.root, honor_override=False)

    def test_disabled_workflow_and_explicit_override_ignore_unavailable_pool(self):
        self.file.unlink()
        result = nodes.TTTripoConvert().run(TASK, False, "FBX", False, 10000, 4096)
        self.assertEqual(result[0], TASK)
        self.assertEqual(self.post.call_count, 0)
        with patch.dict(os.environ, {"TRIPO_API_KEY": "selected"}):
            self.assertEqual(nodes._load_config()["api_key"], "selected")
            self.local.write_text("{")
            self.assertEqual(nodes._load_config()["api_key"], "selected")

    def test_durable_task_ownership_and_bound_insufficiency(self):
        self.post.side_effect = [response(403, REFUSAL), accepted(), response(403, REFUSAL)]
        self.assertEqual(self.submit()[0], TASK)
        self.get.return_value = response(200, {"code": 0, "data": {"status": "success"}})
        fetched = nodes.TTTripoFetch().run(TASK, 10, 1, 0)
        self.assertIn("success", fetched["result"][2])
        self.assertEqual(self.sent_keys(self.get), ["second"])
        ret = nodes.TTTripoConvert().run(TASK, True, "FBX", False, 10000, 4096)
        self.assertIn("TRIPO_OWNER_INSUFFICIENT", ret[0])
        self.assertEqual(self.sent_keys(self.post), ["first", "second", "second"])
        self.save_pool({"replacement": "different"})
        ret = nodes.TTTripoConvert().run(TASK, True, "FBX", False, 10000, 4096)
        self.assertIn("TRIPO_OWNER_UNAVAILABLE", ret[0])
        self.assertEqual(self.post.call_count, 3)

    def test_unknown_legacy_reference_uses_default_without_rotation(self):
        self.post.side_effect = [response(403, REFUSAL), accepted(), response(403, REFUSAL)]
        self.submit()
        ret = nodes.TTTripoConvert().run(CHILD, True, "FBX", False, 10000, 4096)
        self.assertIn("TRIPO_OWNER_INSUFFICIENT", ret[0])
        self.assertEqual(self.sent_keys(self.post), ["first", "second", "first"])

    def test_each_account_receives_fresh_multiview_tokens(self):
        owners = {}
        submissions = []

        def transport(url, **request):
            key = request["headers"]["Authorization"].split()[1]
            self.assertIs(request["allow_redirects"], False)
            if url.endswith("/files"):
                token = "file_token_" + str(len(owners))
                owners[token] = key
                return response(200, {"code": 0, "data": {"file_token": token}})
            inputs = request["json"]["inputs"]
            submissions.append((key, inputs))
            self.assertEqual([list(view.keys())[0] for view in inputs], ["front", "left"])
            self.assertTrue(all(owners[list(view.values())[0]] == key for view in inputs))
            return response(403, REFUSAL) if key == "first" else accepted()

        self.post.side_effect = transport
        images = nodes.torch.zeros((2, 2, 2, 3))
        ret = nodes.TTTripoMultiviewTo3D().run(images, True, "v3.1", 10000, True, True, "default")
        self.assertEqual(ret[0], TASK)
        self.assertEqual([v[0] for v in submissions], ["first", "second"])
        self.assertEqual(len(owners), 4)

    def test_redirected_upload_stops_before_submitting(self):
        self.post.return_value = response(307, {})
        ret = nodes.TTTripoImageTo3D().run(nodes.torch.zeros((1, 2, 2, 3)), True, "v3.1", 10000,
                                          True, True, "original_image", "default", False)
        self.assertIn("重定向", ret[0])
        self.assertEqual(self.post.call_count, 1)
        self.assertIs(self.post.call_args.kwargs["allow_redirects"], False)

    def test_rig_check_returns_token_owned_by_successful_account(self):
        model = self.root / "example.glb"
        model.write_bytes(b"fixture")
        self.post.side_effect = [response(200, {"code": 0, "data": {"file_token": "file_first"}}),
                                 response(403, REFUSAL), response(200, {"code": 0, "data": {"file_token": "file_second"}}),
                                 accepted(), accepted(CHILD)]
        self.get.return_value = response(200, {"code": 0, "data": {"status": "success", "output": {"riggable": True}}})
        token, _ = nodes.TTTripoRigCheck().run("", True, str(model), 10, 1)
        self.assertEqual(token, "file_second")
        self.assertEqual(self.sent_keys(self.get), ["second"])
        result = nodes.TTTripoRig().run(token, True, "v3.0-20260909", "biped", "mixamo", "glb", "")
        self.assertEqual(result[0], CHILD)
        self.assertEqual(self.post.call_args.kwargs["json"]["input"], "file_second")
        self.assertEqual(self.sent_keys(self.post), ["first", "first", "second", "second", "second"])

    def test_concurrent_successful_submissions_remain_bound(self):
        file = self.root / "parallel.sqlite"
        cfg = nodes._load_config()
        def run(i):
            resource = "external-" + str(i)
            key = "first" if i % 2 else "second"
            override = dict(cfg, credentials={"override": key})
            pool.route_request(override, file, [], lambda _: (None, [resource]), is_submission=True)
            actual = pool.route_request(cfg, file, [resource], lambda found: (found, []), is_submission=False)
            self.assertEqual(actual, key)
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(run, range(12)))

    def complete(self, balances, *, cost=30, status="success", task=TASK):
        probed = []
        def get(url, **kwargs):
            if url.endswith("/tasks/" + task):
                return response(200, {"code": 0, "data": {"status": status, "credits_consumed": cost}})
            self.assertEqual(url, BASE + "/account/balance")
            self.assertIs(kwargs["allow_redirects"], False)
            key = kwargs["headers"]["Authorization"].split()[1]
            probed.append(key)
            balance = balances[key]
            if isinstance(balance, Exception):
                raise balance
            return response(200, {"code": 0, "data": balance})
        self.get.side_effect = get
        ret = nodes.TTTripoFetch().run(task, 1, 1, 0)
        return ret["result"][2], probed

    def test_last_charge_reports_true_zero_once_no_repeated_reads(self):
        self.post.side_effect = [response(403, REFUSAL), accepted()]
        self.assertEqual(self.submit()[0], TASK)
        balances = dict.fromkeys(["first", "second", "third"], {"balance": "0.00", "frozen": 0})
        message, probed = self.complete(balances)
        self.assertIn("success", message)
        self.assertIn("TRIPO_POOL_EMPTY", message)
        self.assertEqual(probed, ["second", "first", "third"])
        self.assertEqual(self.complete(balances)[1], [])
        self.assertEqual(self.post.call_count, 2)

    def test_positive_frozen_unknown_or_failed_balance_never_reports_empty(self):
        cases = [({"balance": 2, "frozen": 0}, False), ({"balance": 0, "frozen": 1}, False),
                 ({"balance": 0}, False), ({"balance": "NaN", "frozen": 0}, False),
                 (nodes.requests.Timeout(), False), ({"balance": 0, "frozen": 4}, True)]
        for index, (value, later) in enumerate(cases):
            with self.subTest(value=value, later=later):
                balances = {"first": {"balance": 0, "frozen": 0} if later else value, "second": value}
                status, probed = self.complete(balances, task=TASK[:-1] + str(index))
                self.assertIn("success", status)
                self.assertNotIn("TRIPO_POOL_EMPTY", status)
                self.assertEqual(probed, ["first", "second"] if later else ["first"])

    def test_explicit_selection_does_not_mean_entire_pool_is_empty(self):
        with patch.dict(os.environ, {"TRIPO_API_KEY": "second"}):
            status, probed = self.complete({"second": {"balance": 0, "frozen": 0},
                                            "first": {"balance": 3, "frozen": 0}})
            self.assertEqual(probed, ["second", "first"])
            self.assertNotIn("TRIPO_POOL_EMPTY", status)

    def test_free_failed_and_unknown_cost_do_not_read_balance(self):
        for cost, terminal in [(0, "success"), (None, "success"), (30, "failed")]:
            self.assertEqual(self.complete({}, cost=cost, status=terminal)[1], [])


if __name__ == "__main__":
    unittest.main()
