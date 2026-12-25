import copy
import io
import json
from pathlib import Path

import pytest

from roi.__main__ import main, read_records
from roi.api import make_app
from roi.engine import ConfigError, Packs, TransactionError, check_transaction, evaluate, loads, validate_pack
from roi.store import Store

ROOT = Path(__file__).resolve().parent.parent

# The problem statement's own numbers: $1 cost, $5 wrong outcome, $10 loop.
BRIEF = {
    "industry": "demo", "version": "1.0.0", "effective_from": "2026-01-01T00:00:00Z", "currency": "USD",
    "outcomes": {"ok": {"class": "success"}, "bad": {"class": "wrong"}, "loop": {"class": "looped"},
                 "error": {"class": "errored"}, "silent": {"class": "no_answer"}},
    "default_outcome": "silent",
    "cost_drivers": {"compute": {"category": "infrastructure", "unit_cost": "0.4"},
                     "minutes": {"category": "labour", "unit_cost": "0.6"}},
    "shared_pools": {"platform": {"category": "infrastructure", "driver": "compute"},
                     "supervisors": {"category": "labour", "driver": None}},
    "classify": [{"outcome": "loop", "when": [{"field": "signals.turns", "op": "repeats",
                                               "value": {"count": 3, "similarity": "0.7"}}]},
                 {"outcome": "error", "when": [{"field": "signals.score", "op": "eq", "value": 0.5}]},
                 {"outcome": "bad", "when": [{"field": "signals.right", "op": "eq", "value": False}]},
                 {"outcome": "ok", "when": [{"field": "signals.right", "op": "eq", "value": True}]}],
    "impacts": {"ok": {"value": 3}, "bad": {"penalty": 5}, "loop": {"penalty": 10},
                "error": {"penalty": 2}, "silent": {"penalty": 2}},
    "transaction_types": {"add_to_cart": {}},
}


def txn(ident="t1", signals=None, **extra):
    return {"id": ident, "industry": "demo", "type": "add_to_cart", "timestamp": "2026-02-03T10:00:00Z",
            "journey": "buy", "channel": "web", "team": "a", "usage": {"compute": 1, "minutes": 1},
            "signals": {"right": True} if signals is None else signals, **extra}


def write(folder, pack):
    path = folder / pack["industry"] / f"{pack['version']}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(pack))


@pytest.fixture
def packs(tmp_path):
    write(tmp_path, BRIEF)
    cheaper = copy.deepcopy(BRIEF) | {"version": "2.0.0", "effective_from": "2026-03-01T00:00:00Z"}
    cheaper["impacts"]["bad"] = {"penalty": 1}
    write(tmp_path, cheaper)
    return Packs(tmp_path)


@pytest.fixture
def store(tmp_path, packs):
    with Store(tmp_path / "t.db", packs) as s:
        yield s


@pytest.mark.parametrize("signals,outcome_class,net", [
    ({"right": True}, "success", 2), ({"right": False}, "wrong", -6),
    ({"turns": ["What is your ID?", "what is your id", "Sorry, what is your ID?"]}, "looped", -11),
    ({"score": 0.5}, "errored", -3), ({}, "no_answer", -3)])
def test_every_outcome_is_priced(store, signals, outcome_class, net):
    store.ingest([txn(signals=signals)])
    [row] = store.transactions()
    assert (row["outcome_class"], row["total_cost"], row["net"], row["roi"]) == (outcome_class, 1, net, net)


def test_version_follows_transaction_time(store):
    store.ingest([txn("old", {"right": False}),
                  txn("new", {"right": False}, timestamp="2026-03-01T01:00:00+01:00")])
    rows = {r["id"]: r for r in store.transactions()}
    assert (rows["old"]["config_version"], rows["old"]["net"]) == ("1.0.0", -6)
    assert (rows["new"]["config_version"], rows["new"]["net"]) == ("2.0.0", -2)


def test_used_version_is_frozen(tmp_path, packs, store):
    store.ingest([txn()])
    edited = copy.deepcopy(BRIEF)
    edited["impacts"]["ok"]["value"] = 99
    write(tmp_path, edited)
    with Store(tmp_path / "t.db", Packs(tmp_path)) as again:
        assert "changed after it was used" in again.ingest([txn("t2")])["rejected"][0]["error"]


def test_resend_replaces_and_override_wins(store):
    store.ingest([txn()])
    store.ingest([txn(outcome_override="bad")])
    [row] = store.transactions()
    assert (row["outcome"], row["classified_by"]) == ("bad", "override")


def test_bad_records_do_not_block_good_ones(store):
    bad = [txn(usage={"compute": -1}), txn(usage={"typo": 1}), txn(type="nope"), txn(timestamp="2026-02-03T10:00:00"),
           txn(industry=["x"]), txn(team="\ud800"), txn(signals={"x": loads("1e999")}), txn(usage={"compute": True}), "x", None]
    result = store.ingest([*bad, txn("good")])
    assert result["accepted"] == 1 and len(result["rejected"]) == len(bad)
    assert [r["id"] for r in store.transactions()] == ["good"]


def test_shared_cost_is_split_by_driver_exactly_and_follows_late_data(store):
    store.ingest([txn("a", usage={"compute": 1}), txn("b", usage={"compute": 2}),
                  txn("other", team="b", usage={"compute": 9})])
    pool = {"id": "bill", "industry": "demo", "pool": "platform", "team": "a",
            "start": "2026-02-01", "end": "2026-03-01", "amount": 100}
    store.add_pool(pool)
    share = lambda: {r["id"]: r["allocated_cost"] for r in store.transactions()}
    assert share() == {"a": 33.333333, "b": 66.666667, "other": 0}
    store.ingest([txn("late", usage={"compute": 1})])
    assert share() == {"a": 25, "b": 50, "late": 25, "other": 0}
    store.add_pool({**pool, "id": "lost", "team": "nobody"})
    assert [p["id"] for p in store.unallocated("demo")] == ["lost"]


def test_aggregate_uses_totals_not_mean_of_ratios(store):
    store.ingest([txn("a"), txn("b", {"right": False}, timestamp="2026-02-09T00:00:00Z", usage={"compute": 5})])
    [row] = store.report()
    assert (row["total_cost"], row["net"], row["roi"]) == (3, -5, round(-5 / 3, 4))
    assert [r["week"] for r in store.report(["week"])] == ["2026-02-02", "2026-02-09"]
    assert store.report([], {"from": "2026-02-09"})[0]["transactions"] == 1
    assert store.report([], {"to": "2026-02-09"})[0]["transactions"] == 1
    for by in (["journey"], ["channel"], ["team"], ["day"], ["month"], ["journey", "channel", "team", "day"]):
        assert sum(r["net"] for r in store.report(by)) == -5


def test_zero_cost_has_no_ratio(store):
    store.ingest([txn(usage={})])
    assert store.report()[0]["roi"] is None and store.report()[0]["net"] == 3


def test_simulate_changes_nothing_and_reevaluate_is_stable(store):
    store.ingest([txn("a", {"right": False}), txn("b", {"score": 0.5})])
    store.add_pool({"id": "p", "industry": "demo", "pool": "supervisors", "start": "2026-02-01", "end": "2026-03-01", "amount": 3})
    before = store.transactions()
    result = store.simulate("demo", "2.0.0")
    assert (result["current"][0]["net"], result["simulated"][0]["net"]) == (-12, -8)
    assert store.transactions() == before
    assert store.reevaluate("demo") == 2
    assert store.transactions() == before


@pytest.mark.parametrize("path,value", [
    (("impacts", "bad"), {"penalty": -5}), (("impacts", "bad"), {"value": 1, "penalty": 1}),
    (("default_outcome",), "ok"), (("default_outcome",), []), (("impacts", "silent"), {"value": 100}),
    (("shared_pools", "platform", "driver"), []), (("classify", 0, "when", 0, "field"), "usage.minuts"), (("currency",), "usd"), (("typo",), 1), (("impacts",), {}),
    (("cost_drivers", "compute", "category"), "misc"), (("classify", 0, "when"), []), (("classify", 0, "when", 0, "field"), "signal.turns"),
    (("shared_pools", "platform", "driver"), "nope"), (("effective_from",), "2026-01-01")])
def test_bad_config_is_refused(path, value):
    pack = copy.deepcopy(BRIEF)
    node = pack
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(ConfigError):
        validate_pack(pack)


def test_new_industry_needs_only_a_file(tmp_path):
    """Drop in a config for an industry the code has never heard of."""
    write(tmp_path, copy.deepcopy(BRIEF) | {"industry": "car_wash"})
    record = check_transaction(txn(industry="car_wash"))
    assert evaluate(record, Packs(tmp_path).at("car_wash", record["timestamp"]))["outcome"] == "ok"
    source = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "roi").glob("*.py")).lower()
    assert not [i for i in Packs(ROOT / "packs").by_industry if i in source]


def call(app, method, path, query="", data=None, auth=None, host="localhost:8080", kind="application/json"):
    raw = b"" if data is None else data if isinstance(data, bytes) else json.dumps(data).encode()
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
               "CONTENT_LENGTH": str(len(raw)), "HTTP_HOST": host, "CONTENT_TYPE": kind, "wsgi.input": io.BytesIO(raw)}
    if auth:
        environ["HTTP_AUTHORIZATION"] = auth
    seen = {}
    payload = b"".join(app(environ, lambda status, headers: seen.update(status=int(status[:3]))))
    return seen["status"], json.loads(payload)


def test_api(tmp_path, packs):
    app = make_app(tmp_path / "api.db", packs, "secret")
    ok = "Bearer secret"
    assert call(app, "GET", "/healthz")[0] == 200
    assert call(app, "GET", "/v1/report")[0] == 401
    assert call(app, "GET", "/v1/report", auth="Bearer wrong")[0] == 401
    assert call(app, "POST", "/v1/transactions", data=[txn(), txn("x", type="nope")], auth=ok) == (
        200, {"accepted": 1, "rejected": [{"index": 1, "id": "x", "error":
              "unknown demo transaction type 'nope', have ['add_to_cart']"}]})
    status, result = call(app, "GET", "/v1/report", "by=journey,channel,team,day&industry=demo", auth=ok)
    assert status == 200 and result["rows"][0]["net"] == 2 and result["rows"][0]["day"] == "2026-02-03"
    assert call(app, "POST", "/v1/transactions", data=[txn(type="nope")], auth=ok)[0] == 422
    for query in ("by=raw", "nope=1", "from=yesterday"):
        assert call(app, "GET", "/v1/report", query, auth=ok)[0] == 400
    assert call(app, "GET", "/v1/transactions", "limit=99999", auth=ok)[0] == 400
    assert call(app, "GET", "/v1/simulate", "industry=demo&version=9.9.9", auth=ok)[0] == 400
    assert call(app, "POST", "/v1/transactions", data=b"[NaN]", auth=ok)[0] == 400
    assert call(app, "POST", "/v1/pools", data=[], auth=ok)[0] == 400
    assert call(app, "DELETE", "/v1/report", auth=ok)[0] == 405
    assert call(app, "GET", "/nope", auth=ok)[0] == 404


BILL = {"id": "bill", "industry": "demo", "pool": "platform", "start": "2026-02-01", "end": "2026-03-01", "amount": 100}


def test_bills_survive_later_config_changes(tmp_path, packs, store):
    store.ingest([txn("a", usage={"compute": 3}), txn("b")])
    store.add_pool(BILL)
    before = store.transactions()
    backdated = copy.deepcopy(BRIEF) | {"version": "1.5.0", "effective_from": "2026-01-15T00:00:00Z", "shared_pools": {}}
    write(tmp_path, backdated)
    with Store(tmp_path / "t.db", Packs(tmp_path)) as later:
        assert "split that bill" in later.ingest([txn("c")])["rejected"][0]["error"]
        assert later.ingest([txn("d", timestamp="2026-04-01T00:00:00Z")])["accepted"] == 1
        with pytest.raises(TransactionError):
            later.reevaluate("demo")
        assert [r for r in later.transactions() if r["id"] != "d"] == before


def test_bill_cannot_span_a_change_of_driver(tmp_path, packs):
    changed = copy.deepcopy(BRIEF) | {"version": "3.0.0", "effective_from": "2026-05-01T00:00:00Z"}
    changed["shared_pools"]["platform"]["driver"] = "minutes"
    write(tmp_path, changed)
    with Store(tmp_path / "t.db", Packs(tmp_path)) as s:
        s.add_pool({**BILL, "end": "2026-05-01"})
        with pytest.raises(TransactionError, match="split the bill at 2026-05-01"):
            s.add_pool({**BILL, "end": "2026-05-02"})


def test_same_bill_id_in_two_industries(tmp_path):
    write(tmp_path, BRIEF)
    write(tmp_path, copy.deepcopy(BRIEF) | {"industry": "other"})
    with Store(tmp_path / "t.db", Packs(tmp_path)) as s:
        s.ingest([txn(), txn(industry="other")])
        s.add_pool(BILL)
        s.add_pool({**BILL, "industry": "other", "amount": 7})
        assert [r["allocated_cost"] for r in s.report(["industry"])] == [100, 7]


def test_rules_see_default_usage():
    pack = copy.deepcopy(BRIEF)
    pack["transaction_types"]["add_to_cart"]["default_usage"] = {"minutes": 9}
    pack["classify"].insert(0, {"outcome": "bad", "when": [{"field": "usage.minutes", "op": "gte", "value": 5}]})
    pack = validate_pack(pack)
    assert evaluate(check_transaction(txn(usage={})), pack)["outcome"] == "bad"


def test_rejected_record_does_not_freeze_a_version(tmp_path, packs, store):
    assert store.ingest([txn(team="\ud800")])["accepted"] == 0
    edited = copy.deepcopy(BRIEF)
    edited["impacts"]["ok"]["value"] = 4
    write(tmp_path, edited)
    with Store(tmp_path / "t.db", Packs(tmp_path)) as again:
        assert again.ingest([txn()])["accepted"] == 1


@pytest.mark.parametrize("text", ['{"a": 1, "a": 2}', '{"a": 1e99999999999999999999}', "[NaN]"])
def test_ambiguous_json_is_refused(text):
    with pytest.raises(ValueError):
        loads(text)


def test_concurrent_first_use(tmp_path, packs):
    from concurrent.futures import ThreadPoolExecutor
    app = make_app(tmp_path / "new.db", packs)
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda i: call(app, "POST", "/v1/transactions", data=[txn(f"t{i}")])[0], range(24)))
    assert codes == [200] * 24
    assert call(app, "GET", "/v1/report")[1]["rows"][0]["transactions"] == 24


def test_other_websites_cannot_use_a_local_server(tmp_path, packs):
    app = make_app(tmp_path / "x.db", packs)
    assert call(app, "POST", "/v1/transactions", data=[txn()], kind="text/plain")[0] == 415
    assert call(app, "GET", "/v1/report", host="evil.example")[0] == 403
    assert call(app, "GET", "/v1/report") == (200, {"rows": []})


def test_odd_ids_are_reported_not_crashed_on(tmp_path, packs):
    app = make_app(tmp_path / "x.db", packs)
    data = b'[{"id": 1.5}, {"id": 1e999}, ' + json.dumps(txn()).encode() + b"]"
    status, result = call(app, "POST", "/v1/transactions", data=data)
    assert status == 200 and result["accepted"] == 1 and [r["index"] for r in result["rejected"]] == [0, 1]


def test_file_reading(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_bytes(b"\xef\xbb\xbf" + '{"a": "x\u2028y"}\r\n\n{"a": "caf\u00e9"}\n'.encode())
    assert read_records(path) == [{"a": "x\u2028y"}, {"a": "caf\u00e9"}]
    path.write_text('{"a": 1}\n{oops\n')
    with pytest.raises(ValueError, match="line 2"):
        read_records(path)


def test_cli_errors_are_clean(tmp_path, capsys):
    (tmp_path / "bad.db").write_text("not a database, just some text that is long enough to be read as a header " * 3)
    assert main(["--db", str(tmp_path / "bad.db"), "report"]) == 2
    assert main(["--db", str(tmp_path / "no" / "x.db"), "report"]) == 2
    assert capsys.readouterr().err.count("error:") == 2


def test_receipt_adds_up_and_quote_saves_nothing(store):
    store.ingest([txn("a", {"right": False}), txn("b")])
    store.add_pool(BILL)
    receipt = store.receipt("demo", "a")
    itemised = sum(float(line["amount"]) for line in receipt["lines"]) + sum(s["amount"] for s in receipt["shared"])
    assert (itemised, receipt["total_cost"], receipt["net"]) == (51, 51, -56)
    before = store.report()
    quote = store.quote({**receipt["transaction"], "signals": {"right": True}})
    assert (quote["outcome_class"], quote["net"]) == ("success", 2)
    assert store.report() == before


def test_read_only_demo(tmp_path, packs):
    app = make_app(tmp_path / "x.db", packs, read_only=True)
    assert call(app, "GET", "/v1/report", host="demo.example")[0] == 200
    assert call(app, "POST", "/v1/quote", data=txn(), host="demo.example")[1]["net"] == 2
    for path in ("/v1/transactions", "/v1/pools"):
        assert call(app, "POST", path, data=txn(), host="demo.example")[0] == 403


def test_vercel_entry_point():
    import runpy
    app = runpy.run_path(str(ROOT / "api" / "index.py"))["app"]
    assert len(call(app, "GET", "/v1/report", "by=industry", host="x.vercel.app")[1]["rows"]) == 7
    status, result = call(app, "GET", "/api/index", "__path=/v1/report&by=team&industry=voice", host="x.vercel.app")
    assert status == 200 and "team" in result["rows"][0]
