import asyncio
from datetime import date

from concierge.agent import CallAgent
from concierge.fsm import S
from concierge.llm import LLM, guard_phrasing, validate_slots
from concierge.telemetry import Hub

TODAY = date(2026, 12, 3)


def test_guard_rejects_new_numbers_money_and_dates():
    orig = "How many adults, and will any children be staying?"
    assert guard_phrasing(orig, "Lovely! How many adults, and any little ones joining you?")[0]
    assert not guard_phrasing(orig, "Rooms start at $99. How many adults?")[0]
    assert not guard_phrasing(orig, "How many adults? We have 3 rooms left?")[0]
    assert not guard_phrasing(orig, "How many adults for Friday?")[0]
    assert not guard_phrasing(orig, "Tell me the number of adults.")[0]  # lost the question


def test_validate_slots_drops_ungrounded_values():
    raw = {"check_in": "2027-03-14", "nights": 4, "adults": 5, "child_ages": [6, 12], "name": "Bob"}
    kept = validate_slots(raw, "um the fourteenth of march, two of us and the boy is six", TODAY)
    assert kept["check_in"] == "2027-03-14"
    assert "nights" not in kept and "adults" not in kept  # never said 4 / 5
    assert kept["child_ages"] == [6]
    assert "name" not in kept


class FakeLLM(LLM):
    """Simulates Claude: extraction returns slots, phrasing tries to sneak in a price."""
    def __init__(self):
        super().__init__(enabled=False)
        self.enabled = True
        self.phrasing = True

    async def _call(self, system, user, budget, max_tokens=200):
        if "JSON" in system:
            return '{"check_in": "2027-03-14", "nights": 3}', 5.0, "ok"
        return "Great news, rooms are only $49 tonight! Which dates would you like?", 5.0, "ok"


def test_llm_extraction_fallback_and_phrasing_guard_end_to_end():
    agent = CallAgent("x", Hub(), FakeLLM(), today=TODAY)
    agent.start()
    # Rule parser can't read this; Claude extracts; code keeps only grounded values:
    # "fourteen" was said -> check-in kept; "3 nights" was never said as a number -> dropped, so we ask.
    reply, timing = asyncio.run(agent.handle("fourteen I think, in march, for three-ish nights"))
    assert reply.state == S.DATES
    assert agent.fsm.b.check_in == date(2027, 3, 14) and agent.fsm.b.nights is None
    # The phrasing attempt with an invented $49 was rejected by the guard.
    assert "$49" not in reply.text
    assert any(m.get("rejected") for m in timing["llm"])


def test_llm_disabled_without_key(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_KEY_FILE", str(tmp_path / "missing"))
    assert LLM(enabled=True).enabled is False


# ---------- Claude's role, visible: a line the rule parser cannot read ----------

class DemoClaude(FakeLLM):
    """Mocked Claude for the demo utterance. It proposes two dates the caller said and a night
    count the caller did not say."""
    def __init__(self):
        super().__init__()
        self.phrasing = False

    async def _call(self, system, user, budget, max_tokens=200):
        return ('```json\n{"check_in": "2027-03-12", "check_out": "2027-03-15", "nights": 3, "adults": null, '
                '"children": null, "child_ages": [], "name": null, "phone": null}\n```'), 640.0, "ok"


def test_demo_utterance_rules_fail_claude_extracts_guard_drops_ungrounded():
    from concierge.sim import MESSY_DATES

    # 1. Without Claude the deterministic parser cannot read the line: it re-asks.
    hub = Hub()
    plain = CallAgent("plain", hub, LLM(enabled=False), today=TODAY)
    plain.start()
    r, t = asyncio.run(plain.handle(MESSY_DATES))
    assert r.kind == "reprompt" and r.state == S.DATES and t["parser"] == "rules" and t["llm"] == []

    # 2. With (mocked) Claude the same line moves the call forward.
    hub = Hub()
    agent = CallAgent("demo", hub, DemoClaude(), today=TODAY)
    agent.start()
    reply, timing = asyncio.run(agent.handle(MESSY_DATES))
    assert reply.state == S.GUESTS and "Friday, March 12th to Monday, March 15th" in reply.text
    assert agent.fsm.b.check_in == date(2027, 3, 12) and agent.fsm.b.check_out == date(2027, 3, 15)

    # 3. The guard log says what Claude proposed, what code kept and what it dropped.
    meta = timing["llm"][0]
    assert meta["op"] == "extract" and meta["status"] == "ok"
    assert meta["raw"] == {"check_in": "2027-03-12", "check_out": "2027-03-15", "nights": 3}
    assert meta["kept"] == {"check_in": "2027-03-12", "check_out": "2027-03-15"}
    assert meta["dropped"] == {"nights": 3}           # the caller never said "three"

    # 4. The dashboard receives exactly that on the agent turn.
    turn = [e for e in hub.events if e["event"] == "turn" and e["role"] == "agent"][-1]
    assert turn["parser"] == "claude + guard" and turn["llm"][0]["dropped"] == {"nights": 3}
    assert turn["llm_used"] is True


class BrokenClaude(FakeLLM):
    def __init__(self):
        super().__init__()
        self.phrasing = False

    async def _call(self, system, user, budget, max_tokens=200):
        return None, 2500.0, "ReadTimeout"


def test_model_error_is_logged_and_labelled_not_silent(caplog):
    from concierge.sim import MESSY_DATES

    hub = Hub()
    llm = BrokenClaude()
    agent = CallAgent("err", hub, llm, today=TODAY)
    agent.start()
    with caplog.at_level("WARNING"):
        reply, timing = asyncio.run(agent.handle(MESSY_DATES))
    assert reply.kind == "reprompt" and reply.state == S.DATES        # the caller still gets a sane re-ask
    assert timing["parser"] == "rules (model error)" and timing["llm_used"] is False
    assert llm.last_error == "extract: ReadTimeout"
    assert any("ReadTimeout" in rec.getMessage() for rec in caplog.records)
    turn = [e for e in hub.events if e["event"] == "turn" and e["role"] == "agent"][-1]
    assert turn["parser"] == "rules (model error)" and turn["llm"][0]["status"] == "ReadTimeout"


def test_bad_json_from_the_model_counts_as_a_model_error():
    class Garbage(FakeLLM):
        async def _call(self, system, user, budget, max_tokens=200):
            return "Sure! The dates are March 12 to 15.", 300.0, "ok"

    agent = CallAgent("bad", Hub(), Garbage(), today=TODAY)
    agent.start()
    _, timing = asyncio.run(agent.handle("fourteen I think, in march, for three-ish nights"))
    assert timing["parser"] == "rules (model error)" and timing["llm"][0]["status"] == "bad_json"


def test_claude_answer_with_nothing_grounded_is_labelled():
    class Guesser(FakeLLM):
        async def _call(self, system, user, budget, max_tokens=200):
            return '{"adults": 6, "nights": 9}', 300.0, "ok"

    agent = CallAgent("guess", Hub(), Guesser(), today=TODAY)
    agent.start()
    reply, timing = asyncio.run(agent.handle("blah blah"))
    assert reply.kind == "reprompt" and timing["parser"] == "rules (claude: nothing grounded)"
    assert timing["llm"][0]["dropped"] == {"adults": 6, "nights": 9}


# ---------- "spoken total == engine total" is computed, not asserted in copy ----------

def test_total_check_compares_spoken_text_with_a_fresh_engine_run():
    from concierge.agent import total_check

    hub = Hub()
    agent = CallAgent("chk", hub, LLM(enabled=False), today=TODAY)
    agent.start()
    reply, timing = asyncio.run(agent.handle("Two adults from May 3rd for 2 nights"))
    check = timing["total_check"]
    assert check == {"spoken": [agent.fsm.b.quote.total_spoken], "engine": agent.fsm.b.quote.total_spoken,
                     "match": True, "fingerprint_match": True}
    turn = [e for e in hub.events if e["event"] == "turn" and e["role"] == "agent"][-1]
    assert turn["total_check"]["match"] is True
    b = agent.fsm.b
    wrong = reply.text.replace(b.quote.total_spoken, "$1")
    assert total_check(wrong, b, TODAY)["match"] is False                       # a different amount
    assert total_check("Shall I hold it for you?", b, TODAY)["match"] is False  # no amount at all
    assert total_check(reply.text + " Only $49 tonight!", b, TODAY)["match"] is False   # an extra amount
