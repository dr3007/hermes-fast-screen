"""Live pause/resume: real lane, real gpt-6-luna, real Hermes lease module, sandbox form. A throwaway lease location
keeps the user's own Bot Screen lease untouched. Take Over after the lane's 2nd page action, Hand Back 4 s later.
Pass = zero page events recorded while 'the user' held control AND the fixture's stored submission matches exactly."""
import json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.env import fresh, find_window, http, quit_browser, verify
from bots.desktop import lease
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane

seed = int(sys.argv[1]) if len(sys.argv) > 1 else 221
key = tempfile.mkdtemp(prefix="fastlane-lease-", dir=os.environ.get("TMPDIR"))
texts = fresh("form", seed)
b = _get_backend("fastlane-pause")
pid, wid = find_window(b)
m = {}


def human():
    while http("/state")["events"] < 2:
        time.sleep(0.05)
    lease.acquire("test-viewer", profile_key=key, reason="live pause test")
    m["at_take"] = http("/state")["events"]
    time.sleep(4.0)
    m["at_back"] = http("/state")["events"]
    lease.release("test-viewer", profile_key=key)


threading.Thread(target=human, daemon=True).start()
res = Lane(b, pid=pid, window_id=wid, lease_key=key).run(texts["form"])
time.sleep(1.0)
st = http("/state")
quit_browser()
ok_form, why = verify("form", st, res.status, res.answer)
during = (m.get("at_back", 0) - m.get("at_take", 0)) if "at_back" in m else None
ok = bool(ok_form and during == 0 and res.pauses >= 1)
print(json.dumps({"pass": ok, "form_verified": ok_form, "events_during_takeover": during, "pauses": res.pauses,
                  "paused_s": res.paused_s, "total_s": res.total_s, "active_s": round(res.total_s - res.paused_s, 2),
                  "status": res.status, "why": why[:200], "log": res.log}, indent=1))
sys.exit(0 if ok else 1)
