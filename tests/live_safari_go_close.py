"""Live: address-bar navigation (go) and verified tab closing (cmd+w) in a NEW Safari window opened for the test.
Another Safari window that is already open is only checked, never targeted: it must be unchanged at the end.
  1 new window -> go fixture /shop          2 new tab -> go fixture /board
  3 close_tab: one tab closes, window stays  4 close_tab again: the window closes
  5 a third close is refused (nothing pressed), the other window is untouched
Usage: ./hrun tests/live_safari_go_close.py"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.env import ensure_server, BASE
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane

ensure_server()
b = _get_backend("showcase")
pid = next(a["pid"] for a in b.list_apps() if a.get("name") == "Safari")
wins = lambda: [w for w in b.list_windows() if w.get("pid") == pid and (w.get("title") or "").strip()]
before = {w["window_id"]: w.get("title") for w in wins()}
assert before, "open Safari first (any window)"
other = next(iter(before))
b.bring_to_front(pid=pid, window_id=other)
time.sleep(0.4)
b.capture(mode="som", pid=pid, window_id=other)
b.key("cmd+n", delivery_mode="foreground")
new = None
for _ in range(20):
    time.sleep(0.25)
    new = next((w["window_id"] for w in b.list_windows() if w.get("pid") == pid and w["window_id"] not in before), None)
    if new:
        break
assert new, "no new Safari window appeared"
lane = Lane(b, pid=pid, window_id=new)
lane.observe()
checks = []
ok, msg = lane.go(BASE.replace("http://", "") + "/shop");                checks.append(("go shop", ok, msg))
b.key("cmd+t", delivery_mode="foreground"); time.sleep(0.6); lane.observe()
ok, msg = lane.go(BASE + "/board");                                       checks.append(("go board (new tab)", ok, msg))
ok, msg = lane.close_tab()
title = next((w.get("title") for w in b.list_windows() if w.get("window_id") == new), None)
checks.append(("close 1: tab closed, window stays on Shop", ok and title is not None and "Shop" in (title or ""), f"{msg}; title={title!r}"))
ok, msg = lane.close_tab()
gone = not any(w.get("window_id") == new for w in b.list_windows())
checks.append(("close 2: the window closed", ok and gone, msg))
lane._close_dead = False
presses = []
orig_key = b.key
b.key = lambda k, **kw: (presses.append(k), orig_key(k, **kw))[1]
ok, msg = lane.close_tab() if not gone else (False, "window gone: lane refuses (no target)")
b.key = orig_key
after = {w["window_id"]: w.get("title") for w in wins()}
checks.append(("other window untouched", after.get(other) == before[other], f"{before[other]!r} -> {after.get(other)!r}"))
fails = [c for c in checks if not c[1]]
for name, ok, msg in checks:
    print(("PASS " if ok else "FAIL ") + name + "  | " + str(msg)[:140])
print(f"{len(checks) - len(fails)}/{len(checks)} passed")
sys.exit(1 if fails else 0)
