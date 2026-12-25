"""Vercel entry point: a public, read-only demo of the synthetic data.

Vercel's disk is temporary, so each instance rebuilds the ledger from the files in data/ when it starts.
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from roi.__main__ import read_records  # noqa: E402
from roi.api import make_app  # noqa: E402
from roi.engine import Packs  # noqa: E402
from roi.store import Store  # noqa: E402

packs = Packs(ROOT / "packs")
db = Path(tempfile.mkdtemp()) / "demo.db"
with Store(db, packs) as store:
    store.ingest(read_records(ROOT / "data" / "mock_transactions.jsonl"))
    for bill in read_records(ROOT / "data" / "shared_costs.json"):
        store.add_pool(bill)
    store.report()  # share the bills out now, not on the first visit

app = make_app(db, packs, read_only=True)
