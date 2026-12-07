"""Scripted text simulations of whole phone calls through the real agent stack."""
import asyncio
from datetime import date

from concierge.agent import CallAgent
from concierge.fsm import S
from concierge.llm import LLM
from concierge.telemetry import Hub

TODAY = date(2026, 12, 3)


def call(lines, caller_id="+15550100999", interrupts=None):
    """Run a scripted call. interrupts: {turn_index: heard_text} -> barge-in before that caller turn."""
    hub = Hub()
    agent = CallAgent("t", hub, LLM(enabled=False), caller_id=caller_id, today=TODAY, channel="test")
    agent.start()
    out = []
    for i, line in enumerate(lines):
        if interrupts and i in interrupts:
            agent.interrupt(interrupts[i])
        reply, _ = asyncio.run(agent.handle(line))
        out.append(reply)
        if reply.end:
            break
    return agent, out, hub


def states(replies):
    return [r.state for r in replies]


def test_happy_path_full_booking():
    agent, r, _ = call([
        "Hi, I'd like a room from March 12th to the 15th",
        "Two adults and our daughter, she's seven",
        "Yes please",
        "My name is Alex Morgan",
        "five five five, two zero one, four four seven seven",
        "Yes, that's right",
    ])
    assert states(r) == [S.GUESTS, S.QUOTE, S.NAME, S.PHONE, S.SUMMARY, S.CLOSED]
    assert "$906.92" in r[1].text and "$906.92" in r[4].text
    assert r[-1].end["reason"] == "hold_placed" and r[-1].end["total"] == "906.92"
    assert r[-1].end["proof"] == agent.fsm.b.quote.proof


def test_everything_in_one_breath_skips_to_quote():
    _, r, _ = call(["Two adults from May 3rd for 2 nights"])
    assert r[0].state == S.QUOTE and r[0].kind == "quote"


def test_children_without_ages_asks_ages_then_quotes():
    _, r, _ = call(["April 6th for 2 nights", "two adults and two kids", "they are 3 and 10"])
    assert states(r) == [S.GUESTS, S.CHILD_AGES, S.QUOTE]
    assert "aged 3 and 10" in r[2].text


def test_faq_mid_flow_answers_from_card_and_reasks():
    _, r, _ = call(["Do you have parking?", "March 1st for one night"])
    assert r[0].kind == "faq" and "free on-site parking" in r[0].text
    assert r[0].state == S.DATES and r[1].state == S.GUESTS


def test_unknown_question_never_invents_answer():
    _, r, _ = call(["Is there a rooftop helipad?"])
    assert "not on my information card" in r[0].text
    assert r[0].state == S.DATES


def test_price_question_before_dates_defers_to_engine():
    _, r, _ = call(["How much is a room?"])
    assert "$" not in r[0].text and "exact total" in r[0].text


def test_polite_exit_any_time():
    _, r, _ = call(["March 12 to 14", "no thanks, I'm not interested, bye"])
    assert r[-1].state == S.CLOSED and r[-1].kind == "exit"
    assert r[-1].end["reason"] == "caller_exit"


def test_decline_quote_twice_closes_politely():
    _, r, _ = call(["May 3rd for 2 nights", "two adults", "no", "no"])
    assert r[2].state == S.QUOTE and r[3].state == S.CLOSED
    assert r[3].end["reason"] == "declined_quote"


def test_human_request_hands_off_with_context():
    _, r, _ = call(["May 3rd for 2 nights", "can I speak to a real person?"])
    assert r[-1].state == S.HANDOFF
    assert r[-1].end["reason"] == "caller_requested_human"
    assert r[-1].end["check_in"] == "2027-05-03"


def test_three_misunderstandings_escalate_to_front_desk():
    _, r, _ = call(["blah", "hmm", "uh"])
    assert [x.kind for x in r] == ["reprompt", "reprompt", "handoff"]
    assert "front desk" in r[1].text


def test_group_too_large_goes_to_reservations_team():
    _, r, _ = call(["May 3rd for 2 nights", "four adults and three kids aged 5, 6 and 8"])
    assert r[-1].state == S.HANDOFF and r[-1].end["reason"] == "group_booking"


def test_correction_in_summary_requotes_and_returns_to_summary():
    _, r, _ = call([
        "May 3rd for 2 nights", "two adults", "yes", "Sam Lee", "use this number",
        "no, change the dates", "May 10th for 3 nights",
    ])
    assert r[4].state == S.SUMMARY
    assert r[5].state == S.DATES
    assert r[6].state == S.SUMMARY and "Monday, May 10" in r[6].text
    assert "plus 1, 5 5 5" in r[4].text  # caller ID used and read back digit by digit


def test_barge_in_during_summary_blocks_blind_confirmation():
    # Caller says "yes" while the summary was still being read (total never heard) -> restate, don't book.
    _, r, _ = call(
        ["May 3rd for 2 nights", "two adults", "yes", "Sam Lee", "five five five one two three four five six seven",
         "yes"],
        interrupts={5: "Let me confirm everything once: Harbour"},
    )
    assert r[5].state == S.SUMMARY and r[5].kind == "summary"
    assert r[5].end is None


def test_barge_in_with_new_information_is_used():
    _, r, _ = call(["May 3rd for 2 nights", "two adults", "actually make it three adults"],
                   interrupts={2: "For Monday, May 3"})
    assert r[2].state == S.QUOTE and "3 adults" in r[2].text


def test_repeat_request_repeats_last_line():
    _, r, _ = call(["May 3rd for 2 nights", "sorry, can you repeat that?"])
    assert r[1].text == r[0].text and r[1].state == S.GUESTS


def test_telemetry_records_states_latency_and_price_proof():
    agent, r, hub = call(["Two adults from May 3rd for 2 nights"])
    turns = [e for e in hub.events if e["event"] == "turn" and e["role"] == "agent"]
    last = turns[-1]
    assert last["state"] == "QUOTE" and last["prev_state"] == "DATES"
    assert last["quote"]["proof"] == agent.fsm.b.quote.proof
    assert last["total_ms"] < 200  # deterministic path is fast


def test_caller_hears_at_most_one_apology_per_call():
    # Two separate misunderstandings in one call (the miss counter resets in between).
    _, r, _ = call(["blah", "May 3rd for 2 nights", "hmm", "two adults", "maybe", "yes", "x"])
    texts = [x.text for x in r]
    assert sum(t.startswith("Sorry") for t in texts) == 1
    assert sum("didn't catch" in t for t in texts) <= 1
    assert r[2].kind == "reprompt" and r[2].text == "How many adults, and any children?"


def test_second_miss_in_a_row_is_reworded_not_repeated():
    _, r, _ = call(["blah", "hmm"])
    assert r[0].text.startswith("Sorry, I didn't catch the dates.")
    assert "didn't catch" not in r[1].text and r[1].text.startswith("Which dates would you like?")
    assert r[1].text.endswith("Or say 'front desk' and I'll connect you.")


def test_dates_are_spoken_with_ordinals_and_sentences_stay_short():
    from concierge.fsm import ordinal

    assert [ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 31)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "23rd", "31st"]
    _, r, _ = call(["May 1st to the 3rd", "two adults", "yes", "Sam Lee", "five five five one two three four five six seven"])
    assert "Saturday, May 1st to Monday, May 3rd" in r[0].text
    import re
    for reply in r:
        for sentence in re.split(r"(?<=[.!?])\s+", reply.text):
            assert len(sentence.split()) <= 24, sentence
