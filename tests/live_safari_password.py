"""Live, real site: the planner fills a new-password field with Safari's own strong password (Apple Passwords)
through the lane's `password` command, in a NEW private Safari window opened for the test. Nothing is submitted.
  1 the planner used `password N` (not typing) and the run ended done
  2 the password field is filled: its character count changes (macOS count only; the text is never read)
  3 no submit / create button was pressed, and the page did not move on
  4 the test window closes; another Safari window that was already open is unchanged
Side effect: Safari may save the generated password for the site in Passwords (no account is created).
Usage: ./hrun tests/live_safari_password.py [url]"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane, _secret
from fastlane.axcount import char_count

URL = sys.argv[1] if len(sys.argv) > 1 else "en.wikipedia.org/wiki/Special:CreateAccount"
b = _get_backend("showcase")
pid = next(a["pid"] for a in b.list_apps() if a.get("name") == "Safari")
wins = lambda: [w for w in b.list_windows() if w.get("pid") == pid and (w.get("title") or "").strip()]
before = {w["window_id"]: w.get("title") for w in wins()}
assert before, "open Safari first (any window)"
other = next((w for w, t in before.items() if "Create account" not in (t or "")), next(iter(before)))
b.bring_to_front(pid=pid, window_id=other)
time.sleep(0.4)
b.capture(mode="som", pid=pid, window_id=other)
b.key("cmd+shift+n", delivery_mode="foreground")
new = None
for _ in range(20):
    time.sleep(0.25)
    new = next((w["window_id"] for w in b.list_windows() if w.get("pid") == pid and w["window_id"] not in before), None)
    if new:
        break
assert new, "no new Safari window appeared"
lane = Lane(b, pid=pid, window_id=new)
lane.observe()
ok, msg = lane.go(URL)
for _ in range(15):
    time.sleep(0.6)
    if any(_secret(e) for e in lane.elements.values()):
        break
    lane.observe()
def dont_save(pid):
    """Press Safari's "Don't Save" in its save-password panel, found BY NAME in Safari's accessibility tree."""
    import ctypes
    from fastlane import axcount as ax
    AS, CF = ax._libs()
    AS.AXUIElementPerformAction.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    def walk(el, depth):
        if depth > 9:
            return None
        role, title = ax._attr(el, "AXRole"), ax._attr(el, "AXTitle")
        r, t = (ax._str(role) if role else ""), (ax._str(title) if title else "")
        if r == "AXButton" and t.replace("\u2019", "'") == "Don't Save":
            return el
        kids = ax._attr(el, "AXChildren")
        if not kids:
            return None
        CF.CFArrayGetCount.restype = ctypes.c_long; CF.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        CF.CFArrayGetValueAtIndex.restype = ctypes.c_void_p; CF.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        for k in range(CF.CFArrayGetCount(kids)):
            hit = walk(CF.CFArrayGetValueAtIndex(kids, k), depth + 1)
            if hit:
                return hit
        return None
    hit = walk(AS.AXUIElementCreateApplication(pid), 0)
    if not hit:
        return False
    key = CF.CFStringCreateWithCString(None, b"AXPress", 0x08000100)
    return AS.AXUIElementPerformAction(hit, key) == 0


def pw_count():
    rows = lane._raw_gws(lane.b._gws_args(), 15.0)
    b.capture(mode="som", pid=pid, window_id=new)
    r = next((r for r in rows if r.get("label") == "Password" and r.get("subrole") == "AXSecureTextField"), None)
    if not r:
        return None
    f = r["frame"]
    return char_count(pid, f["x"] + f["w"] / 2, f["y"] + f["h"] / 2, "Password")


rows0 = lane._raw_gws(lane.b._gws_args(), 15.0)
b.capture(mode="som", pid=pid, window_id=new)
empty_before = [r.get("label") for r in rows0 if r.get("subrole") == "AXSecureTextField" and not r.get("value")]
c0 = pw_count()
checks = [("page with a password field opened, fields read empty",
           any(_secret(e) for e in lane.elements.values()) and bool(empty_before), f"{msg}; empty={empty_before}")]

pressed = []
orig_click = b.click
b.click = lambda *a, **kw: (pressed.append((a, kw)), orig_click(*a, **kw))[1]
goal = ("On this account page, fill the Password field with the browser's suggested strong password. "
        "Do not type a username or anything else, and do not press Create account or any other button. "
        "Reply done when the password field is filled.")
res = lane.run(goal)
b.click = orig_click
log = "\n".join(res.log)
checks.append(("planner used the password command and finished", res.status == "done" and
               any(l.startswith("password ") and "-> ok" in l for l in res.log), f"{res.status}: {res.answer[:80]}"))
lane.observe()
c1 = pw_count()
checks.append(("password field filled (character count changed; text never read)",
               c0 is not None and c1 is not None and c1 > 0 and c1 != c0, f"count {c0} -> {c1}"))
labels = [lane.elements[a[0]].label if a and isinstance(a[0], int) and a[0] in lane.elements else str(a)[:40]
          for a, kw in pressed]
title = next((w.get("title") for w in b.list_windows() if w.get("window_id") == new), "")
checks.append(("nothing submitted", not any("create" in (l or "").lower() or "submit" in (l or "").lower()
                                            for l in labels) and "Create account" in (title or ""),
               f"clicks={labels} title={title!r}"))
# clear the test password (nothing to save, so Safari asks nothing on close), then close the test window
for lab in ("Password", "Confirm password"):
    lane.observe()
    i = next((i for i, e in lane.elements.items() if _secret(e) and e.label == lab), None)
    if i is not None and lane._fg_click(i).ok:
        b.key("cmd+a", delivery_mode="foreground"); b.key("delete", delivery_mode="foreground"); time.sleep(0.3)
c2 = pw_count()
# Safari's suggestion list re-opens on the cleared field (an untitled window above the page): the TEST dismisses
# it (the lane itself refuses cmd+w while it is up), waiting until this window is in front again
for _ in range(3):
    b.key("escape", delivery_mode="foreground")
    time.sleep(0.8)
    ws = [w for w in b.list_windows() if w.get("pid") == pid and not w.get("off_screen")]
    if ws and max(ws, key=lambda w: w.get("z_index", -1)).get("window_id") == new:
        break
lane.observe()
# Test cleanup. The lane presses cmd+w once and checks the effect (never repeats). Seen live: a few seconds after a
# strong-password fill Safari ignores cmd+w; half a minute later it closes. So the test retries with a fresh lane.
tries = 0
for tries in range(1, 5):
    if tries > 1:
        time.sleep(6)
        lane = Lane(b, pid=pid, window_id=new)
        lane.observe()
    ok, cmsg = lane.close_tab()       # verified close: front-window check, one press, effect checked
    time.sleep(0.5)
    if not ok and "prompt window" in cmsg:
        print("cleanup: Don't Save pressed" if dont_save(pid) else "cleanup: save prompt left open")
        time.sleep(0.8)
    if not any(w.get("window_id") == new for w in b.list_windows()):
        break
cmsg = f"{cmsg} (close attempt {tries})"
checks.append(("test password cleared before closing (back to the empty count)", c2 == c0, f"count -> {c2} (empty = {c0})"))
after = {w["window_id"]: w.get("title") for w in wins()}
checks.append(("test window closed, other window untouched",
               new not in after and after.get(other) == before[other], f"{cmsg}; {before[other]!r} -> {after.get(other)!r}"))
print("\n".join(l[:180] for l in res.log if not l.startswith("(")))
fails = [c for c in checks if not c[1]]
for name, ok, msg in checks:
    print(("PASS " if ok else "FAIL ") + name + "  | " + str(msg)[:160])
print(f"{len(checks) - len(fails)}/{len(checks)} passed  ({res.total_s or 0:.1f} s lane)")
sys.exit(1 if fails else 0)
