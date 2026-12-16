#!/usr/bin/env python3
"""rpc-method-guard: a small local proxy that sits in front of a blockchain RPC node.

It counts JSON-RPC requests per method, enforces per-method limits
(requests per second and requests per day) and reports where the quota went.
Optionally it also estimates provider pricing units (compute units) per call
and stops forwarding when a unit budget is used up.

Standard library only. The upstream URL is read from the UPSTREAM_URL
environment variable and is never printed or written to disk.
"""
import csv
import io
import json
import os
import re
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
UNITS_FILE = os.environ.get("UNITS_FILE", "units.json")

lock = threading.Lock()
stats = defaultdict(lambda: {"allowed": 0, "blocked_rps": 0, "blocked_daily": 0,
                             "blocked_budget": 0, "units": 0,
                             "errors": 0, "latency_ms": 0.0, "last_blocked_by": ""})
clients = defaultdict(lambda: {"allowed": 0, "blocked": 0, "units": 0, "methods": defaultdict(int)})
MAX_CLIENTS = 100                    # more names than this are counted together as "other"
recent = defaultdict(deque)          # method -> timestamps of the last second
daily = defaultdict(int)             # method -> allowed requests today (UTC)
state = {"day": None, "started": time.time(), "units_spent": 0, "warned_budget": False}
limits_cache = {"default": {}, "methods": {}, "warned": False}
units_cache = {"cfg": None, "warned": False}


def load_limits():
    """Read limits.json. If it is missing, use no limits. If it is broken
    (typo, or being written right now), keep the last limits that parsed."""
    try:
        with open(LIMITS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("limits file must be a JSON object")
        limits_cache["default"] = data.get("default", {}) or {}
        limits_cache["methods"] = data.get("methods", {}) or {}
        limits_cache["warned"] = False
    except FileNotFoundError:
        limits_cache["default"], limits_cache["methods"] = {}, {}
    except (ValueError, OSError):
        if not limits_cache["warned"]:
            print(f"warning: cannot read {LIMITS_FILE}, keeping the last valid limits", file=sys.stderr)
            limits_cache["warned"] = True
    return limits_cache["default"], limits_cache["methods"]


def limit_for(method):
    default, methods = load_limits()          # re-read so edits apply without restart
    rule = dict(default)
    rule.update(methods.get(method, {}))
    return rule.get("rps"), rule.get("daily")


def load_units():
    """Read units.json. If it is missing, unit counting is off. If it is broken,
    keep the last config that parsed."""
    try:
        with open(UNITS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("units file must be a JSON object")
        units_cache["cfg"] = data
        units_cache["warned"] = False
    except FileNotFoundError:
        units_cache["cfg"] = None
    except (ValueError, OSError):
        if not units_cache["warned"]:
            print(f"warning: cannot read {UNITS_FILE}, keeping the last valid unit settings", file=sys.stderr)
            units_cache["warned"] = True
    return units_cache["cfg"]


def number(value, fallback):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else fallback


def unit_cost(method, cfg):
    """Estimated units for one call: chain multiplier x method multiplier x archive modifier.
    A method rule can be an exact name or a prefix that ends with * (for example debug_*)."""
    if not cfg:
        return 0
    rules = cfg.get("method_multipliers")
    if not isinstance(rules, dict):
        rules = {}
    mult = rules.get(method)
    if mult is None:
        prefixes = [k for k in rules if k.endswith("*") and method.startswith(k[:-1])]
        mult = rules[max(prefixes, key=len)] if prefixes else cfg.get("default_method_multiplier")
    cost = number(cfg.get("chain_multiplier"), 1) * number(mult, 1)
    return cost * 2 if cfg.get("archive") else cost


def budget_settings(cfg):
    """Return (units, period, warn_at) or (None, ...) when no budget is set."""
    b = (cfg or {}).get("budget")
    if not isinstance(b, dict):
        b = {"units": b}                  # "budget": 2000 is accepted as a daily budget
    units = number(b.get("units"), None)
    if units is not None and units < 0:
        units = 0
    period = b.get("period") if b.get("period") in ("day", "session") else "day"
    return units, period, number(b.get("warn_at"), 0.8)


def budget_status():
    cfg = load_units()
    units, period, warn_at = budget_settings(cfg)
    with lock:
        spent = state["units_spent"]
        top = sorted(((m, s["units"]) for m, s in stats.items() if s["units"]), key=lambda kv: -kv[1])[:5]
    out = {"units_enabled": cfg is not None, "units_spent": spent, "budget": units, "period": period,
           "top_methods_by_units": [{"method": m, "units": u} for m, u in top]}
    if units is None:
        out["state"] = "no budget"
        return out
    out["remaining"] = max(0, units - spent)
    out["used_percent"] = round(100 * spent / units, 1) if units else 100.0
    out["state"] = "exhausted" if spent >= units else "warning" if spent >= units * warn_at else "ok"
    return out


def client_name(raw):
    """Name from the X-Guard-Client header. It is a label for the report, not a login:
    any client can send any name. Calls without the header are counted as "unlabeled"."""
    name = re.sub(r"[^A-Za-z0-9._-]", "", raw or "")[:64]
    if not name:
        return "unlabeled"
    with lock:
        if name not in clients and len(clients) >= MAX_CLIENTS:
            return "other"
    return name


def check(method, client="unlabeled"):
    """Return None if the call is allowed, otherwise (reason, limit_value)."""
    rps, per_day = limit_for(method)
    cfg = load_units()
    cost = unit_cost(method, cfg)
    budget, period, warn_at = budget_settings(cfg)
    now = time.time()
    today = datetime.now(timezone.utc).date().isoformat()
    with lock:
        if state["day"] != today:
            state["day"] = today
            daily.clear()
            if period == "day":
                state["units_spent"] = 0
                state["warned_budget"] = False
        window = recent[method]
        while window and now - window[0] >= 1.0:
            window.popleft()
        if per_day is not None and daily[method] >= per_day:
            stats[method]["blocked_daily"] += 1
            stats[method]["last_blocked_by"] = f"{per_day} per day"
            clients[client]["blocked"] += 1
            return "daily", per_day
        if rps is not None and len(window) >= rps:
            stats[method]["blocked_rps"] += 1
            stats[method]["last_blocked_by"] = f"{rps} per second"
            clients[client]["blocked"] += 1
            return "rps", rps
        if budget is not None and state["units_spent"] + cost > budget:
            stats[method]["blocked_budget"] += 1
            stats[method]["last_blocked_by"] = f"unit budget {budget} per {period}"
            clients[client]["blocked"] += 1
            return "budget", {"budget": budget, "spent": state["units_spent"], "cost": cost, "period": period}
        window.append(now)
        daily[method] += 1
        stats[method]["allowed"] += 1
        stats[method]["units"] += cost
        state["units_spent"] += cost
        clients[client]["allowed"] += 1
        clients[client]["units"] += cost
        clients[client]["methods"][method] += 1
        if budget is not None and not state["warned_budget"] and state["units_spent"] >= budget * warn_at:
            state["warned_budget"] = True
            print(f"warning: {state['units_spent']} of {budget} units used ({period} budget)", file=sys.stderr, flush=True)
        return None


def rpc_error(call_id, code, message, data=None):
    # "source" tells an error made by the guard from an error returned by the node:
    # both can use the same code (-32005 is a common "limit exceeded" code).
    err = {"code": code, "message": message,
           "data": dict(data or {}, source="rpc-method-guard")}
    return {"jsonrpc": "2.0", "id": call_id, "error": err}


def blocked_error(call, reason, value):
    if reason == "budget":
        return rpc_error(call.get("id"), -32005,
                         f"rpc-method-guard: unit budget reached ({value['spent']} of {value['budget']} units "
                         f"spent this {value['period']}, this call needs {value['cost']}). "
                         "Do not retry. Stop and ask the user before sending more calls.",
                         {"limit": "budget", "method": call.get("method"), **value})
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
            return e.code, {"error": {"code": e.code, "message": "upstream error"}}
    except Exception as e:  # network errors: never include the upstream URL
        return 502, {"error": {"code": -32000, "message": f"upstream unreachable: {type(e).__name__}"}}


def report():
    load_units()
    with lock:
        rows = []
        for method, s in sorted(stats.items(), key=lambda kv: -(kv[1]["allowed"] + kv[1]["blocked_rps"] + kv[1]["blocked_daily"] + kv[1]["blocked_budget"])):
            rps, per_day = limit_for(method)
            avg = round(s["latency_ms"] / s["allowed"], 1) if s["allowed"] else 0
            rows.append({"method": method, "allowed": s["allowed"],
                         "units": s["units"], "unit_cost": unit_cost(method, units_cache["cfg"]),
                         "blocked_rps": s["blocked_rps"], "blocked_daily": s["blocked_daily"],
                         "blocked_budget": s["blocked_budget"],
                         "upstream_errors": s["errors"], "avg_latency_ms": avg,
                         "last_blocked_by": s["last_blocked_by"],
                         "current_limit_rps": rps, "current_limit_daily": per_day})
        total = sum(r["allowed"] for r in rows)
        blocked = sum(r["blocked_rps"] + r["blocked_daily"] + r["blocked_budget"] for r in rows)
        units_total = sum(r["units"] for r in rows)
        by_client = [{"client": name, "allowed": c["allowed"], "blocked": c["blocked"], "units": c["units"],
                      "top_method": max(c["methods"], key=c["methods"].get) if c["methods"] else ""}
                     for name, c in sorted(clients.items(), key=lambda kv: (-kv[1]["units"], -kv[1]["allowed"], kv[0]))]
    for r in rows + by_client:
        r["share_of_allowed"] = round(100 * r["allowed"] / total, 1) if total else 0
        r["share_of_units"] = round(100 * r["units"] / units_total, 1) if units_total else 0
    return {"since_utc": datetime.fromtimestamp(state["started"], timezone.utc).isoformat(timespec="seconds"),
            "forwarded_to_node": total, "blocked_by_guard": blocked,
            "units_estimated": units_total, "budget": budget_status(), "methods": rows,
            "clients": by_client}


def report_csv():
    data = report()
    out = io.StringIO()
    fields = ["method", "allowed", "share_of_allowed", "units", "share_of_units", "unit_cost",
              "blocked_rps", "blocked_daily", "blocked_budget",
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
        elif self.path == "/_budget":
            self.send_json(200, budget_status())
        elif self.path == "/_report.csv":
            body = report_csv().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_json(404, {"error": "use POST / for JSON-RPC, GET /_report, /_report.csv or /_budget"})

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
        client = client_name(self.headers.get("X-Guard-Client"))   # stays here, never sent to the node
        results, allowed, reasons = {}, [], set()
        for i, call in enumerate(calls):
            if not isinstance(call, dict) or not isinstance(call.get("method"), str):
                results[i] = rpc_error(call.get("id") if isinstance(call, dict) else None,
                                       -32600, "Invalid Request")   # never forwarded
                continue
            hit = check(call["method"], client)
            if hit:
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
            ids = [c.get("id") for _, c in allowed]
            unique_ids = len(set(map(json.dumps, ids))) == len(ids) and None not in ids
            by_id = {json.dumps(a.get("id")): a for a in answers if isinstance(a, dict)}
            for n, (i, call) in enumerate(allowed):
                if not is_batch or len(answers) == 1 and len(allowed) > 1:
                    a = answers[0]                        # single call, or one error for the whole batch
                elif unique_ids and json.dumps(call.get("id")) in by_id:
                    a = by_id[json.dumps(call.get("id"))]
                elif n < len(answers):
                    a = answers[n]                        # duplicate or missing ids: match by position
                else:
                    a = rpc_error(call.get("id"), -32000, "no answer from node")
                results[i] = a
                with lock:
                    st = stats[call["method"]]
                    st["latency_ms"] += elapsed
                    if status != 200 or (isinstance(a, dict) and "error" in a):
                        st["errors"] += 1
        ordered = [results[i] for i in range(len(calls))]
        headers = {}
        if not allowed:
            if reasons == {"rps"}:
                status, headers = 429, {"Retry-After": "1"}   # worth retrying in a second
            elif reasons:
                status = 403                                  # daily limit or budget: retrying will not help
            else:
                status = 400                                  # nothing valid in the request
        b = budget_status()
        if b["budget"] is not None:                           # visible with curl -i and to any HTTP client
            headers["X-Guard-Units-Spent"] = str(b["units_spent"])
            headers["X-Guard-Units-Budget"] = str(b["budget"])
            headers["X-Guard-Budget-State"] = b["state"]
        self.send_json(status, ordered if is_batch else ordered[0], headers)


def save_usage():
    with open("usage.csv", "w", encoding="utf-8", newline="") as f:
        f.write(report_csv())


def main():
    if not UPSTREAM:
        sys.exit("Set UPSTREAM_URL to your node HTTPS endpoint (keep it out of code and chats).")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, stop)     # also works when started in the background
    signal.signal(signal.SIGTERM, stop)
    print(f"rpc-method-guard listening on http://127.0.0.1:{PORT}  (upstream: set, hidden)")
    print(f"limits: {LIMITS_FILE}   units: {UNITS_FILE}   report: http://127.0.0.1:{PORT}/_report  /_report.csv  /_budget", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        save_usage()
        print("\nsaved usage.csv", flush=True)


if __name__ == "__main__":
    main()
