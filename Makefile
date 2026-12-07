.PHONY: install test run sim demo demo-claude sim-call bench sim-video redteam demo-site demo-parity demo-deploy
install:
	python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
test:
	.venv/bin/python -m pytest -q
run:
	set -a; [ -f .env ] && . ./.env; set +a; .venv/bin/uvicorn concierge.app:app --host 0.0.0.0 --port 8000
sim:
	.venv/bin/python -m concierge.sim
demo:
	.venv/bin/python -m concierge.sim --script demo
demo-claude:
	.venv/bin/python -m concierge.sim --script claude --llm
# SIMULATED ConversationRelay calls against a local server. No Twilio, no phone network.
sim-call:
	.venv/bin/python -m concierge.relay_sim --scenario booking
bench:
	.venv/bin/python -m concierge.relay_sim --bench 20
sim-video:
	.venv/bin/python scripts/record_simulated_call.py
# SIMULATED red-team calls (attack library + deterministic mutations) through the local
# ConversationRelay simulator. No Twilio, no paid model. Writes docs/redteam/scorecard.json;
# open /redteam on a running server to see it.
redteam:
	.venv/bin/python -m concierge.redteam --variants 2
# Public judge demo: a static REPLAY of simulator calls (no phone, no Twilio, no model), in demo/site.
# demo-site records the calls + a red-team run; demo-parity proves the in-browser engine reproduces
# every recording (needs Node + Playwright via NODE_PATH, and cdn.jsdelivr.net for Pyodide).
demo-site:
	.venv/bin/python -m concierge.demo_export
demo-parity:
	node scripts/demo_parity.cjs demo/site
demo-deploy:
	cd demo/site && npx vercel --prod --yes
