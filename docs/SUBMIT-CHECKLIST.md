# Submission checklist: Twilio Voice AI Hackathon

Checked against the official pages on 2026-12-07:

- Overview and "What to Submit": https://twilio.devpost.com/
- Official Rules: https://twilio.devpost.com/rules
- FAQs (video, AI narration, live-call guidance): https://twilio.devpost.com/details/faqs
- Resources (promo code, starter kits): https://twilio.devpost.com/resources
- Submit: https://devpost.com/submit-to/31893-twilio-voice-ai-hackathon

**Deadline: January 25, 2027, 5:00 PM PT** (January 26, 04:00 Türkiye time). Judging runs February 4 to 16, 2027;
winners are announced February 19. After the deadline nothing may change until winners are announced: not the
Devpost page, the video, the repository or the live app (FAQ). Keep working in a fork.

> **BLOCKED until the real line exists.** No call has gone through Twilio yet. ConversationRelay does not run on trial
> accounts, so the account must be upgraded with the hackathon promo code. Every item marked **BLOCKED** below
> depends on that. Promo code requests: form linked on the Resources page, last request **January 22, 2027, 12:00 PM
> PT**, not processed **December 23 to January 4**, allow 3 business days, code expires January 25, 5:00 PM PT.

## What the rules require

| Requirement (source) | Rule text, short | Status |
|---|---|---|
| Required tech (Rules §4 "What to Build", FAQ) | Real-time voice AI agent on ConversationRelay, Agent Connect, Media Streams or Elastic SIP Trunking | Code is written for ConversationRelay and tested against a local simulator. **BLOCKED**: never run on Twilio |
| Functionality (Rules §4) | Must run consistently, "function as depicted in the video and/or text", and **provide a phone number to dial or an outbound-call trigger** | **BLOCKED**: no number |
| Phone number field (Rules §5) | "Include the phone number you used in your Project" | **BLOCKED** |
| Repository (Rules §5) | Public GitHub/GitLab/Bitbucket, open source license file, license visible in the About section | Done: github.com/ozgundoganbatuhan-lang/concierge-fsm-twilio, MIT |
| Text description (Rules §5) | Features and functionality; what it does, who it is for, how it uses Twilio | Draft ready: `~/Desktop/Twilio-Devpost-FINAL.md` |
| Video (Rules §5) | **Less than 3 minutes**; judges need not watch past 3:00; public on YouTube; shows the project functioning on its intended device; no third-party trademarks, copyrighted music or material without permission | v1 is 2:19, simulator replay only (see below). Upload is **USER** |
| Video content (FAQ "What should my demo video show?") | "A real, live call working end-to-end … do not use mockups or pre-recorded audio"; show a live call in the first 10 to 15 seconds | **BLOCKED**: v1 has a marked slot at 0:00 to 0:17 for the real-call clip |
| AI narration (FAQ "Using AI") | "Narrate your demo video. Use your own voice or an AI voice … Make sure the narration is accurate." Don't use AI to "fake what's working. Show a real call, live." | Allowed. v1 uses Google Chirp 3 HD "Charon", disclosed on the end card and in the description |
| Language (Rules §5) | English, or English translation of video, description and testing instructions | English; the German call is subtitled by the on-screen transcript and the narration |
| Testing access (Rules §5) | Website, functioning demo, test build, a phone number, or an outbound trigger; free and unrestricted until **Feb 16, 2027, 5:00 PM PT**; credentials if behind a login | The replay demo (https://concierge-fsm-twilio.vercel.app) is public, no login. The phone path is **BLOCKED** |
| New work (Rules §4, FAQ) | New, or significantly updated after Dec 1, 2026, explained in the description | Written from scratch after Dec 1, 2026 (stated in the description) |
| Architecture write-up (Rules §5, optional) | Diagram of the Twilio voice stack and AI backend | `docs/architecture.png` |
| Multiple submissions | Allowed only if substantially different | One submission, Track 1 |
| Prizes | Track 1: $7,500 / $3,000; 6 × $1,500 honorable mentions; one prize per project | |

Judging: Stage One is pass/fail (fits the theme and uses the required Twilio API). Stage Two weighs five criteria
equally: Technological Implementation, Design, Potential Impact, Innovation/Idea, Presentation. Presentation asks
"Does the video show a live call working end to end?" Judges may score from the description, images and video alone.

## Devpost form fields

| Field | Source |
|---|---|
| Project name, elevator pitch, track | `~/Desktop/Twilio-Devpost-FINAL.md` |
| About the project (Inspiration, What it does, How we built it, Challenges, Accomplishments, What we learned, What's next) | same file |
| Built with | same file |
| Try it out links | Replay demo first, repository second; the live dashboard only once the line exists |
| Video demo link | YouTube, **Public** (USER uploads `docs/video/final/twilio-v1.mp4` + `.srt`) |
| Image gallery | `docs/*.png` with captions ≤ 140 characters (listed in the Devpost file) |
| Phone number used in the project | **BLOCKED** |
| Testing instructions | same file; phone steps marked as pending until the number exists |
| Built during the submission period? | Yes, from scratch after Dec 1, 2026 |
| Architecture diagram (optional) | `docs/architecture.png` |

## What is ready now

- [x] Public repository with MIT license, 198 offline tests, CI.
- [x] Public replay demo: https://concierge-fsm-twilio.vercel.app (labelled REPLAY / SIMULATED CALL on every page).
- [x] Video v1 (`docs/video/final/twilio-v1.mp4`, 2:19, 1920×1080, narrated, captions in `twilio-v1.srt`,
      small copy `twilio-v1-yt.mp4`). Every scene after the slot is labelled "Simulator replay — not a live phone call".
      Kept out of git (`docs/video/final/` is ignored).
- [x] Devpost text: `~/Desktop/Twilio-Devpost-FINAL.md`.
- [x] Judge brief: `docs/Twilio-Judge-Brief.pdf`.

## BLOCKED until the real line exists (USER steps first)

1. **USER:** request the $25 promo code (form on the Resources page; draft text in `~/Desktop/Twilio-Promo-Talep.md`)
   before December 23 if possible, at the latest January 22, 12:00 PM PT.
2. **USER:** upgrade the Twilio account, redeem the code (Billing → Add more funds → Redeem promo code), buy a US number.
   Charges beyond the $25 are the entrant's: check pricing before buying.
3. Deploy the backend on a host that keeps a WebSocket open through Feb 16 (`scripts/serve-judging.sh`, `docs/SETUP.md`;
   Vercel static hosting cannot serve the WebSocket). Ask before any paid plan.
4. Place one real end-to-end call (`docs/DEMO-SCRIPT.md`, model off). Check the dashboard shows **LIVE CALL**.
5. Record the real call and drop it into the 0:00 to 0:17 slot of the video (replace the slot's picture and narration,
   keep the rest). Then the first line of the video can say "a real phone call". Not before.
6. Fill the "Phone number" field and add the live dashboard + `/redteam` to "Try it out", below the replay demo.
7. Remove the "no real call yet" sentences from the description only after step 4 is true.
8. Keep the number and host up, free and unrestricted, until February 16, 2027, 5:00 PM PT.

## If there is still no line by January 25

Submit anyway with the phone field empty or marked "not connected", the replay demo as the testing link, and the
v1 video. The description already says plainly that no real call has been made. Expect a Stage One risk: the rules
ask for a number or an outbound trigger, and the FAQ asks for a real live call in the video.

## Before every push or upload

- Secret scan: `git grep -nE "(AC[0-9a-f]{32}|SK[0-9a-f]{32}|sk-ant-|AIza[0-9A-Za-z_-]{35}|-----BEGIN)" -- ':!docs/SUBMIT-CHECKLIST.md'` must print nothing (this file is excluded because it contains the pattern).
- `.env` stays untracked; `docs/video/final/` and `docs/video/draft/` stay out of git.
- Video: no third-party logos or music; the only voices are the disclosed synthetic narration (and, later, the real call).
