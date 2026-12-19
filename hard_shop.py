"""Hard case: the shop's first Add fails with a "server busy" error and saves nothing (fixture seeds 900-999).
Pass = exactly one product with the right name and price in the fixture's records AND status done.
FASTLANE_VERIFY=0 runs the control (no independent done-check). Real Bot Screen lease. Usage: hard_shop.py SEED [steps]"""
import json, os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench.env import ensure_server, http, quit_browser, find_window, APP, BASE
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane
from fastlane import verify as V

seed = int(sys.argv[1])
ensure_server()
http(f"/reset?seed={seed}")
quit_browser()
subprocess.run(["open", "-n", str(APP), "--args", BASE + "/shop"], check=True)
time.sleep(1.6)
http(f"/reset?seed={seed}")
goal = "On the Shop page, add a product named Hermes Agent Fundamentals with price 29 using the Add a product form."
b = _get_backend("showcase")
pid, wid = find_window(b)
lane = Lane(b, pid=pid, window_id=wid, budget_s=90, max_turns=14)
res = lane.run_steps(goal) if (len(sys.argv) > 2 and sys.argv[2] == "steps") else lane.run(goal)
st = http("/state")
ok = res.status == "done" and [(a["name"], a["price"]) for a in st["added"]] == [("Hermes Agent Fundamentals", "29")]
print(json.dumps({"seed": seed, "verify_on": lane.verify is not None, "status": res.status, "pass": ok,
                  "total_s": res.total_s, "turns": res.turns, "added": len(st["added"]), "attempts": st["add_attempts"],
                  "vetoes": sum("independent check" in l for l in res.log), "verify_stats": V.stats,
                  "answer": res.answer, "log": res.log}, ensure_ascii=False, indent=1))
