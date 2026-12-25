"""Pure evaluation: a transaction plus a versioned pack gives outcome, cost, impact and ROI.

Nothing in this file knows about any industry. Industry facts live in packs/<industry>/<version>.json.
"""
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path

CLASSES = ("success", "wrong", "looped", "errored", "no_answer")
CATEGORIES = ("infrastructure", "labour")
DIMENSIONS = ("journey", "channel", "team")
MICROS = 1_000_000  # money is stored as integer millionths of the currency unit
MAX_QUANTITY = Decimal(10) ** 12
MAX_AMOUNT = Decimal(10) ** 9
FIELD = re.compile(r"(signals|usage)\..+|id|type|timestamp|journey|channel|team")
AMOUNT = re.compile(r"(signals|usage)\..+")
OPS = ("eq", "ne", "gt", "gte", "lt", "lte", "in", "exists", "repeats")


class ConfigError(ValueError):
    """The pack is wrong."""


class TransactionError(ValueError):
    """The transaction (or other caller-supplied data) is wrong."""


def loads(text):
    def bad(token):
        raise ValueError(f"{token} is not valid JSON")

    def exact(token):
        try:
            return Decimal(token)
        except InvalidOperation:
            raise ValueError(f"number out of range: {token:.40}") from None

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f"repeated key in object with keys {sorted(k for k, _ in pairs)}")
        return obj
    return json.loads(text, parse_float=exact, parse_constant=bad, object_pairs_hook=unique)


def dumps(obj):
    """Decimals go out as JSON numbers, so a stored transaction re-evaluates exactly as it first did."""
    return json.dumps(obj, sort_keys=True, default=float, allow_nan=False)


def number(value, what, limit, error=TransactionError, low=0):
    """Finite, bounded, by default non-negative Decimal. Strings are accepted so configs can write exact decimals."""
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
            raise InvalidOperation
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise error(f"{what} must be a number, got {value!r:.80}") from None
    if not result.is_finite() or not low <= result <= limit:
        raise error(f"{what} must be between {low} and {limit:f}")
    return result


def micros(amount):
    if abs(amount) > MAX_AMOUNT:
        raise TransactionError(f"amount exceeds {MAX_AMOUNT:f}")
    return int((amount * MICROS).to_integral_value(ROUND_HALF_EVEN))


def timestamp(value, what="timestamp", assume_utc=False, error=TransactionError):
    """Normalise to second-precision UTC text, which sorts and compares correctly in SQL."""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            if not assume_utc:
                raise error(f"{what} needs a timezone, e.g. 2026-01-31T09:00:00Z")
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + "Z"
    except (TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, error):
            raise
        raise error(f"{what} is not an ISO 8601 time: {value!r:.80}") from None


# ---------------------------------------------------------------- packs

def _need(condition, message):
    if not condition:
        raise ConfigError(message)


def _keys(obj, where, required=(), optional=()):
    _need(isinstance(obj, dict), f"{where} must be an object")
    missing = set(required) - set(obj)
    unknown = set(obj) - set(required) - set(optional)
    _need(not missing, f"{where}: missing {sorted(missing)}")
    _need(not unknown, f"{where}: unknown keys {sorted(unknown)}")


def _check_field(path, where, drivers, pattern):
    _need(isinstance(path, str) and pattern.fullmatch(path),
          f"{where}: {path!r} must be signals.<name>, usage.<cost driver> or a transaction field")
    _need(not path.startswith("usage.") or path[6:] in drivers, f"{where}: unknown cost driver in {path!r}")


def _check_rules(rules, where, outcomes, drivers):
    _need(isinstance(rules, list), f"{where} must be a list")
    for i, rule in enumerate(rules):
        at = f"{where}[{i}]"
        _keys(rule, at, ("outcome", "when"))
        _need(isinstance(rule["outcome"], str) and rule["outcome"] in outcomes, f"{at}: unknown outcome {rule['outcome']!r}")
        _need(isinstance(rule["when"], list) and rule["when"], f"{at}.when must be a non-empty list")
        for cond in rule["when"]:
            _keys(cond, f"{at}.when", ("field", "op", "value"))
            op, value = cond["op"], cond["value"]
            _check_field(cond["field"], f"{at}.when", drivers, FIELD)
            _need(op in OPS, f"{at}.when: unknown op {op!r}, use one of {OPS}")
            if op in ("gt", "gte", "lt", "lte"):
                number(value, f"{at}.when value", MAX_QUANTITY, ConfigError, -MAX_QUANTITY)
            elif op == "in":
                _need(isinstance(value, list), f"{at}.when: 'in' needs a list")
            elif op == "exists":
                _need(isinstance(value, bool), f"{at}.when: 'exists' needs true or false")
            elif op == "repeats":
                _keys(value, f"{at}.when value", ("count", "similarity"))
                _need(type(value["count"]) is int and value["count"] >= 2, f"{at}: repeats.count must be 2 or more")
                _need(0 < number(value["similarity"], f"{at} similarity", Decimal(1), ConfigError),
                      f"{at}: repeats.similarity must be above 0")


def _check_impacts(impacts, where, outcomes, drivers, default):
    _need(isinstance(impacts, dict), f"{where} must be an object")
    for name, impact in impacts.items():
        at = f"{where}.{name}"
        _need(name in outcomes, f"{at}: unknown outcome")
        _keys(impact, at, (), ("value", "penalty", "rate", "of"))
        _need(("value" in impact) != ("penalty" in impact), f"{at}: give exactly one of value or penalty")
        number(impact.get("value", impact.get("penalty")), at, MAX_AMOUNT, ConfigError)
        _need(("rate" in impact) == ("of" in impact), f"{at}: rate and of go together")
        if "rate" in impact:
            number(impact["rate"], f"{at}.rate", MAX_QUANTITY, ConfigError)
            _check_field(impact["of"], f"{at}.of", drivers, AMOUNT)
        _need(name != default or "penalty" in impact, f"{at}: the default outcome needs a penalty (0 is allowed)")


def _check_usage(usage, where, drivers):
    _need(isinstance(usage, dict), f"{where} must be an object")
    for name, quantity in usage.items():
        _need(name in drivers, f"{where}: unknown cost driver {name!r}")
        number(quantity, f"{where}.{name}", MAX_QUANTITY, ConfigError)


def validate_pack(pack):
    """Reject anything that would otherwise become a silently wrong number."""
    _keys(pack, "pack",
          ("industry", "version", "effective_from", "currency", "outcomes", "default_outcome",
           "cost_drivers", "classify", "impacts", "transaction_types"),
          ("description", "shared_pools"))
    _need(isinstance(pack["industry"], str) and re.fullmatch(r"[a-z][a-z0-9_]*", pack["industry"]),
          "industry must be lower_snake_case")
    _need(isinstance(pack["version"], str) and re.fullmatch(r"\d+\.\d+\.\d+", pack["version"]),
          "version must look like 1.0.0")
    _need(isinstance(pack["currency"], str) and re.fullmatch(r"[A-Z]{3}", pack["currency"]),
          "currency must be a 3-letter code")
    pack["effective_from"] = timestamp(pack["effective_from"], "effective_from", error=ConfigError)

    outcomes = pack["outcomes"]
    _need(isinstance(outcomes, dict) and outcomes, "outcomes must be a non-empty object")
    for name, spec in outcomes.items():
        _keys(spec, f"outcomes.{name}", ("class",), ("description",))
        _need(spec["class"] in CLASSES, f"outcomes.{name}.class must be one of {CLASSES}")
    _need(isinstance(pack["default_outcome"], str) and pack["default_outcome"] in outcomes, "default_outcome is not a declared outcome")
    _need(outcomes[pack["default_outcome"]]["class"] != "success",
          "default_outcome cannot be a success: unmatched transactions must not earn value")

    drivers = pack["cost_drivers"]
    _need(isinstance(drivers, dict) and drivers, "cost_drivers must be a non-empty object")
    for name, spec in drivers.items():
        _keys(spec, f"cost_drivers.{name}", ("category", "unit_cost"), ("description",))
        _need(spec["category"] in CATEGORIES, f"cost_drivers.{name}.category must be one of {CATEGORIES}")
        number(spec["unit_cost"], f"cost_drivers.{name}.unit_cost", MAX_AMOUNT, ConfigError)

    pools = pack.setdefault("shared_pools", {})
    _need(isinstance(pools, dict), "shared_pools must be an object")
    for name, spec in pools.items():
        _keys(spec, f"shared_pools.{name}", ("category", "driver"), ("description",))
        _need(spec["category"] in CATEGORIES, f"shared_pools.{name}.category must be one of {CATEGORIES}")
        _need(spec["driver"] is None or isinstance(spec["driver"], str) and spec["driver"] in drivers, f"shared_pools.{name}: unknown driver")

    _check_rules(pack["classify"], "classify", outcomes, drivers)
    _check_impacts(pack["impacts"], "impacts", outcomes, drivers, pack["default_outcome"])
    types = pack["transaction_types"]
    _need(isinstance(types, dict) and types, "transaction_types must be a non-empty object")
    for name, spec in types.items():
        at = f"transaction_types.{name}"
        _keys(spec, at, (), ("description", "classify", "impacts", "default_usage"))
        _check_rules(spec.get("classify", []), f"{at}.classify", outcomes, drivers)
        _check_impacts(spec.get("impacts", {}), f"{at}.impacts", outcomes, drivers, pack["default_outcome"])
        _check_usage(spec.get("default_usage", {}), f"{at}.default_usage", drivers)
        unpriced = set(outcomes) - set(pack["impacts"]) - set(spec.get("impacts", {}))
        _need(not unpriced, f"{at}: no value or penalty for {sorted(unpriced)}")
    return pack


class Packs:
    """All versions of all industry packs in a directory."""

    def __init__(self, directory):
        self.by_industry = {}
        self.sha = {}
        for path in sorted(Path(directory).glob("*/*.json")):
            if path.name == "samples.json":
                continue
            try:
                pack = validate_pack(loads(path.read_text(encoding="utf-8-sig")))
                _need((path.parent.name, path.stem) == (pack["industry"], pack["version"]),
                      "path must be <industry>/<version>.json")
            except ValueError as exc:
                raise ConfigError(f"{path}: {exc}") from exc
            self.by_industry.setdefault(pack["industry"], []).append(pack)
            self.sha[pack["industry"], pack["version"]] = hashlib.sha256(dumps(pack).encode()).hexdigest()
        _need(self.by_industry, f"no packs found in {directory}")
        for industry, packs in self.by_industry.items():
            packs.sort(key=lambda p: p["effective_from"])
            _need(len({p["effective_from"] for p in packs}) == len(packs),
                  f"{industry}: two versions share an effective_from")
            _need(len({p["currency"] for p in packs}) == 1, f"{industry}: versions must share one currency")

    def versions(self, industry):
        if not isinstance(industry, str) or industry not in self.by_industry:
            raise TransactionError(f"unknown industry {industry!r:.80}, have {sorted(self.by_industry)}")
        return self.by_industry[industry]

    def get(self, industry, version):
        for pack in self.versions(industry):
            if pack["version"] == version:
                return pack
        raise TransactionError(f"{industry} has no version {version!r:.80}")

    def at(self, industry, when):
        """The version in force at a normalised UTC time."""
        live = [p for p in self.versions(industry) if p["effective_from"] <= when]
        if not live:
            raise TransactionError(f"no {industry} pack is effective at {when}")
        return live[-1]

    def shared_pool(self, industry, name, start, end):
        """How a bill for [start, end) is shared. Versions inside the period must agree on it."""
        packs = [self.at(industry, start)] + [p for p in self.versions(industry) if start < p["effective_from"] < end]
        rules = [p["shared_pools"].get(name) for p in packs]
        if rules[0] is None:
            raise TransactionError(f"{industry} {packs[0]['version']} has no shared pool {name!r:.80}, "
                                   f"have {sorted(packs[0]['shared_pools'])}")
        for pack, rule in zip(packs, rules):
            if rule is None or (rule["category"], rule["driver"]) != (rules[0]["category"], rules[0]["driver"]):
                raise TransactionError(f"{industry} {pack['version']} changes shared pool {name!r}; "
                                       f"split the bill at {pack['effective_from']}")
        return packs[0], rules[0]


# ---------------------------------------------------------------- evaluation

def lookup(txn, path):
    node = txn
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _max_repeats(items, similarity):
    """Size of the largest group of near-identical texts, by word overlap (Jaccard).

    ponytail: word overlap misses full paraphrases, and is O(n^2) on at most 200 distinct turns.
    Swap in embeddings here if paraphrased loops matter.
    """
    texts = [frozenset(re.findall(r"\w+", item.lower())) for item in items]
    counts = Counter(t for t in texts if t)
    return max((sum(n for b, n in counts.items() if len(a & b) / len(a | b) >= similarity) for a in counts), default=0)


def _matches(cond, txn):
    actual, op, expected = lookup(txn, cond["field"]), cond["op"], cond["value"]
    if op == "exists":
        return (actual is not None) == expected
    if actual is None:
        return False
    if op == "eq":
        return actual == expected and isinstance(actual, bool) == isinstance(expected, bool)
    if op == "ne":
        return not (actual == expected and isinstance(actual, bool) == isinstance(expected, bool))
    if op == "in":
        return any(actual == e and isinstance(actual, bool) == isinstance(e, bool) for e in expected)
    if op == "repeats":
        if not isinstance(actual, list) or len(actual) > 200 or not all(isinstance(i, str) for i in actual):
            raise TransactionError(f"{cond['field']} must be a list of at most 200 texts")
        return _max_repeats(actual, float(expected["similarity"])) >= expected["count"]
    actual = number(actual, cond["field"], MAX_QUANTITY, low=-MAX_QUANTITY)
    expected = Decimal(str(expected))
    return {"gt": actual > expected, "gte": actual >= expected,
            "lt": actual < expected, "lte": actual <= expected}[op]


def _classify(txn, pack, spec):
    override = txn.get("outcome_override")
    if override is not None:
        if not isinstance(override, str) or override not in pack["outcomes"]:
            raise TransactionError(f"outcome_override {override!r:.80} is not one of {sorted(pack['outcomes'])}")
        return override, "override"
    for scope, rules in ((f"{txn['type']}.classify", spec.get("classify", [])), ("classify", pack["classify"])):
        for i, rule in enumerate(rules):
            if all(_matches(cond, txn) for cond in rule["when"]):
                return rule["outcome"], f"{scope}[{i}]"
    return pack["default_outcome"], "default"


def check_transaction(txn):
    """Industry-independent shape check. Returns a copy with a normalised timestamp."""
    if not isinstance(txn, dict):
        raise TransactionError("transaction must be an object")
    allowed = {"id", "industry", "type", "timestamp", *DIMENSIONS, "usage", "signals", "outcome_override"}
    unknown = set(txn) - allowed
    if unknown:
        raise TransactionError(f"unknown fields {sorted(unknown)}; put business data under signals")
    for field in ("id", "industry", "type", *DIMENSIONS):
        value = txn.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise TransactionError(f"{field} must be text of 1 to 200 characters")
    for field in ("usage", "signals"):
        if not isinstance(txn.get(field, {}), dict):
            raise TransactionError(f"{field} must be an object")
    return {**txn, "timestamp": timestamp(txn.get("timestamp"))}


def evaluate(txn, pack):
    """Classify and price one checked transaction. Money in the result is integer micros."""
    spec = pack["transaction_types"].get(txn["type"])
    if spec is None:
        raise TransactionError(f"unknown {pack['industry']} transaction type {txn['type']!r}, "
                               f"have {sorted(pack['transaction_types'])}")
    supplied = txn.get("usage", {})
    defaults = spec.get("default_usage", {})
    usage = {name: number(q, f"usage.{name}", MAX_QUANTITY) for name, q in {**defaults, **supplied}.items()}
    txn = {**txn, "usage": usage}  # rules and impacts see the same quantities that are costed
    outcome, reason = _classify(txn, pack, spec)
    cost = dict.fromkeys(CATEGORIES, Decimal(0))
    lines = []
    for name, quantity in usage.items():
        driver = pack["cost_drivers"].get(name)
        if driver is None:  # dropping it would understate cost
            raise TransactionError(f"unknown cost driver {name!r}, have {sorted(pack['cost_drivers'])}")
        rate = Decimal(str(driver["unit_cost"]))
        cost[driver["category"]] += quantity * rate
        lines.append({"driver": name, "category": driver["category"], "quantity": quantity, "unit_cost": rate,
                      "amount": quantity * rate, "estimated": name not in supplied})

    impact = spec.get("impacts", {}).get(outcome) or pack["impacts"][outcome]
    amount = Decimal(str(impact.get("value", impact.get("penalty"))))
    if "rate" in impact:
        amount += Decimal(str(impact["rate"])) * number(lookup(txn, impact["of"]), impact["of"], MAX_AMOUNT)
    return {
        "outcome": outcome,
        "outcome_class": pack["outcomes"][outcome]["class"],
        "classified_by": reason,
        "config_version": pack["version"],
        "currency": pack["currency"],
        "usage": usage,
        "lines": lines,
        "estimated": sorted(set(defaults) - set(supplied)),
        "infrastructure": micros(cost["infrastructure"]),
        "labour": micros(cost["labour"]),
        "impact": micros(amount if "value" in impact else -amount),
    }
