"""End-to-end tests: the guard runs against a local stub node. No endpoint needed.

The tests share one guard process and run in name order (test_1 ... test_8):
later tests rely on the counters left by earlier ones.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STUB_PORT, GUARD_PORT = 18911, 18912
GUARD = f"http://127.0.0.1:{GUARD_PORT}"
SECRET = "secret-token-for-tests"
seen = []                                   # methods the stub node received
seen_headers = []                           # header names the stub node received


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calls = body if isinstance(body, list) else [body]
        seen.extend(c.get("method") for c in calls)
        seen_headers.extend(k.lower() for k in self.headers.keys())
        out = [{"jsonrpc": "2.0", "id": c.get("id"), "result": 1} for c in calls]
        data = json.dumps(out if isinstance(body, list) else out[0]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def post(payload, client=None):
    headers = {"Content-Type": "application/json"}
    if client is not None:
        headers["X-Guard-Client"] = client
    req = urllib.request.Request(GUARD, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read()), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), dict(e.headers)


def get(path):
    with urllib.request.urlopen(GUARD + path, timeout=5) as r:
        return r.read().decode()


def call(method, call_id=1):
    return {"jsonrpc": "2.0", "id": call_id, "method": method}


class GuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = HTTPServer(("127.0.0.1", STUB_PORT), Stub)
        threading.Thread(target=cls.stub.serve_forever, daemon=True).start()
        cls.dir = tempfile.TemporaryDirectory()
        cls.limits = os.path.join(cls.dir.name, "limits.json")
        cls.units = os.path.join(cls.dir.name, "units.json")
        cls.write(cls.limits, {"default": {}, "methods": {
            "getBlock": {"daily": 2}, "getSlot": {"rps": 1}}})
        env = dict(os.environ, UPSTREAM_URL=f"http://127.0.0.1:{STUB_PORT}/{SECRET}",
                   GUARD_PORT=str(GUARD_PORT), LIMITS_FILE=cls.limits, UNITS_FILE=cls.units)
        cls.log = open(os.path.join(cls.dir.name, "guard.log"), "w+")
        cls.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "guard.py")],
                                    cwd=cls.dir.name, env=env, stdout=cls.log, stderr=cls.log)
        for _ in range(50):
            try:
                get("/_report")
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        cls.stub.shutdown()
        cls.log.close()
        cls.dir.cleanup()

    @staticmethod
    def write(path, obj):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def test_1_daily_limit_blocks_only_that_method(self):
        self.assertEqual(post(call("getBlock"))[0], 200)
        self.assertEqual(post(call("getBlock"))[0], 200)
        status, body, _ = post(call("getBlock", 7))
        self.assertEqual(status, 403)                       # retrying will not help
        self.assertEqual(body["id"], 7)
        self.assertEqual(body["error"]["code"], -32005)
        self.assertEqual(body["error"]["data"]["limit"], "daily")
        self.assertEqual(body["error"]["data"]["source"], "rpc-method-guard")
        self.assertEqual(post(call("getHealth"))[0], 200)   # other methods still pass

    def test_2_rps_limit_returns_429_with_retry_after(self):
        self.assertEqual(post(call("getSlot"))[0], 200)
        status, body, headers = post(call("getSlot"))
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "1")
        self.assertEqual(body["error"]["data"]["limit"], "rps")

    def test_3_batch_keeps_order_and_never_forwards_bad_items(self):
        before = len(seen)
        status, body, _ = post([call("getHealth", 1), call("getBlock", 2), {"bad": 1}])
        self.assertEqual(status, 200)
        self.assertEqual([b.get("id") for b in body], [1, 2, None])
        self.assertIn("result", body[0])
        self.assertEqual(body[1]["error"]["code"], -32005)   # getBlock is over its daily limit
        self.assertEqual(body[2]["error"]["code"], -32600)
        self.assertEqual(seen[before:], ["getHealth"])       # only the allowed call reached the node

    def test_4_broken_json_is_a_parse_error(self):
        req = urllib.request.Request(GUARD, data=b"{oops", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(json.loads(ctx.exception.read())["error"]["code"], -32700)

    def test_5_limit_change_applies_without_restart(self):
        self.write(self.limits, {"default": {}, "methods": {"getBlock": {"daily": 100}}})
        self.assertEqual(post(call("getBlock"))[0], 200)

    def test_6_unit_budget_warns_then_stops(self):
        self.write(self.units, {"chain_multiplier": 10, "method_multipliers": {"trace_*": 2},
                                "budget": {"units": 50, "period": "session", "warn_at": 0.8}})
        self.assertEqual(post(call("eth_blockNumber"))[2].get("X-Guard-Budget-State"), "ok")   # 10 of 50
        self.assertEqual(post(call("trace_block"))[0], 200)                                     # 30 of 50
        self.assertEqual(post(call("eth_chainId"))[2].get("X-Guard-Budget-State"), "warning")  # 40 of 50
        before = len(seen)
        status, body, _ = post(call("trace_block"))          # needs 20, only 10 left
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["data"]["limit"], "budget")
        self.assertEqual(len(seen), before)                  # a blocked call costs nothing
        budget = json.loads(get("/_budget"))
        self.assertEqual((budget["units_spent"], budget["remaining"]), (40, 10))

    def test_7_report_counts_and_endpoint_stays_hidden(self):
        csv_text = get("/_report.csv")
        self.assertTrue(csv_text.startswith("method,allowed,"))
        self.assertIn("getBlock", csv_text)
        self.log.flush()
        self.log.seek(0)
        self.assertNotIn(SECRET, self.log.read() + csv_text + get("/_report"))

    def test_8_report_shows_who_spent_the_units(self):
        self.write(self.units, {"chain_multiplier": 10, "method_multipliers": {"trace_*": 2},
                                "budget": {"units": 1000, "period": "session", "warn_at": 0.8}})
        for _ in range(3):
            self.assertEqual(post(call("eth_call"), client="billing-service")[0], 200)     # 3 x 10 units
        self.assertEqual(post(call("trace_block"), client="research-agent")[0], 200)       # 20 units
        self.assertEqual(post([call("trace_block", 1), call("eth_call", 2)],
                              client="research-agent")[0], 200)                            # 20 + 10 units
        self.write(self.limits, {"default": {}, "methods": {"eth_getLogs": {"daily": 0}}})
        self.assertEqual(post(call("eth_getLogs"), client="research-agent")[0], 403)       # method is switched off
        self.assertEqual(post(call("eth_call"), client="bad name; <script>")[0], 200)      # unsafe characters are dropped

        by_name = {c["client"]: c for c in json.loads(get("/_report"))["clients"]}
        agent, service = by_name["research-agent"], by_name["billing-service"]
        self.assertEqual((agent["allowed"], agent["units"], agent["blocked"]), (3, 50, 1))
        self.assertEqual(agent["top_method"], "trace_block")
        self.assertEqual((service["allowed"], service["units"], service["blocked"]), (3, 30, 0))
        self.assertIn("unlabeled", by_name)                    # calls from the earlier tests had no label
        self.assertIn("badnamescript", by_name)
        self.assertGreater(agent["share_of_units"], service["share_of_units"])
        self.assertNotIn("x-guard-client", seen_headers)       # the label is not sent to the node


if __name__ == "__main__":
    unittest.main()
