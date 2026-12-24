"""A false Jev at the HTTP client of `app/jev.py`: it records each text that leaves, and gives a score."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator
from unittest.mock import patch

import httpx

from app import jev


@contextlib.contextmanager
def false_jev(score: float | Callable[[str], float] = 0.1) -> Iterator[list[str]]:
    """The states that `app.jev` sends inside the block, in order. `score` is one score, or a function of the state."""
    states: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        states.append(json.loads(request.content)["state"])
        noul = score(states[-1]) if callable(score) else score
        return httpx.Response(200, json={"answers": {
            "q": {"noul": noul}, "open_question": {"noul": noul}, "closure": {"choice": "continue", "confidence": 0.5},
        }})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    with patch.object(jev, "get_jev_client", lambda: client):
        yield states
