"""English, German and Turkish calls: language switching, localized wording around the same
deterministic engine numbers, the zero-key hint, the confirmation message (Twilio Messaging
mocked) and the front-desk handoff card."""
import asyncio
import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from concierge import confirm, i18n
from concierge.agent import CallAgent
from concierge.app import build_twiml
from concierge.fsm import S
from concierge.llm import LLM
from concierge.pricing import fmt_money, quote
from concierge.telemetry import Hub

TODAY = date(2026, 12, 3)
DTMF_ZERO = "transfer me to the front desk please"      # the phrase app.py feeds the dialog for key 0
ZERO_HINT = {"en": "press zero at any time to reach the front desk",
             "de": "Mit der Taste Null erreichen Sie jederzeit die Rezeption",
             "tr": "sıfıra basarak resepsiyona bağlanabilirsiniz"}


def call(lines, channel="test"):
    hub = Hub()
    agent = CallAgent("t", hub, LLM(enabled=False), caller_id="+15550100999", today=TODAY, channel=channel)
    first = agent.start()
    out = []
    for line in lines:
        via = "dtmf" if line == DTMF_ZERO else "speech"
        reply, _ = asyncio.run(agent.handle(line, via=via))
        out.append(reply)
        if reply.end:
            break
    return agent, [first] + out, hub


def events(hub, name):
    return [e for e in hub.events if e["event"] == name]


# ------------------------------------------------------------------ zero-key hint
@pytest.mark.parametrize("lang", i18n.LANGS)
def test_welcome_gives_zero_key_hint_in_every_language(lang):
    assert ZERO_HINT[lang] in i18n.t(lang, "welcome")


@pytest.mark.parametrize("lang,request_words", [("de", "Deutsch, bitte"), ("tr", "Türkçe lütfen")])
def test_switch_repeats_zero_key_hint_in_new_language(lang, request_words):
    _, r, hub = call([request_words])
    assert r[1].lang == i18n.code(lang) and r[1].state == S.DATES
    assert ZERO_HINT[lang] in r[1].text
    sw = events(hub, "language")
    assert sw and sw[0]["to"] == i18n.code(lang)


def test_switch_back_to_english_gives_english_hint():
    _, r, _ = call(["Deutsch, bitte", "English please"])
    assert r[2].lang == "en-US" and ZERO_HINT["en"] in r[2].text


# ------------------------------------------------------------------ detection
def test_german_first_sentence_is_detected_without_request():
    _, r, _ = call(["Guten Tag, ich möchte ein Zimmer vom 3. Mai für 2 Nächte"])
    assert r[1].lang == "de-DE" and r[1].state == S.GUESTS
    assert "dritten Mai" in r[1].text and "2 Nächte" in r[1].text


def test_turkish_first_sentence_is_detected_without_request():
    _, r, _ = call(["Merhaba, 3 Mayıs'tan itibaren iki gece oda istiyorum"])
    assert r[1].lang == "tr-TR" and r[1].state == S.GUESTS and "3 Mayıs" in r[1].text


def test_english_caller_stays_english():
    _, r, hub = call(["Hi, two adults from May 3rd for two nights"])
    assert r[1].lang == "en-US" and not events(hub, "language")


# ------------------------------------------------------------------ same engine, three wordings
@pytest.mark.parametrize("lang,lines,spoken", [
    ("en", ["Two adults from March 12th to the 15th"], "$588.84"),
    ("de", ["Deutsch bitte", "vom 12. bis 15. März zwei Erwachsene"], "588,84 US-Dollar"),
    ("tr", ["Türkçe lütfen", "12 Mart'tan 15 Mart'a kadar iki yetişkin"], "588,84 ABD doları"),
])
def test_quote_is_the_same_engine_total_in_every_language(lang, lines, spoken):
    agent, r, hub = call(lines)
    q = quote(date(2027, 3, 12), date(2027, 3, 15), 2, [])
    assert r[-1].state == S.QUOTE and spoken in r[-1].text
    assert agent.fsm.b.quote.total == q.total == Decimal("588.84")
    check = [e for e in events(hub, "turn") if e.get("total_check")][-1]["total_check"]
    assert check["match"] is True


@pytest.mark.parametrize("lang,expect", [("en", "Friday, March 12th"), ("de", "Freitag, den zwölften März"),
                                         ("tr", "12 Mart Cuma")])
def test_dates_are_read_the_local_way(lang, expect):
    assert i18n.say_date(date(2027, 3, 12), lang) == expect


def test_money_is_written_the_local_way():
    assert fmt_money(Decimal("1906.92"), "en") == "$1,906.92"
    assert fmt_money(Decimal("1906.92"), "de").startswith("1.906,92")
    assert fmt_money(Decimal("1906.92"), "tr").startswith("1.906,92")


def test_turkish_age_before_noun_is_not_a_second_child():
    _, r, _ = call(["Türkçe lütfen", "12 Mart'tan 15 Mart'a kadar iki yetişkin ve 7 yaşında bir çocuk"])
    assert r[-1].state == S.QUOTE and "1 çocuk" in r[-1].text and "2 çocuk" not in r[-1].text


def test_german_full_booking_places_hold_and_renders_german_confirmation():
    agent, r, hub = call(["Deutsch bitte", "vom 12. bis 15. März zwei Erwachsene und unsere Tochter sie ist 7",
                          "Ja, gerne", "Mein Name ist Jonas Weber", "+49 151 2345 6789", "Ja, das stimmt"])
    assert r[-1].state == S.CLOSED and r[-1].end["reason"] == "hold_placed"
    assert r[-1].end["total"] == "906.92" and "Auf Wiederhören" in r[-1].text
    conf = events(hub, "confirmation")
    assert len(conf) == 1 and conf[0]["status"] == "simulated" and conf[0]["sent"] is False
    body = conf[0]["body"]
    assert "Ihr Zimmer ist vorgemerkt" in body and "906,92 US-Dollar" in body and r[-1].end["ref"] in body
    assert "+49" not in conf[0]["to"] or "•" in conf[0]["to"] or "*" in conf[0]["to"]     # masked on screen


def test_turkish_full_booking_by_keypad():
    _, r, hub = call(["Türkçe lütfen", "12 Mart'tan 15 Mart'a kadar iki yetişkin", "Evet, ayırın",
                      "Adım Ayşe Yılmaz", "5552014477", "Evet, doğru"])
    assert r[-1].state == S.CLOSED and r[-1].end["lang"] == "tr-TR"
    body = events(hub, "confirmation")[0]["body"]
    assert "odanız ön rezervasyona alındı" in body and "588,84 ABD doları" in body


# ------------------------------------------------------------------ TwiML
def test_twiml_declares_the_other_languages(monkeypatch):
    monkeypatch.delenv("DEFAULT_LANGUAGE", raising=False)
    x = build_twiml("example.org")
    assert 'language="en-US"' in x and '<Language code="de-DE"' in x and '<Language code="tr-TR"' in x


# ------------------------------------------------------------------ confirmation message
END = {"reason": "hold_placed", "ref": "LBC680", "check_in": "2027-03-12", "check_out": "2027-03-15", "adults": 2,
       "child_ages": [7], "name": "Alex Morgan", "phone": "+15552014477", "total": "906.92", "room": "Family Loft"}


@pytest.mark.parametrize("lang,words", [
    ("en", ["Fri, Mar 12, 2027", "3 nights", "$906.92", "Cancel: https://example.com/cancel/LBC680"]),
    ("de", ["Fr. 12.03.2027", "3 Nächte", "906,92 US-Dollar", "Stornieren: "]),
    ("tr", ["12.03.2027 Cum", "3 gece", "906,92 ABD doları", "İptal: "]),
])
def test_confirmation_text_per_language(lang, words):
    body = confirm.render(END, lang)
    assert "LBC680" in body and "Family Loft" in body
    for w in words:
        assert w in body, (w, body)


class FakeTwilio:
    """A mock transport for the Twilio Messages API: records each request, answers like Twilio."""

    def __init__(self, status=201):
        self.requests, self.status = [], status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={"sid": "SMtest", "status": "queued"})

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def _form(req):
    return dict(httpx.QueryParams(req.content.decode()))


def _dispatch(monkeypatch, fake, call_channel="twilio", channel="sms", **env):
    monkeypatch.setenv("CONFIRMATION_MODE", "live")
    monkeypatch.setenv("CONFIRMATION_CHANNEL", channel)
    monkeypatch.setenv("TWILIO_MESSAGING_FROM", "+15550001111")
    monkeypatch.setenv("TWILIO_WHATSAPP_FROM", "+15550002222")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(confirm, "messenger", confirm.TwilioMessenger("ACtest", "secret", fake.client()))
    hub = Hub()

    async def go():
        task = confirm.dispatch(hub, "CA1", call_channel, END, "de")
        if task:
            await task
    asyncio.run(go())
    return hub


def test_live_sms_goes_to_twilio_messages_api(monkeypatch):
    fake = FakeTwilio()
    hub = _dispatch(monkeypatch, fake)
    (req,) = fake.requests
    assert req.method == "POST" and req.url.path == "/2010-04-01/Accounts/ACtest/Messages.json"
    f = _form(req)
    assert f["To"] == "+15552014477" and f["From"] == "+15550001111" and "906,92 US-Dollar" in f["Body"]
    status = events(hub, "confirmation_status")[0]
    assert status["sent"] is True and status["message_sid"] == "SMtest"


def test_live_whatsapp_uses_whatsapp_addresses(monkeypatch):
    fake = FakeTwilio()
    _dispatch(monkeypatch, fake, channel="whatsapp")
    f = _form(fake.requests[0])
    assert f["To"] == "whatsapp:+15552014477" and f["From"] == "whatsapp:+15550002222"


def test_simulated_calls_never_send_even_in_live_mode(monkeypatch):
    fake = FakeTwilio()
    hub = _dispatch(monkeypatch, fake, call_channel="relay-sim")
    assert fake.requests == []
    assert events(hub, "confirmation")[0]["status"] == "simulated"


def test_twilio_error_is_reported_not_raised(monkeypatch):
    fake = FakeTwilio(status=400)
    hub = _dispatch(monkeypatch, fake)
    status = events(hub, "confirmation_status")[0]
    assert status["status"] == "failed" and status["sent"] is False and "400" in status["error"]


def test_confirmation_off_does_nothing(monkeypatch):
    monkeypatch.setenv("CONFIRMATION_MODE", "off")
    hub = Hub()
    assert confirm.dispatch(hub, "CA1", "twilio", END, "en") is None and not hub.events


# ------------------------------------------------------------------ handoff card
def test_zero_in_german_call_builds_handoff_card_with_open_question():
    _, r, hub = call(["Deutsch bitte", "vom 12. bis 15. März zwei Erwachsene", "Haben Sie eine Sauna?", DTMF_ZERO])
    end = r[-1].end
    assert r[-1].state == S.HANDOFF and end["reason"] == "caller_requested_human"
    card = end["handoff"]
    assert card["trigger"] == "pressed 0" and card["language"] == "de-DE" and card["stage"] == "QUOTE"
    assert card["caller_intent"] == "Book a room: quote given, hold not placed"
    assert card["collected"]["total"] == "588.84" and card["collected"]["room"] == "Harbour View Double"
    assert card["missing"] == ["name", "phone"]
    assert "Sauna" in card["open_question"]
    # The card travels as JSON inside handoffData, which must be a string.
    assert json.loads(json.dumps(end))["handoff"]["summary"].startswith("German-speaking caller, pressed 0")
    shown = [e for e in events(hub, "turn") if e.get("end")][-1]["end"]["handoff"]
    assert shown["summary"] == card["summary"]


@pytest.mark.parametrize("lang,first", [("en", "Hi there"), ("de", "Deutsch bitte"), ("tr", "Türkçe lütfen")])
def test_zero_at_the_start_hands_off_in_every_language(lang, first):
    _, r, _ = call([first, DTMF_ZERO])
    card = r[-1].end["handoff"]
    assert r[-1].state == S.HANDOFF and r[-1].lang == i18n.code(lang)
    assert card["open_question"] == "Agent was waiting for: Which dates the caller wants to stay"
    assert card["caller_intent"].startswith(("Speak to the front desk", "Information request"))
