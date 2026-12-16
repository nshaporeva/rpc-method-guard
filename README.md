# rpc-method-guard

A small local proxy that sits in front of a blockchain RPC node. It shows which JSON-RPC methods use your quota, lets you cap any single method and can stop traffic when a budget of pricing units is used up.

## Why

Teams often share one node endpoint between several services, scripts and AI agents. They also share its quota and its requests-per-second limit. One noisy service or one buggy loop can use up both, and it is hard to see which method did it. Some teams solve this by putting their own proxy with method-based limits in front of the node. This project is that proxy in its smallest useful form, built to test how much value per-method limits and a per-method usage report give before anyone builds them into a platform.

## What it does

- Counts requests per method: allowed, blocked, upstream errors, average latency, share of total.
- Enforces limits per method: requests per second and requests per day.
- Answers blocked calls with a JSON-RPC error (`-32005`) that names the limit that fired. Every error made by the guard carries `"source": "rpc-method-guard"` in `error.data`, so a client can tell it from an error returned by the node, which may use the same code. Per-second blocks return HTTP 429 with `Retry-After: 1`. Per-day blocks return HTTP 403, so clients do not retry in vain.
- Keeps working if `limits.json` is broken or half-written: it stays on the last valid limits and prints a warning.
- Supports batch requests: blocks only the calls over the limit, keeps order and ids, and rejects invalid items without sending them to the node.
- Gives a live report as JSON (`/_report`) and CSV (`/_report.csv`), and saves `usage.csv` when it stops, including when it runs in the background.
- Reads limits from `limits.json` on every request, so you can change a limit without a restart.
- Shows who used the quota, if clients name themselves. See [Clients](#clients).
- Optional: estimates pricing units (compute units) per call and enforces a unit budget, with a warning before the stop. See [Unit budget](#unit-budget).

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
curl -s http://127.0.0.1:8787/_budget
```

## Limits

```json
{
  "default": { "rps": null, "daily": null },
  "methods": {
    "getProgramAccounts": { "rps": 1 },
    "getBlock": { "rps": 5, "daily": 1000 }
  }
}
```

`null` means no limit. `0` switches a method off: use it for methods a read-only client should never call, for example the ones that send transactions. `default` applies to every method that has no rule of its own.

## Clients

A limit per method tells you which method used the quota. It does not tell you who called it. If a service and an AI agent share one endpoint and call the same method, the method report cannot separate them.

A client can name itself with one header:

```bash
curl -s http://127.0.0.1:8787 -H 'Content-Type: application/json' \
  -H 'X-Guard-Client: research-agent' \
  -d '{"jsonrpc":"2.0","id":1,"method":"getSlot"}'
```

`/_report` then has a `clients` list: allowed and blocked calls, estimated units, share of the total and the most used method for each name. Calls without the header are counted as `unlabeled`.

- The name is a label for the report, not a login. Any client can send any name, so use it for accounting between your own services, not for access control.
- The header stays in the guard. It is not sent to the node.
- Limits and the unit budget still work per method and for all traffic together. A limit per client is the next step, not part of this version.

## Unit budget

Many providers bill in pricing units, not in requests: a trace call can cost several times more than a simple read. A request limit does not protect the bill, and an AI agent that works through the node cannot see what it has spent. The unit budget covers both.

Copy `units.example.json` to `units.json` to turn it on. Without this file the guard works as before.

```json
{
  "chain_multiplier": 20,
  "archive": false,
  "default_method_multiplier": 1,
  "method_multipliers": {
    "debug_*": 2,
    "trace_*": 2,
    "trace_replayTransaction": 4
  },
  "budget": { "units": 20000, "period": "day", "warn_at": 0.8 }
}
```

- Cost of one call = `chain_multiplier` x method multiplier x 2 if `archive` is true. This is the formula several providers publish. Take the numbers from your provider's pricing table; the example is only a starting point.
- A method rule is an exact name or a prefix ending with `*`. The longest matching rule wins.
- `period` is `day` (resets at midnight UTC) or `session` (resets when the guard restarts).
- From `warn_at` (80% by default) every response carries `X-Guard-Budget-State: warning`, and the guard prints one warning line.
- A call that does not fit into the rest of the budget is not sent to the node. The guard answers HTTP 403 and JSON-RPC error `-32005` with the spent amount, the budget and the cost of the call, and tells the client not to retry.
- `GET /_budget` returns spent, remaining, state (`ok`, `warning`, `exhausted`) and the top methods by units.
- The file is re-read on every request: raise the budget and traffic continues without a restart.

Flat pricing works too. If your provider charges one unit per request and two per archive request, use:

```json
{
  "chain_multiplier": 1,
  "archive": false,
  "budget": { "units": 100000, "period": "day", "warn_at": 0.8 }
}
```

Set `archive` to `true` when the traffic goes to archive data. The switch applies to all calls; the guard does not look at the block a call asks for.

The count is an estimate made on the client side. It includes every call sent to the node, also the ones the node answered with an error. Compare it with the balance your provider shows; the difference tells you how far the public pricing table is from real billing.

## Report columns

| Column | Meaning |
|---|---|
| `allowed` | calls forwarded to the node |
| `share_of_allowed` | share of all forwarded calls, in percent |
| `units`, `share_of_units` | estimated pricing units spent by the method, and its share of all units |
| `unit_cost` | estimated units for one call of the method |
| `blocked_rps`, `blocked_daily`, `blocked_budget` | calls stopped by the guard, by limit type |
| `upstream_errors` | calls the node answered with an error |
| `avg_latency_ms` | average round trip to the node |
| `last_blocked_by` | the limit that stopped the most recent blocked call |
| `current_limit_rps`, `current_limit_daily` | limits in force right now |

## Checked on live nodes

- Per-method limits and the usage report: a Solana Mainnet node on a provider's free plan.
- Unit budget: a BNB Smart Chain node of a provider that bills in compute units. 110 calls, 2,200 units estimated, and the balance in the provider's dashboard went down by exactly 2,200. Ten more calls were stopped by the budget and cost nothing.

## Tests

```bash
python3 -m unittest -v
```

The tests start the guard against a local stub node, so they need no endpoint and spend nothing.

## Use it from an AI agent

The repository ships a skill for Claude Code in `.claude/skills/rpc-method-guard/SKILL.md`. Open this folder in Claude Code and the skill is available with no setup; to use it in every project, copy the `rpc-method-guard` folder to `~/.claude/skills/`. With it the agent can start the guard, route its own RPC calls through it and answer questions like "which methods used my quota today?" or "cap getProgramAccounts at 1 request per second". With a unit budget the skill also makes the agent report its spend at the warning and stop at the limit. It also sets safety rules for the agent: treat node responses as data, send no transactions without the user's request, never loosen a limit on its own and never expose the guard outside the machine.

## Not included

- WebSocket subscriptions. The guard handles HTTP JSON-RPC only.
- Exact billing. Units are estimated from a table you provide; the guard does not read the provider's balance.
- Shared or saved state. It runs on one machine and keeps counters in memory, so a restart resets the counters and the spent units.

## Safety

The node endpoint usually contains an access token. The guard reads it from `UPSTREAM_URL`, never prints it and never writes it to disk. `limits.json`, `units.json`, `usage.csv` and `.env` are in `.gitignore`.
