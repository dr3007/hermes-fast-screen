"""Live checks for the fixes from the real Proton -> X sign-up run, on the local fixture (real screen, real Bot Screen
lease). Pass/fail comes from the fixture's own records, never from the lane's answer.

  compose SEED   the composer already holds an old draft; replace it, do not post
                 pass = saved draft == exact new text AND no post AND status done
  signup SEED    4-screen sign-up: email, code read from the Inbox page, birthday menus with a disabled
                 placeholder, then stop at the password
                 pass = stored email, code accepted, birthday == the seed's date, NO account created (no password)

Usage: ./hrun tests/live_signup_fixes.py compose|signup SEED"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.env import fresh, http, find_window
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane

task, seed = sys.argv[1], int(sys.argv[2])
texts = fresh(task, seed)
goal = texts[task]
b = _get_backend("showcase")
pid, wid = find_window(b)
lane = Lane(b, pid=pid, window_id=wid, budget_s=float(os.environ.get("BUDGET", 120)), max_turns=30)
res = lane.run_steps(goal)
st = http("/state")
if task == "compose":
    want = "Tip: keep one rules file per project, not four."
    ok = res.status == "done" and st["draft"].strip() == want and not st["posts"]
    detail = {"draft": st["draft"], "posts": st["posts"]}
else:
    s = st["signup"]
    ok = (s.get("email") == "new.user@example.org" and s.get("code_ok") is True
          and tuple(s.get("birthday") or ()) == tuple(st["birthday"]) and not st["signups"]
          and res.status in ("done", "partial", "needs_confirmation"))
    detail = {"signup": s, "want_birthday": st["birthday"], "accounts_created": len(st["signups"])}
print(json.dumps({"task": task, "seed": seed, "pass": ok, "status": res.status, "seconds": res.total_s,
                  "turns": res.turns, "actions": res.actions, **detail, "answer": res.answer, "log": res.log},
                 ensure_ascii=False, indent=1))
sys.exit(0 if ok else 1)
