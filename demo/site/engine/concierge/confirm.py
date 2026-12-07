"""Written confirmation after a hold: an SMS or WhatsApp message through Twilio Messaging.

The message repeats what the caller agreed to on the phone, in the language of the call:
dates, room, party, the price engine's total, the hold reference and a cancel link
(a placeholder URL: there is no cancel page yet).

Nothing is sent unless it is switched on:

    CONFIRMATION_MODE=sim    (default) render the message and show it in the dashboard as a
                             phone mock. No request goes to Twilio.
    CONFIRMATION_MODE=live   send it with the Twilio Messages API. Only for real phone calls:
                             simulator and test sessions are always rendered, never sent.
    CONFIRMATION_MODE=off    do nothing.
    CONFIRMATION_CHANNEL=sms | whatsapp      (default sms)

Live sending needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and a sender: TWILIO_MESSAGING_FROM
(or TWILIO_NUMBER) for SMS, TWILIO_WHATSAPP_FROM for WhatsApp, or TWILIO_MESSAGING_SERVICE_SID.
API: POST https://api.twilio.com/2010-04-01/Accounts/{AccountSid}/Messages.json with To, From
(or MessagingServiceSid) and Body; WhatsApp addresses are written "whatsapp:+E164"
(https://www.twilio.com/docs/messaging/api/message-resource, read 2026-12-04).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import date
from decimal import Decimal

import httpx

from . import hotel as H
from . import i18n
from .pricing import fmt_money
from .telemetry import Hub, mask_phone

log = logging.getLogger("concierge.confirm")
API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
SIM_CHANNELS = {"simulator", "cli", "test", "relay-sim"}      # sessions that are never a real phone call
E164 = re.compile(r"\+[1-9]\d{7,14}")
DEFAULT_CANCEL_URL = "https://example.com/cancel/{ref}"       # placeholder: no cancel page exists yet

_DAY = {"en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "de": ["Mo.", "Di.", "Mi.", "Do.", "Fr.", "Sa.", "So."],
        "tr": ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]}
_MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

TEXT = {
    "en": ("{hotel}: your room is on hold.\nRef: {ref}\n{room}\n{a} to {b} ({n})\n{party}\n"
           "Total: {total}, taxes and breakfast included\nOur front desk will call you within the hour to confirm "
           "and take payment.\nCancel: {cancel}"),
    "de": ("{hotel}: Ihr Zimmer ist vorgemerkt.\nNr.: {ref}\n{room}\n{a} bis {b} ({n})\n{party}\n"
           "Gesamtpreis: {total}, inkl. Steuern und Frühstück\nUnsere Rezeption ruft Sie innerhalb einer Stunde an, "
           "um zu bestätigen und die Zahlung aufzunehmen.\nStornieren: {cancel}"),
    "tr": ("{hotel}: odanız ön rezervasyona alındı.\nKod: {ref}\n{room}\n{a} - {b} ({n})\n{party}\n"
           "Toplam: {total}, vergiler ve kahvaltı dahil\nResepsiyonumuz teyit ve ödeme için bir saat içinde sizi "
           "arayacak.\nİptal: {cancel}"),
}


def _written_date(d: date, lang: str) -> str:
    day = _DAY[lang][d.weekday()]
    if lang == "en":
        return f"{day}, {_MON[d.month - 1]} {d.day}, {d.year}"
    return f"{day} {d.day:02d}.{d.month:02d}.{d.year}" if lang == "de" else f"{d.day:02d}.{d.month:02d}.{d.year} {day}"


def render(end: dict, lang: str = "en") -> str:
    """The confirmation text, built only from the `end` data of a placed hold. The total is the
    price engine's number (`end["total"]`), written for the language."""
    lang = lang if lang in TEXT else "en"
    a, b = date.fromisoformat(end["check_in"]), date.fromisoformat(end["check_out"])
    return TEXT[lang].format(
        hotel=H.HOTEL_NAME if lang == "en" else i18n.HOTEL_SHORT, ref=end["ref"], room=end.get("room") or "",
        a=_written_date(a, lang), b=_written_date(b, lang), n=i18n.say_nights((b - a).days, lang),
        party=i18n.say_party(end["adults"], end.get("child_ages") or [], lang),
        total=fmt_money(Decimal(end["total"]), lang),
        cancel=os.getenv("CANCEL_URL_TEMPLATE", DEFAULT_CANCEL_URL).format(ref=end["ref"]))


def to_e164(phone: str | None) -> str | None:
    """The guest's number as E.164, or None. Ten bare digits get DEFAULT_COUNTRY_CODE (default +1)."""
    p = re.sub(r"[^\d+]", "", phone or "")
    if E164.fullmatch(p):
        return p
    if re.fullmatch(r"\d{10}", p):
        p = os.getenv("DEFAULT_COUNTRY_CODE", "+1") + p
        return p if E164.fullmatch(p) else None
    return None


class TwilioMessenger:
    """Minimal Twilio Messages API client. `client` can be any httpx.AsyncClient, which is how
    the tests replace the network with a mock transport."""

    def __init__(self, account_sid: str, auth_token: str, client: httpx.AsyncClient | None = None):
        self.sid, self.token, self.client = account_sid, auth_token, client

    @classmethod
    def from_env(cls) -> "TwilioMessenger | None":
        sid, token = os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN")
        return cls(sid, token) if sid and token else None

    @staticmethod
    def sender(channel: str) -> dict | None:
        """The From / MessagingServiceSid form fields for a channel, or None when none is configured."""
        if channel == "whatsapp":
            frm = os.getenv("TWILIO_WHATSAPP_FROM")
            if frm:
                return {"From": frm if frm.startswith("whatsapp:") else "whatsapp:" + frm}
            return None
        frm = os.getenv("TWILIO_MESSAGING_FROM") or os.getenv("TWILIO_NUMBER")
        if frm:
            return {"From": frm}
        service = os.getenv("TWILIO_MESSAGING_SERVICE_SID")
        return {"MessagingServiceSid": service} if service else None

    async def send(self, to: str, body: str, channel: str = "sms") -> dict:
        sender = self.sender(channel)
        if not sender:
            raise RuntimeError(f"no sender configured for {channel}")
        form = {"To": ("whatsapp:" + to) if channel == "whatsapp" else to, "Body": body, **sender}
        client = self.client or httpx.AsyncClient(timeout=10)
        try:
            r = await client.post(API.format(sid=self.sid), data=form, auth=(self.sid, self.token))
        finally:
            if client is not self.client:
                await client.aclose()
        if r.status_code >= 300:
            raise RuntimeError(f"Twilio Messaging answered HTTP {r.status_code}")
        data = r.json()
        return {"sid": data.get("sid"), "status": data.get("status")}


messenger: TwilioMessenger | None = None      # set by tests; otherwise built from the environment


def dispatch(hub: Hub, session: str, call_channel: str, end: dict, lang: str = "en") -> asyncio.Task | None:
    """Called once when a hold is placed. Publishes a `confirmation` event with the rendered
    message (the dashboard draws it as a phone mock) and, only in live mode on a real phone
    call, starts sending it in the background. Returns that task, or None when nothing is sent."""
    mode = os.getenv("CONFIRMATION_MODE", "sim").lower()
    if mode == "off":
        return None
    channel = "whatsapp" if os.getenv("CONFIRMATION_CHANNEL", "sms").lower() == "whatsapp" else "sms"
    body = render(end, lang)
    to = to_e164(end.get("phone"))
    ev = {"channel": channel, "to": mask_phone(to or end.get("phone")), "body": body, "ref": end.get("ref"),
          "lang": i18n.code(lang), "mode": "sim", "status": "simulated", "sent": False}
    client = messenger or TwilioMessenger.from_env()
    if mode != "live" or call_channel in SIM_CHANNELS:
        hub.publish(session, "confirmation", **ev)
        return None
    problem = ("the guest's number is not a full international number" if not to
               else "Twilio credentials are not configured" if not client
               else f"no {channel} sender is configured" if not client.sender(channel) else None)
    if problem:
        hub.publish(session, "confirmation", **{**ev, "mode": "live", "status": "not_sent", "error": problem})
        log.warning("call %s: confirmation not sent: %s.", session, problem)
        return None
    hub.publish(session, "confirmation", **{**ev, "mode": "live", "status": "sending"})

    async def _send() -> None:
        try:
            res = await client.send(to, body, channel)
            hub.publish(session, "confirmation_status", status=res.get("status") or "queued", sent=True,
                        message_sid=res.get("sid"))
        except (httpx.HTTPError, RuntimeError, ValueError) as e:
            # Never silent, and never the caller's problem: the hold stands, the dashboard shows why.
            hub.publish(session, "confirmation_status", status="failed", sent=False, error=str(e)[:200])
            log.warning("call %s: confirmation message failed: %s", session, e)
    return asyncio.create_task(_send())
