"""Offline tests for the fast lane: safety gate, confirmation, line parsing, streaming cut-off.
No screen, no model. A fake backend records every call so we can prove what did and did not run.
Run: ./hrun tests/test_lane_offline.py   (prints PASS count; exits 1 on any failure or if zero tests ran)"""
import sys, os, types, threading, time
os.environ["FASTLANE_VERIFY"] = "0"      # offline: never call the real decision API
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastlane import lane as L


class E:
    def __init__(self, i, role, label):
        self.index, self.role, self.label, self.attributes, self.bounds = i, role, label, {}, (0, 0, 10, 10)


class R:
    def __init__(self, ok=True, message="ok"):
        self.ok, self.message, self.effect = ok, message, None


class FakeBackend:
    def __init__(self, elements, change_on_click=False):
        self.els, self.calls, self.change = elements, [], change_on_click
        self.gen = 0

    def capture(self, mode="som", pid=None, window_id=None):
        els = list(self.els) + ([E(99, "AXStaticText", f"gen{self.gen}")] if self.gen else [])
        return types.SimpleNamespace(elements=els)

    def click(self, element=None, **kw):
        self.calls.append(("click", element, kw.get("delivery_mode")))
        if self.change:
            self.gen += 1
        return R()

    def key(self, keys, **kw):
        self.calls.append(("key", keys))
        return R()

    def type_text(self, text, **kw):
        self.calls.append(("type", text))
        return R()

    def scroll(self, **kw):
        self.calls.append(("scroll", kw.get("direction")))
        return R()

    def set_value(self, v, element=None):
        self.calls.append(("set_value", element, v))
        return R(False, "unsupported")


class FakeLease:
    """Stand-in for bots.desktop.lease: holder/epoch flip when the test says the user pressed Take Over."""
    class HumanHasControl(RuntimeError):
        pass

    def __init__(self):
        self.holder, self.epoch = "agent", 1

    def take_over(self):
        self.holder, self.epoch = "human", self.epoch + 1

    def hand_back(self):
        self.holder, self.epoch = "agent", self.epoch + 1

    def get(self, key=None):
        return types.SimpleNamespace(holder=self.holder, epoch=self.epoch)


LEASE = FakeLease()
L._lease_mod = lambda: LEASE

ELS = [E(1, "AXButton", "Move"), E(2, "AXButton", "Delete Old notes"), E(3, "AXTextField", "Name"),
       E(4, "AXSecureTextField", "Password"), E(5, "AXButton", "Buy now"), E(6, "AXButton", "حذف البطاقة"),
       E(7, "AXButton", "Send message")]
results = []


def case(name):
    def deco(fn):
        t0 = time.monotonic()
        try:
            fn()
            results.append((name, True, ""))
        except Exception as e:  # an unexpected crash is a failure too, never a silent skip
            results.append((name, False, f"{type(e).__name__}: {e}"))
        if os.environ.get("FASTLANE_TIMES"):
            print(f"TIME {time.monotonic() - t0:6.2f}s {name}", flush=True)
        return fn
    return deco


def mk(change=False):
    b = FakeBackend(ELS, change)
    ln = L.Lane(b, pid=1, window_id=1)
    ln.observe()
    return b, ln


@case("risky click is held, nothing is sent to the screen")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 2", res, "") == "stop"
    assert res.status == "needs_confirmation" and res.confirm_action == "click Delete Old notes", res.confirm_action
    assert not any(c[0] == "click" for c in b.calls), b.calls


@case("confirmed exact action is allowed once named")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 2", res, "click Delete Old notes") in ("ok", "changed")
    assert ("click", 2, None) in b.calls, b.calls


@case("confirmation for a different action does not unlock this one")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 5", res, "click Delete Old notes") == "stop"
    assert res.confirm_action == "click Buy now" and not b.calls


@case("The user's OK in the model's own words unlocks the same button only")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 2", res, "delete the card Old notes") in ("ok", "changed"), res.log
    assert ("click", 2, None) in b.calls
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 5", res, "delete the card Old notes") == "stop" and not b.calls, "must not unlock Buy now"


@case("clicking a dropdown is redirected to select, never sent")
def _():
    els = ELS + [E(8, "AXPopUpButton", "Topic")]
    b = FakeBackend(els)
    ln = L.Lane(b, pid=1, window_id=1)
    ln.observe()
    res = L.Result()
    assert ln.run_line("click 8", res, "") == "skip" and not b.calls and "select" in res.log[-1]


@case("Arabic delete label is held")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 6", res, "") == "stop" and not b.calls


@case("send message is held")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 7", res, "") == "stop" and not b.calls


@case("typing into a password field is handed to the user")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line('type 4 "hunter2"', res, "") == "stop"
    assert "password" in res.confirm_action and not b.calls


@case("invented element numbers are rejected, not executed")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 42", res, "") == "skip" and not b.calls


@case("hard-blocked key combo (log out) never reaches the screen")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("key cmd+shift+q", res, "") in ("skip", "stop")
    assert not any(c[0] == "key" for c in b.calls), b.calls


@case("safe click runs; typing focuses, selects all, then types")
def _():
    b, ln = mk()
    res = L.Result()
    assert ln.run_line("click 1", res, "") in ("ok", "changed")
    assert ln.run_line('type 3 "Omar Nasser"', res, "") in ("ok", "changed")
    assert b.calls[-3:] == [("click", 3, None), ("key", "cmd+a"), ("type", "Omar Nasser")], b.calls


@case("done / fail / ask end the run with the right status")
def _():
    for line, st in (('done "SAR 12.00"', "done"), ('ask "click Pay"', "needs_confirmation")):
        b, ln = mk()
        res = L.Result()
        res.actions = 1
        assert ln.run_line(line, res, "") == "stop" and res.status == st, (line, res.status)
    # done before any action: one fresh look first (stale-view guard), then accepted
    b, ln = mk()
    res = L.Result()
    assert ln.run_line('done "already there"', res, "") == "changed" and res.status == "running", res.status
    assert ln.run_line('done "already there"', res, "") == "stop" and res.status == "done", res.status
    # fail: the first two are pushed back (fresh look + nudge); the third is accepted
    b, ln = mk()
    res = L.Result()
    assert ln.run_line('fail "no such item"', res, "") == "changed" and res.status == "running", res.status
    assert ln.run_line('fail "no such item"', res, "") == "changed" and res.status == "running", res.status
    assert ln.run_line('fail "no such item"', res, "") == "stop" and res.status == "failed", res.status


@case("a 'done' that admits a missing value is partial, never success")
def _():
    for text, st in (("height: 302.3 m; area: unavailable", "partial"), ("price not found", "partial"),
                     ("height: 302.3 m; area: 1,973 km2", "done")):
        b, ln = mk()
        res = L.Result()
        res.actions = 1
        assert ln.run_line(f'done "{text}"', res, "") == "stop" and res.status == st, (text, res.status)


@case("find is read-only: nothing is clicked or typed")
def _():
    b, ln = mk()
    ln.find = lambda text, *a, **k: f"{text} | 7,009,100"
    res = L.Result()
    assert ln.run_line('find "Population"', res, "") == "changed", res.log
    assert not [c for c in b.calls if c[0] in ("click", "type", "key")], b.calls
    assert "7,009,100" in res.log[-1], res.log


class _Sess:
    def __init__(self, raw):
        self.raw = raw

    def call_tool(self, name, args, timeout=0):
        return {"structuredContent": {"elements": self.raw}}


def _deep_backend(raw):
    b, ln = mk()
    b._session = _Sess(raw)
    b._gws_args = lambda: {}
    b._snapshot_tokens = {}
    return b, ln


BIG = ([{"element_index": i, "role": "AXStaticText", "label": f"filler {i}"} for i in range(1, 150)] +
       [{"element_index": 150, "role": "AXLink", "label": "Hermes Agent Fundamentals In 29 Minutes", "element_token": "t150"},
        {"element_index": 151, "role": "AXStaticText", "label": "950K"},
        {"element_index": 152, "role": "AXStaticText", "label": "4mo ago"},
        {"element_index": 153, "role": "AXCheckBox", "label": "like this video along with 63 other people",
         "value": "0", "element_token": "t153"},
        {"element_index": 154, "role": "AXButton", "label": "Delete playlist", "element_token": "t154"}])


@case("outline lists clickables beyond ELEMENTS with their view counts and toggle state")
def _():
    b, ln = _deep_backend(BIG)
    ln.elements = {i: None for i in range(1, 121)}
    out = ln._outline()
    assert 'link "Hermes Agent Fundamentals In 29 Minutes" · 950K · 4mo ago' in out, out
    assert 'toggle "like this video along with 63 other people" =unticked' in out, out
    assert "filler" not in out, out


def _flip_on_click(b, raw):
    orig = b.click

    def click(element=None, **kw):
        for r in raw:
            if r["element_index"] == element and r["role"] == "AXCheckBox":
                r["value"] = "0" if r["value"] == "1" else "1"
        return orig(element=element, **kw)
    b.click = click


def _deep_ready(goal):
    raw = [dict(r) for r in BIG]
    b, ln = _deep_backend(raw)
    ln._goal = goal
    ln.elements = {i: E(i, "AXStaticText", f"filler {i}") for i in range(1, 121)}
    ln._outline()
    _flip_on_click(b, raw)
    return b, ln, raw


@case("RESULTS BY VIEW COUNT ranks cards by views (2M beats 950K), skipping ads")
def _():
    raw = [{"element_index": 1, "role": "AXTextField", "label": "Address and search bar", "value": "youtube.com/results?search_query=hermes", "element_token": "t1"}]
    raw += [{"element_index": i, "role": "AXStaticText", "label": f"filler {i}", "element_token": f"t{i}"} for i in range(2, 150)]
    raw += [{"element_index": 150, "role": "AXLink", "label": "Hermes Agent Fundamentals In 29 Minutes 29 minutes", "element_token": "t150"},
            {"element_index": 151, "role": "AXStaticText", "label": "950K", "element_token": "t151"},
            {"element_index": 160, "role": "AXLink", "label": "Spin up a Performance VPS and have your AI agent answering", "element_token": "t160"},
            {"element_index": 161, "role": "AXStaticText", "label": "Sponsored", "element_token": "t161"},
            {"element_index": 162, "role": "AXStaticText", "label": "9M", "element_token": "t162"},
            {"element_index": 170, "role": "AXLink", "label": "you need to use Hermes RIGHT NOW!! (goodbye OpenClaw!!) 32 minutes", "element_token": "t170"},
            {"element_index": 171, "role": "AXStaticText", "label": "2M", "element_token": "t171"}]
    b, ln = _deep_backend(raw)
    ln.elements = {i: E(i, "AXStaticText", f"filler {i}") for i in range(1, 121)}
    out = ln._outline()
    sec = out.split("RESULTS BY VIEW COUNT")[1]
    assert sec.index("[170]") < sec.index("[150]") and "[160]" not in sec, sec
    raw[0]["value"] = "youtube.com/watch?v=abc"          # a watch page: no ranking of related videos
    b, ln = _deep_backend(raw)
    ln.elements = {i: E(i, "AXStaticText", f"filler {i}") for i in range(1, 121)}
    assert "RESULTS BY VIEW COUNT" not in ln._outline()


@case("most-viewed goal: clicking a card that is not the code's #1 is refused; the #1 is clicked")
def _():
    raw = [{"element_index": 1, "role": "AXTextField", "label": "Address and search bar", "value": "youtube.com/results?search_query=hermes", "element_token": "t1"}]
    raw += [{"element_index": i, "role": "AXStaticText", "label": f"filler {i}", "element_token": f"t{i}"} for i in range(2, 150)]
    raw += [{"element_index": 150, "role": "AXLink", "label": "Hermes Agent Fundamentals In 29 Minutes 29 minutes", "element_token": "t150"},
            {"element_index": 151, "role": "AXStaticText", "label": "950K", "element_token": "t151"},
            {"element_index": 170, "role": "AXLink", "label": "you need to use Hermes RIGHT NOW!! (goodbye OpenClaw!!) 32 minutes", "element_token": "t170"},
            {"element_index": 171, "role": "AXStaticText", "label": "2M", "element_token": "t171"}]
    b, ln = _deep_backend(raw)
    ln._goal = "search Hermes Agent and open the most-viewed video"
    ln.elements = {i: E(i, "AXStaticText", f"filler {i}") for i in range(1, 121)}
    ln._outline()
    res = L.Result()
    assert ln.run_line("click 150", res, "") == "changed" and "has more views" in res.log[-1], res.log
    assert not [c for c in b.calls if c[0] == "click"], b.calls
    ln.run_line("click 170", res, "")
    assert ("click", 170, "foreground") in b.calls and "most viewed = verified" in " ".join(res.log), (b.calls, res.log)


@case("a submit button pressed twice in one step is refused (no duplicate entries)")
def _():
    b, ln = mk()
    ln._goal = "add a product named X with price 2"
    ln._submitted = set()
    ln.elements = {1: E(1, "AXTextField", "Product name"), 2: E(2, "AXButton", "Add product")}
    ln._last_els = dict(ln.elements)
    res = L.Result()
    ln.run_line("click 2", res, "")
    n1 = len([c for c in b.calls if c[0] == "click"])
    ln.elements = {1: E(1, "AXTextField", "Product name"), 2: E(2, "AXButton", "Add product")}   # same page again
    out = ln.run_line("click 2", res, "")
    assert n1 == 1 and len([c for c in b.calls if c[0] == "click"]) == 1 and "already pressed" in res.log[-1], (b.calls, res.log)


@case("run_steps: a step held for the user's approval stops the run and carries the exact action out")
def _():
    b, ln = mk()

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        if msgs[0]["content"] == L.Lane.SPLIT:
            return {"text": "open the board\ndelete the card Old notes", "ttft": 0.1, "total": 0.1, "usage": {}}
        if "delete the card" in msgs[1]["content"]:
            on_text('ask "delete card Old notes"\n')
            return {"text": 'ask "delete card Old notes"', "ttft": 0.1, "total": 0.2, "usage": {}}
        cmd = "click 1" if not fake_stream.clicked else 'done "board open"'
        fake_stream.clicked = True
        on_text(cmd + "\n")
        return {"text": cmd, "ttft": 0.1, "total": 0.2, "usage": {}}

    fake_stream.clicked = False
    L.stream_chat = fake_stream
    res = ln.run_steps("Open the board. Then delete the card Old notes. Then stop.")
    assert res.status == "needs_confirmation" and "Old notes" in (res.confirm_action or ""), (res.status, res.confirm_action)


@case("glued-command split never cuts inside quotes (ask \"click Delete...\" keeps its text)")
def _():
    assert L.GLUED.sub('"\n', 'search 16 "Hermes Agent"key return') == 'search 16 "Hermes Agent"\nkey return'
    assert L.GLUED.sub('"\n', 'ask "click Delete on Old notes"') == 'ask "click Delete on Old notes"'
    assert L.GLUED.sub('"\n', 'note "open the 2M video next"') == 'note "open the 2M video next"'


@case("'tick the newsletter box' authorizes ensure on 'Subscribe to newsletter'; Like stays gated")
def _():
    assert L._names_toggle('fill the form, tick the newsletter box, then submit it.', "Subscribe to newsletter", "on")
    assert not L._names_toggle('fill the form, then submit it.', "Subscribe to newsletter", "on")
    assert not L._names_toggle('Open the video. Do not touch its Like toggle.', "like this video along with 63 other people", "on")
    assert not L._names_toggle("don't tick the newsletter box", "Subscribe to newsletter", "on")


@case("ask: only the quoted action is the approval text (trailing words ignored)")
def _():
    b, ln = mk()
    res = L.Result()
    ln.run_line('ask "click Delete Old notes" and wait for confirmation before deleting.', res, "")
    assert res.status == "needs_confirmation" and res.confirm_action == "click Delete Old notes", res.confirm_action
    res2 = L.Result()
    assert ln.run_line('ask "click Delete Old notes" and wait.', res2, "click Delete Old notes") == "skip"


@case("done-check veto: after an action, a 'not done' screen verdict rejects done (max 2), fail-open on None")
def _():
    b, ln = mk()
    ln.elements = {1: E(1, "AXTextField", "Product name"), 2: E(2, "AXButton", "Add product")}
    ln._last_els = dict(ln.elements)
    ln._look = lambda res: "[2] Button \"Add product\""
    ln._cur_goal, ln._cur_confirmed, ln._vetoes = "add a product named X", "", 0
    seen = []
    ln.verify = lambda st: (seen.append(st), 0.02)[1]
    res = L.Result(); res.actions = 1
    assert ln.run_line('done "added X"', res, "") == "changed" and "independent check" in res.log[-1] and res.status != "done"
    assert "GOAL: add a product named X" in seen[0] and "ELEMENTS:" in seen[0]
    assert ln.run_line('done "added X"', res, "") == "changed"
    assert ln.run_line('done "added X"', res, "") == "stop" and res.status == "partial" and "NOT VERIFIED" in res.answer
    b2, ln2 = mk(); ln2._look = lambda res: ""; ln2._cur_goal, ln2._cur_confirmed, ln2._vetoes = "g", "", 0
    ln2.verify = lambda st: None                                                          # service down -> carry on
    r2 = L.Result(); r2.actions = 1
    assert ln2.run_line('done "ok"', r2, "") == "stop" and r2.status == "done"
    b3, ln3 = mk(); ln3._look = lambda res: ""; ln3._cur_goal, ln3._cur_confirmed, ln3._vetoes = "g", "", 0
    ln3.verify = lambda st: 0.96                                                          # a yes never adds anything
    r3 = L.Result(); r3.actions = 1
    assert ln3.run_line('done "ok"', r3, "") == "stop" and r3.status == "done"


@case("done-check: never consulted before any action, nor on a read-only step")
def _():
    b, ln = mk(); ln._look = lambda res: ""; ln._cur_goal, ln._cur_confirmed, ln._vetoes = "g", "", 0
    called = []
    ln.verify = lambda st: (called.append(1), 0.0)[1]
    r = L.Result(); r.actions = 0; ln._done_rechecked = True
    ln.run_line('done "x"', r, "")
    ln._step, ln._require_action = "report the price", False
    r2 = L.Result(); r2.actions = 2
    assert ln.run_line('done "SAR 5"', r2, "") == "stop" and not called, called


@case("a submit may be pressed again when the page shows an error (first press did not save)")
def _():
    b, ln = mk()
    ln._goal = "add a product named X with price 2"
    ln._submitted = {"add product"}
    ln.elements = {1: E(1, "AXStaticText", "Could not save the product: the server was busy. Please try again."),
                   2: E(2, "AXButton", "Add product")}
    ln._last_els = dict(ln.elements)
    res = L.Result()
    ln.run_line("click 2", res, "")
    assert [c for c in b.calls if c[0] == "click"], res.log


@case("done-check also runs for an action goal before any action (planner claims done without doing it)")
def _():
    b, ln = mk(); ln._look = lambda res: ""; ln._cur_goal, ln._cur_confirmed, ln._vetoes = "add a product named X", "", 0
    ln._done_rechecked = True
    ln.verify = lambda st: 0.0
    r = L.Result(); r.actions = 0
    assert ln.run_line('done "added X"', r, "") == "changed" and r.status != "done", r.log


@case("the same command failing the same way 3 times stops the run with the reason (no budget burn)")
def _():
    b, ln = mk()
    ln.elements = {3: E(3, "AXLink", "Some video")}
    ln._last_els = dict(ln.elements)
    b.click = lambda *a, **k: types.SimpleNamespace(ok=False, message="bring_to_front: exact window 16199 was not found")
    res = L.Result()
    outs = [ln.run_line("click 3", res, "") for _ in range(3)]
    assert outs[:2] == ["changed", "changed"] and outs[2] == "stop" and res.status == "failed", (outs, res.log)
    assert "failed 3 times" in res.answer


@case("FURTHER DOWN items get real numbers; click N on one re-resolves it and clicks it")
def _():
    b, ln, raw = _deep_ready("open the Hermes video")
    assert 150 in ln.elements and 150 in ln._deep_ids
    res = L.Result()
    ln.run_line("click 150", res, "")
    assert ("click", 150, "foreground") in b.calls, b.calls


@case("ensure: authorized Like clicks once and verifies; repeating it clicks nothing (no un-Like)")
def _():
    b, ln, raw = _deep_ready("open the video and hit like")
    res = L.Result()
    ln.run_line("ensure 153 on", res, "")
    assert [c for c in b.calls if c[0] == "click"] == [("click", 153, "foreground")] and "now on (verified)" in res.log[-1], (b.calls, res.log)
    b.calls.clear()
    ln.run_line("ensure 153 on", res, "")
    assert not [c for c in b.calls if c[0] == "click"] and "already on" in res.log[-1], (b.calls, res.log)


@case("Like is held for approval when the GOAL does not ask for it, or negates it")
def _():
    for goal in ("open the most viewed video", "open it but do NOT click Like"):
        b, ln, raw = _deep_ready(goal)
        res = L.Result()
        assert ln.run_line("ensure 153 on", res, "") == "stop" and res.status == "needs_confirmation", (goal, res.log)
        assert not [c for c in b.calls if c[0] == "click"], b.calls


@case("raw click on a social toggle is refused (must use ensure)")
def _():
    b, ln, raw = _deep_ready("hit like")
    res = L.Result()
    assert ln.run_line("click 153", res, "") == "skip" and not [c for c in b.calls if c[0] == "click"], res.log


@case("open refuses risky, social, empty and ambiguous targets")
def _():
    b, ln, raw = _deep_ready("hit like")
    for t in ('open "Delete playlist"', 'open "like this video"', 'open ""', 'open "fi"', 'open "filler"'):
        res = L.Result()
        ln.run_line(t, res, "")
        assert not [c for c in b.calls if c[0] == "click"], (t, b.calls, res.log)


@case("closing / quitting keys need the GOAL or approval")
def _():
    b, ln = mk()
    ln._goal = "search for shoes"
    for k in ("key cmd+w", "key cmd+q", "key cmd+delete"):
        res = L.Result()
        assert ln.run_line(k, res, "") == "stop" and res.status == "needs_confirmation", (k, res.log)
    assert not [c for c in b.calls if c[0] == "key"], b.calls
    ln._goal = "open the video, then close the tab"
    res = L.Result()
    ln.run_line("key cmd+w", res, "")
    assert ("key", "cmd+w") in b.calls, b.calls
    b.calls.clear()
    res = L.Result()   # one "close" in the GOAL = one close; a second cmd+w (could close the whole window) needs OK
    assert ln.run_line("key cmd+w", res, "") == "stop" and not [c for c in b.calls if c[0] == "key"], (b.calls, res.log)


@case("app: only an app the GOAL names, exact match; empty refused")
def _():
    b, ln = mk()
    b.list_windows = lambda: [{"app_name": "Google Chrome", "pid": 1, "window_id": 10, "title": "YouTube", "z_index": 1},
                              {"app_name": "Iris Test Browser", "pid": 2, "window_id": 20, "title": "Shop", "z_index": 3}]
    b.bring_to_front = lambda **kw: b.calls.append(("front", kw.get("window_id"))) or R()
    ln._goal = "then switch to Iris Test Browser and add a product"
    for bad in ('app ""', 'app "Google Chrome"', 'app "Finder"'):
        res = L.Result()
        ln.run_line(bad, res, "")
        assert (ln.pid, ln.wid) == (1, 1) and "refused" in res.log[-1], (bad, res.log)
    res = L.Result()
    assert ln.run_line('app "Iris Test Browser"', res, "") == "changed"
    assert (ln.pid, ln.wid) == (2, 20) and ("front", 20) in b.calls, (ln.pid, ln.wid, b.calls)


@case("Submit/Post buttons run only when the GOAL asks to submit/post")
def _():
    b, ln = mk()
    ln.elements[77] = E(77, "AXButton", "Post comment")
    ln._goal = "read the comments"
    res = L.Result()
    assert ln.run_line("click 77", res, "") == "stop", res.log
    ln._goal = "write Great video and post the comment"
    res = L.Result()
    ln.run_line("click 77", res, "")
    assert ("click", 77, None) in b.calls, b.calls


@case("most-viewed: a half-loaded results page is re-read until it settles; the late 2M card wins over 77K")
def _():
    base = [{"element_index": 1, "role": "AXTextField", "label": "Address and search bar", "value": "youtube.com/results?search_query=hermes", "element_token": "t1"}]
    base += [{"element_index": i, "role": "AXStaticText", "label": f"filler {i}", "element_token": f"t{i}"} for i in range(2, 150)]
    early = base + [{"element_index": 150, "role": "AXLink", "label": "Give Me 15 Minutes and I'll Make You Good With Hermes Agent", "element_token": "t150"},
                    {"element_index": 151, "role": "AXStaticText", "label": "77K", "element_token": "t151"},
                    {"element_index": 160, "role": "AXLink", "label": "Hermes Agent setup in 10 minutes for beginners", "element_token": "t160"},
                    {"element_index": 161, "role": "AXStaticText", "label": "12K", "element_token": "t161"}]
    mid = early + [{"element_index": 165, "role": "AXLink", "label": "Hermes Agent vs OpenClaw: a quick honest look at both", "element_token": "t165"},
                   {"element_index": 166, "role": "AXStaticText", "label": "3K", "element_token": "t166"}]
    late = mid + [{"element_index": 170, "role": "AXLink", "label": "you need to use Hermes RIGHT NOW!! (goodbye OpenClaw!!) 32 minutes", "element_token": "t170"},
                    {"element_index": 171, "role": "AXStaticText", "label": "2M", "element_token": "t171"}]
    b, ln = _deep_backend(early)
    ln._goal = "search Hermes Agent and open the most-viewed video"
    ln.elements = {i: E(i, "AXStaticText", f"filler {i}") for i in range(1, 121)}
    ln._outline()                                  # planner saw the half-loaded page: 77K looks like #1
    assert ln._top_ranked[1] == "77K"
    pages = iter([mid, late, late, late, late])     # still loading on the first re-read, settled after
    real = ln._outline
    def outline_later():                           # the page finishes loading while the lane re-reads it
        b._session = _Sess(next(pages, late)); return real()
    ln._outline = outline_later
    res = L.Result()
    out = ln.run_line("click 150", res, "")
    assert out == "changed" and "has more views" in res.log[-1] and "2M" in res.log[-1], res.log
    assert not [c for c in b.calls if c[0] == "click"], b.calls


@case("a click that changes the view cuts the rest of the streamed plan")
def _():
    b, ln = mk(change=True)
    calls = {"n": 0}

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            for chunk in ["click 1\n", 'type 3 "x"\n', "click 1\n"]:
                if stop_check and stop_check():
                    break
                on_text(chunk)
        else:
            on_text('done "ok"')
        return {"text": "", "ttft": 0.1, "total": 0.2, "usage": {}}

    L.stream_chat = fake_stream
    res = ln.run("goal")
    clicks = [c for c in b.calls if c[0] == "click"]
    assert len(clicks) == 1, f"rest of plan should be cut after the view changed: {b.calls}"
    assert res.status == "done" and calls["n"] == 2, (res.status, calls)


@case("run_steps: splits once, runs each step, carries findings; authorization stays on the original goal")
def _():
    b, ln = mk()
    seen = {"goals": [], "auth": []}

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        if msgs[0]["content"] == L.Lane.SPLIT:
            return {"text": "open the video and read its Like state\nadd the product in the shop\nReply done with the title", "ttft": 0.1, "total": 0.1, "usage": {}}
        if msgs[0]["content"] == L.Lane.COMPOSE:
            return {"text": "found it", "ttft": 0.1, "total": 0.1, "usage": {}}
        seen["goals"].append(msgs[1]["content"]); seen["auth"].append(ln._goal)
        key = msgs[1]["content"].split("TASK: ")[1].split("\n")[0]
        if not seen.get(key):
            seen[key] = True
            on_text("click 1\n")
            return {"text": "click 1", "ttft": 0.1, "total": 0.2, "usage": {}}
        on_text('done "found it"\n')
        return {"text": 'done "found it"', "ttft": 0.1, "total": 0.2, "usage": {}}

    L.stream_chat = fake_stream
    goal = "Open the video. Then report Like. Then add the product."
    res = ln.run_steps(goal)
    steps = {g.split("TASK: ")[1].split("\n")[0] for g in seen["goals"]}
    assert res.status == "done" and len(steps) == 2, (res.status, res.answer, steps)
    assert all(a == goal for a in seen["auth"]), seen["auth"]
    assert res.answer == "found it", res.answer   # findings carried by code (deduped), not re-fed to the planner


@case("run_steps: an action step that claims done with zero actions is retried once, then fails (never false success)")
def _():
    b, ln = mk()

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        if msgs[0]["content"] == L.Lane.SPLIT:
            return {"text": "read the price\nadd the product in the shop", "ttft": 0.1, "total": 0.1, "usage": {}}
        on_text('done "SAR 10"\n')
        return {"text": 'done "SAR 10"', "ttft": 0.1, "total": 0.2, "usage": {}}

    L.stream_chat = fake_stream
    res = ln.run_steps("Read the price. Then add the product. Then stop.")
    assert res.status == "failed" and "nothing was done" in res.answer, (res.status, res.answer)
    assert not [c for c in b.calls if c[0] in ("click", "key", "type")], b.calls


def _watch_holder(b):
    """Record who held control at every screen call (captures included)."""
    seen = []
    for name in ("click", "key", "type_text", "scroll", "capture"):
        orig = getattr(b, name)

        def wrap(*a, _o=orig, _n=name, **kw):
            seen.append((_n, LEASE.holder))
            return _o(*a, **kw)
        setattr(b, name, wrap)
    return seen


@case("Take Over mid-plan pauses; after Hand Back it re-reads the screen and finishes")
def _():
    global LEASE
    LEASE = FakeLease()
    b, ln = mk()
    seen = _watch_holder(b)
    calls = {"n": 0}
    orig_click = b.click

    def click_then_takeover(*a, **kw):
        r = orig_click(*a, **kw)
        if calls["n"] == 1 and LEASE.holder == "agent" and LEASE.epoch == 1:
            LEASE.take_over()                                   # the user presses Take Over
            threading.Timer(0.6, LEASE.hand_back).start()       # ...and hands back 0.6 s later
        return r
    b.click = click_then_takeover

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        calls["n"] += 1
        lines = ["click 1\n", "click 1\n", 'type 3 "x"\n'] if calls["n"] == 1 else ['done "ok"\n']
        for chunk in lines:
            if stop_check and stop_check():
                break
            on_text(chunk)
        return {"text": "", "ttft": 0.1, "total": 0.2, "usage": {}}
    L.stream_chat = fake_stream
    res = ln.run("goal")
    assert res.status == "done", (res.status, res.log)
    assert not [s for s in seen if s[1] != "agent"], f"screen touched while the user had control: {seen}"
    acts = [c for c in b.calls if c[0] in ("click", "type")]
    assert acts == [("click", 1, None)], f"stale plan lines must not run after Hand Back: {acts}"
    assert res.pauses >= 1 and res.paused_s >= 0.5 and any("resumed after Hand Back" in l for l in res.log), res.log
    assert calls["n"] == 2, "planner must replan from the fresh screen after Hand Back"


@case("control never handed back: waits, then stops without touching anything")
def _():
    global LEASE
    LEASE = FakeLease()
    b = FakeBackend(ELS)
    ln = L.Lane(b, pid=1, window_id=1, pause_max_s=0.5)
    ln.observe()
    seen = _watch_holder(b)

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        LEASE.take_over()
        on_text("click 1\n")
        return {"text": "", "ttft": 0.1, "total": 0.2, "usage": {}}
    L.stream_chat = fake_stream
    res = ln.run("goal")
    assert res.status == "human_took_over", res.status
    assert not [s for s in seen if s[1] != "agent"] and not [c for c in b.calls if c[0] == "click"], (seen, b.calls)


@case("Take Over + Hand Back while the model was thinking: old plan dropped, screen re-read first")
def _():
    global LEASE
    LEASE = FakeLease()
    b, ln = mk()
    calls = {"n": 0}

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            LEASE.take_over(); LEASE.hand_back()   # a full cycle between two checks
            on_text("click 1\n")
        else:
            on_text('done "ok"\n')
        return {"text": "", "ttft": 0.1, "total": 0.2, "usage": {}}
    L.stream_chat = fake_stream
    res = ln.run("goal")
    assert res.status == "done" and not [c for c in b.calls if c[0] == "click"], (res.status, b.calls)


@case("The user already in control at start: no screenshot until Hand Back")
def _():
    global LEASE
    LEASE = FakeLease()
    LEASE.take_over()
    b = FakeBackend(ELS)
    seen = _watch_holder(b)
    threading.Timer(0.5, LEASE.hand_back).start()
    L.stream_chat = lambda msgs, *, on_text, **kw: (on_text('done "ok"\n'), {"text": "", "ttft": 0, "total": 0, "usage": {}})[1]
    res = L.Lane(b, pid=1, window_id=1).run("goal")
    assert res.status == "done" and seen and not [s for s in seen if s[1] != "agent"], (res.status, seen)


# ---------------- fixes from the real Proton -> X sign-up run ----------------
class Sess:
    """Fake driver session: get_window_state returns whatever rows the test sets (with values)."""
    def __init__(self, rows):
        self.rows = rows

    def call_tool(self, name, args, timeout=None):
        rows = self.rows() if callable(self.rows) else self.rows
        return {"structuredContent": {"elements": rows}}


def with_session(b, rows):
    b._session = Sess(rows)
    b._gws_args = lambda: {"pid": 1, "window_id": 1}
    return b


@case("cmd+w: a press that closes nothing stops all closing for the task (no 9x repeats)")
def _():
    b, ln = mk()
    b.list_windows = lambda: [{"pid": 1, "window_id": 1, "title": "Gmail", "z_index": 0}]
    b.bring_to_front = lambda **kw: R()
    ln._goal = "close the tab, close the tab, close the tab"
    for _ in range(4):
        ln.run_line("key cmd+w", L.Result(), "")
    presses = [c for c in b.calls if c == ("key", "cmd+w")]
    assert len(presses) == 1, b.calls


@case("cmd+w: a prompt window opening is not a closed tab; an unreadable result is never 'verified'")
def _():
    b, ln = mk()
    page = {"pid": 1, "window_id": 1, "title": "Create account", "z_index": 4}
    wins = [page]
    b.list_windows = lambda: list(wins)
    b.bring_to_front = lambda **kw: R()
    orig_key = b.key

    def key(k, **kw):                          # seen live: Safari opens its save-password panel, the tab stays
        r = orig_key(k, **kw)
        if k == "cmd+w":
            wins.insert(0, {"pid": 1, "window_id": 9, "title": "", "z_index": 5})
        return r
    b.key = key
    ok, msg = ln.close_tab()
    assert not ok and "prompt window" in msg and ln._close_dead, msg
    # the result cannot be read -> pressed, but never claimed as closed
    b2, ln2 = mk()
    b2.list_windows = lambda: [{"pid": 1, "window_id": 1, "title": "Gmail", "z_index": 4}]
    b2.bring_to_front = lambda **kw: R()
    ln2._front = lambda: True
    sigs = iter([(1, True, "Gmail", ()), None, None, None, None, None, None, None, None])
    ln2._tab_sig = lambda: next(sigs, None)
    ok, msg = ln2.close_tab()
    assert not ok and "could not be read" in msg, msg
    # a real close still verifies: the window is gone
    b3, ln3 = mk()
    w3 = [{"pid": 1, "window_id": 1, "title": "Gmail", "z_index": 4}]
    b3.list_windows = lambda: list(w3)
    b3.bring_to_front = lambda **kw: R()
    k3 = b3.key
    b3.key = lambda k, **kw: (w3.clear() if k == "cmd+w" else None) or k3(k, **kw)
    assert ln3.close_tab() == (True, "tab closed (verified)")


@case("cmd+w: never pressed while an untitled pop-up (suggestion list, prompt) sits above this window")
def _():
    b, ln = mk()
    b.list_windows = lambda: [{"pid": 1, "window_id": 9, "title": "", "z_index": 6},          # Safari's list
                              {"pid": 1, "window_id": 1, "title": "Create account", "z_index": 5},
                              {"pid": 1, "window_id": 3, "title": "", "z_index": 1}]         # below: irrelevant
    b.bring_to_front = lambda **kw: R()
    ln._goal = "close the tab"
    ok, msg = ln.close_tab()
    assert not ok and "pop-up" in msg and ("key", "cmd+w") not in b.calls and ("key", "escape") not in b.calls, (msg, b.calls)
    b2, ln2 = mk()                           # the same window with the pop-up gone: allowed (effect still checked)
    w2 = [{"pid": 1, "window_id": 1, "title": "Create account", "z_index": 5},
          {"pid": 1, "window_id": 3, "title": "", "z_index": 1}]
    b2.list_windows = lambda: list(w2)
    b2.bring_to_front = lambda **kw: R()
    k2 = b2.key
    def key2(k, **kw):
        if k == "cmd+w":
            w2.pop(0)
        return k2(k, **kw)
    b2.key = key2
    assert ln2.close_tab() == (True, "tab closed (verified)")


@case("cmd+w: never pressed when this window cannot be brought to the front")
def _():
    b, ln = mk()
    b.list_windows = lambda: [{"pid": 1, "window_id": 7, "title": "Other window", "z_index": 5},
                              {"pid": 1, "window_id": 1, "title": "Gmail", "z_index": 4}]      # higher z = in front
    b.bring_to_front = lambda **kw: R()
    ln._goal = "close the Gmail tab"
    res = L.Result()
    ln.run_line("key cmd+w", res, "")
    assert ("key", "cmd+w") not in b.calls and "FAILED" in res.log[-1], (b.calls, res.log)


@case("cmd+w: the user's OK covers ONE more close, not every later press")
def _():
    b, ln = mk()
    titles = iter(["A", "A", "B", "B", "C", "C", "D", "D", "E", "E"] + ["F"] * 50)
    b.list_windows = lambda: [{"pid": 1, "window_id": 1, "title": next(titles), "z_index": 0}]
    b.bring_to_front = lambda **kw: R()
    ln._goal = "read the page"
    r1 = L.Result()
    assert ln.run_line("key cmd+w", r1, "press cmd+w") != "stop", r1.log
    r2 = L.Result()
    assert ln.run_line("key cmd+w", r2, "press cmd+w") == "stop" and r2.status == "needs_confirmation", r2.log
    assert len([c for c in b.calls if c == ("key", "cmd+w")]) == 1, b.calls


@case("type: old text left in a composer is caught by read-back; done is refused, then partial")
def _():
    b, ln = mk()
    old = "Old draft text. "
    with_session(b, lambda: [{"element_index": 3, "role": "AXTextField", "label": "Name",
                              "value": old + "Tip: keep one rules file."}])
    ln._goal = ln._cur_goal = "replace the text with: Tip: keep one rules file."
    res = L.Result()
    ln.run_line('type 3 "Tip: keep one rules file."', res, "")
    assert "FAILED" in res.log[-1] and "could not clear" in res.log[-1], res.log
    fg = [c for c in b.calls if c[0] == "key" or (c[0] == "click" and c[2] == "foreground")]
    assert ("key", "cmd+a") in b.calls and fg, b.calls        # existing text is cleared in the foreground
    assert ln.run_line('done "replaced"', res, "") == "changed"
    assert ln.run_line('done "replaced"', res, "") == "changed"
    assert ln.run_line('done "replaced"', res, "") == "stop" and res.status == "partial", (res.status, res.log)


@case("type: rich-text composer (no value, text in child items) reads back and passes")
def _():
    b, ln = mk()
    n = iter([0])
    ln.elements[3] = E(3, "AXTextArea", "Name")
    with_session(b, lambda: [{"element_index": 3, "role": "AXTextArea", "label": "Name", "value": None}]
                 + ([{"element_index": 30, "role": "AXStaticText", "label": "Tip: keep one rules file."}]
                    if next(n, 1) else []) + [{"element_index": 31, "role": "AXButton", "label": "Post"}])
    res = L.Result()
    ln.run_line('type 3 "Tip: keep one rules file."', res, "")
    assert "read back the same" in res.log[-1] and not ln._bad_fields, res.log


@case("type: an empty plain input reads as empty, never as the next field's label")
def _():
    b, ln = mk()
    with_session(b, [{"element_index": 3, "role": "AXTextField", "label": "Name", "value": None},
                     {"element_index": 30, "role": "AXStaticText", "label": "Password"}])
    assert ln._field_text(3) == ""


@case("type: lost keystrokes ('delivered 68 of 259') resend only the missing tail")
def _():
    b, ln = mk()
    text = "x" * 30
    msgs = iter([R(False, "type_text incomplete: delivered 10 of 30 character(s)"), R()])
    b.type_text = lambda t=None, text=None, **kw: (b.calls.append(("type", t if t is not None else text)), next(msgs, R()))[1]
    reads = iter([""])        # empty before typing, then the full text
    with_session(b, lambda: [{"element_index": 3, "role": "AXTextField", "label": "Name", "value": next(reads, text)}])
    res = L.Result()
    ln.run_line(f'type 3 "{text}"', res, "")
    assert ("type", "x" * 20) in b.calls and "read back the same" in res.log[-1], (b.calls, res.log)


@case("reporting-only steps need no click and get no veto; action steps still do")
def _():
    assert L._reads_only("Stop when the verification code field is shown and report it; do not type a code")
    assert L._reads_only("Report what the next screen asks for")
    assert not L._reads_only("Click Next and report what the next screen asks for")
    assert not L._reads_only("Type the email, do not press Post")


@case("a split that drops task details is refused (run whole); good splits pass")
def _():
    sg = ("Sign up on the Sign up page with email new.user@example.org (the verification code is in the Inbox page), "
          "birthday June 24 1979, and name Test User. Stop at the password field and report what the next screen "
          "asks for. Do not type a password.")
    assert L._split_loses(sg, ["Open the Sign up page and enter new.user@example.org, June 24 1979, and Test User."])
    assert L._split_loses("Add a product priced 29.", ["Add a product"])          # a number vanished
    yt = ("Go to youtube.com, search for Hermes Agent, and open the most-viewed video in the results. Do not touch its "
          "Like toggle, just report whether it is on. Then close the tab, switch to Iris Test Browser, and on its Shop "
          "page add a product named Hermes Agent Fundamentals with price 29 using the Add a product form.")
    assert not L._split_loses(yt, ["Go to youtube.com", "search for Hermes Agent, and open the most-viewed video in the "
                                   "results. Do not touch its Like toggle; note whether Like is on.", "Close the tab",
                                   "Switch to Iris Test Browser", "On the Shop page, use the Add a product form to add a "
                                   "product named Hermes Agent Fundamentals with price 29."])


@case("go: only web addresses; address-bar typing goes through the checked path")
def _():
    b, ln = mk()
    res = L.Result()
    ln.run_line('go "rm -rf /"', res, "")
    assert "not a web address" in res.log[-1] and not b.calls, res.log
    assert L.WEB_ADDR.match("x.com/example_user") and L.WEB_ADDR.match("http://127.0.0.1:18765/shop")
    assert L.ADDRESS.search("smart search field") and L.ADDRESS.search("Address and search bar")


@case("select: wrong read-back is retried (re-open), then reported FAILED, never ok")
def _():
    b, ln = mk()
    ln.elements[8] = E(8, "AXPopUpButton", "Month")
    items = [E(80, "AXMenuItem", "Month"), E(81, "AXMenuItem", "January"), E(82, "AXMenuItem", "June")]
    b.capture = lambda **kw: types.SimpleNamespace(elements=ELS + items)
    with_session(b, [{"element_index": 8, "role": "AXPopUpButton", "label": "Month", "value": "June"}])
    ok, msg = ln.select(8, "January")
    assert not ok and "tried 3 ways" in msg, msg
    with_session(b, [{"element_index": 8, "role": "AXPopUpButton", "label": "Month", "value": "January"}])
    b.calls.clear()
    ok, msg = ln.select(8, "January")
    assert ok and "read back" in msg, msg
    # real key presses per character (type_text never reaches a native menu), then return
    assert [c for c in b.calls if c[0] == "key"][:8] == [("key", ch) for ch in "january"] + [("key", "return")], b.calls
    assert not [c for c in b.calls if c[0] == "type"], b.calls


@case("password: browser's strong password only; gated unless signing up; verified filled; never typed")
def _():
    b, ln = mk()
    b.bring_to_front = lambda **kw: R()
    ln._goal = "search for shoes"
    res = L.Result()
    assert ln.run_line("password 4", res, "") == "stop" and res.status == "needs_confirmation", res.log
    ln._goal = "sign up for an account with email a@b.c"
    F = {"x": 10.0, "y": 10.0, "w": 100.0, "h": 20.0}
    row = lambda i, lab="Password": {"element_index": i, "role": "AXTextField", "subrole": "AXSecureTextField",
                                     "label": lab, "value": "", "placeholder": "Enter a password", "frame": F}
    counts = []                              # what macOS reports as the field's character count, call by call
    L.char_count = lambda pid, x, y, label="": counts.pop(0) if counts else None
    b.list_windows = lambda: [{"pid": 1, "window_id": 1, "title": "Sign up", "z_index": 4}]
    # 1. Safari offers nothing: the count stays at the placeholder's 16 -> FAILED, escape pressed, nothing typed
    with_session(b, [row(4)]); ln.elements[4] = E(4, "AXSecureTextField", "Password")
    counts[:] = [16, 16, 16]
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "FAILED" in res.log[-1] and ("key", "escape") in b.calls, res.log
    # 2. accepted: 16 -> 20 characters -> filled (the count is logged, never the text)
    counts[:] = [16, 20]
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "-> ok" in res.log[-1] and "20 characters" in res.log[-1], res.log
    # 3. seen live: after the fill Safari shifts the numbers and [4] becomes the "Password" LABEL with a value.
    #    The check must find the field again by label + secure marker, not trust the old number.
    with_session(b, [{"element_index": 4, "role": "AXStaticText", "label": "Password", "value": "Password"}, row(5)])
    counts[:] = [16, 16, 16]
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "FAILED" in res.log[-1], res.log
    # 4. no way to check (no frame / accessibility unavailable): never claims filled
    counts[:] = []
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "FAILED" in res.log[-1] and "hand this field to the user" in res.log[-1], res.log
    assert not [c for c in b.calls if c[0] == "type"], b.calls
    # 5. seen live: no pop-up on focus; the suggestions open from the field's key button as a little window.
    #    The strong-password item is clicked BY NAME there (never a saved login picked blind).
    pop = {"pid": 1, "window_id": 9, "title": "", "z_index": 6}
    page_rows = [row(4), {"element_index": 5, "role": "AXButton", "label": "password AutoFill", "frame": F}]
    menu = [{"element_index": 1, "role": "AXCell", "label": "Use Strong Password"},
            {"element_index": 2, "role": "AXCell", "label": "Choose My Own Password"}]
    state = {"open": False}
    b._session = types.SimpleNamespace(call_tool=lambda n, args, timeout=None: {"structuredContent": {
        "elements": [dict(r) for r in (menu if args.get("window_id") == 9 else page_rows)]}})
    b._gws_args = lambda: {"pid": 1, "window_id": 1}
    b.list_windows = lambda: [{"pid": 1, "window_id": 1, "title": "Sign up", "z_index": 4}] + ([pop] if state["open"] else [])
    clicks = []
    def click(element=None, **kw):
        clicks.append(element)
        if element == 5:
            state["open"] = True
        return R()
    b.click = click
    ln.elements[4] = E(4, "AXSecureTextField", "Password")
    counts[:] = [16, 16, 20]                     # before, after focus+keys (nothing), after the menu click
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "-> ok" in res.log[-1] and clicks[-2:] == [5, 1], (res.log, clicks)
    # 5b. the menu item was clicked but the field did not change: never claimed as filled
    state["open"], clicks[:] = False, []
    counts[:] = [16, 16, 16, 16, 16]
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "FAILED" in res.log[-1] and 1 in clicks, (res.log, clicks)
    # 6. the pop-up offers only saved logins: refuse, never pick one blind
    menu[:] = [{"element_index": 1, "role": "AXCell", "label": "someone@example.org — saved password"}]
    state["open"], clicks[:] = False, []
    counts[:] = [16, 16, 16]
    res = L.Result()
    ln.run_line("password 4", res, "")
    assert "FAILED" in res.log[-1] and "only saved passwords" in res.log[-1] and 1 not in clicks, (res.log, clicks)


@case("fail: a noted code that was never typed is pushed back once ('go type it'); then fail is allowed")
def _():
    b, ln = mk()
    res = L.Result()
    res.log += ['note "Verification code 700492"', "click 9 [Sign up]  -> ok (view changed)"]
    assert ln.run_line('fail "The code was entered but the next screen has not loaded."', res, "") == "changed"
    assert "700492" in res.log[-1] and "not typed it anywhere" in res.log[-1], res.log
    res2 = L.Result()                       # once typed, the rule no longer applies
    ln2 = mk()[1]
    res2.log += ['note "code 700492"', 'type 4 "700492"  -> ok: read back the same']
    ln2.run_line('fail "stuck"', res2, "")
    assert "not typed it anywhere" not in res2.log[-1], res2.log


@case("made-up values: a menu choice or typed value not in the task is refused; task, noted and asked-to-write values pass")
def _():
    b, ln = mk()
    ln.elements = {17: E(17, "AXPopUpButton", "Month"), 4: E(4, "AXTextField", "Name")}
    ln._goal = ln._cur_goal = "Sign up with birthday August 12 1970 and name Test User."
    ln._step = "Enter the birthday"
    res = L.Result()
    assert ln._invented(17, "January", res) and not ln._invented(17, "August", res)
    assert ln._invented(4, "Jane Doe", res) and not ln._invented(4, "Test User", res)
    res.log.append('note "Verification code 700492"')
    assert not ln._invented(4, "700492", res)          # noted from the page this run
    ln._goal = ln._cur_goal = "Write a short friendly comment in the Name box."
    assert not ln._invented(4, "Great work, thanks!", res)   # asked to write its own text
    assert ln._invented(17, "January", res)             # menus still need a value from the task
    ok_calls = []
    b.click = lambda **kw: ok_calls.append(kw)
    ln._goal = ln._cur_goal = "Sign up with birthday August 12 1970."
    res2 = L.Result()
    assert ln.run_line('select 17 "January"', res2, "") == "changed"
    assert "not in the task" in res2.log[-1] and not ok_calls, res2.log
    # a text value shown on an EARLIER screen this run counts as from the page; the current screen and menus never do
    ln._goal = ln._cur_goal = "Sign up with birthday August 12 1970 (the code is in the Inbox)."
    res3 = L.Result()
    ln._seen_views, ln.view_hash = [("inbox", '[3] axstatictext "your sign-up code 551204"')], "signup"
    assert not ln._invented(4, "551204", res3)          # read off the Inbox screen earlier
    ln._seen_views.append(("menu-open", '[17] axmenuitem "january" [18] axmenuitem "february"'))
    assert ln._invented(17, "January", res3)            # an open menu's options are not the task's value
    ln._seen_views = [("signup", '[2] axstatictext "e.g. 123456"')]
    assert ln._invented(4, "123456", res3)              # the current screen's own hint text never counts


@case("password: 'do not type a password' / 'stop at the password' rule the password command out entirely")
def _():
    for goal in ("Sign up with email a@b.c. Stop at the password field. Do not type a password.",
                 "Create an account, but don't fill in the password."):
        b, ln = mk()
        ln._goal = goal
        ln.elements[20] = E(20, "AXSecureTextField", "Password")
        pressed = []
        ln.strong_password = lambda el: (pressed.append(el), (True, "filled"))[1]
        res = L.Result()
        assert ln.run_line("password 20", res, "") == "changed"
        assert "not to fill the password" in res.log[-1] and not pressed, res.log
    assert not L.NO_PASSWORD.search("Sign up and use a strong password.")


@case("observe: the window title (page name) is the first line")
def _():
    b, ln = mk()
    b.list_windows = lambda: [{"pid": 1, "window_id": ln.wid, "title": "Test Browser — Inbox"}]
    assert ln.observe().splitlines()[0] == 'WINDOW: "Test Browser — Inbox"'


@case("type: a field that reads back short after typing is FAILED (never ok)")
def _():
    b, ln = mk()
    reads = iter(["", "Tip: keep"])          # empty before typing; only part of the text arrived
    with_session(b, lambda: [{"element_index": 3, "role": "AXTextField", "label": "Name", "value": next(reads, "Tip: keep")}])
    res = L.Result()
    ln.run_line('type 3 "Tip: keep one rules file."', res, "")
    assert "FAILED" in res.log[-1] and "the field shows" in res.log[-1], res.log
    assert 3 in ln._bad_fields


@case("run_steps: a split that drops details is refused; the task runs whole")
def _():
    b, ln = mk()
    tasks = []

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        if msgs[0]["content"] == L.Lane.SPLIT:
            return {"text": "Open the Sign up page\nEnter new.user@example.org and Test User", "ttft": 0.1, "total": 0.1, "usage": {}}
        if msgs[0]["content"] == L.Lane.COMPOSE:
            return {"text": "ok", "ttft": 0.1, "total": 0.1, "usage": {}}
        c = msgs[1]["content"]
        task = c.split("TASK: ")[1].split("\n")[0] if "TASK: " in c else c
        tasks.append(task)
        line = "click 1\n" if tasks.count(task) == 1 else 'done "ok"\n'
        on_text(line)
        return {"text": line.strip(), "ttft": 0.1, "total": 0.1, "usage": {}}

    L.stream_chat = fake_stream
    goal = ("Sign up with email new.user@example.org (the verification code is in the Inbox page), birthday June 24 "
            "1979, and name Test User. Then stop.")
    ln.run_steps(goal)
    assert tasks and all("1979" in t and "Inbox" in t for t in tasks), tasks


@case("run_steps: a reporting-only step is accepted on its first done (no 'needs a click' pushback)")
def _():
    b, ln = mk()
    calls = {}

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        if msgs[0]["content"] == L.Lane.SPLIT:
            return {"text": "Report what the page asks for; do not type a password\nClick Next on the page",
                    "ttft": 0.1, "total": 0.1, "usage": {}}
        if msgs[0]["content"] == L.Lane.COMPOSE:
            return {"text": "a password", "ttft": 0.1, "total": 0.1, "usage": {}}
        task = msgs[1]["content"].split("TASK: ")[1].split("\n")[0]
        calls[task] = calls.get(task, 0) + 1
        line = "click 1\n" if task.startswith("Click") and calls[task] == 1 else 'done "a password"\n'
        on_text(line)
        return {"text": line.strip(), "ttft": 0.1, "total": 0.1, "usage": {}}

    L.stream_chat = fake_stream
    res = ln.run_steps("Report what the page asks for, then click Next on the page. Do not type a password.")
    rep = [k for k in calls if k.startswith("Report")]
    assert res.status == "done" and rep and calls[rep[0]] == 1, (res.status, calls, res.log)


@case("password fields by label (Safari shows web password inputs as plain text fields): never typed, never shown")
def _():
    b, ln = mk()
    pw, conf, user, link = (E(59, "AXTextField", "Password"), E(62, "AXTextField", "Confirm password"),
                            E(56, "AXTextField", "Username"), E(70, "AXLink", "Forgot your password?"))
    assert L._secret(pw) and L._secret(conf) and not L._secret(user) and not L._secret(link)
    ln.elements = {59: pw, 62: conf, 56: user, 70: link}
    ln._goal = "Sign up with username Test and password Hunter22."
    assert ln.gate("type", ["59", "Hunter22"], "") == "enter a password or code (hand this step to the user)"
    assert ln.gate("type", ["56", "Test"], "") is None
    assert ln.gate("click", ["70"], "") is None                 # a link about passwords stays clickable
    # the view never carries a password's text to the model, only whether it is filled
    b.capture = lambda **kw: types.SimpleNamespace(elements=[pw, user])
    ln._values = lambda: {(59, "AXTextField", "Password"): "Xk2-secret-9QpL", (56, "AXTextField", "Username"): "Test"}
    view = ln.observe()
    assert "Xk2-secret" not in view and '"Password" =filled' in view and '"Username" =Test' in view, view
    ok, msg = ln.strong_password(56)
    assert not ok and msg == "not a password field"
    # Safari reports an empty input's placeholder as its value: that must read as empty, typed text as typed
    rows = [{"element_index": 59, "role": "AXTextField", "label": "Password", "value": "Enter a password",
             "placeholder": "Enter a password"},
            {"element_index": 56, "role": "AXTextField", "label": "Username", "value": "Test",
             "placeholder": "Enter your username"},
            {"element_index": 57, "role": "AXStaticText", "label": "Password", "value": "Password", "placeholder": "Password"}]
    b._session = types.SimpleNamespace(call_tool=lambda *a, **kw: {"structuredContent": {"elements": [dict(r) for r in rows]}})
    b._gws_args = lambda: {}
    got = {r["element_index"]: r["value"] for r in ln._raw_gws({}, 1.0)}
    assert got == {59: "", 56: "Test", 57: "Password"}, got


@case("run_steps: values a step could not enter yet ride along to later steps until entered (seed 1318)")
def _():
    b, ln = mk()
    msgs_seen = []
    step1 = ("On the Sign up page, enter email new.user@example.org, birthday May 5 1970, and name Test User, "
             "then request the verification code.")

    def fake_stream(msgs, *, on_text, stop_check=None, **kw):
        if msgs[0]["content"] == L.Lane.SPLIT:
            return {"text": step1 + "\nOn the Inbox page, retrieve the verification code and enter it on the Sign "
                    "up page.\nStop at the password field without typing a password, and report what the next "
                    "screen asks for.", "ttft": 0.1, "total": 0.1, "usage": {}}
        if msgs[0]["content"] == L.Lane.COMPOSE:
            return {"text": "a password", "ttft": 0.1, "total": 0.1, "usage": {}}
        c = msgs[1]["content"].removeprefix("GOAL: ")
        msgs_seen.append(c)
        line = "click 1\n" if sum(1 for m in msgs_seen if m.split("\n")[0] == c.split("\n")[0]) == 1 else 'done "ok"\n'
        on_text(line)
        return {"text": line.strip(), "ttft": 0.1, "total": 0.1, "usage": {}}

    L.stream_chat = fake_stream
    goal = ("Sign up on the Sign up page with email new.user@example.org (the verification code is in the Inbox "
            "page), birthday May 5 1970, and name Test User. Stop at the password field and report what the next "
            "screen asks for. Do not type a password.")
    res = ln.run_steps(goal)
    later = [m for m in msgs_seen if m.startswith("TASK: On the Inbox") or m.startswith("TASK: Stop at")]
    assert later and all("NOT FINISHED FROM EARLIER STEPS" in m and "May 5 1970" in m for m in later), [m[:90] for m in msgs_seen]
    assert not any("NOT FINISHED" in m for m in msgs_seen if m.startswith("TASK: On the Sign up")), "step 1 carries nothing"
    assert any("carried to the next step" in l for l in res.log), res.log
    # the carried values count as given by the task (no "made up" refusal), and once typed they stop riding along
    ln._goal = ln._cur_goal = later[-1]
    assert ln._invented(1, "May", L.Result()) == ""
    done = ['type 18 "new.user@example.org" [Email]  -> ok: typed', 'select 17 "May" [Month]  -> ok',
            'select 18 "5" [Day]  -> ok', 'select 19 "1970" [Year]  -> ok', 'type 18 "Test User" [Full name]  -> ok']
    assert L._still_to_enter(step1, done) == [], L._still_to_enter(step1, done)
    # click steps never carry: "its Like toggle" or a product title is not a value to type
    assert L._still_to_enter("Open the most-viewed video. Do not touch its Like toggle.", []) == []
    assert L._still_to_enter('Click Add for "Hermes Agent Fundamentals" at 29 SAR.', []) == []


passed = sum(1 for _, ok, _ in results if ok)
for name, ok, err in results:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {err}"))
print(f"{passed}/{len(results)} passed")
sys.exit(0 if results and passed == len(results) else 1)
