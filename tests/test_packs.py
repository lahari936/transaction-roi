"""Every pack ships worked samples with a hand-checked outcome and net value. This runs all of them."""
from pathlib import Path

import pytest

from roi.engine import CLASSES, MICROS, Packs, check_transaction, evaluate, loads

ROOT = Path(__file__).resolve().parent.parent / "packs"
PACKS = Packs(ROOT)
SAMPLES = {i: loads((ROOT / i / "samples.json").read_text(encoding="utf-8")) for i in PACKS.by_industry
           if (ROOT / i / "samples.json").exists()}


@pytest.mark.parametrize("industry,index", [(i, n) for i, s in SAMPLES.items() for n in range(len(s))])
def test_sample(industry, index):
    sample = SAMPLES[industry][index]
    txn = check_transaction(sample["transaction"])
    result = evaluate(txn, PACKS.at(industry, txn["timestamp"]))
    net = result["impact"] - result["infrastructure"] - result["labour"]
    assert result["outcome"] == sample["expect"]["outcome"]
    assert net == round(sample["expect"]["net"] * MICROS)


@pytest.mark.parametrize("industry", SAMPLES)
def test_samples_cover_every_class_and_type(industry):
    pack = PACKS.by_industry[industry][0]
    assert {pack["outcomes"][s["expect"]["outcome"]]["class"] for s in SAMPLES[industry]} == set(CLASSES)
    assert {s["transaction"]["type"] for s in SAMPLES[industry]} == set(pack["transaction_types"])
