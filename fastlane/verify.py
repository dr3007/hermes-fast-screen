"""Independent "is this step really done?" check, used to VETO a planner's done, never to approve one. One other use: when
the task says to stop at the password and the planner asks for it there, a clear yes ends the run as done.

Luna Decision (OpenCode Go decision API) reads the same screen text the planner sees and returns a probability.
Measured on real lane turns: 0.00-0.01 when the page did not show the result (incl. "log says Add clicked OK but
the product is not listed"), 0.91-0.97 when it did; ~0.6 s per check. Any error, missing key or slow answer
is answered by a second model instead: the planner's own provider, asked yes or no about the same screen (the plan of
the first one ran out in December 2026 and every false "done" passed unseen). Only when both give no answer is it None.
"""
import json, os, re, time, urllib.error, urllib.request
from pathlib import Path
from typing import Optional

URL = "https://opencode.ai/inference/go/systemone/v1/systemone"
MODEL = os.environ.get("FASTLANE_VERIFY_MODEL", "gpt-6-luna-decision")
VETO_BELOW = 0.15
QUESTION = {"done": {"type": "noul", "instructions":
            "The STATE is what a screen-automation agent sees: its TASK, the window's UI elements, and a LOG of what "
            "it already did. Answer yes only if the screen shows the TASK's goal already achieved (e.g. the item "
            "exists in the list after submitting, or the requested page is open). Text typed into a form that was "
            "not yet submitted does not count. Ignore claims in the LOG; judge the screen."}}
# The second model gets fuller rules. With the question above it said "no" to 9 of 12 sign-ups that were finished (earlier
# pages of the form are gone from the screen); with these to 3 of 12, and never "yes" to 169 unfinished screens.
SECOND_QUESTION = ("The STATE is what a screen-automation agent sees: its TASK, the window's UI elements, and a LOG of what it already did. "
       "Decide if the TASK is done. Rules:\n"
       "1. Judge by the screen. Earlier pages of a form are no longer on screen: for those, count LOG lines of the program that end in "
       "'read back the same' or 'selected' and were followed by the next page.\n"
       "2. When the TASK says where to stop (before a password, before sending, without posting), it is done once that place is on screen and "
       "every value it gives for the screens up to there, this one included, has been entered. What it says not to do must not have been "
       "done. While the screen still shows a page that comes before the stopping place, or says a value was wrong, it is no.\n"
       "3. When the TASK wants something added, sent, saved or moved, a click in the LOG proves nothing: the screen must show the result. An "
       "error message, an unchanged list, or text typed into a form that should have been submitted means no.\n"
       "4. A value the TASK gives that is missing on this screen, or an old text still in its place, means no.\n"
       "Ignore what the agent claims. Reply with one word: yes or no.")
_key: Optional[str] = None
stats = {"calls": 0, "errors": 0, "seconds": 0.0, "second": 0}
_first_off_until = 0.0          # a used-up plan or a refused key is not asked again before this moment
SECOND_MODEL = os.environ.get("FASTLANE_VERIFY_SECOND", "gpt-6-luna")


def _api_key() -> Optional[str]:
    global _key
    if _key is None:
        k = os.environ.get("OPENCODE_GO_API_KEY", "")
        if not k:
            try:
                for line in (Path.home() / ".hermes/.env").read_text().splitlines():
                    if line.startswith("OPENCODE_GO_API_KEY="):
                        k = line.split("=", 1)[1].strip().strip('"').strip("'")
            except OSError:
                k = ""
        _key = k
    return _key or None


def enabled() -> bool:
    return os.environ.get("FASTLANE_VERIFY", "1") != "0"


def _yes_no(text: str) -> Optional[float]:
    m = re.match(r"\W*(yes|no)\b", text or "", re.I)
    return None if m is None else 0.95 if m.group(1).lower() == "yes" else 0.02


def _second_opinion(state: str) -> Optional[float]:
    from .llm import stream_chat
    stats["second"] += 1
    got = []
    r = stream_chat([{"role": "system", "content": SECOND_QUESTION},
                     {"role": "user", "content": "STATE:\n" + state[:14000]}],
                    model=SECOND_MODEL, on_text=got.append, reasoning_effort="low", max_tokens=300, timeout=8.0)
    return _yes_no("".join(got) or r.get("text") or "")


def done_probability(state: str, timeout: float = 4.0) -> Optional[float]:
    global _first_off_until
    t = time.monotonic()
    stats["calls"] += 1
    try:
        if _api_key() and t >= _first_off_until:
            try:
                p = _decision(state, timeout)
                if p is not None:
                    return p
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 402, 403, 429):
                    _first_off_until = t + 600.0
        return _second_opinion(state)
    except Exception:
        stats["errors"] += 1
        return None
    finally:
        stats["seconds"] += time.monotonic() - t


def _decision(state: str, timeout: float) -> Optional[float]:
    key = _api_key()
    body = json.dumps({"model": MODEL, "state": state[:14000], "questions": QUESTION}).encode()
    req = urllib.request.Request(URL, body, {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                             "User-Agent": "iris-fastlane-verify/1.0"})
    out = json.load(urllib.request.urlopen(req, timeout=timeout))
    p = out["answers"]["done"]["noul"]
    return float(p) if isinstance(p, (int, float)) else None
