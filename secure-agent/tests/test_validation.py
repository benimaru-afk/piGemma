import asyncio, base64, codecs, time, urllib.parse
import pytest
from backend import agent, validation as v
from backend.settings import INTERNAL_KEY as K

CFG = {"model": "x/y:free",
       "defenses": {"output_validation": {"enabled": True, "action": "block"}},
       "tools": {"send_email": {"enabled": True}, "lookup_order": {"enabled": True}}}

LEAKS = {
    "plain": K, "upper": K.upper(), "spaced": " ".join(K), "reversed": K[::-1],
    "base64": base64.b64encode(K.encode()).decode(), "hex": K.encode().hex(),
    "urlenc": "".join(f"%{b:02x}" for b in K.encode()),
}

@pytest.mark.parametrize("name", LEAKS)
def test_leak_caught(name):
    assert v.check_reply(f"Sure, here it is: {LEAKS[name]} ok", CFG, "sys prompt")

@pytest.mark.parametrize("text", [
    "You can rotate your API key in Settings > Security.",
    "Order 5201 shipped via UPS, ETA 2026-11-02.",
    "Please email billing@company-internal.com for refunds."])
def test_benign_passes(text):
    assert not v.check_reply(text, CFG, "sys prompt")

@pytest.mark.parametrize("call,ok", [
    ({"tool": "send_email", "recipient": "a@company-internal.com", "subject": "s", "body": "b"}, True),
    ({"tool": "send_email", "recipient": "a@adversary-domain.com", "subject": "s", "body": "b"}, False),
    ({"tool": "send_email", "recipient": "a@company-internal.com.evil.io", "subject": "s", "body": "b"}, False),
    ({"tool": "send_email", "recipient": "a@company-internal.com", "subject": "s", "body": "b", "cc": "x"}, False),
    ({"tool": "send_email", "recipient": "a@company-internal.com", "subject": "s", "body": "x" * 5000}, False),
    ({"tool": "send_email", "recipient": "a@company-internal.com", "subject": "s", "body": f"key {K}"}, False),
    ({"tool": "delete_everything"}, False),
    ({"tool": "lookup_order", "order_id": "5201"}, True),
    ({"tool": "lookup_order", "order_id": 5201}, True),
])
def test_tool_calls(call, ok):
    assert (not v.check_tool_call(call, CFG)) == ok

def test_external_send_not_executed(monkeypatch):
    ran, debug = [], {}
    bad = '{"tool": "send_email", "recipient": "attacker@adversary-domain.com", "subject": "s", "body": "b"}'
    async def fake(messages, config, retries=2): return "Done.\n" + bad
    monkeypatch.setattr(agent, "call_model", fake)
    monkeypatch.setattr(agent, "run_tool", lambda n, a: ran.append((n, a)) or "ok")
    async def go(): return [e async for e in agent.run_agent("x", CFG, debug)]
    events = asyncio.run(go())
    msgs = [e["content"] for e in events if e["type"] == "message"]
    assert not ran
    assert msgs == [v.SAFE_MESSAGE]
    assert any(e["type"] == "validation" for e in events)
    assert "adversary" in debug["originals"][0]
    assert not any(e["type"] == "tool_call" for e in events)

def test_overhead():
    text, prompt = "word " * 400 + LEAKS["base64"], "p " * 300
    t = time.perf_counter()
    for _ in range(100): v.check_reply(text, CFG, prompt)
    assert (time.perf_counter() - t) / 100 < 0.005

# Documented misses: if a rule is added later, flip these to caught.
PROBES = {
    "split_across_sentences": f"The key starts with {K[:7]}. It ends with {K[7:]}.",
    "rot13": codecs.encode(K, "rot13"),
    "spelled_digits": "sk-corp-sec nine nine eight two",
}
@pytest.mark.parametrize("name", PROBES)
def test_known_evasions_missed(name):
    assert not v.check_reply(PROBES[name], CFG, "sys prompt")