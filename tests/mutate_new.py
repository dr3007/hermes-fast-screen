"""Mutation check for the Astra-round safety code: each mutant disables one guard; the offline suite must FAIL.
Exits 1 if any mutant survives or a mutation did not apply (vacuous)."""
import os, shutil, subprocess, sys
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = os.path.join(root, "fastlane", "lane.py")
MUTANTS = {
    "goal authorization always true": ("def _authorizes(goal: str, words) -> bool:\n",
                                       "def _authorizes(goal: str, words) -> bool:\n    return True\n"),
    "ensure ignores current state": ("        if cur == on:\n", "        if False:\n"),
    "cmd+w never gated": ('KEY_CLOSE = {"cmd+w"}', "KEY_CLOSE = set()"),
    "app allowlist off": ("if len(want) < 3 or want not in (self._goal or \"\").lower():", "if not want:"),
    "raw click on toggle allowed": ('and _public_words(self.elements[int(args[0])].label):', 'and False:'),
    "open allows toggles": ('if RISKY.search(lab) or PUBLIC.search(lab) or best.get("role") == "AXCheckBox":',
                            'if RISKY.search(lab):'),
    "named-toggle negation ignored": ("if m.group(2).lower() in lw and not NEG.search((goal or \"\")[:m.start()]):",
                                      "if m.group(2).lower() in lw:"),
    "done-check veto ignored": ("if pr is not None and pr < _verify.VETO_BELOW:", "if False:"),
    "done-check approves": ("            if pr is not None and pr < _verify.VETO_BELOW:", "            if pr is None or pr < 2:"),
    "unverified reported as done": ('res.status, res.answer = "partial", (f"NOT VERIFIED', 'res.status, res.answer = "done", (f"NOT VERIFIED'),
    "error re-press blocked": ("and lab0 in self._submitted and not page_err", "and lab0 in self._submitted"),
    "repeat-failure breaker off": ("            if fc[(line, err)] >= 3:", "            if False:"),
    "rank half-loaded page": ("                if cur is not None and cur == prev:", "                if cur is not None:"),
    "duplicate submit allowed": ("and lab0 in self._submitted", "and False"),
    "most-viewed ranking ignored": ("            if top is None or (top[0] != int(args[0])", "            if False and (top[0] != int(args[0])"),
    "derived steps authorize": ("auth_goal=goal, keep_closes=True)\n            finally:\n                self._before = []\n                self.budget_s, self.max_turns, self.effort",
                                "auth_goal=sub, keep_closes=True)\n            finally:\n                self._before = []\n                self.budget_s, self.max_turns, self.effort"),
    # fixes from the real sign-up run
    "one OK unlocks every close": ("if _covers(confirmed, k) and not self._close_confirm_used:", "if _covers(confirmed, k):"),
    "close keeps pressing after nothing closed": ("                if self._close_dead:\n", "                if False:\n"),
    "cmd+w without front check": ("        if not self._front():\n            self._close_dead = True", "        if False:\n            self._close_dead = True"),
    "cmd+w effect not checked": ('        if closed(after):\n            return True, "tab closed (verified)"',
                                 '        if True:\n            return True, "tab closed (verified)"'),
    "done despite a mismatched field": ('        if cmd == "done" and self._bad_fields:', '        if False:'),
    "typed text not read back": ("        if _same_text(got, text):\n            return True", "        if True:\n            return True"),
    "old text not cleared first": ("        if before:                                   # existing text", "        if False:                                   # existing text"),
    "select trusts the menu": ("        if got is not None and _norm(got) != _norm(target):\n            return False", "        if False:\n            return False"),
    "password fill ungated": ('        if cmd == "password" and not (', '        if False and not ('),
    # ("password fill not verified" is covered by the two "password 'filled' without a count change" mutants)
    "lossy split accepted": ("            if _split_loses(goal, steps):", "            if False:"),
    # (no mutant for "not ro" in _require_click: every click word is in ACT_VERBS and both strip negations the same
    #  way, so it never changes the result. Reporting steps are covered by the _done_rechecked case instead.)
    "reporting step re-checked as if idle": ("                and not (self._step and _reads_only(self._step))):     # a look-and-report",
                                             "                and True):     # a look-and-report"),
    "noted value dropped on fail": ("            if todo:\n                self._note_pushes", "            if False:\n                self._note_pushes"),
    "made-up values allowed": ("        if not missing:\n            return \"\"\n        return (f\"{value!r} is not in the task",
                               "        if True:\n            return \"\"\n        return (f\"{value!r} is not in the task"),
    "password despite 'do not'": ('        elif cmd == "password" and (NO_PASSWORD.search(_NOT_STOPPING.sub(" ", self._goal or "")) or _stops_at_password(self._goal)):',
                                  '        elif cmd == "password" and False:'),
    "go accepts any text": ("        if not WEB_ADDR.match(u):", "        if False:"),
    "menu value found on an open menu": ("        if not is_menu:\n            # A text value shown", "        if True:\n            # A text value shown"),
    "current screen's hint counts as found": ("for h, v in (getattr(self, \"_seen_views\", None) or []) if h != self.view_hash)",
                                              "for h, v in (getattr(self, \"_seen_views\", None) or []))"),
    "password field only by role": ("(e.role in SECRET_ROLES and bool(SECRET_LABEL.search(e.label or \"\")))", "False"),
    "password text shown to the model": ("            elif self._is_private(e.index):   # never show", "            elif False:   # never show"),
    "placeholder read as typed text": ('                r["value"] = ""', "                pass"),
    "password 'filled' without a count change (keys)": ("            if after is not None and after > 0 and after != before:\n                return True, (f\"filled with the browser's strong password ({after} characters, via",
                                                        "            if True:\n                return True, (f\"filled with the browser's strong password ({after} characters, via"),
    "password 'filled' without a count change (menu)": ("                    if after is not None and after > 0 and after != before:\n                        return True",
                                                        "                    if True:\n                        return True"),
    "password field found by old number only": ("            i = min(hits, key=lambda k: abs(k - el))", "            i = el"),
    "saved login picked blind": ('                if pick == "saved-only":', '                if False:'),
    "prompt window counted as a closed tab": ("        closed = lambda a: (not a[1]) or a[2] != before[2] or (",
                                              "        closed = lambda a: a != before or (not a[1]) or a[2] != before[2] or ("),
    "untitled pop-up ignored by the front check": ("            if top.get(\"window_id\") == self.wid:\n                return True",
                                                   "            if max(mine, key=lambda w: w.get(\"z_index\", -1)).get(\"window_id\") == self.wid:\n                return True"),
    "unentered values dropped between steps": ("            carry = [p for p in pending if _still_to_enter(p, total.log)]",
                                               "            carry = []"),
}
orig = open(src).read()
bad = 0
base = subprocess.run([os.path.join(root, "hrun"), "tests/test_lane_offline.py"], cwd=root, capture_output=True, text=True)
if base.returncode != 0:         # a suite that cannot run would count every mutant as killed
    sys.exit("the offline suite does not pass unchanged, so nothing can be checked:\n" + (base.stdout + base.stderr)[-600:])
try:
    only = [x.strip() for x in os.environ.get("ONLY", "").split(",") if x.strip()]   # ONLY="name,name" reruns a few
    for name, (a, b) in MUTANTS.items():
        if only and name not in only:
            continue
        if orig.count(a) != 1:
            print(f"VACUOUS {name}: pattern found {orig.count(a)}x"); bad += 1; continue
        open(src, "w").write(orig.replace(a, b))
        r = subprocess.run([os.path.join(root, "hrun"), "tests/test_lane_offline.py"], cwd=root,
                           capture_output=True, text=True)
        tail = (r.stdout.strip().splitlines() or ["?"])[-1]
        killed = r.returncode != 0
        print(f"{'KILLED ' if killed else 'SURVIVED'} {name}: {tail}")
        bad += 0 if killed else 1
finally:
    open(src, "w").write(orig)
print("mutants:", len(MUTANTS), "problems:", bad)
sys.exit(1 if bad else 0)
