# Transaction ROI

Works out what every single transaction cost, how it turned out, and what it was worth. The same engine handles chatbots, voice agents, insurance claims, hospital administration, supply chain, e-commerce and professional services, because everything specific to an industry lives in a versioned JSON file.

Python 3.11 or newer. No packages to install (pytest only if you want to run the tests).

**[Live demo](https://transaction-roi.vercel.app)** (made-up data)

![Dashboard showing chatbot ROI, with a priced receipt for one transaction](docs/dashboard.png)

## Try it

```
python -m roi validate
python -m roi ingest data/mock_transactions.jsonl
python -m roi pool data/shared_costs.json
python -m roi report --by industry
python -m roi report --by journey,channel,team,day --industry chatbot
python -m roi transactions --industry chatbot --worst --limit 5
python -m roi simulate --industry chatbot --version 1.1.0 --by outcome_class
```

The log is synthetic: 1,050 transactions from May to July 2026 across seven industries. All dollar values in the packs are illustrative, so replace them before drawing conclusions.

Then open the dashboard with `python -m roi serve` and go to http://127.0.0.1:8080.

## Dashboard

- **How the result was reached**: value earned, less penalties, infrastructure and labour, leaves net.
- **A receipt for every transaction**: each quantity, rate and shared bill, plus the rule that decided the outcome in plain words.
- **Edit and re-price**: change a quantity or signal and see the new receipt. Nothing is saved.
- **Same history, different config**: compare any two versions of an industry's config.
- Breakdowns by journey, channel, team, type, config version and time. Filters are kept in the URL, so a view can be shared.

## Host it on Vercel

Import the repository in Vercel and deploy; no settings or environment variables are needed. `api/index.py` serves the dashboard and API as a public, read-only demo of the synthetic log. Vercel's disk is temporary, so it rebuilds the ledger each time an instance starts and refuses uploads.

Don't put real data in `data/` for this: anyone with the link can read it. For real use, run it on a server with a permanent disk and `ROI_API_TOKEN` set.

## The ROI formula

```
cost   = infrastructure + labour
         each = Σ (usage quantity × unit cost)  +  share of team or system bills
impact = + value    if the outcome earned something
         − penalty  if it did damage
net    = impact − cost
roi    = net ÷ cost
```

`net` is the return in money and `roi` is the return per unit of cost: 0.5 means you got your cost back plus 50%. The examples from the problem statement, each costing $1:

| Outcome | Impact | Net | ROI |
|---|---|---|---|
| Success worth $3 | +3 | +2 | 2.0 |
| Wrong, $5 penalty | −5 | −6 | −6.0 |
| Looped, $10 penalty | −10 | −11 | −11.0 |

- A group's ROI is total net ÷ total cost, not the average of individual ROIs, which would let tiny cheap transactions dominate.
- If cost is zero, `roi` is `null`. `net` is still correct.
- Penalties exclude the cost of running the transaction. Don't count it twice when you set them.

## How it works

```
transactions ─► check ─► pick pack version ─► classify ─► price ─► ledger ─► report
                         in force at the      first rule   usage    (SQLite)
                         transaction's time   that matches × rates     ▲
team/system bills ──────────────── shared out by driver ───────────────┘
```

| File | Role |
|---|---|
| `packs/<industry>/<version>.json` | Everything specific to an industry |
| `roi/engine.py` | Pack validation, classification and pricing. No I/O beyond loading packs, no industry knowledge |
| `roi/store.py` | Ledger, sharing out of bills, aggregation, simulation |
| `roi/api.py`, `roi/__main__.py` | HTTP API and command line |
| `roi/dashboard.html` | Dashboard, one file with no libraries |
| `api/index.py`, `vercel.json` | Read-only demo on Vercel |

**Classification.** Rules run in order and the first match wins; a transaction type's own rules run before the pack's. Each result records which rule decided it (`classified_by`). If nothing matches, the pack's `default_outcome` applies. That can never be a success or earn value, and reports count these as `unmatched`. A reviewer's verdict can be sent as `outcome_override`.

**Loops** are detected from the text of the turns: the `repeats` rule counts near-identical messages by word overlap. It does not catch a question that is completely reworded, and accepts up to 200 turns.

**Shared costs.** Bills that exist only at team or system level are split across the transactions they covered, in proportion to a driver such as tokens or minutes, or evenly. The shares add up to the bill exactly, and are recalculated when late transactions arrive. A bill with nothing to land on is listed as `unallocated`. If a new version changes how a bill is shared, end the bill there and start another. Don't put the same money in both a unit cost and a shared bill.

**Versions.** A transaction is priced by the version in force when it happened. Once a version has priced anything it is frozen: editing the file is refused, so publish a new one. `simulate` shows history under another version without saving, and `reevaluate` re-prices history after you add a back-dated version.

**Corrections.** Sending the same `industry` and `id` again replaces the earlier record, which is how you report an answer that later turned out to be wrong.

Money is stored as whole millionths, not floating point. Currencies are never added together.

## Add an industry

1. Create `packs/<industry>/1.0.0.json`. The folder and file names must match `industry` and `version` inside.
2. Run `python -m roi validate`, and restart the API if it is running.

There is no code to change. A complete pack:

```json
{
  "industry": "car_wash",
  "version": "1.0.0",
  "effective_from": "2026-01-01T00:00:00Z",
  "currency": "USD",
  "outcomes": {
    "washed": {"class": "success"},
    "rewash_needed": {"class": "wrong"},
    "payment_retry_loop": {"class": "looped"},
    "machine_fault": {"class": "errored"},
    "drove_off": {"class": "no_answer"}
  },
  "default_outcome": "drove_off",
  "cost_drivers": {
    "water_litres": {"category": "infrastructure", "unit_cost": "0.004"},
    "attendant_minutes": {"category": "labour", "unit_cost": "0.35"}
  },
  "shared_pools": {
    "site_rent": {"category": "infrastructure", "driver": null}
  },
  "classify": [
    {"outcome": "machine_fault", "when": [{"field": "signals.fault_code", "op": "exists", "value": true}]},
    {"outcome": "payment_retry_loop", "when": [{"field": "signals.card_attempts", "op": "gte", "value": 4}]},
    {"outcome": "rewash_needed", "when": [{"field": "signals.complaint", "op": "eq", "value": true}]},
    {"outcome": "washed", "when": [{"field": "signals.finished", "op": "eq", "value": true}]}
  ],
  "impacts": {
    "washed": {"value": 0, "rate": "0.9", "of": "signals.price"},
    "rewash_needed": {"penalty": "6.00"},
    "payment_retry_loop": {"penalty": "10.00"},
    "machine_fault": {"penalty": "4.00"},
    "drove_off": {"penalty": "1.00"}
  },
  "transaction_types": {
    "basic_wash": {"default_usage": {"water_litres": 120}},
    "full_valet": {"impacts": {"rewash_needed": {"penalty": "15.00"}}}
  }
}
```

- **Outcomes** can have any name and number, each mapped to one of `success`, `wrong`, `looped`, `errored`, `no_answer`.
- **Rules**: every condition in `when` must hold; write several rules for "or". Operators: `eq ne gt gte lt lte in exists repeats`. A missing field matches nothing except `exists: false`.
- **Impacts** are a fixed `value` or `penalty`, plus optionally `rate` × a field (`of`). If that field is missing the transaction is rejected, not guessed.
- **`default_usage`** fills in quantities the source doesn't send. Those are listed as `estimated` on the transaction.
- To run it with the test suite, add `packs/<industry>/samples.json` with worked examples covering every type and outcome class.

To change values later, add `1.1.0.json` with a later `effective_from`. `packs/chatbot/1.1.0.json` is an example.

## Transaction format

```json
{"id": "c-1001", "industry": "chatbot", "type": "order_status", "timestamp": "2026-05-04T09:12:00Z",
 "journey": "post_purchase", "channel": "web_chat", "team": "self_service",
 "usage": {"input_tokens": 1800, "output_tokens": 350, "agent_minutes": 0},
 "signals": {"resolved": true, "bot_turns": ["Could you share your order number?"]}}
```

`usage` holds quantities of the pack's cost drivers; an unknown one is rejected, because ignoring it would understate cost. `signals` holds whatever the rules look at. Files can be JSON or JSON Lines. Records that fail a check are returned with a reason and the rest are kept; a file that isn't valid JSON is refused whole, with the line number.

Signals are stored so history can be re-priced. Leave out personal and health data the rules don't need.

## HTTP API

```
python -m roi serve
```

| Request | Purpose |
|---|---|
| `POST /v1/transactions` | Ingest one transaction or a list (5 MB limit) |
| `POST /v1/pools` | Add a shared bill: `id, industry, pool, start, end, amount`, optional `team`, `channel` |
| `GET /v1/report?by=journey,channel,team,day` | Aggregated ROI |
| `GET /v1/transactions?limit=25&offset=0&sort=worst` | ROI of each transaction |
| `GET /v1/receipt?industry=chatbot&id=mock-000042` | One transaction, itemised |
| `POST /v1/quote` | Price a transaction without saving it |
| `GET /v1/simulate?industry=chatbot&version=1.1.0` | Current against simulated |
| `GET /v1/unallocated`, `/v1/packs`, `/healthz` | Bills not shared out, loaded packs, health check |

Group by any of `industry journey channel team type outcome outcome_class config_version hour day week month`. Filter by `industry id journey channel team type outcome outcome_class from to`. `to` is exclusive and periods are in UTC.

Send POST bodies with `Content-Type: application/json`. Set `ROI_API_TOKEN` and send `Authorization: Bearer <token>`. Without a token the server only listens locally. For production, run `roi.api:from_env` (it requires the token) in a WSGI server behind HTTPS, for example `waitress-serve --call roi.api:from_env`. `ROI_DB` and `ROI_PACKS` set the database file and packs folder.

## Tests

```
python -m pytest -q
```

Every pack's samples have net values worked out by hand from its config.

## Limits

- SQLite suits one server. Ingest ran at roughly 250 to 1,800 transactions a second on a laptop depending on what else it was doing, and sharing out a bill re-reads the transactions it covers. Move the ledger to a database server beyond a few million rows.
- One token gives full access. There are no per-team permissions.
- Classification is only as good as the signals you send: a wrong answer nobody flags looks like a success.
