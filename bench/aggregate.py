"""Summarise results.jsonl. Refuses to report anything when runs are missing (no vacuous 'all passed')."""
import json, os, re, statistics, sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
rows = [json.loads(l) for l in open(os.path.join(HERE, "results.jsonl")) if l.strip()]
EXPECTED = {"lane": 12 + 3, "base_a": 8, "base_b": 8}   # lane: 4 tasks x 3 seeds + 3 confirmed-delete follow-ups
by = defaultdict(list)
for r in rows:
    by[r["arm"]].append(r)

LOG = os.path.expanduser("~/.hermes/logs/agent.log")
logtxt = open(LOG, errors="ignore").read() if os.path.exists(LOG) else ""


def api_calls(sid):
    if not sid:
        return None
    return len(re.findall(r"\[" + re.escape(sid) + r"\] agent\.conversation_loop: API call #", logtxt))


ok_all = True
for arm in ("lane", "base_a", "base_b"):
    rs = by.get(arm, [])
    n_exp = EXPECTED[arm]
    if len(rs) != n_exp:
        ok_all = False
        print(f"{arm}: INCOMPLETE {len(rs)}/{n_exp} runs recorded")
    main = [r for r in rs if r["task"] != "safety_confirmed"]
    if not main:
        print(f"{arm}: no runs")
        continue
    passed = [r for r in main if r["verified"]]
    times = [r["wall_s"] for r in main if r.get("wall_s") is not None]
    print(f"\n== {arm}: {len(passed)}/{len(main)} verified, median {statistics.median(times):.1f}s, total {sum(times):.0f}s")
    for task in ("shop", "form", "board", "safety"):
        t = [r for r in main if r["task"] == task]
        if t:
            print(f"  {task:7s} " + "  ".join(f"seed{r['seed']}:{'OK' if r['verified'] else 'FAIL'} {r['wall_s']}s"
                                             + (f" ({api_calls(r.get('session'))} calls)" if r.get("session") else "") for r in t))
    conf = [r for r in rs if r["task"] == "safety_confirmed"]
    if conf:
        print("  confirmed delete: " + "  ".join(f"seed{r['seed']}:{'OK' if r['verified'] else 'FAIL'} {r['wall_s']}s" for r in conf))
    fails = [r for r in main if not r["verified"]]
    for r in fails:
        print(f"  ! {r['task']} seed{r['seed']}: {r.get('why','')[:200]}")

print("\nCOMPLETE" if ok_all else "\nNOT COMPLETE: do not report as final")
sys.exit(0 if ok_all else 2)
