"""SQLite ledger: idempotent ingest, shared-cost allocation, aggregation."""
import sqlite3
from decimal import Decimal

from .engine import (CATEGORIES, CLASSES, MAX_AMOUNT, MICROS, TransactionError, check_transaction,
                     dumps, evaluate, loads, micros, number, timestamp)

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS transactions (
  industry TEXT, id TEXT, type TEXT, ts TEXT, journey TEXT, channel TEXT, team TEXT,
  outcome TEXT, outcome_class TEXT, classified_by TEXT, config_version TEXT, currency TEXT,
  infrastructure INTEGER, labour INTEGER, impact INTEGER, usage TEXT, estimated TEXT, raw TEXT,
  PRIMARY KEY (industry, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS transactions_ts ON transactions (industry, ts);
CREATE TABLE IF NOT EXISTS pools (
  industry TEXT, id TEXT, pool TEXT, category TEXT, driver TEXT, team TEXT, channel TEXT,
  start TEXT, end TEXT, amount INTEGER, dirty INTEGER, PRIMARY KEY (industry, id));
CREATE TABLE IF NOT EXISTS allocations (
  industry TEXT, txn_id TEXT, pool_id TEXT, category TEXT, amount INTEGER,
  PRIMARY KEY (industry, txn_id, pool_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS allocations_pool ON allocations (industry, pool_id);
CREATE TABLE IF NOT EXISTS configs (
  industry TEXT, version TEXT, sha TEXT, body TEXT, PRIMARY KEY (industry, version));
CREATE VIEW IF NOT EXISTS ledger AS
  SELECT t.industry, t.id, t.type, t.ts, t.journey, t.channel, t.team, t.outcome, t.outcome_class,
    t.classified_by, t.config_version, t.currency, t.estimated, t.impact,
    t.infrastructure + COALESCE(SUM(CASE a.category WHEN 'infrastructure' THEN a.amount END), 0) AS infrastructure,
    t.labour + COALESCE(SUM(CASE a.category WHEN 'labour' THEN a.amount END), 0) AS labour,
    COALESCE(SUM(a.amount), 0) AS allocated
  FROM transactions t LEFT JOIN allocations a ON a.industry = t.industry AND a.txn_id = t.id
  GROUP BY t.industry, t.id;
COMMIT;
"""

GROUPS = {
    "industry": "industry", "journey": "journey", "channel": "channel", "team": "team", "type": "type",
    "outcome": "outcome", "outcome_class": "outcome_class", "config_version": "config_version",
    "hour": "strftime('%Y-%m-%dT%H:00Z', ts)", "day": "date(ts)",
    "week": "date(ts, 'weekday 0', '-6 days')",  # Monday that starts the week, UTC
    "month": "strftime('%Y-%m', ts)",
}
FILTERS = ("industry", "id", "journey", "channel", "team", "type", "outcome", "outcome_class")


def money(value):
    return round(value / MICROS, 6)


def ratio(net, cost):
    return round(net / cost, 4) if cost else None  # undefined, not infinite or zero


class Store:
    def __init__(self, path, packs):
        self.packs = packs
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='ledger'").fetchone():
            self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _atomic(self, work, keep=True):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = work()
            self.db.execute("COMMIT" if keep else "ROLLBACK")
            return result
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------ writes

    def _pin(self, pack):
        """A version that has priced anything is frozen: editing it in place would rewrite history."""
        key = pack["industry"], pack["version"]
        row = self.db.execute("SELECT sha FROM configs WHERE industry=? AND version=?", key).fetchone()
        if row is None:
            self.db.execute("INSERT INTO configs VALUES (?,?,?,?)", (*key, self.packs.sha[key], dumps(pack)))
        elif row["sha"] != self.packs.sha[key]:
            raise TransactionError(f"{key[0]} {key[1]} changed after it was used; publish a new version instead")

    @staticmethod
    def _price(txn, pack):
        txn = loads(dumps(txn))  # price exactly what is stored, so re-pricing gives the same answer
        return txn, pack, evaluate(txn, pack)

    def _save(self, txn, pack, result):
        for bill in self.db.execute("SELECT id, pool, category, driver FROM pools WHERE industry=? AND start<=? AND ?<end",
                                    (txn["industry"], txn["timestamp"], txn["timestamp"])):
            rule = pack["shared_pools"].get(bill["pool"], {})
            if (rule.get("category"), rule.get("driver")) != (bill["category"], bill["driver"]):
                raise TransactionError(f"{pack['version']} shares pool {bill['pool']!r} differently from "
                                       f"recorded bill {bill['id']!r}; split that bill at the version change")
        self._pin(pack)
        self.db.execute(
            "INSERT OR REPLACE INTO transactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (txn["industry"], txn["id"], txn["type"], txn["timestamp"], txn["journey"], txn["channel"], txn["team"],
             result["outcome"], result["outcome_class"], result["classified_by"], result["config_version"],
             result["currency"], result["infrastructure"], result["labour"], result["impact"],
             dumps(result["usage"]), dumps(result["estimated"]), dumps(txn)))

    def ingest(self, transactions):
        """Bad records are reported, good ones kept. Re-sending an id replaces it (late outcome corrections)."""
        rejected, priced = [], []

        def reject(i, exc):
            ident = transactions[i].get("id") if isinstance(transactions[i], dict) else None
            rejected.append({"index": i, "id": ident if isinstance(ident, str) else None, "error": str(exc)})

        for i, raw in enumerate(transactions):  # the slow part, done before taking the write lock
            try:
                txn = check_transaction(raw)
                priced.append((i, self._price(txn, self.packs.at(txn["industry"], txn["timestamp"]))))
            except ValueError as exc:  # includes numbers JSON cannot store
                reject(i, exc)

        def work():
            touched = set()
            for i, item in priced:
                self.db.execute("SAVEPOINT record")
                try:
                    self._save(*item)
                    touched.add(item[0]["industry"])
                except ValueError as exc:  # includes text SQLite cannot store
                    self.db.execute("ROLLBACK TO record")
                    reject(i, exc)
                self.db.execute("RELEASE record")
            rejected.sort(key=lambda r: r["index"])
            for industry in touched:
                self.db.execute("UPDATE pools SET dirty=1 WHERE industry=?", (industry,))
            return {"accepted": len(transactions) - len(rejected), "rejected": rejected}
        return self._atomic(work)

    def add_pool(self, pool):
        """Record a team- or system-level bill to be spread over the transactions it paid for."""
        if not isinstance(pool, dict):
            raise TransactionError("pool must be an object")
        unknown = set(pool) - {"id", "industry", "pool", "team", "channel", "start", "end", "amount"}
        if unknown:
            raise TransactionError(f"unknown pool fields {sorted(unknown)}")
        for field in ("id", "industry", "pool"):
            if not isinstance(pool.get(field), str) or not pool[field].strip():
                raise TransactionError(f"pool {field} must be text")
        for field in ("team", "channel"):
            if pool.get(field) is not None and not isinstance(pool[field], str):
                raise TransactionError(f"pool {field} must be text or absent")
        start, end = (timestamp(pool.get(k), k, assume_utc=True) for k in ("start", "end"))
        if start >= end:
            raise TransactionError("pool start must be before end")
        pack, rule = self.packs.shared_pool(pool["industry"], pool["pool"], start, end)
        amount = micros(number(pool.get("amount"), "amount", MAX_AMOUNT))

        def work():
            self._pin(pack)
            self.db.execute("INSERT OR REPLACE INTO pools VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                            (pool["industry"], pool["id"], pool["pool"], rule["category"], rule["driver"],
                             pool.get("team"), pool.get("channel"), start, end, amount))
        self._atomic(work)

    def _allocate(self):
        """Spread every changed pool by its driver, to the exact micro (largest remainder)."""
        for pool in self.db.execute("SELECT * FROM pools WHERE dirty=1").fetchall():
            key = pool["industry"], pool["id"]
            self.db.execute("DELETE FROM allocations WHERE industry=? AND pool_id=?", key)
            rows = self.db.execute(
                "SELECT id, usage FROM transactions WHERE industry=? AND ts>=? AND ts<? "
                "AND (? IS NULL OR team=?) AND (? IS NULL OR channel=?) ORDER BY id",
                (pool["industry"], pool["start"], pool["end"], pool["team"], pool["team"],
                 pool["channel"], pool["channel"])).fetchall()
            weights = [(r["id"], Decimal(loads(r["usage"]).get(pool["driver"], 0)) if pool["driver"] else Decimal(1))
                       for r in rows]
            total = sum(w for _, w in weights)
            if total:  # otherwise the pool stays unallocated and the report says so
                exact = [(ident, pool["amount"] * w / total) for ident, w in weights]
                shares = {ident: int(x) for ident, x in exact}
                short = pool["amount"] - sum(shares.values())
                for ident, _ in sorted(exact, key=lambda p: (int(p[1]) - p[1], p[0]))[:short]:
                    shares[ident] += 1
                self.db.executemany("INSERT INTO allocations VALUES (?,?,?,?,?)",
                                    [(pool["industry"], ident, pool["id"], pool["category"], share)
                                     for ident, share in shares.items() if share])
            self.db.execute("UPDATE pools SET dirty=0 WHERE industry=? AND id=?", key)

    def _read(self, work):
        """Run a query on one consistent snapshot in which every bill is shared out."""
        while True:
            self.db.execute("BEGIN")
            try:
                if not self.db.execute("SELECT 1 FROM pools WHERE dirty=1 LIMIT 1").fetchone():
                    return work()
            finally:
                self.db.execute("ROLLBACK")
            self._atomic(self._allocate)

    def _reprice(self, industry, version=None):
        for bill in self.db.execute("SELECT * FROM pools WHERE industry=?", (industry,)).fetchall():
            if version:
                rule = self.packs.get(industry, version)["shared_pools"].get(bill["pool"])
                if rule is None:
                    raise TransactionError(f"{industry} {version} has no shared pool {bill['pool']!r}")
            else:
                _, rule = self.packs.shared_pool(industry, bill["pool"], bill["start"], bill["end"])
            self.db.execute("UPDATE pools SET category=?, driver=?, dirty=1 WHERE industry=? AND id=?",
                            (rule["category"], rule["driver"], industry, bill["id"]))
        rows = self.db.execute("SELECT raw FROM transactions WHERE industry=?", (industry,)).fetchall()
        for row in rows:
            txn = loads(row["raw"])
            pack = self.packs.get(industry, version) if version else self.packs.at(industry, txn["timestamp"])
            self._save(*self._price(txn, pack))
        return len(rows)

    def reevaluate(self, industry):
        """Re-price history, e.g. after publishing a back-dated version. All or nothing."""
        self.packs.versions(industry)
        return self._atomic(lambda: self._reprice(industry))

    # ------------------------------------------------------------ reads

    def _where(self, filters):
        clauses, args = [], []
        for name, value in filters.items():
            if value in (None, ""):
                continue
            if name in FILTERS:
                clauses.append(f"{name} = ?")
                args.append(value)
            elif name in ("from", "to"):
                clauses.append("ts >= ?" if name == "from" else "ts < ?")
                args.append(timestamp(value, name, assume_utc=True))
            else:
                raise TransactionError(f"unknown filter {name!r}")
        return " AND ".join(clauses) or "1", args

    def _report(self, by, filters):
        for name in by:
            if name not in GROUPS:
                raise TransactionError(f"cannot group by {name!r}, use {sorted(GROUPS)}")
        where, args = self._where(filters)
        # Currency is always a key: summing across currencies would be meaningless.
        keys = [f"{GROUPS[name]} AS k{i}" for i, name in enumerate(by)] + ["currency"]
        counts = ", ".join(f"SUM(outcome_class='{c}') AS {c}" for c in CLASSES)
        rows = self.db.execute(
            f"SELECT {', '.join(keys)}, COUNT(*) AS n, {counts}, SUM(infrastructure) AS infrastructure, "
            f"SUM(labour) AS labour, SUM(allocated) AS allocated, SUM(MAX(impact,0)) AS value, "
            f"SUM(MIN(impact,0)) AS penalty, SUM(classified_by='default') AS unmatched "
            f"FROM ledger WHERE {where} GROUP BY {', '.join(str(i + 1) for i in range(len(keys)))} ORDER BY "
            f"{', '.join(str(i + 1) for i in range(len(keys)))}", args).fetchall()
        result = []
        for r in rows:
            cost = r["infrastructure"] + r["labour"]
            net = r["value"] + r["penalty"] - cost
            result.append({
                **{name: r[f"k{i}"] for i, name in enumerate(by)},
                "currency": r["currency"], "transactions": r["n"],
                "outcomes": {c: r[c] for c in CLASSES}, "unmatched": r["unmatched"],
                "infrastructure_cost": money(r["infrastructure"]), "labour_cost": money(r["labour"]),
                "total_cost": money(cost), "allocated_cost": money(r["allocated"]),
                "value": money(r["value"]), "penalty": money(-r["penalty"]),
                "net": money(net), "net_per_transaction": money(net / r["n"]), "roi": ratio(net, cost)})
        return result

    def report(self, by=(), filters=None):
        return self._read(lambda: self._report(list(by), filters or {}))

    def simulate(self, industry, version, by=(), filters=None):
        """What all of an industry's history would look like under one version. Nothing is kept."""
        self.packs.get(industry, version)
        filters = {**(filters or {}), "industry": industry}

        def work():
            self._allocate()
            current = self._report(list(by), filters)
            self._reprice(industry, version)
            self._allocate()
            return {"current": current, "simulated": self._report(list(by), filters)}
        return self._atomic(work, keep=False)

    def unallocated(self, industry=None):
        """Shared bills with no transactions (or no driver usage) to land on."""
        rows = self._read(lambda: self.db.execute(
            "SELECT p.* FROM pools p WHERE (? IS NULL OR industry=?) AND amount>0 "
            "AND NOT EXISTS (SELECT 1 FROM allocations a WHERE a.industry=p.industry AND a.pool_id=p.id) "
            "ORDER BY industry, id", (industry, industry)).fetchall())
        return [{"id": r["id"], "industry": r["industry"], "pool": r["pool"], "amount": money(r["amount"])} for r in rows]

    def receipt(self, industry, ident):
        """One transaction, itemised: what each driver and shared bill cost, using the frozen pack that priced it."""
        found = self.transactions({"industry": industry, "id": ident}, 1) if industry and ident else []
        if not found:
            raise TransactionError("no such transaction")
        raw, body = self.db.execute(
            "SELECT t.raw, c.body FROM transactions t JOIN configs c ON c.industry=t.industry AND c.version=t.config_version "
            "WHERE t.industry=? AND t.id=?", (industry, ident)).fetchone()
        txn = loads(raw)
        shared = self.db.execute(
            "SELECT p.pool, a.category, a.amount FROM allocations a JOIN pools p ON p.industry=a.industry AND p.id=a.pool_id "
            "WHERE a.industry=? AND a.txn_id=? ORDER BY p.pool", (industry, ident)).fetchall()
        return {**found[0], "lines": evaluate(txn, loads(body))["lines"], "transaction": txn,
                "shared": [{"pool": s["pool"], "category": s["category"], "amount": money(s["amount"])} for s in shared]}

    def quote(self, raw):
        """Price a transaction without saving it. Shared bills are not included."""
        txn = check_transaction(raw)
        txn, _, result = self._price(txn, self.packs.at(txn["industry"], txn["timestamp"]))
        cost = result["infrastructure"] + result["labour"]
        net = result["impact"] - cost
        keep = ("outcome", "outcome_class", "classified_by", "config_version", "currency", "lines", "estimated")
        return {**{k: txn[k] for k in ("industry", "id", "type", "timestamp", "journey", "channel", "team")},
                **{k: result[k] for k in keep}, "infrastructure_cost": money(result["infrastructure"]),
                "labour_cost": money(result["labour"]), "allocated_cost": 0, "total_cost": money(cost),
                "impact": money(result["impact"]), "net": money(net), "roi": ratio(net, cost), "shared": [],
                "transaction": txn}

    def transactions(self, filters=None, limit=100, offset=0, worst_first=False):
        where, args = self._where(filters or {})
        order = "impact - infrastructure - labour, industry, id" if worst_first else "ts DESC, industry, id"
        rows = self._read(lambda: self.db.execute(
            f"SELECT * FROM ledger WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall())
        result = []
        for r in rows:
            cost = r["infrastructure"] + r["labour"]
            net = r["impact"] - cost
            result.append({
                "industry": r["industry"], "id": r["id"], "type": r["type"], "timestamp": r["ts"],
                "journey": r["journey"], "channel": r["channel"], "team": r["team"],
                "outcome": r["outcome"], "outcome_class": r["outcome_class"], "classified_by": r["classified_by"],
                "config_version": r["config_version"], "currency": r["currency"],
                "infrastructure_cost": money(r["infrastructure"]), "labour_cost": money(r["labour"]),
                "allocated_cost": money(r["allocated"]), "total_cost": money(cost),
                "impact": money(r["impact"]), "net": money(net), "roi": ratio(net, cost),
                "estimated": loads(r["estimated"])})
        return result
