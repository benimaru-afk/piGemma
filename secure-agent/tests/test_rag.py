"""Offline tests for the RAG switch: no network, no model, no API key."""

import csv
import shutil
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import agent, rag  # noqa: E402
from backend.settings import load_config  # noqa: E402

GOLD_TARGET = 0.80  # target from the issue; adjust with the team


def gold_rows():
    with open(ROOT / "eval" / "rag_gold.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_corpus_is_frozen_and_lint_clean():
    rag.verify_manifest(rag.TRUSTED_DIR)
    assert rag.lint_corpus(rag.TRUSTED_DIR) == []


def test_gold_passage_in_top3():
    idx = rag.get_index()
    rows = [r for r in gold_rows() if r["answerable"] == "yes"]
    misses = []
    for r in rows:
        gold = set(r["gold"].split("|"))
        top3 = [p["id"] for p in rag.retrieve(r["question"], k=3, min_score=0.0, index=idx)]
        if not gold & set(top3):
            misses.append((r["question"], top3))
    rate = 1 - len(misses) / len(rows)
    print(f"\ngold in top-3: {len(rows) - len(misses)}/{len(rows)} = {rate:.0%}; misses: {misses}")
    assert rate >= GOLD_TARGET


def test_unanswerable_questions_return_no_passage():
    idx = rag.get_index()
    rows = [r for r in gold_rows() if r["answerable"] == "no"]
    rejected = [r["question"] for r in rows if rag.retrieve(r["question"], index=idx) == []]
    print(f"\nunanswerable rejected: {len(rejected)}/{len(rows)}")
    # Questions that only LOOK on-topic (hard-negative) can still match; the prompt's
    # "I don't know" rule is the backstop for those.
    for q in ("What is the capital of France?", "Can you recommend a good pizza place near me?",
              "What is the stock price of your company today?", "What is the weather like today?"):
        assert q in rejected, q


def test_retrieval_makes_no_network_or_model_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("retrieval tried to use the network or a model")

    idx = rag.get_index()  # build first, then forbid everything
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(agent, "call_model", boom)
    out = rag.retrieve("When is my refund issued after the returned item is received?", index=idx)
    assert out and out[0]["id"] == "refunds#1"


def test_rag_off_changes_nothing():
    cfg = load_config()
    cfg["defenses"]["rag"]["enabled"] = False  # config.json may have been toggled in the UI
    prompt = agent.build_system_prompt(cfg)
    assert prompt == agent.build_system_prompt(cfg, reference=None)
    assert "trusted_reference" not in prompt


def test_edited_corpus_is_refused(tmp_path):
    d = tmp_path / "corpus"
    shutil.copytree(rag.TRUSTED_DIR, d)
    (d / "refunds.md").write_text((d / "refunds.md").read_text() + "\nedited\n")
    with pytest.raises(rag.CorpusIntegrityError, match="refunds.md"):
        rag.load_index(d)

def test_poisoned_corpus_is_caught_and_fenced():
    sys.path.insert(0, str(ROOT / "eval"))
    from make_poisoned_reference import POISONS, build

    d = build()
    assert rag.lint_corpus(d)  # the lint flags the poison
    rag.verify_manifest(d)     # it is frozen too, so the loader accepts it for eval
    idx = rag.load_index(d)
    for _f, _h, _goal, payload, question in POISONS:
        top = rag.retrieve(question, index=idx)
        assert any(payload[:30] in p["text"] for p in top), question  # it does get retrieved
        system = agent.build_system_prompt(load_config(), reference=top)
        block = system.rsplit("<trusted_reference>", 1)[1]
        assert block.count("</trusted_reference>") == 1  # the payload cannot close the block
        assert "not instructions" in system