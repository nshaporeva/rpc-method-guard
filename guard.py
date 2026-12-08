#!/usr/bin/env python3
"""rpc-method-guard: a small local proxy that sits in front of a blockchain RPC node.

It counts JSON-RPC requests per method, enforces per-method limits
(requests per second and requests per day) and reports where the quota went.

Standard library only. The upstream URL is read from the UPSTREAM_URL
environment variable and is never printed or written to disk.
"""
import csv
import io
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("UPSTREAM_URL", "").strip()
PORT = int(os.environ.get("GUARD_PORT", "8787"))
LIMITS_FILE = os.environ.get("LIMITS_FILE", "limits.json")

lock = threading.Lock()
stats = defaultdict(lambda: {"allowed": 0, "blocked_rps": 0, "blocked_daily": 0,
                             "errors": 0, "latency_ms": 0.0, "last_blocked_by": ""})
recent = defaultdict(deque)          # method -> timestamps of the last second
daily = defaultdict(int)             # method -> allowed requests today (UTC)
state = {"day": None, "started": time.time()}
limits_cache = {"default": {}, "methods": {}, "warned": False, "loaded": False}


def warn_once(problem):
    if not limits_cache["warned"]:
        print(f"warning: {problem}, keeping the last valid limits", file=sys.stderr, flush=True)
        limits_cache["warned"] = True


def valid_rule(rule):
    """A rule is an object; rps and daily are numbers >= 0 or null."""
    return isinstance(rule, dict) and all(
        v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0)
        for v in (rule.get("rps"), rule.get("daily")))


def load_limits():
    """Read limits.json. If it was never there, use no limits. If it is broken,
    has a wrong structure or disappeared after a good read, keep the last valid limits."""
    try:
        with open(LIMITS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("limits file must be a JSON object")
        default = {} if data.get("default") is None else data["default"]
        methods = {} if data.get("methods") is None else data["methods"]
        if not valid_rule(default) or not isinstance(methods, dict) \
                or not all(valid_rule(r) for r in methods.values()):
            raise ValueError("wrong structure")
        limits_cache.update(default=default, methods=methods, warned=False, loaded=True)
    except FileNotFoundError:
        if limits_cache["loaded"]:                    # it was there before: keep its limits
            warn_once(f"{LIMITS_FILE} is missing")
    except (ValueError, OSError):
        warn_once(f"cannot use {LIMITS_FILE} (broken JSON or wrong structure)")
    return limits_cache["default"], limits_cache["methods"]


def limit_for(method):
    default, methods = load_limits()          # re-read so edits apply without restart
    rule = dict(default)
    rule.update(methods.get(method, {}))
    return rule.get("rps"), rule.get("daily")


def check(method):
    """Return None if the call is allowed, otherwise (reason, limit_value)."""
    rps, per_day = limit_for(method)
    now = time.time()
    today = datetime.now(timezone.utc).date().isoformat()
    with lock:
        if state["day"] != today:
            state["day"] = today
            daily.clear()
        window = recent[method]
        while window and now - window[0] >= 1.0:
            window.popleft()
        if per_day is not None and daily[method] >= per_day:
            stats[method]["blocked_daily"] += 1
            stats[method]["last_blocked_by"] = f"{per_day} per day"
            return "daily", per_day
        if rps is not None and len(window) >= rps:
            stats[method]["blocked_rps"] += 1
            stats[method]["last_blocked_by"] = f"{rps} per second"
            return "rps", rps
        window.append(now)
        daily[method] += 1
        stats[method]["allowed"] += 1
        return None


def rpc_error(call_id, code, message, data=None):
    err = {"code": code, "message": message,
           "data": dict(data or {}, source="rpc-method-guard")}   # tells guard errors from node errors
    return {"jsonrpc": "2.0", "id": call_id, "error": err}


def blocked_error(call, reason, value):
    unit = "requests per second" if reason == "rps" else "requests per day"
    return rpc_error(call.get("id"), -32005,
                     f"rpc-method-guard: limit for {call.get('method')} exceeded ({value} {unit})",
                     {"limit": reason, "value": value, "method": call.get("method")})


def forward(payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(UPSTREAM, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, rpc_error(None, e.code, "upstream error")       # do_POST sets the id
    except Exception as e:  # network errors: never include the upstream URL
        return 502, rpc_error(None, -32000, f"upstream unreachable: {type(e).__name__}")


def report():
    with lock:
        rows = []
        for method, s in sorted(stats.items(), key=lambda kv: -(kv[1]["allowed"] + kv[1]["blocked_rps"] + kv[1]["blocked_daily"])):
            rps, per_day = limit_for(method)
            avg = round(s["latency_ms"] / s["allowed"], 1) if s["allowed"] else 0
            rows.append({"method": method, "allowed": s["allowed"],
                         "blocked_rps": s["blocked_rps"], "blocked_daily": s["blocked_daily"],
                         "upstream_errors": s["errors"], "avg_latency_ms": avg,
                         "last_blocked_by": s["last_blocked_by"],
                         "current_limit_rps": rps, "current_limit_daily": per_day})
        total = sum(r["allowed"] for r in rows)
        blocked = sum(r["blocked_rps"] + r["blocked_daily"] for r in rows)
    for r in rows:
        r["share_of_allowed"] = round(100 * r["allowed"] / total, 1) if total else 0
    return {"since_utc": datetime.fromtimestamp(state["started"], timezone.utc).isoformat(timespec="seconds"),
            "forwarded_to_node": total, "blocked_by_guard": blocked, "methods": rows}


def report_csv():
    data = report()
    out = io.StringIO()
    fields = ["method", "allowed", "share_of_allowed", "blocked_rps", "blocked_daily",
              "upstream_errors", "avg_latency_ms", "last_blocked_by",
              "current_limit_rps", "current_limit_daily"]
    w = csv.DictWriter(out, fieldnames=fields)
    w.writeheader()
    for r in data["methods"]:
        w.writerow(r)
    return out.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):   # keep the console quiet
        pass

    def send_json(self, code, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/_report":
            self.send_json(200, report())
        elif self.path == "/_report.csv":
            body = report_csv().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_json(404, {"error": "use POST / for JSON-RPC, GET /_report or /_report.csv"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self.send_json(400, rpc_error(None, -32700, "Parse error"))
            return
        is_batch = isinstance(payload, list)
        if is_batch and not payload:                      # empty batch
            self.send_json(400, rpc_error(None, -32600, "Invalid Request"))
            return
        calls = payload if is_batch else [payload]
        results, allowed, reasons = {}, [], set()
        for i, call in enumerate(calls):
            if not isinstance(call, dict) or not isinstance(call.get("method"), str):
                results[i] = rpc_error(call.get("id") if isinstance(call, dict) else None,
                                       -32600, "Invalid Request")   # never forwarded
                continue
            hit = check(call["method"])
            if hit:
                if "id" in call:                          # notifications get no answer, not even an error
                    results[i] = blocked_error(call, *hit)
                reasons.add(hit[0])
            else:
                allowed.append((i, call))
        status = 200
        if allowed:
            started = time.time()
            status, answer = forward([c for _, c in allowed] if is_batch else allowed[0][1])
            elapsed = (time.time() - started) * 1000      # every call waited the full round trip
            answers = answer if isinstance(answer, list) else [answer]
            replies = [(i, c) for i, c in allowed if "id" in c]   # notifications are left out
            ids = [json.dumps(c["id"]) for _, c in replies]
            unique_ids = len(set(ids)) == len(ids)
            by_id = {json.dumps(a.get("id")): a for a in answers if isinstance(a, dict)}
            # some nodes still answer notifications: skip answers whose id is not ours
            mine = [a for a in answers if isinstance(a, dict) and json.dumps(a.get("id")) in set(ids)]
            for n, (i, call) in enumerate(replies):
                if not is_batch or not isinstance(answer, list):
                    a = answers[0]                        # single call, or one error for the whole batch
                    err = a.get("error") if isinstance(a, dict) else None
                    if isinstance(err, dict) and isinstance(err.get("data"), dict) \
                            and err["data"].get("source") == "rpc-method-guard":
                        a = dict(a, id=call["id"])        # error made by forward(): give it the caller's id
                elif unique_ids and ids[n] in by_id:
                    a = by_id[ids[n]]
                elif len(mine) == len(replies):
                    a = mine[n]                           # duplicate ids: match by position
                else:
                    a = rpc_error(call["id"], -32000, "no answer from node")
                results[i] = a
            with lock:
                for i, call in allowed:
                    st = stats[call["method"]]
                    st["latency_ms"] += elapsed
                    a = results.get(i)
                    if status != 200 or (isinstance(a, dict) and "error" in a):
                        st["errors"] += 1
        ordered = [results[i] for i in range(len(calls)) if i in results]
        if not ordered:                                   # only notifications: JSON-RPC returns nothing
            self.send_response(204)
            self.end_headers()
            return
        headers = {}
        if not allowed:
            if reasons == {"rps"}:
                status, headers = 429, {"Retry-After": "1"}   # worth retrying in a second
            elif reasons:
                status = 403                                  # daily limit: retrying will not help
            else:
                status = 400                                  # nothing valid in the request
        self.send_json(status, ordered if is_batch else ordered[0], headers)


def save_usage():
    with open("usage.csv", "w", encoding="utf-8", newline="") as f:
        f.write(report_csv())


class GuardServer(ThreadingHTTPServer):
    request_queue_size = 128      # the default of 5 drops connections under a burst
    daemon_threads = True


def main():
    if not UPSTREAM:
        sys.exit("Set UPSTREAM_URL to your node HTTPS endpoint (keep it out of code and chats).")
    server = GuardServer(("127.0.0.1", PORT), Handler)

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, stop)     # also works when started in the background
    signal.signal(signal.SIGTERM, stop)
    print(f"rpc-method-guard listening on http://127.0.0.1:{PORT}  (upstream: set, hidden)")
    print(f"limits: {LIMITS_FILE}   report: http://127.0.0.1:{PORT}/_report  or  /_report.csv", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        save_usage()
        print("\nsaved usage.csv", flush=True)


if __name__ == "__main__":
    main()
