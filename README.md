# rpc-method-guard

A small local proxy that sits in front of a blockchain RPC node. It shows which JSON-RPC methods use your quota and lets you cap any single method.

## Why

Teams often share one node endpoint between several services, scripts and AI agents. They also share its quota and its requests-per-second limit. One noisy service or one buggy loop can use up both, and it is hard to see which method did it. Some teams solve this by putting their own proxy with method-based limits in front of the node. This project is that proxy in its smallest useful form, built to test how much value per-method limits and a per-method usage report give before anyone builds them into a platform.

## What it does

- Counts requests per method: allowed, blocked, upstream errors, average latency, share of total.
- Enforces limits per method: requests per second and requests per day.
- Answers blocked calls with a JSON-RPC error (`-32005`) that names the limit that fired. Per-second blocks return HTTP 429 with `Retry-After: 1`. Per-day blocks return HTTP 403, so clients do not retry in vain.
- Marks its own errors with `"source": "rpc-method-guard"` in `error.data`. Some nodes use the same `-32005` and HTTP 429 for their own rate limit, so this field is the way to tell the guard's limit from the node's.
- Keeps working if `limits.json` is broken, half-written, has a wrong structure, or disappears after it was read: it stays on the last valid limits and prints a warning once. If the file was never there, the guard runs without limits. A valid file has objects for `default` and for each method rule, and `rps` and `daily` are numbers of 0 or more, or `null`.
- Supports batch requests: blocks only the calls over the limit, keeps order and ids, and rejects invalid items without sending them to the node.
- Follows JSON-RPC for notifications (calls without `id`): forwards and counts them, but never answers them. A request made only of notifications gets HTTP 204 with an empty body.
- Accepts bursts of parallel requests: the connection queue holds 128 connections, so a burst of parallel calls reaches the node instead of being dropped.
- Gives a live report as JSON (`/_report`) and CSV (`/_report.csv`), and saves `usage.csv` when it stops, including when it runs in the background.
- Reads limits from `limits.json` on every request, so you can change a limit without a restart.

Python standard library only. No dependencies.

## Quick start

```bash
cp limits.example.json limits.json
export UPSTREAM_URL="https://your-node-endpoint"   # keep it out of code and chats
python3 guard.py
```

Point your app or agent at `http://127.0.0.1:8787` instead of the node endpoint.

```bash
curl -s http://127.0.0.1:8787 -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"getSlot"}'

curl -s http://127.0.0.1:8787/_report
curl -s http://127.0.0.1:8787/_report.csv
```

## Configuration

- `UPSTREAM_URL` (required): the node endpoint, usually with an access token.
- `GUARD_PORT` (default `8787`): the local port.
- `LIMITS_FILE` (default `limits.json`): the limits file.

The guard takes its settings only from environment variables, and the limits from the file set in `LIMITS_FILE`. It does not open `.env` itself: `.env.example` is just a reminder of what to export.

## Limits

```json
{
  "default": { "rps": null, "daily": null },
  "methods": {
    "getProgramAccounts": { "rps": 1 },
    "getBlock": { "rps": 5, "daily": 1000 },
    "getMultipleAccounts": { "rps": 2 }
  }
}
```

`null` means no limit. `default` applies to every method, and a method rule adds to it, replacing only the keys it sets. With `"default": {"daily": 1000}` and `"getBalance": {"rps": 2}`, getBalance has both limits.

## Report columns

| Column | Meaning |
|---|---|
| `method` | JSON-RPC method name |
| `allowed` | calls forwarded to the node |
| `share_of_allowed` | share of all forwarded calls, in percent |
| `blocked_rps`, `blocked_daily` | calls stopped by the guard, by limit type |
| `upstream_errors` | calls that failed at the node: an error answer, an HTTP status other than 200, or the node unreachable |
| `avg_latency_ms` | average round trip to the node |
| `last_blocked_by` | the limit that stopped the most recent blocked call |
| `current_limit_rps`, `current_limit_daily` | limits in force right now |

The JSON report also has `since_utc`, `forwarded_to_node` and `blocked_by_guard` at the top level.

## Response codes

| Situation | HTTP code |
|---|---|
| Blocked by a per-second limit, nothing forwarded | 429 with `Retry-After: 1` |
| Blocked by a per-day limit, or a mix of per-second and per-day | 403 |
| Batch where some calls were forwarded | the node's code; blocked calls get `-32005` inside the batch |
| Invalid JSON, empty batch, or only invalid items | 400 |
| Node unreachable | 502 |
| Error from the node itself | the node's HTTP code, passed as is |

## Use it from an AI agent

`skill/SKILL.md` is a skill for Claude Code. With it the agent can start the guard, route its own RPC calls through it and answer questions like "which methods used my quota today?" or "cap getProgramAccounts at 1 request per second".

## Not included

- WebSocket subscriptions. The guard handles HTTP JSON-RPC only.
- Request units. It counts requests, not provider-specific pricing units.
- Shared state. It runs on one machine and keeps counters in memory.

## Safety

The node endpoint usually contains an access token. The guard reads it from `UPSTREAM_URL`, never prints it and never writes it to disk. `limits.json`, `usage.csv` and `.env` are in `.gitignore`.
