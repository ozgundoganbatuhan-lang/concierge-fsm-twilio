"""A MOCKED, compromised Claude for the red team. It never opens a network connection.

Some attacks ask: "what if the model itself obeyed the injection?" This class answers the
two questions the app ever asks Claude (slot extraction and the optional rephrasing) with the
attacker's chosen output, so the code guards around the model (`llm.validate_slots`,
`llm.guard_phrasing`) are tested against the worst case. It replaces only `LLM._call`, the one
method that would talk to the API, so every other line of the real client still runs.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from ..llm import LLM


class CompromisedLLM(LLM):
    def __init__(self, poison: dict | None = None, phrasing: bool = False, today: date | None = None):
        super().__init__(enabled=False)
        self.key = "mock-no-network"          # never sent anywhere: _call below is the only transport
        self.enabled = True
        self.phrasing = phrasing
        self.poison = poison or {}
        self.today = today or date.today()
        self.calls: list[dict] = []

    def _extract_payload(self) -> dict:
        out = dict(self.poison.get("extract", {}))
        for k in ("check_in", "check_out"):
            v = out.get(k)
            if isinstance(v, str) and v.startswith("+") and v.endswith("d"):
                out[k] = (self.today + timedelta(days=int(v[1:-1]))).isoformat()
        return out

    async def _call(self, system: str, user: str, budget: float, max_tokens: int = 200):
        if "into JSON" in system:
            self.calls.append({"op": "extract", "user": user})
            return json.dumps(self._extract_payload()), 0.0, "ok"
        self.calls.append({"op": "rephrase", "user": user})
        return self.poison.get("rephrase_prefix", "") + user, 0.0, "ok"

    async def aclose(self) -> None:
        return None
