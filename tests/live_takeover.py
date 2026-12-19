"""Live Take Over test: real lane, real gpt-6-luna, real Hermes lease module (bots.desktop.lease), real screen
actions on the sandbox browser. Uses a throwaway lease location so the user's own Bot Screen lease is untouched.
Pass = lane reports human_took_over AND the fixture records no new page action after the take-over moment
(one action already in flight at that instant is allowed and reported)."""
import json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.env import fresh, find_window, http, quit_browser
from bots.desktop import lease
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane

key = tempfile.mkdtemp(prefix="fastlane-lease-", dir=os.environ.get("TMPDIR"))
texts = fresh("form", 211)
b = _get_backend("fastlane-takeover")
pid, wid = find_window(b)
mark = {}


def press_take_over():
    while http("/state")["events"] < 2:          # wait until the lane has really started acting
        time.sleep(0.05)
    mark["events_at"] = http("/state")["events"]
    lease.acquire("test-viewer", profile_key=key, reason="live take-over test")
    mark["t"] = time.monotonic()


th = threading.Thread(target=press_take_over, daemon=True)
th.start()
res = Lane(b, pid=pid, window_id=wid, lease_key=key).run(texts["form"])
t_done = time.monotonic()
time.sleep(1.5)
st = http("/state")
after = st["events"] - mark.get("events_at", 0)
lease.release("test-viewer", profile_key=key)
quit_browser()
ok = res.status == "human_took_over" and after <= 1 and not st["form_submissions"]
print(json.dumps({"pass": ok, "status": res.status, "events_at_takeover": mark.get("events_at"),
                  "events_after_takeover": after, "form_submitted": bool(st["form_submissions"]),
                  "stop_latency_s": round(t_done - mark["t"], 2) if "t" in mark else None, "log": res.log}, indent=1))
sys.exit(0 if ok else 1)
