---
name: rpc-method-guard
description: Use when the user wants to see which JSON-RPC methods consume their blockchain node quota, or wants to cap a specific method. Starts a local guard proxy, routes RPC calls through it and reads its usage report.
---

# rpc-method-guard

A local proxy in front of a blockchain RPC node. It counts requests per method and enforces per-method limits.

## Rules

- Never ask the user to paste the node endpoint into the chat. It contains an access token. Ask them to set it themselves: `export UPSTREAM_URL=...`
- Never print, log or write `UPSTREAM_URL` anywhere.
- Send all RPC calls to `http://127.0.0.1:8787`, not to the node directly, while the guard is running.

## Start

1. Check that `UPSTREAM_URL` is set: `test -n "$UPSTREAM_URL" && echo set || echo missing`. If missing, ask the user to export it and stop.
2. If `limits.json` does not exist, copy `limits.example.json` to `limits.json`.
3. Start the guard in the background: `python3 guard.py &`. To stop it later use `kill <pid>`; it saves `usage.csv` on stop.
4. Confirm it answers: `curl -s http://127.0.0.1:8787/_report`

## Change a limit

Edit `limits.json`. Limits are re-read on every request, no restart needed.

- `rps`: requests per second for the method
- `daily`: requests per day (UTC) for the method
- `null`: no limit

Example: "cap getProgramAccounts at 1 request per second" means set `"getProgramAccounts": { "rps": 1 }` under `methods`.

## Report

1. Read `curl -s http://127.0.0.1:8787/_report`.
2. Answer in plain language:
   - total requests forwarded to the node and total blocked by the guard
   - the top methods by share of forwarded requests
   - any method with blocked calls, and which limit blocked it
   - any method with upstream errors, with a likely reason if the error message makes it clear
3. If the user wants a file, save `curl -s http://127.0.0.1:8787/_report.csv` to `usage.csv`.

## When a call is blocked

The guard and the node can both answer with JSON-RPC error `-32005` and HTTP 429. Look at `error.data.source` to tell them apart. Every error made by the guard has `"source": "rpc-method-guard"`. Errors from the node do not.

Blocked by the guard (`data.source` is `rpc-method-guard`, `data.limit` names the limit):

- HTTP 429 with `Retry-After: 1`, `data.limit` is `rps`: a per-second limit. Wait one second and retry.
- HTTP 403, `data.limit` is `daily`: a per-day limit. Do not retry. Stop and tell the user.

Limited by the node itself (no `data.source`, usually HTTP 429 and a message about the plan's RPS limit):

- The whole endpoint is over its plan limit, not just this method. Retry with a growing pause (1 s, 2 s, 4 s), send fewer calls in parallel, and tell the user if it keeps happening. Suggest a guard `rps` limit for the heaviest method from the report.

Other node errors (no `data.source`), for example HTTP 403 about archive data or the current plan: the plan does not allow this call. Do not retry. Tell the user.

Calls without `id` are JSON-RPC notifications: the guard forwards them but never answers them, not even with an error.

Do not bypass the guard.
