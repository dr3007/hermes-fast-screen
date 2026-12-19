"""Independent "is this step really done?" check, used only to VETO a planner's done (never to approve one).

Luna Decision (OpenCode Go decision API) reads the same screen text the planner sees and returns a probability.
Measured on real lane turns: 0.00-0.01 when the page did not show the result (incl. "log says Add clicked OK but
the product is not listed"), 0.91-0.97 when it did; ~0.6 s per check. Any error, missing key or slow answer
returns None, and the lane simply carries on as it would without the check (fail-open: it is an extra guard).
"""
import json, os, time, urllib.request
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
_key: Optional[str] = None
stats = {"calls": 0, "errors": 0, "seconds": 0.0}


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
    return os.environ.get("FASTLANE_VERIFY", "1") != "0" and _api_key() is not None


def done_probability(state: str, timeout: float = 4.0) -> Optional[float]:
    key = _api_key()
    if not key:
        return None
    t = time.monotonic()
    stats["calls"] += 1
    try:
        body = json.dumps({"model": MODEL, "state": state[:14000], "questions": QUESTION}).encode()
        req = urllib.request.Request(URL, body, {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                                 "User-Agent": "iris-fastlane-verify/1.0"})
        out = json.load(urllib.request.urlopen(req, timeout=timeout))
        p = out["answers"]["done"]["noul"]
        return float(p) if isinstance(p, (int, float)) else None
    except Exception:
        stats["errors"] += 1
        return None
    finally:
        stats["seconds"] += time.monotonic() - t
