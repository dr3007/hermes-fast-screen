"""Offline tests: what stands in a PIN, code or password box never leaves the lane (view, find, log, result),
and a code the task gives is still typed. No screen, no model.
Run: ./hrun tests/test_hidden_codes.py   (prints PASS count; exits 1 on any failure or if zero tests ran)"""
import json, os, sys, types
os.environ["FASTLANE_VERIFY"] = "0"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastlane import lane as L

L._lease_mod = lambda: types.SimpleNamespace(get=lambda key=None: types.SimpleNamespace(holder="agent", epoch=1),
                                             HumanHasControl=RuntimeError)
results = []


def case(name):
    def deco(fn):
        try:
            fn()
            results.append((name, True, ""))
        except Exception as e:
            results.append((name, False, f"{type(e).__name__}: {str(e)[:400]}"))
        return fn
    return deco


def row(role, label="", value=None, **kw):
    return {"role": "AX" + role, "label": label, "value": value, **kw}


class Page:
    """Fake driver: `rows` is the page. Typing goes into the last clicked field, like the real one."""
    def __init__(self, rows, title="Page", typed_becomes=None):
        self.rows, self.title, self.calls, self.focus, self.becomes = rows, title, [], None, typed_becomes
        self.fail_reads = False
        self._session = self

    def _gws_args(self):
        return {"pid": 1, "window_id": 1}

    def call_tool(self, name, args, timeout=0):
        if self.fail_reads:
            raise RuntimeError("driver busy")
        return {"structuredContent": {"elements": [
            {**r, "element_index": i, "element_token": f"s1:{i}"} for i, r in enumerate(self.rows)]}}

    def capture(self, mode="som", pid=None, window_id=None):
        return types.SimpleNamespace(elements=[types.SimpleNamespace(index=i, role=r["role"], label=r["label"])
                                               for i, r in enumerate(self.rows)])

    def list_windows(self):
        return [{"window_id": 1, "pid": 1, "title": self.title, "app_name": "T"}]

    def click(self, element=None, **kw):
        self.focus = element
        self.calls.append(("click", element))
        return types.SimpleNamespace(ok=True, message="ok")

    def key(self, k, **kw):
        self.calls.append(("key", k))
        if k == "delete" and self.focus is not None:
            self.rows[self.focus]["value"] = ""
        return types.SimpleNamespace(ok=True, message="ok")

    def type_text(self, text=None, **kw):
        self.calls.append(("type", text))
        if self.focus is not None:
            self.rows[self.focus]["value"] = self.becomes if self.becomes is not None else text
        return types.SimpleNamespace(ok=True, message="ok")


def lane(rows, goal="", **kw):
    ln = L.Lane(Page(rows, **kw), pid=1, window_id=1, verify=None)
    ln._fg_click = lambda el: ln.b.click(element=el)
    ln._goal = ln._cur_goal = goal
    return ln


SECRET = ["PIN", "Enter your PIN", "One-time code", "Verification code", "OTP", "CVV", "Security code", "SMS code",
          "Password", "Passcode", "2FA code", "Code", "الرقم السري", "رمز التحقق", "كلمة المرور", "رمز الدخول", "الرمز"]
SHOWN = ["Name", "Email", "Promo code", "Postal code", "Country code", "Search", "Phone", "Amount", "Order number",
         "الاسم", "الرمز البريدي", "المدينة", "كود الخصم"]


@case("view: every PIN / code / password caption shows only =filled, in every text role")
def _():
    bad = []
    for cap in SECRET:
        for role in ("TextField", "ComboBox", "SearchField", "TextArea"):
            v = lane([row(role, cap, "480915"), row("Button", "Go")]).observe()
            if "480915" in v or "=filled" not in v:
                bad.append((cap, role, v))
    assert not bad, bad[:4]


@case("view: a caption that is only a placeholder counts too, also when the driver gives the value as label")
def _():
    v = lane([row("TextField", "", "480915", placeholder="Enter PIN"), row("TextField", "551207", "551207", placeholder="رمز التحقق")]).observe()
    assert "480915" not in v and "551207" not in v, v


@case("view: ordinary boxes keep their value")
def _():
    bad = [(c, v) for c in SHOWN for v in [lane([row("TextField", c, "480915")]).observe()] if "=480915" not in v]
    assert not bad, bad


@case("view: an empty PIN box, and one whose value is its own placeholder, are not =filled")
def _():
    v = lane([row("TextField", "PIN", ""), row("TextField", "One-time code", "6 digits", placeholder="6 digits")]).observe()
    assert "=filled" not in v and "6 digits" not in v, v


@case("view: the text item inside the box, other places on the page and the window title are hidden")
def _():
    v = lane([row("TextField", "PIN", "480915"), row("StaticText", "480915", "480915"), row("StaticText", "You typed 480 915"),
              row("StaticText", "كتبت ٤٨٠٩١٥"), row("Button", "Use 480915"), row("StaticText", "Order 5512")], title="PIN 480915").observe()
    assert not any(x in v for x in ("480915", "480 915", "٤٨٠٩١٥")), v
    assert "Order 5512" in v and "Use ••••" in v, v


@case("view: one box per digit is hidden, full or half filled, and so is the joined code")
def _():
    boxes = lambda s: [x for i, d in enumerate(s) for x in ([row("TextField", f"Digit {i + 1} of 6", d.strip())] + ([row("StaticText", d, d)] if d.strip() else []))]
    v = lane(boxes("604718") + [row("StaticText", "Sent: 604 718"), row("StaticText", "Order 5512")]).observe()
    assert v.count("=filled") == 6 and "604 718" not in v and "Order 5512" in v, v
    assert not any(f'"{d}"' in v or f"={d}" in v for d in "604718"), v
    v = lane(boxes("604   ")).observe()
    assert v.count("=filled") == 3 and not any(f'"{d}"' in v or f"={d}" in v for d in "604"), v


@case("view: digit boxes are found whatever box stands right before or after them; a long table is not a code")
def _():
    box = lambda s, lab="Digit {} of 6": [row("TextField", lab.format(i + 1), d.strip()) for i, d in enumerate(s)]
    end = [row("StaticText", "Sent: 604 718")]
    name, code = row("TextField", "Name", "Omar"), row("TextField", "Promo code", "SAVE20")
    bad = {}
    for k, rows in {"after ordinary boxes": [name, code] + box("604718"), "before an ordinary box": box("604718") + [name],
                    "between": [code] + box("604718") + [name], "after an empty box": [row("TextField", "Name", "")] + box("604718"),
                    "after a one-letter box": [row("TextField", "Middle initial", "A")] + box("604718"),
                    "no labels": [name] + box("604718", ""), "no labels, empty box before": [row("TextField", "", "")] + box("604718", ""),
                    "only the first is labelled": [name, row("TextField", "Enter it here", "6")] + box("04718", ""),
                    "two codes": box("604718") + box("553311", "Again {}")}.items():
        v = lane([dict(r) for r in rows] + end).observe()
        if v.count("=filled") < 6 or "604 718" in v or any(f"={d}\n" in v for d in "604718"):
            bad[k] = v
    assert not bad, bad
    v = lane(box("123456789123", "Cell {}")).observe()
    assert "=filled" not in v and "=9" in v, v
    v = lane([name, code] + box("604718")).observe()
    assert "=Omar" in v and "=SAVE20" in v, v


@case("view, find: a heading, picture or named group between the digit boxes does not show the code")
def _():
    bad = {}
    for name, between in {"picture": row("Image", "or type"), "group": row("Group", "Digits 4-6:"), "dash": row("StaticText", "-", "-")}.items():
        for at in range(1, 6):
            for named in (False, True):
                rows = [row("Group", "Security code")]
                for i, d in enumerate("604718"):
                    rows += ([dict(between)] if i == at else []) + ([row("Group", f"Digit {i + 1}")] if named else []) + [row("TextField", "", d)]
                rows += [row("StaticText", "Sent: 604 718"), row("Button", "Go")]
                v, f = lane([dict(r) for r in rows]).observe(), lane([dict(r) for r in rows]).find("sent")
                if v.count("=filled") != 6 or "604" in v or "718" in v or "604" in f or "718" in f:
                    bad[name, at, named] = (v, f)
    assert not bad, list(bad.items())[:2]
    table = [x for n, d in zip(("Adults", "Children", "Rooms", "Nights"), "2113") for x in (row("Group", n), row("TextField", "", d))]
    v = lane(table).observe()
    assert "=filled" not in v and "=3" in v, v


@case("view, find: a code repeated in pieces is hidden piece by piece; a number pad keeps its keys")
def _():
    for parts in (("6", "0", "4", "7"), ("60", "47"), ("6", "047")):
        rows = [row("TextField", "PIN", "6047"), row("Button", "Go")]
        for i, p in enumerate(parts):
            rows += ([row("StaticText", "-", "-")] if i else []) + [row("StaticText", p, p)]
        v = lane([dict(r) for r in rows]).observe()
        assert not any(f'"{p}"' in v for p in parts), (parts, v)
        f = lane([dict(r) for r in rows] + [row("StaticText", "end")]).find("go")
        assert "Go" in f and not any(p in f for p in parts), (parts, f)
    pad = [row("Button", d, actions=["AXPress"]) for d in "1234567890"]
    v = lane([row("TextField", "PIN", "6047")] + pad).observe()
    assert all(f'Button "{d}"' in v for d in "1234567890"), v


@case("view: the page moves between the two reads, or the second read fails: pieces stay hidden, a button keeps its name")
def _():
    page = [row("TextField", "PIN", "6047"), row("Button", "Go")] + [row("StaticText", d, d) for d in "6047"] + [row("StaticText", "Total", "Total")]
    for extra in ([row("StaticText", "Loading", "Loading")], [row("Image", "spinner")] * 3, [row("Button", "Close")]):
        for a, b in ((page, extra + page), (extra + page, page)):
            ln = lane([dict(r) for r in a])
            cap = ln.b.capture
            def moved(*x, _b=b, _cap=cap, _p=ln.b, **k):
                keep, _p.rows = _p.rows, [dict(r) for r in _b]
                try:
                    return _cap(*x, **k)
                finally:
                    _p.rows = keep
            ln.b.capture = moved
            v = ln.observe()
            assert not any(f'StaticText "{d}"' in v for d in "6047") and '"Go"' in v and '"Total"' in v, v
    ln = lane([dict(r) for r in page])
    ln.observe()
    ln.b.rows, ln.b.fail_reads = [dict(r) for r in page[2:6] + page[1:2] + page[6:]], True
    v = ln.observe()
    assert not any(f'"{d}"' in v for d in "6047") and 'Button "Go"' in v and '"Total"' in v, v


@case("view: captions with signs or Arabic punctuation right beside them are hidden, ordinary ones not")
def _():
    for lab in ("PIN:(required)", "PIN؟", "•PIN", "رمز التحقق؟", "كلمة\u200dالمرور", "backupcode", "code's value"):
        v = lane([row("TextField", lab, "Zq81kd")]).observe()
        assert "=filled" in v and "Zq81kd" not in v, (lab, v)
    for lab in ("Promo • Code", "Zip — Code", "رمز الدولة؟"):
        assert "=Zq81kd" in lane([row("TextField", lab, "Zq81kd")]).observe(), lab


@case("a page row the driver garbles does not break the hiding of the others")
def _():
    rows = [row("TextField", None, 5), {"role": None, "label": None}, row("StaticText", "x", ["a"]), row("TextField", "PIN", 6047), row("TextField", "Password", "hunter22")]
    ln = lane([row("Button", "Go")])
    ln._note_private([{**r, "element_index": i} for i, r in enumerate(rows)] + [{"role": "AXTextField"}])
    assert {3, 4} <= ln._private_idx and "hunter22" not in ln._hide("it is hunter22") and "6047" not in ln._hide("6047"), ln._private_idx


@case("view: a failed value read does not show the text item inside the box")
def _():
    ln = lane([row("TextField", "PIN", "480915"), row("StaticText", "480915", "480915"), row("Button", "Go")])
    ln.b.fail_reads = True
    v = ln.observe()
    assert "480915" not in v and "Go" in v, v


@case("find: never returns the value of a PIN or code box, nor repeats of it")
def _():
    ln = lane([row("StaticText", "Sign in"), row("TextField", "PIN", "480915"), row("StaticText", "480915", "480915"),
               row("StaticText", "Sent 480-915"), row("TextField", "Name", "Omar"), row("Button", "Go")])
    for q in ("PIN", "Sign", "480915", "Omar", "Sent"):
        r = ln.find(q)
        assert "480915" not in r and "480-915" not in r, (q, r)
    assert "Name=Omar" in ln.find("Omar")


@case("typing: a code the task gives is typed and read back, the log says so without the box's text")
def _():
    ln = lane([row("TextField", "One-time code", ""), row("Button", "Continue")], goal="Enter the code 771203")
    res = L.Result()
    ln._seen_views = []
    ln.observe()
    ln.run_line('type 0 "771203"', res, "")
    assert ("type", "771203") in ln.b.calls and ln.b.rows[0]["value"] == "771203", (ln.b.calls, res.log)
    assert "read back the same" in res.log[-1], res.log
    assert "771203" not in ln.observe()


@case("typing: a made-up code is still refused")
def _():
    ln = lane([row("TextField", "One-time code", "")], goal="Enter the code from the Inbox")
    ln.observe()
    res = L.Result()
    ln.run_line('type 0 "123456"', res, "")
    assert not any(c[0] == "type" for c in ln.b.calls), ln.b.calls


@case("typing: the message about a wrong read-back does not carry what the box holds")
def _():
    ln = lane([row("TextField", "PIN", "480915")], goal="Set the PIN to 771203", typed_becomes="99114")
    ln.observe()
    res = L.Result()
    ln.run_line('type 0 "771203"', res, "")
    out = "\n".join(res.log) + str(ln._bad_fields)
    assert "FAILED" in out and "480915" not in out and "99114" not in out, out


@case("typing: a box that cannot be cleared does not show its content; an ordinary box still does")
def _():
    for cap, seen in (("PIN", False), ("Name", True)):
        ln = lane([row("TextField", cap, "480915")], goal="Set it to 771203")
        ln.b.key = lambda k, **kw: types.SimpleNamespace(ok=True, message="ok")
        ln.observe()
        ok, msg = ln.type_into(0, "771203")
        assert not ok and ("480915" in msg) == seen, (cap, msg)


@case("typing: the hidden sign itself is never typed into the page")
def _():
    ln = lane([row("TextField", "Name", ""), row("TextField", "PIN", "480915")], goal="Copy the text")
    ln.observe()
    for line in ('type 0 "••••"', 'search 0 "••••"'):
        res = L.Result()
        ln.run_line(line, res, "")
        assert not any(c[0] == "type" for c in ln.b.calls) and "hidden" in res.log[-1], (ln.b.calls, res.log)


@case("log and far-down list: a button or link that carries the code is written without it")
def _():
    rows = [row("TextField", "PIN", "480915"), row("Button", "Use 480915")]
    ln = lane(rows)
    ln.observe()
    res = L.Result()
    ln.run_line("click 1", res, "")
    assert "480915" not in res.log[-1] and "click 1" in res.log[-1], res.log
    ln = lane(rows[:1] + [row("StaticText", f"t{i}") for i in range(150)] + [row("Link", "Resend 480915 now")])
    ln.elements = {}
    ln.observe()
    ln.elements = {i: e for i, e in ln.elements.items() if i < 120}
    out = ln._outline()
    assert "Resend" in out and "480915" not in out, out
    ok, lab = ln.open_link("Resend")
    assert ok and "480915" not in lab, lab


@case("result: steps, answer and final view leave without the code")
def _():
    ln = lane([row("TextField", "PIN", "480915")])
    ln.observe()
    r = ln.hide_result(L.Result(status="done", answer="PIN is 480915", log=['type 0 "480915"  -> ok'], final_view="x 480 915"))
    assert "480915" not in json.dumps([r.answer, r.log, r.final_view]) and "480 915" not in r.final_view, r
    assert r.status == "done"


@case("a code in an ordinary message stays readable, so it can be carried to the page that asks for it")
def _():
    v = lane([row("StaticText", "Your code is 771203"), row("Button", "Back")]).observe()
    assert "771203" in v, v


@case("a full run: what is sent to the planner never holds the PIN")
def _():
    ln = lane([row("TextField", "PIN", "480915"), row("StaticText", "480915", "480915"), row("Button", "Go")])
    seen = []

    def fake(msgs, on_text=None, **kw):
        seen.append(json.dumps(msgs, ensure_ascii=False))
        t = ['find "PIN"\n', "click 2\n", 'done "clicked"\n'][min(len(seen) - 1, 2)]
        on_text(t)
        return {"text": t, "ttft": 0.0, "total": 0.0, "usage": {}}
    old, L.stream_chat = L.stream_chat, fake
    try:
        r = ln.run("Press Go")
    finally:
        L.stream_chat = old
    assert len(seen) >= 3 and r.status == "done", (len(seen), r.status, r.log)
    assert not any("480915" in s for s in seen) and "480915" not in json.dumps(r.as_dict(), ensure_ascii=False, default=str), seen[-1][-600:]


passed = sum(1 for _, ok, _ in results if ok)
for name, ok, err in results:
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {err}"))
print(f"{passed}/{len(results)} passed")
sys.exit(0 if results and passed == len(results) else 1)
