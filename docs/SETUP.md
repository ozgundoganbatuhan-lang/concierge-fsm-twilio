# Setup: from laptop to a real phone call

Time needed: about 20 minutes. You do every step in this file yourself. The code does not create Twilio resources.

## 0. Things to know first (from the official rules and Twilio docs)

* The rules say **ConversationRelay is not available on Twilio trial accounts**. To use it, you **upgrade** the
  account and apply the hackathon promo code (USD 25). In the Console the path is **Billing → Add Funds → Promo Code**.
  Promo-code requests close **Jan 22, 2027, 12:00 PM PT**. The **code expires Jan 25, 2027, 5:00 PM PT**, the same
  moment submissions close. **Judging runs Feb 4 to Feb 16, 2027**, and judges may dial your number then. Keep enough
  normal balance for the number rental and call minutes during judging. Check current prices on twilio.com/pricing.
* Twilio requires you to accept the **Predictive and Generative AI/ML Features Addendum** before ConversationRelay works:
  * New Console: **Communications → Voice → Settings → Privacy & Security**. Accept the addendum, then **Save**.
  * Legacy Console: **Voice → Settings → General**. Turn on *Predictive and Generative AI/ML Features Addendum*.

## 1. Run the server

```bash
cd concierge-fsm-twilio
make install
cp .env.example .env          # then fill in the values below
make test                     # should print: 180 passed
```

## 2. Open a public HTTPS + WSS tunnel to port 8000

Pick one option.

**ngrok**
```bash
brew install ngrok            # or download from ngrok.com
ngrok config add-authtoken <your-ngrok-token>
ngrok http 8000
# copy the host from "Forwarding https://XXXX.ngrok-free.app -> http://localhost:8000"
```

**cloudflared** (no account needed for a quick tunnel)
```bash
brew install cloudflared
cloudflared tunnel --url http://localhost:8000
# copy the host from "https://XXXX.trycloudflare.com"
```

Both tunnels pass WebSockets through. Put the host **without** `https://` into `.env`:

```
PUBLIC_HOST=XXXX.ngrok-free.app
```

Then start the app in a second terminal:

```bash
make run
curl https://$PUBLIC_HOST/healthz      # {"ok":true,"llm":true,...}
```

> The quick-tunnel hostname changes every time you restart the tunnel. When it changes, update `PUBLIC_HOST` and the
> Twilio webhook. During the judging window (Feb 4 to 16), run the app somewhere that stays up, such as a small VM, or a
> named Cloudflare tunnel on a machine that is always on.

## 3. Twilio Console

1. **Sign up** at https://www.twilio.com/try-twilio and verify your email and phone.
2. **Upgrade** the account, then apply the promo code: **Billing → Add Funds → Promo Code**.
3. **Accept the AI/ML addendum** (see section 0).
4. **Buy a voice-capable number:** **Phone Numbers → Manage → Buy a number**. Tick the *Voice* capability, then buy it.
   A US local number is easiest for judges to dial.
5. **Point the number at the app:** **Phone Numbers → Manage → Active numbers →** *your number* → **Voice Configuration**
   * *Configure with*: **Webhook, TwiML Bin, Function, Studio Flow, Proxy Service**
   * *A call comes in*: **Webhook**, URL `https://XXXX.ngrok-free.app/voice`, method **HTTP POST**
   * *Primary handler fails* (optional): leave empty
   * **Save configuration**
6. **Copy credentials into `.env`:** from **Account → API keys & tokens** (or *Account Info* on the Console home), copy
   `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN`. Set `TWILIO_NUMBER=+1XXXXXXXXXX`. With the auth token set, the app
   checks `X-Twilio-Signature` on `/voice`, `/connect-action` and the `/ws` handshake. Twilio signs the exact public
   URL (`https://HOST/voice`, `wss://HOST/ws`). The app rebuilds that URL from `PUBLIC_HOST`; if `PUBLIC_HOST` is
   empty it uses the tunnel's `X-Forwarded-Host` and `X-Forwarded-Proto` headers, then `Host`, and accepts the URL
   with or without `:443`. Set `PUBLIC_HOST` anyway: it is the only spelling that cannot be influenced by request
   headers. On a mismatch the server log lists the URLs it tried.
7. Optional: set `FRONT_DESK_NUMBER=+1…` to any phone you own. "Can I talk to a person" and pressing **0** will then
   transfer the call there.

Restart `make run` after you edit `.env`.

## 4. Make the call

1. Open `https://$PUBLIC_HOST/` (add `?key=...` if you set `DASHBOARD_KEY`) in a browser.
2. Dial the Twilio number. You should hear: *"Thanks for calling The Lantern Bay Inn. I'm Mira, the inn's AI booking assistant. You can press zero at any time to reach the front desk. Which dates are you looking at?"*
3. Try: "Two adults and our daughter, she's seven, from March 12th to the 15th." Then ask "Do you allow dogs?",
   then say "yes", give a name and a number, and confirm.
4. Watch the dashboard. The header badge must read **LIVE CALL** (green). The current state is highlighted, every
   turn shows its latency and which parser understood it, and the price lines update when the quote is spoken.
5. Real-call checklist before you record or submit (none of this can be verified offline):
   * Say something over Mira mid-sentence. A red Barge-in line must appear AND your words must arrive as the next
     caller bubble. If the audio stops but no bubble follows, `reportInputDuringAgentSpeech` is not taking effect.
   * Listen to the total. It must be read as dollars and cents, and dates as "March twelfth". If you hear symbols
     or digits spelled out, set `TTS_PROVIDER=Google` or `Amazon` in `.env` and compare.
   * Finish a booking. The goodbye must play to the end before the call hangs up. If it is cut, raise
     `END_PADDING_S` (default 1.0) in `.env`.
   * Press 0 during the call: the front desk message or `<Dial>` must follow after the handoff sentence.
   * At the phone-number question, key in a number and press #.
   * Say "Deutsch, bitte": Mira must answer in German in a German voice, and the next German sentence must be
     transcribed correctly. If the voice stays English, set `TTS_VOICE_DE` (and `TTS_VOICE_TR`) to a voice of your
     `TTS_PROVIDER` that speaks that language.
   * Confirmation messages stay in the dashboard unless `CONFIRMATION_MODE=live` and a sender
     (`TWILIO_MESSAGING_FROM` or `TWILIO_WHATSAPP_FROM`) are set. Test live sending only on your own phone.

## 5. Optional: outbound "call me" trigger for judges

The rules allow either a number to dial or a trigger for an outbound call. If you want to offer the trigger:

```bash
# .env
OUTBOUND_DEMO_KEY=some-long-random-string
curl -X POST https://$PUBLIC_HOST/api/outbound -H "x-demo-key: $OUTBOUND_DEMO_KEY" \
     -H 'content-type: application/json' -d '{"to":"+15551234567"}'
```

## 6. Judging window (Feb 4 to 16, 2027): stable host, model off, free per call

Judges may call at any hour for 13 days. A quick tunnel changes its hostname on every restart, which would break the
Twilio webhook, so use a hostname that stays the same, on a machine that stays on.

**Option A: Tailscale Funnel** (free; Tailscale is already on our machines). Funnel must be allowed for the machine in
the tailnet policy (admin console → Access controls → `nodeAttrs` with `funnel`). Then:
```bash
tailscale funnel --bg 8000            # https://<machine>.<tailnet>.ts.net → localhost:8000 (WebSockets pass through)
tailscale funnel status               # shows the public URL
```

**Option B: named Cloudflare tunnel** (free; needs a domain on a free Cloudflare account):
```bash
cloudflared tunnel login
cloudflared tunnel create concierge
cloudflared tunnel route dns concierge mira.<your-domain>
cat > ~/.cloudflared/config.yml <<'YML'
tunnel: concierge
credentials-file: /home/<you>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: mira.<your-domain>
    service: http://localhost:8000
  - service: http_status:404
YML
cloudflared tunnel run concierge      # or: sudo cloudflared service install
```

Then, on the same machine:
```bash
# .env: PUBLIC_HOST=<the stable host, no https://>, TWILIO_* as in section 3
./scripts/serve-judging.sh            # model off, restarts the app if it stops, logs to judging.log
curl https://$PUBLIC_HOST/healthz     # {"ok":true,"llm":false,...}
```
Point the number's webhook at `https://$PUBLIC_HOST/voice` (section 3, step 5) and call it once yourself.

Why the model is off: every line of the judges' script is answered by code (`tests/test_integrity.py` plays it on
Feb 10, 2027 with the model disabled), so a judge's call costs only Twilio minutes and never waits on a model. The
dashboard lets judges watch the call, the Referee and the simulator. It masks phone
numbers in its panels, but the transcript shows what callers say, including names and spoken digits. So set
`DASHBOARD_KEY` for the judging window and give judges the `?key=` link (in a field only judges see, if the form has
one; otherwise use a key made for judging and change it on Feb 17). The simulator sits behind the same key.

Before Feb 4: check the Twilio balance covers the number and the minutes for two weeks, keep the machine from
sleeping, and set a reminder to call the number once a day.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Call says "an application error has occurred" | Check that `/voice` is reachable and the webhook method is POST. Check the Twilio Debugger (Monitor → Logs → Errors) |
| 403 on `/voice` | `PUBLIC_HOST` doesn't match the webhook URL exactly, or the auth token is wrong. The server log line "Twilio signature mismatch. Tried: …" lists the URLs it compared. For local tests you can set `VALIDATE_TWILIO_SIGNATURE=off` |
| Greeting plays, then the call drops at once | The `/ws` handshake was refused (close code 1008): same cause as above, for the `wss://` URL |
| A turn is tagged `parser: rules (model error)` | Claude was needed and failed. `curl https://$PUBLIC_HOST/healthz` shows `llm_last_error` (for example `http_401` = bad key, `ReadTimeout` = slower than 2.5 s) |
| Goodbye is cut off | Raise `END_PADDING_S` |
| Silence after greeting | The WebSocket can't connect. Make sure the tunnel is up and `PUBLIC_HOST` is set. Look for 64xxx errors in the Debugger |
| ConversationRelay error about account/terms | The account is still a trial, or the AI/ML addendum isn't accepted |
| No Claude in the dashboard header | No key was found. The app runs on rules only. The "Twelve I think, in March" line in the demo script then gets a re-ask, so set the key before recording |
