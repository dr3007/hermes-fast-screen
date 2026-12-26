"""fast-screen: hand one on-screen goal to a fast lane instead of driving computer_use click by click.

Registers one tool, ``screen_task``, in its own toolset so it is off until enabled. The lane plans with gpt-6-luna on
the ChatGPT subscription (openai-codex provider), acts through Hermes's own computer_use backend, and holds every
delete / pay / buy / send / password step behind Hermes's human approval gate.
"""
from __future__ import annotations

import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

SCHEMA = {
    "name": "screen_task",
    "description": (
        "Do one task in one app window on the Mac, fast: give the goal in plain words and the window's app or title. "
        "A small planner reads the window and acts on its own (about 2-4 s per step) and returns the result. Prefer this "
        "over many computer_use calls. Deleting, paying, buying, sending messages and passwords are held: the tool "
        "itself shows the user a Hermes approval prompt with the exact action and only does it if he approves there, so "
        "don't ask them separately. If the user presses Take Over on Bot Screen the task pauses without touching the "
        "screen and continues from the current screen after Hand Back."),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "What to do, in plain words, including exact values to enter. "
                     "Make a delete a task of its own with the exact name in quotes: Delete the card \"Old notes\"."},
            "app": {"type": "string", "description": "App name or window title to work in, e.g. 'Safari' or 'Iris Test Browser'."},
            "max_seconds": {"type": "integer", "description": "Time budget, default 150."},
        },
        "required": ["goal", "app"],
    },
}


def _find_window(backend, app: str):
    want = app.strip().lower()
    apps = backend.list_apps()
    wins = backend.list_windows()
    pids = {a.get("pid") for a in apps if want in str(a.get("name", "")).lower() or want == str(a.get("bundle_id", "")).lower()}
    cand = [w for w in wins if w.get("pid") in pids] or [w for w in wins if want in str(w.get("title", "")).lower()]
    if not cand:
        return None, None
    return cand[0].get("pid"), cand[0].get("window_id")


def _ask_human(action: str, app: str, goal: str) -> tuple[bool, str]:
    """Hermes's own human approval gate (the one dangerous shell commands use): CLI prompt or chat approval buttons,
    fails closed when nobody can answer. The calling model has no way to approve on the user's behalf. The rule key is
    unique per request so an 'always' or 'session' answer can never become a standing pass for later deletes."""
    import uuid
    from approval.gate import request_tool_approval
    r = request_tool_approval(
        "screen_task", f"on screen in {app}: {action}  (task: {goal[:160]})",
        rule_key=f"fast_screen:once:{uuid.uuid4().hex}")
    return bool(r.get("approved")), str(r.get("message") or "")


def _open_window(b, app: str):
    pid = wid = None
    t0 = time.monotonic()
    while time.monotonic() - t0 < 6.0:   # wait for the window and for its content to reach the accessibility tree
        pid, wid = _find_window(b, app)
        if pid:
            try:
                if sum(1 for e in b.capture(mode="som", pid=pid, window_id=wid).elements
                       if e.role not in ("AXWindow", "AXMenuBar", "AXMenuBarItem")) >= 3:
                    break
            except Exception:
                pass
        time.sleep(0.2)
    return pid, wid


def _handle(args, **kw):
    # Same admission path as Hermes's computer_use: device check, Bot Screen lease, screen bring-up, and the
    # session's backend call lock held for the whole run so a parallel computer_use call can't interleave.
    from bots.desktop import lease as _bd_lease
    from bots.desktop.runtime import ensure_started_for_tool
    from tools.computer_use.tool import _backend_for_call
    from tools.user_device.binding import device_task_for
    from fastlane.lane import Lane
    goal, app = (args.get("goal") or "").strip(), (args.get("app") or "").strip()
    if not goal or not app:
        return json.dumps({"status": "error", "error": "goal and app are required"})
    if device_task_for(kw.get("task_id")):
        return json.dumps({"status": "error", "error": "screen_task only drives this Mac; use computer_use for the user's device"})
    if _bd_lease.get().holder != "agent":
        # the user has control right now: don't block the chat turn for minutes, tell Iris to wait for Hand Back
        return json.dumps({"status": "human_has_control", "error": "the user holds control on Bot Screen; try again after Hand Back"})
    ensure_started_for_tool()
    sid, budget = str(kw.get("session_id") or ""), float(args.get("max_seconds") or 150)

    def run_once(confirmed: str):
        with _backend_for_call(sid) as b:   # released while waiting for the user's answer
            pid, wid = _open_window(b, app)
            if not pid:
                return None
            # run_steps: multi-step goals are split into one-screen steps; a single-step goal runs as before
            lane = Lane(b, pid=pid, window_id=wid, budget_s=budget)
            return lane.hide_result(lane.run_steps(goal, confirmed=confirmed))   # no PIN or code leaves in the result

    t0 = time.monotonic()
    res = run_once("")
    if res is None:
        return json.dumps({"status": "error", "error": f"no open window for {app!r}; open it first (e.g. computer_use focus_app)"})
    approval = None
    if res.status == "needs_confirmation":
        held = res.confirm_action
        ok, msg = _ask_human(held, app, goal)
        approval = {"action": held, "approved": ok}
        if ok:
            res2 = run_once(held)
            res = res2 if res2 is not None else res
            if res2 is None:
                res.status, res.answer = "error", "window closed while waiting for approval"
        else:
            res.status = "declined"
            res.answer = f"Not done: the user did not approve '{held}'. {msg}"[:400]
    out = {"status": res.status, "answer": res.answer, "seconds": round(time.monotonic() - t0, 2), "turns": res.turns,
           "actions": res.actions, "paused_s": res.paused_s, "approval": approval, "steps": res.log[-20:],
           "final_view": res.final_view[:1500],
           "note": "final_view is a fresh read of the window after the last step; use it as the evidence"}
    if res.status == "declined":
        out["next"] = "Tell the user it was not done. Don't retry it another way."
    if res.status == "needs_confirmation" and approval and approval["approved"]:
        out["next"] = (f"Stopped before '{' '.join(res.confirm_action.split())[:90]}': his OK covers one press, and this needs a new one (often a second item of the "
                       "same name). Look at final_view, tell the user what is done and what is left (a question may still be open), and ask him before you go on.")
    return json.dumps(out, ensure_ascii=False)


def _check():
    try:
        from tools.computer_use.tool import _get_backend  # noqa: F401
        return True
    except Exception:
        return False


def register(ctx):
    ctx.register_tool(name="screen_task", toolset="fast_screen", schema=SCHEMA, handler=_handle, check_fn=_check, emoji="⚡")
