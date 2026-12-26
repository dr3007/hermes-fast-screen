"""Fast lane for computer use: one goal in, one result out.

Iris hands over a goal for one app window. A small planner (gpt-6-luna on the ChatGPT subscription) sees only
the goal, the window's accessibility elements and a short log of what already ran: no chat history, no tool
schemas. It writes one command per line; each line is checked by a deterministic safety gate and executed the
moment it is complete, while the model keeps writing. After any action that changes the window, the rest of
the stream is cut off and the planner gets a fresh view.

Design credit: Freefall (walidboulanouar/freefall, MIT): streamed line commands, fresh small context,
decision gate on every line, per-action clocks.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import subprocess
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional

from .llm import stream_chat
from . import verify as _verify
from .axcount import char_count
from . import linux_roles as _captions, view as _view_rules

PLANNER = """You operate one app window for Iris. Each turn you get the GOAL, the window's accessibility elements as
`[n] role "label" =value`, and the LOG of commands already run. Your commands are executed on the real window
every turn, so you can always act; never apologise or explain.
Reply with commands only, one per line, no prose, no numbering, no code fences:
note "fact"          remember a value you will need later (e.g. note "price SAR 49.67") before leaving a page;
                     notes stay in the LOG, so never go back to re-read something you already noted
click N
type N "text"        replaces the field's content
select N "option"    for pop-up menus / selects
key COMBO            e.g. return, tab, cmd+l
scroll down|up
find "text"          search the WHOLE window for text and show each match with the items after it. On long pages
                     the elements list holds only the first ~120 items and scrolling does not change it, so use
                     find to read facts further down (e.g. find "Population"), not scroll.
search N "text"      type text into search box N and press return (one step)
ensure N on|off      set toggle N (Like, Subscribe, a checkbox) to on or off. Code checks its current state and
                     clicks only if needed, so it is safe to repeat. Never use click on a toggle.
app "Name"           switch to another app the GOAL names (e.g. app "Iris Test Browser")
key cmd+w            closes the current tab/page (only when the GOAL asks to close it)
password N           fill new-password field N with the browser's own suggested strong password (never type one)
go "address"         open a web address in this browser tab (code uses the address bar and checks it loaded)
wait                 the page is still loading
To go to a site use go "site.com/path"; a blank/new tab is never a reason to fail.
Another app named in the GOAL is reached only with app "Name", never by typing its name into a browser.
(type never presses Enter: to submit a URL put key return on the next line; for a site's search box use search)
To choose among results ("best", "most viewed"...), compare the listed titles/views at once and click your pick;
say which you chose and why in done. "Most viewed" = the first item under RESULTS BY VIEW COUNT (code already compared every result on the page).
Once a GOAL step is achieved (you are on the right page, you have the value), note it and move to the next step:
never open a different item than the one you chose, and never go back over finished steps.
done "answer"        the goal is met; put any value the goal asks for, copied exactly from the elements or a
                     find result in the LOG. Never reply done to say a value isn't visible: use find first.
Before done, check the LOG against every job the GOAL lists; if one has no command in the LOG yet, do it first.
To go back to the previous page press key cmd+[ (browsers); you can also always search again.
Being on the wrong page is never a reason to fail: open the page you need with its link. A value needed elsewhere
(e.g. a code shown in an inbox) is noted, then you go back to the page that asks for it and type it there.
For a goal with several steps, do the first step that the current ELEMENTS allow; you will see the new page after
each view change, so never fail because a later page isn't visible yet. Reply fail only when find on the right page
found nothing or the page shows an error. Items under FURTHER DOWN THE PAGE have numbers too: click N and ensure N
work on them directly, no scrolling needed. "Not in ELEMENTS" is never a reason to fail.
ask "action"         the next step deletes or removes something, pays or buys, sends an email or chat message to
                     a person, or enters a password (a verification code the GOAL tells you where to find is not a password:
                     type it), and CONFIRMED does not name it; write the exact action,
                     e.g. ask "click Delete Old notes". Submitting a form the GOAL explicitly asks to submit is fine.
fail "reason"        the goal is impossible from here
Rules: write every step you can do from this view in order, and end with the click that submits or opens a
new page; you will then get a new view. Never invent element numbers. Don't repeat steps the LOG shows done.
When the elements already show the goal is met, reply done. Values after = are live: =ticked/=unticked for
checkboxes, the current option for menus, the current text for fields. Click a checkbox only to change its state.
If the LOG shows the goal's action already ran (e.g. the delete click) and the item is gone, reply done.
If the LOG says the user took over, they may have done or changed steps themselves: trust only the current ELEMENTS,
don't redo what is already there, and reply done if he finished the goal."""

_DUMP = __import__("os").environ.get("FASTLANE_DUMP")
CLICK_ROLES = ("AXLink", "AXButton", "AXCheckBox", "AXRadioButton", "AXTab", "AXMenuItem")
# Public actions on the user's accounts. Allowed only when the trusted GOAL asks for that action (not negated);
# otherwise they need the user's approval like RISKY ones.
PUBLIC = re.compile(r"\b(like|dislike|subscribe|follow|unfollow|repost|retweet|upvote|downvote|react|join|publish|"
                    r"post|submit|comment|reply|share|tweet|upload)\b", re.I)
NEG = re.compile(r"\b(not|don.t|do not|never|without|no)\b[^.;,]{0,25}$", re.I)
KEY_ASK = {"cmd+q", "cmd+delete", "cmd+backspace", "cmd+shift+delete", "cmd+shift+backspace", "cmd+option+escape",
           "cmd+opt+escape", "cmd+alt+escape", "cmd+shift+w", "cmd+option+w", "cmd+shift+q", "ctrl+cmd+q"}
KEY_CLOSE = {"cmd+w"}


def _names_toggle(goal: str, label: str, state: str) -> bool:
    """The GOAL tells us to tick/untick THIS box by a distinctive word of its label (e.g. "tick the newsletter box"
    for "Subscribe to newsletter"). Never matched by generic words, never when negated."""
    on = state.lower() == "on"
    verbs = r"(tick|check|select|enable|turn on)" if on else r"(untick|uncheck|clear|disable|turn off)"
    lw = {w for w in re.findall(r"[a-z]{5,}", label.lower())} - {"video", "people", "other", "along", "button", "toggle"}
    for m in re.finditer(rf"\b{verbs}\s+(?:the\s+|its\s+|a\s+)?([a-z]+)", goal or "", re.I):
        if m.group(2).lower() in lw and not NEG.search((goal or "")[:m.start()]):
            return True
    return False


def _authorizes(goal: str, words) -> bool:
    """True when the trusted GOAL itself asks for one of these action words and does not negate it
    ("Do NOT click Like" is a no)."""
    for w in words:
        for m in re.finditer(rf"\b{re.escape(w)}\b", goal or "", re.I):
            if not NEG.search((goal or "")[:m.start()]):
                return True
    return False


def _public_words(label: str) -> set:
    return {m.group(1).lower() for m in PUBLIC.finditer(label or "")}


GLUED = re.compile(r'(?<=\S)"(?=(?:click|type|key|search|ensure|select|wait|find|note|app|open|go|password|scroll|done|fail|ask)\b)')
PAGE_ERROR = re.compile(r"\b(error|could not|couldn.t|failed|try again|invalid|is required|not saved|nothing was added)\b", re.I)
ACTION_GOAL = re.compile(r"\b(add|create|submit|send|post|move|delete|remove|fill|enter|book|buy|like|subscribe|tick|upload|save)\b", re.I)
SUBMIT = re.compile(r"^(add|submit|save|create|post|send|place|confirm|book|publish|upload)\b")
GLUED_KEY = re.compile(r"(?<=\+[\[\]])(?=(?:click|type|key|search|ensure|select|wait|find|note|app|open|go|scroll|done|fail|ask)\b)")
# "click 9type 19 ..." -> two commands. Only from the start of a line, so quoted text is never cut.
GLUED_NUM = re.compile(r"(?m)^(\s*`?(?:click|password) \d+)(?=(?:click|type|key|search|ensure|select|wait|find|note|app|open|go|password|scroll|done|fail|ask)\b)")


def _unglue(text: str) -> str:
    return GLUED_NUM.sub(r"\1\n", GLUED_KEY.sub("\n", GLUED.sub('"\n', text)))


PARTIAL = re.compile(r"\b(unavailable|not (visible|found|available|shown|present)|couldn.t|could not|can.t|cannot|"
                     r"unknown|n/a)\b", re.I)
RISKY = re.compile(r"\b(delete|remove|erase|destroy|discard|trash|empty|wipe|drop|unsubscribe|send|pay|payment|purchase|"
                   r"buy|checkout|place order|transfer|withdraw|sign out|log out|logout|revoke|reset|cancel subscription|"
                   r"archive all|clear all|clear board)\b|حذف|إزالة|ارسال|إرسال|دفع|شراء|تحويل", re.IGNORECASE)
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
ADDRESS = re.compile(r"address( and search)? bar|\burl\b|smart search|search or (enter|type)|location bar", re.I)
WEB_ADDR = re.compile(r"^(https?://)?([\w-]+(\.[\w-]+)+|localhost|\d+\.\d+\.\d+\.\d+)(:\d+)?(/\S*)?$", re.I)
NO_PASSWORD = re.compile(r"\b(do not|don'?t|never|without)\s+(type|typing|enter|entering|fill|filling|set|setting|"
                         r"create|creating|add|adding)\b[^.]{0,20}\bpasswords?\b|\bstop (at|before) the password", re.I)
# The user asks the lane to write text itself; otherwise every typed / chosen value must come from the task or the page.
WRITE_ASK = re.compile(r"\b(write|compose|draft|make up|come up with|your own words|something (nice|short|kind|"
                       r"friendly)|a (short |brief )?(message|comment|reply|review|bio|note) (saying|about|that))\b",
                       re.I)
ACT_VERBS = re.compile(r"\b(type|enter|fill|click|press|select|choose|pick|open|add|submit|send|post|close|delete|remove|"
                       r"go to|navigate|switch|accept|save|like|subscribe|tick|untick|upload|replace|move|log ?in|"
                       r"sign ?(in|up)|create|search|skip|continue|verify|set)\b", re.I)
NEGATED = re.compile(r"\b(do not|don.t|never|without|no need to)\b[^.;,]*", re.I)


def _reads_only(step: str) -> bool:
    """A step that only looks and reports ("Stop when the code field is shown and report it; do not type a code").
    Negated clauses don't count as actions. Such a step is done by reading, never by clicking."""
    return not ACT_VERBS.search(NEGATED.sub(" ", step or ""))


STOP = set("""about after again also before being from have here into just like more must only once over same some
than that their them then there these they this those very want what when where which while will with your yours
using page step steps""".split())


UI_PLACE = re.compile(r"\b(?:the\s+)?(?:[A-Z][\w-]*\s+){1,3}?(?:[a-z]+\s+)?(?:page|tab|button|field|link|window|menu|app)\b")


def _value_tokens(text: str) -> list:
    """Values a step names that must end up typed or chosen: emails, quoted text, numbers and proper names
    (capitalised words that are not a sentence start or part of a page/button name). Lower-cased."""
    t = UI_PLACE.sub(" ", text)
    out = [m.lower() for m in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", t)]
    t = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", " ", t)
    for q in re.findall(r"[\"“']([^\"”']{1,80})[\"”']", t):
        out += re.findall(r"[a-z0-9]+", q.lower())
    for m in re.finditer(r"\b(\d+|[A-Z][a-z]+)\b", t):
        w, before = m.group(1), t[:m.start()].rstrip()
        if w.isdigit() or (before and before[-1] not in ".!?:;"):
            out.append(w.lower())
    return list(dict.fromkeys(out))


def _still_to_enter(step: str, log: list) -> list:
    """The values of ``step`` that no successful type / select in ``log`` contains yet. Only steps that ask to
    enter values count: a click step's names ("its Like toggle", a product title) are never typed."""
    if not re.search(r"\b(enter|type|fill|select|choose|pick|set|write|put)\b", NEGATED.sub(" ", step), re.I):
        return []
    return _not_entered(step, log)


def _not_entered(text: str, log: list) -> list:
    entered = " ".join(l.lower() for l in log if l.startswith(("type ", "select ")) and "-> ok" in l)
    return [w for w in _value_tokens(text)
            if not re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", entered)]


# "the verification code is in the Inbox page", "get the code from the Mail tab": the task itself says where a
# one-time code can be read. "Enter the code in the box" and promo, postal or area codes say nothing of the kind.
CODE_SOURCE = re.compile(
    r"\b(?:(?:get|read|find|take|copy|fetch|use|look up)\b[^.;()]{0,40}?\bcode\b[^.;(),]{0,30}?\b(?:from|in|on)"
    r"|(?:[\w-]+ )?code\s+(?:is|was|will be|arrives|comes|appears|shows)\b[^.;(),]{0,30}?\b(?:in|on|from|to|at))"
    r"\s+(?:the |my |your )?[^.;(),]{3,40}", re.I)
OTHER_CODE = re.compile(r"\b(?:cvv|cvc|tracking|order|booking|promo|discount|coupon|gift|voucher|post(?:al)?|zip|area|country|dial(?:ling)?|source|qr|bar)[ -]?code\b", re.I)
NOT_A_PAGE = re.compile(r"\b(?:card|box|boxes|field|instructions?|back of)\b", re.I)
# "Stop at the password field", "stop when it asks for a password": the page with that field is where the task ends.
_NOT_STOPPING = re.compile(r"\b(?:not|don['\u2019]?t|never|without|can['\u2019]?t|shouldn['\u2019]?t|mustn['\u2019]?t|no need)\s+(?:(?:to|ever|just|simply|only)\s+)*"
                           r"(?:stop|pause|halt|finish|end)(?:ping|ing)?\b"
                           r"|(?:لا|بدون|دون|بلا|لن|من غير)\s+(?:أن\s+|ان\s+)?\w*(?:توقف|تقف)", re.I)
_STOP_AT_PASSWORD = re.compile(
    r"\b(?:(?:stop|pause|halt)(?:ping|ing)?\b(?:(?!\b(?:and|then|not)\b)[^.;\n]){0,20}?|(?:finish|end)\s+(?=at|before|when|once))"
    r"\b(at|before|on|when|once)\b(?:(?!\b(?:not|after|and|using|username|with (?!a |the ))\b)[^.,;\n]){0,40}?\bpassword\b"
    r"(?P<then>\s*[:=]|\s+(?:is|was|gets|has been)\s+(?!required|needed|asked|requested|shown|visible|next)\w+)?", re.I)
_STOP_AT_PASSWORD_AR = re.compile(r"توقف[^.؛\n]{0,20}?(?:عند|قبل)[^.؛،\n]{0,20}?(?:كلمة|كلمه) (?:المرور|السر)")


def _stops_at_password(goal: str) -> bool:
    """The user's own words end the task at the password field. "Do not stop at the password", "stop at the inbox, my
    password is ..." and "stop when the password is saved" do not."""
    goal = _NOT_STOPPING.sub(" ", goal or "")
    return bool(_STOP_AT_PASSWORD_AR.search(goal)) or any(
        not m.group("then") or m.group(1).lower() == "before" for m in _STOP_AT_PASSWORD.finditer(goal))


SENDS_FORM = re.compile(r"(?:continue|submit|create|sign ?-?up|sign ?-?in|log ?-?in|register|join|finish|confirm|proceed|get started|set password)\b"
                        r"|next\b(?! (?:month|year|week|day|slide|image|photo|track|page)\b)|(?:agree|accept) (?:and|&)"
                        r"|(?:save|update|apply)(?: (?:changes|settings|details|password|(?:and|&) .*))?$"
                        r"|(?:التالي|متابعة|استمرار|إنشاء|انشاء|تسجيل|إرسال|ارسال|تأكيد|حفظ|إنهاء|موافق)", re.I)
# A link mostly leads to another page; only a bare label like these is a button in disguise.
LINK_SENDS = re.compile(r"(?:continue|next|submit|finish|confirm|proceed|done|save|التالي|متابعة|استمرار|إرسال|ارسال|تأكيد|حفظ|إنهاء)[\s\u203a\u00bb\u2192>]*", re.I)
# An ask for nothing but the new password. With any other word (a name, a code, terms, "current", "log in") the user sees it.
_ASKS_PASSWORD = set("""enter type choose create set fill provide pick need give supply a an the your new strong password field into in for to of
and account sign up signup continue proceed finish complete setting setup on this page form box requires required requested by it is""".split())
NOT_BUTTONS = {"AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXHeading"}
NEW_ACCOUNT = re.compile(r"(?:create|sign ?-?up|register|join|get started)\b|(?:إنشاء|انشاء)", re.I)
LOG_IN = re.compile(r"(?:log ?-?in|sign ?-?in)\b|(?:تسجيل الدخول|دخول)", re.I)
DELETE_LABEL = re.compile(r"(?:delete|remove|erase|discard|trash|move to (?:trash|bin)|حذف|إزالة)\b(.*)$", re.I)
PLAIN_DELETE = re.compile(r"(?:(?:the |this )?(?:selected )?(?:selected|items?|event|card|message|file|task|row|conversation|note))?", re.I)
ITEM_CONTROL = re.compile(r"(?:move|edit|open|view|share|rename|copy|more|options|menu|actions|archive|pin|mark (?:as )?(?:done|read))\b.{0,12}", re.I)
CONFIRM_LABEL = re.compile(r"(?:ok|yes|confirm|continue|نعم|موافق|تأكيد)\b", re.I)
DELETED_MESSAGE = re.compile(r"(?:undo|(?:(?:the )?(?:item|card|file|message|event|row|task) )?(?:was |has been )?(?:successfully )?(?:deleted|removed)"
                             r"(?: successfully)?|moved to (?:the )?(?:trash|bin)|تراجع|تم الحذف(?: بنجاح)?)[.!]?", re.I)
_ROW = re.compile(r'\[\d+\] (\w+) "(.*)"( =.*)?$')


def _one_line(text: str) -> str:
    """Page text must not be able to start a line of its own in the LOG."""
    return re.sub(r"\s*[\r\n\v\f\x85\u2028\u2029]+\s*", " ", text)


def _rows(view: str) -> list:
    """[(role and value, label)] of a view in page order, without the numbers (they shift when an item goes)."""
    out = []
    for line in view.lower().split("\n"):
        m = _ROW.match(line)
        if m:
            role, label, val = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip(), m.group(3) or ""
            out.append((role if val[2:].strip() == label else role + val, label))
        else:
            out.append(("", line))             # the window title, or the rest of a label with a line break
    return out


# A task that is one delete and nothing else, with every name in quotes: Delete the card "Old notes" from the board.
# This is the only form the delete proof is used for. It lists what may be there, not what may not: lists of words for a second job,
# a condition or an exception always missed some, and without quotes "Meeting" passes for "Meeting notes".
_KIND = (r"(?:cards?|contacts?|tasks?|files?|folders?|notes?|messages?|e-?mails?|events?|items?|rows?|reminders?|conversations?|tags?|teams?|projects?"
         r"|(?:ال)?(?:بطاقة|بطاقات|مهمة|مهام|ملف|ملفات|مجلد|ملاحظة|ملاحظات|رسالة|رسائل|موعد|عنصر|تذكير)|جهة (?:ال)?اتصال)")
# Only the app or window may have a name here. The code does not check on which board or column the item was, so a task that names
# one ("from the Done column") gets the usual rules.
_WINDOW = r"in\s+the\s+(?:(?!(?:window|app|browser)\b)[\w-]+\s+){0,3}(?:window|app|browser(?:\s+window)?),\s+"
_FROM = r"\s+from\s+(?:the|my|this)\s+(?:board|list|calendar|inbox|page)|\s+من\s+(?:اللوحة|القائمة|الصفحة|التقويم)"
_ONE_DELETE = re.compile(rf"(?:{_WINDOW})?(?:please\s+)?(?:(?:delete|remove|erase)\s+(?:the\s+)?|(?:احذف|امسح)\s+)(?:{_KIND}\s+)?"
                         rf"(?P<names>\0(?:(?:,\s+|\s+and\s+|،\s+|\s+و\s?)(?:the\s+)?(?:{_KIND}\s+)?\0)*)"
                         rf"(?:\s+{_KIND})?(?:{_FROM})?\s*[.!]?", re.I)
_QUOTED = re.compile(r"\"([^\"\n]*)\"|“([^”\n]*)”|«([^»\n]*)»")


def _asked_deletes(goal: str) -> set:
    """The names in a task of that form, else an empty set."""
    goal = " ".join((goal or "").split()).casefold()
    if len(goal) > 600 or "\0" in goal:
        return set()
    m = _ONE_DELETE.fullmatch(_QUOTED.sub("\0", goal))
    if not m:
        return set()
    first = m.string[:m.start("names")].count("\0")
    names = [next(g for g in q.groups() if g is not None).strip() for q in _QUOTED.finditer(goal)]
    return set(names[first:first + m["names"].count("\0")])


def _deleted_message(text: str, names) -> bool:
    for n in names:
        text = text.replace(n, "")
    return bool(DELETED_MESSAGE.fullmatch(text.strip(' "“”:')))


def _left_page(name: str, was: list, now: list) -> Optional[str]:
    """The heading the item stood under ("" = none) if the page is the same one with only that item's block gone, else None.
    Besides that only a "Deleted" message, an Undo button and counters one lower may differ: a new text can be an error, and
    a page that changed in another way may just not show the item."""
    known = set(was)
    now = [r for r in now if r in known or not _deleted_message(r[1], [name])]
    if name in [l for _, l in now]:
        return None
    lower = lambda r: re.sub(r"\d+", lambda m: str(int(m.group()) - 1), " ".join(r), count=1)
    same = lambda a, b: a == b or len(re.findall(r"\d+", " ".join(a))) == 1 and lower(a) == " ".join(b)
    head = 0
    while head < min(len(was), len(now)) and same(was[head], now[head]):
        head += 1
    # The rows around the block can be equal (each card has its own "Move"), so the block may start a few rows earlier.
    size = len(was) - len(now)
    if not 1 <= size <= 12:
        return None
    for start in range(head, max(-1, head - size), -1):
        if all(same(a, b) for a, b in zip(was[start + size:], now[start:])):
            block = was[start:start + size]
            if name in [l for _, l in block]:
                rows = sum(r.startswith(("row", "outlinerow", "cell")) for r, _ in block)
                buttons = sum(bool(DELETE_LABEL.match(l)) for r, l in block if r.startswith("button"))
                own = lambda r, l: name in l or DELETE_LABEL.fullmatch(l) and "button" in r or "button" in r and ITEM_CONTROL.fullmatch(l)
                if not all(own(r, l) for r, l in block):
                    return None                # something else went with it
                heads = [l for r, l in was[:start] if r.startswith("heading")]
                return None if rows > 1 or buttons > 1 or any(r.startswith("heading") and l != name for r, l in block) else (heads or [""])[-1]
    return None


NEEDS_CODE = re.compile(r"\b(sign(?:ing)?[ -]?(?:up|in)|log(?:ging)?[ -]?in|register|verify|verification|enter|type|confirm)\b", re.I)
CODE_VALUE = re.compile(r"(?<![\w.,-])(?:\d{4,8}|\d{3}[ -]\d{3})(?![\w-]|[.,]\d)")


def _code_source(goal) -> str:
    """The words of the user's task that say where a one-time code is, or ""."""
    for m in CODE_SOURCE.finditer(goal or ""):
        if not OTHER_CODE.search(m.group(0)) and not NOT_A_PAGE.search(m.group(0)):
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return ""


def _code_entered(log: list) -> int:
    """Index of the last log line that typed a one-time code into its field, or -1."""
    return max((i for i, l in enumerate(log) for m in [re.match(r'type \d+ ".*" \[([^\]]*)\]\s+-> ok', l)]
                if m and re.search(r"\bcode\b", m.group(1), re.I) and not OTHER_CODE.search(m.group(1))
                and not re.search(r"\bsecurity\b", m.group(1), re.I)), default=-1)      # that may be a card's


_CODE_NAME = (r"(?:the |my |your |that )?(?:(?:verification|confirmation|sign-?up|sign-?in|log-?in|one-time|security|e?mailed|email) )*code")
_CODE_PARTS = (      # (pattern of a whole part, whose place its last group names)
    (re.compile(rf"(?:get|read|find|take|copy|fetch|retrieve|look up|use|note|enter|type) {_CODE_NAME}(?: (?:from|in|on|at) (.+))?"), "source"),
    (re.compile(r"(?:open|go to|switch to) (.+)"), "source"),
    (re.compile(rf"(?:enter|type|submit|use|copy|note)(?: (?:it|{_CODE_NAME}))?(?: (?:in|into|on|at) (.+))?"), "form"),
    (re.compile(r"(?:return|go back|switch back)(?: to (.+))?"), "form"))
_FORM_WORDS = set("sign up signup in verification registration code form field".split())
_PLACE_FILL = set("the my your page tab app window screen".split())
ANOTHER_CODE = re.compile(r"\b(second|another|new|next|other|report|tell|say)\b", re.I)


def _code_step_done(step: str, goal: str, log: list, elements=()) -> bool:
    """A step that only fetches and enters the code, after the code was entered and accepted. Seen live: the planner's
    split asked for the code a second time and the run looped until time was up. Leaving out a step that still has work
    in it would be worse, so every part of it must match in full; anything not understood runs."""
    at = _code_entered(log)
    if at < 0 or ANOTHER_CODE.search(step) or OTHER_CODE.search(step) or RISKY.search(step) or not re.search(r"\bcode\b", step, re.I):
        return False
    if not _code_source(goal) or len(CODE_SOURCE.findall(goal)) > 1:
        return False
    # accepted: a field that was not there before the code was filled after it, and the page asks for no code now
    filled = [(i, m.group(1).lower()) for i, l in enumerate(log) for m in [re.match(r"(?:type|select) .* \[([^\]]*)\]\s+-> ok", l)] if m]
    if not {f for i, f in filled if i > at} - {f for i, f in filled if i <= at}:
        return False
    if any(e.role in TEXT_ROLES and re.search(r"\bcode\b", e.label or "", re.I) for e in elements):
        return False
    words = lambda t: set(re.findall(r"[^\W_]+", (t or "").lower())) - _PLACE_FILL
    source = words(re.split(r"\b(?:in|on|from|to|at)\b", _code_source(goal), flags=re.I)[-1])
    for part in re.split(r"[,;.]|\band\b|\bthen\b", step, flags=re.I):
        part = re.sub(r"\s+", " ", part).strip().lower()
        if part and not any(m and words(m.group(1)) <= (source if kind == "source" else _FORM_WORDS)
                            for p, kind in _CODE_PARTS for m in [p.fullmatch(part)]):
            return False
    return True


_STOP_PARTS = (
    re.compile(r"(?:stop|stopping|pause|finish)(?: (?:there|here|(?:at|on|before|when) .*\bpassword\b.*))?"),
    re.compile(r"(?:continue|proceed|go|move)(?: on)? (?:to|until) (?:the )?password (?:field|page|screen|step)"),
    re.compile(r"(?:do not|don['\u2019]?t|without) (?:type|typing|enter|entering|fill|filling|choose|choosing|create|creating) (?:a |the |any )?password"),
    re.compile(r"(?:report|tell me|say) (?:what|which)\b.*\b(?:screen|page|field)\b.*\b(?:asks?|asking|wants?|requires?|requests?)(?: for)?(?: without (?:typing|entering) (?:a |the |any )?password)?"))


def _only_stop_left(step: str, goal: str, log: list) -> bool:
    """A step with nothing in it but stopping at the password, saying what that screen asks for, and a code that was already
    entered. Every part must match in full; anything else runs."""
    if ANOTHER_CODE.search(re.sub(r"\b(?:next (?=screen|page)|report\b|tell\b|say\b)", " ", step, flags=re.I)) or OTHER_CODE.search(step) or RISKY.search(step):
        return False
    words = lambda t: set(re.findall(r"[^\W_]+", (t or "").lower())) - _PLACE_FILL
    source = words(re.split(r"\b(?:in|on|from|to|at)\b", _code_source(goal) or "", flags=re.I)[-1])
    code = _code_entered(log) >= 0 and len(CODE_SOURCE.findall(goal)) == 1
    parts = [re.sub(r"\s+", " ", p).strip().lower() for p in re.split(r"[,;.]|\band\b|\bthen\b", step, flags=re.I)]
    split = [q for p in parts if p for q in re.split(r" (?=without (?:typing|entering|filling))", p)]
    return bool(split) and all(
        any(p.fullmatch(part) for p in _STOP_PARTS)
        or code and any(m and words(m.group(1)) <= (source if kind == "source" else _FORM_WORDS)
                        for p, kind in _CODE_PARTS for m in [p.fullmatch(part)])
        for part in split)


def _untyped_codes(log: list) -> list:
    """Noted values with a digit (a code, a number) that no successful type command holds."""
    noted = [v for l in log for m in [re.match(r'note "(.+?)"', l)] if m
             for v in re.findall(r"\b[A-Za-z0-9-]{4,}\b", m.group(1)) if re.search(r"\d", v)]
    typed = " ".join(l for l in log if l.startswith("type ") and "-> ok" in l)
    return [v for v in noted if v not in typed]


STRONG_ITEM = re.compile(r"strong password|suggest(?:ed)? (?:new |strong )?password|new password", re.I)
SECRET_LABEL = re.compile(r"\bpass(?:word|code|phrase)s?\b", re.I)
SECRET_ROLES = ("AXTextField", "AXSecureTextField", "AXComboBox")


def _secret(e) -> bool:
    """A password field. Not by role alone: Safari exposes web password inputs as a plain AXTextField with no
    secure marker (seen live on Wikipedia's sign-up page), so a text field labelled password/passcode counts."""
    if e is None:
        return False
    return e.role == "AXSecureTextField" or (e.role in SECRET_ROLES and bool(SECRET_LABEL.search(e.label or "")))


MASK = "••••"


def _caption_private(text) -> bool:
    """Does a field's caption name a password, PIN or one-time code (English or Arabic)? Doubt hides."""
    try:
        return bool(text) and _captions._caption_is_secret(str(text)) is not False
    except Exception:
        return True


def _code_boxes(rows: list) -> tuple[set, list, list]:
    """One box per digit: (element numbers of the boxes, the codes standing in them, the rows as view.py reads them).
    The search is view.py's own, so both always agree on what a code is."""
    R = _view_rules
    elements = [e for e in map(R._record, rows) if e is not None]
    R._settle_placeholders(elements)
    runs = R._find_code_runs(elements)
    return ({f["index"] for run in runs for f in run}, [c for run in runs for c in R._code_run_secrets(run)], elements)


def _split_loses(goal: str, steps: list) -> bool:
    """True if the steps drop any exact detail of the task (numbers, emails, quoted text) or more than a fifth of its
    content words. Seen live: 'the code is in the Inbox page' and 'stop at the password' vanished in a split."""
    joined = " ".join(steps).lower()
    exact = re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\d+|\"[^\"]+\"|'[^']{3,}'", goal)
    if any(x.lower().strip("\"'") not in joined for x in exact):
        return True
    words = {w for w in re.findall(r"[a-z]{4,}", goal.lower()) if w not in STOP}
    have = set(re.findall(r"[a-z]{4,}", joined))
    missing = {w for w in words if w not in have and w.rstrip("s") not in have and w + "s" not in have}
    return len(missing) >= 2 and len(missing) / len(words) > 0.2


def _same_text(a: str, b: str) -> bool:
    """Field read-back: same letters and digits in the same order (spacing, punctuation and case may differ,
    e.g. a phone field that adds spaces). Leftover old text, or text cut short, is never the same."""
    k = lambda s: re.sub(r"[\W_]+", "", (s or "").casefold())
    return k(a) == k(b)
SKIP_ROLES = {"AXMenuBar", "AXMenuBarItem", "AXWindow", "AXWebArea", "AXGroup", "AXScrollArea"}


@dataclass
class Result:
    status: str = "running"                 # done | needs_confirmation | failed | timeout | error
    answer: str = ""
    confirm_action: str = ""               # set when status == needs_confirmation
    turns: int = 0
    actions: int = 0
    log: list[str] = field(default_factory=list)
    clocks: list[dict[str, Any]] = field(default_factory=list)
    total_s: float = 0.0
    model_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    final_view: str = ""
    paused_s: float = 0.0                  # time spent waiting while the user had control (not counted in budget)
    pauses: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _words(s: str) -> set:
    return set(re.findall(r"\w+", (s or "").lower()))


def _covers(confirmed: str, label: str) -> bool:
    """the user's confirmation covers an element when every word of its label appears in what he confirmed:
    'delete the card Old notes' covers 'Delete Old notes' but not 'Delete Renew domain'."""
    lw = _words(label)
    return bool(confirmed) and bool(lw) and lw <= _words(confirmed)


# The way out of a question that hides the page behind it.
DIALOG_WAY_OUT = re.compile(r"(?:cancel|close|dismiss|never ?mind|no|(?:no, )?keep(?: it)?|not now|don['’]t (?:delete|send|remove)|go back"
                            r"|إلغاء|الغاء|إغلاق|لا|تراجع)", re.I)


class HumanTookOver(RuntimeError):
    pass


def _lease_mod():
    from bots.desktop import lease
    return lease


class HandedBack(RuntimeError):
    """the user took over and has handed back: whatever the lane planned or saw before is stale."""


class _Fenced:
    """Every backend call goes through the Bot Screen lease, like Hermes's own computer_use tool. Checked before
    and after each call. While a human holds control the lane PAUSES: no clicks, no keys, not even a screenshot
    (they may be typing a password). On Hand Back it raises HandedBack so the lane drops its old plan and re-reads
    the screen before doing anything. If control isn't handed back within pause_max_s it gives up (HumanTookOver)."""

    def __init__(self, backend, lease_key=None, pause_max_s: float = 600.0, on_pause=None):
        self._b, self._key, self.pause_max_s, self.on_pause = backend, lease_key, pause_max_s, on_pause
        self.paused_s, self.pauses, self.mutations = 0.0, 0, 0
        self._epoch = self._lease().epoch
        if self._lease().holder != "agent":   # the user already has control: wait before even looking
            self._wait_for_hand_back()

    def _lease(self):
        return _lease_mod().get(self._key)

    def _wait_for_hand_back(self):
        t0 = time.monotonic()
        self.pauses += 1
        if self.on_pause:
            self.on_pause("paused")
        while self._lease().holder != "agent":
            if time.monotonic() - t0 > self.pause_max_s:
                self.paused_s += time.monotonic() - t0
                raise HumanTookOver(f"you kept control for over {int(self.pause_max_s)} s, so the lane stopped")
            time.sleep(0.25)
        self.paused_s += time.monotonic() - t0
        self._epoch = self._lease().epoch
        if self.on_pause:
            self.on_pause("resumed")

    def check(self):
        lease = self._lease()
        if lease.holder != "agent":
            self._wait_for_hand_back()
            raise HandedBack("resumed after Hand Back")
        if lease.epoch != self._epoch:      # a whole take-over / hand-back happened between two checks
            self._epoch = lease.epoch
            self.pauses += 1
            raise HandedBack("control changed hands and came back")

    def __getattr__(self, name):
        attr = getattr(self._b, name)
        if not callable(attr) or name.startswith("_"):
            return attr

        def call(*a, **kw):
            self.check()
            out = attr(*a, **kw)
            if name in ("click", "type_text", "key", "scroll", "set_value", "drag"):
                self.mutations += 1   # it ran, even if the post-check below then pauses for a take-over
            self.check()
            return out
        return call


class Lane:
    def __init__(self, backend, *, pid: int, window_id: int, model: str = "gpt-6-luna",
                 max_turns: int = 12, budget_s: float = 150.0, reasoning_effort: Optional[str] = "none",
                 lease_key: Optional[str] = None, pause_max_s: float = 600.0, verify="default"):
        self.lease_key, self.pause_max_s = lease_key, pause_max_s
        # independent done-check (veto only): a callable state -> probability|None, or None to switch it off
        self.verify = (_verify.done_probability if _verify.enabled() else None) if verify == "default" else verify
        self.b, self.pid, self.wid = backend, pid, window_id
        self.model, self.max_turns, self.budget_s, self.effort = model, max_turns, budget_s, reasoning_effort
        self.elements: dict = {}
        self._last_els: dict = {}
        self.view_hash = ""
        self._gone, self._deleting, self._picked, self._after, self._proofs = set(), None, "", [], []
        self._twins: set = set()           # names that stood on the page more than once when one was deleted: no proof for them
        self._new_since = False            # something new was seen on the page after a delete, such as an error: no proof any more
        self._ok_used = None               # the press the user's OK was spent on (see _ok_left)
        self._view = self._last_view = ""
        self._goal = ""
        self._closes = 0
        self._submitted: set = set()
        self._step = ""
        self._deep_ids: set = set()
        self._close_confirm_used = False   # a confirmation covers ONE extra close, never every later one
        self._seen_actions: dict = {}
        self._circles = 0
        self._start_screen = ""
        self._last_vals: dict = {}
        self._close_dead = False
        self._bad_fields: dict = {}        # fields whose read-back did not match what was typed
        self._private_idx: set = set()     # fields of the newest read whose text is never shown (password, PIN, code)
        self._private_vals: list = []      # what stood in them during this task: (4+ characters, "password" | "code")
        self._private_forms = None         # the same, prepared for searching; None = make it anew
        self._private_pieces: dict = {}    # rows of the newest read that are a piece of a repeated code: number -> (role, text)
        self._private_short: set = set()   # the same for 1-3 characters, newest read only

    # ---------- private fields ----------
    # A PIN or one-time code stands in an ordinary text box on many sites, so the driver hands out its text. It is
    # used here only to compare; the planner, the done-check, the log and the result see =filled or ••••. Whether a
    # code may be TYPED is a separate question (_secret, gate, _invented) and is unchanged.
    def _note_private(self, rows: list) -> None:
        idx, short = set(), set()

        def add(v, label="", kind="password"):
            v = "" if v is None else str(v)
            if not v.strip(" •*·.●") or (v == label and _caption_private(label)):
                return                                  # empty, bullets, or the driver repeating the caption
            if len(v) < 4:
                short.add(_view_rules._nfkc(v).strip())
            else:
                self._add_private(v, kind)

        for r in rows:
            role, sub = str(r.get("role") or ""), r.get("subrole")
            if (role == "AXSecureTextField" or sub == "AXSecureTextField" or role in TEXT_ROLES and
                    (_caption_private(r.get("label")) or _caption_private(r.get("placeholder")))):
                idx.add(r.get("element_index"))
                add(r.get("value"), str(r.get("label") or ""))
        boxes, codes, elements = _code_boxes(rows)
        idx |= boxes
        for c in codes:
            add(c, kind="code")
        self._private_idx, self._private_short = idx, short
        pieces = _view_rules._pieces_to_hide(elements, self._forms()) if self._private_vals else {}
        self._private_pieces = {e["index"]: (e["role"], _view_rules._element_text(e)[0].strip()) for e in elements if id(e) in pieces}

    def _add_private(self, value: str, kind: str = "password") -> None:
        if (value, kind) not in self._private_vals:
            self._private_vals.append((value, kind))
            self._private_forms = None

    def _forms(self):
        if self._private_forms is None:
            self._private_forms = _view_rules._Secrets(self._private_vals)
        return self._private_forms

    def _is_private(self, el: int) -> bool:
        e = self.elements.get(el)
        return el in self._private_idx or _secret(e) or (
            e is not None and e.role in TEXT_ROLES and _caption_private(e.label))

    def _hide(self, text) -> str:
        """`text` without anything that stood in a private field (also spaced, dashed or in Arabic digits)."""
        t = str(text or "")
        if self._private_short and _view_rules._nfkc(t).strip() in self._private_short:
            return MASK
        if not self._private_vals:
            return t
        out = _view_rules._hide_secret_text(t, self._forms())
        # a half-typed code read a moment earlier must not leave the other half standing
        return re.sub(rf"[^\W_]*{MASK}[^\W_]*", MASK, out) if out != t else t

    def hide_result(self, res: "Result") -> "Result":
        """The result on its way out of the lane. confirm_action stays: it must match the button it asks about."""
        res.answer, res.final_view = self._hide(res.answer), self._hide(res.final_view)
        res.log = [self._hide(l) for l in res.log]
        for c in res.clocks:
            if "line" in c:
                c["line"] = self._hide(c["line"])
        return res

    # ---------- observation ----------
    def _raw_gws(self, args: dict, timeout: float):
        """Raw driver read, fenced before AND after (Take Over during the read is caught at this boundary)."""
        if isinstance(self.b, _Fenced):
            self.b.check()
        out = self.b._session.call_tool("get_window_state", args, timeout=timeout)
        if isinstance(self.b, _Fenced):
            self.b.check()
        rows = [r for r in ((out.get("structuredContent") or {}).get("elements") or []) if isinstance(r, dict)]
        for r in rows:
            # Safari reports an EMPTY input's placeholder as its value ("Enter a password"), so every empty field
            # on a real page read as filled (seen live on Wikipedia's sign-up page: a false "done" got through).
            if r.get("placeholder") and r.get("value") == r.get("placeholder") and r.get("role") != "AXStaticText":
                r["value"] = ""
        self._note_private(rows)
        return rows

    def _values(self) -> dict:
        """Field values (text, checkbox state, selected option) straight from the driver's element list.
        Hermes's parser drops ``value``; without it the planner cannot tell a ticked box from an empty one.
        Read BEFORE capture(): capture() must be the newest snapshot so element tokens stay valid for clicks."""
        if isinstance(self.b, _Fenced):
            self.b.check()
        try:
            raw = self._raw_gws(self.b._gws_args(), 15.0)
        except (HandedBack, HumanTookOver):
            raise
        except Exception:
            return {}
        self._secure_idx = {r.get("element_index") for r in raw if r.get("subrole") == "AXSecureTextField"}
        self._frames = {r.get("element_index"): (r.get("frame"), r.get("label") or "", r.get("placeholder") or "")
                        for r in raw if r.get("role") in ("AXTextField", "AXSecureTextField")}
        return {(r.get("element_index"), r.get("role"), r.get("label") or ""): r.get("value") for r in raw}

    def find(self, text: str, limit: int = 6000, ctx: int = 6) -> str:
        """find, retried once after a short wait: a page still loading exposes only part of its tree."""
        r = self._find(text, limit, ctx)
        if r.startswith("no match"):
            time.sleep(1.0)
            r = self._find(text, limit, ctx)
        return r

    def _find(self, text: str, limit: int = 6000, ctx: int = 6) -> str:
        """Read-only search over a much deeper accessibility walk than the planner's view (which the driver cuts
        at ~120 nodes in document order). Returns matches with the following items, where table values live."""
        raw = self._raw_gws({**self.b._gws_args(), "max_elements": limit}, 30.0)
        items, box = [], None
        for r in raw:
            if not isinstance(r, dict):
                continue
            lab, val = str(r.get("label") or "").strip(), str(r.get("value") or "").strip()
            if box is not None and r.get("role") == "AXStaticText" and (lab or val) == box:
                box = None                              # the text item inside a private box
                continue
            box = None
            if r.get("element_index") in self._private_idx:
                box, val = val or None, "filled" if val and val != lab else ""
            lab, val = self._hide(lab), self._hide(val)
            if r.get("element_index") in self._private_pieces:
                lab, val = MASK, ""
            s = lab if (not val or val == lab) else (f"{lab}={val}" if lab else val)
            if re.fullmatch(r"[\[\]\d•·,.\s]{1,4}", s or " "):   # footnote markers like [2], bullets
                continue
            if s and (not items or items[-1] != s):
                items.append(s[:120])
        want, hits, used = text.lower(), [], set()
        for i, s in enumerate(items):
            if want in s.lower() and i not in used:
                span = " | ".join(items[i:i + ctx])
                used.update(range(i, i + ctx))
                if span not in hits:
                    hits.append(span)
            if len(hits) >= 4:
                break
        return ("; ".join(hits) if hits else f"no match in {len(items)} items")[:900]

    def _deep(self, limit: int = 6000) -> list:
        return self._raw_gws({**self.b._gws_args(), "max_elements": limit}, 30.0)

    def _outline(self, max_lines: int = 45) -> str:
        """On big pages the planner's ELEMENTS stop at ~120 nodes. List the clickable things further down (search
        results, a video's Like button...) with the short text right after each (e.g. "950K · 4mo ago") so the
        planner can pick one and `open` it without spending turns on find. Read BEFORE observe()'s capture."""
        try:
            raw = self._deep()
        except (HandedBack, HumanTookOver):
            raise
        except Exception:
            return ""
        # The deep read is now the driver's current snapshot: register its tokens (same document-order numbering
        # as observe()) so clicks on ELEMENTS numbers stay valid.
        rb = getattr(self.b, "_b", self.b)
        toks = {x["element_index"]: x["element_token"] for x in raw if x.get("element_token")}
        if toks:
            rb._snapshot_tokens = toks
        top = [i for i in self.elements if i not in self._deep_ids]
        shown = max(top) if top else 0
        for i in self._deep_ids:
            self.elements.pop(i, None)
        self._deep_ids = set()
        if len(raw) <= 140:
            return ""
        lines, seen, used = [], set(), set()
        NOISE = re.compile(r"(go to channel|more actions|shorts - more actions|action menu|my ad center|close$|close tab|mute tab|unmute tab)", re.I)
        META = re.compile(r"^(\d[\d.,]*\s*[KMB]?( views?)?|.+ ago|Verified|Sponsored|Live|LIVE|New|\d+:\d\d(:\d\d)?)$")

        def lbl(x):
            if x.get("element_index") in self._private_pieces:
                return MASK
            return " ".join(str(x.get("label") or "").split())

        def is_title(x):
            return x.get("role") == "AXLink" and len(lbl(x)) > 40

        for i, r in enumerate(raw):
            role, lab = r.get("role"), lbl(r)
            if (r.get("element_index", 0) <= shown or role not in CLICK_ROLES or len(lab) < 3 or lab in seen
                    or i in used or NOISE.match(lab) or lab.count(" | ") >= 2):
                continue
            seen.add(lab)
            ctx = []
            if is_title(r):
                # a result card: collect its channel (short link) and meta (views, age...) up to the next title
                for j in range(i + 1, min(i + 18, len(raw))):
                    x = raw[j]
                    if is_title(x):
                        break
                    s2 = lbl(x)
                    if x.get("role") == "AXLink" and 3 <= len(s2) <= 40 and not NOISE.match(s2):
                        if not any(c.startswith("by ") for c in ctx):
                            ctx.append("by " + s2)
                        used.add(j)
                    elif x.get("role") not in CLICK_ROLES and META.match(s2) and s2 not in ctx:
                        ctx.append(s2)
            else:
                for x in raw[i + 1:i + 7]:
                    if x.get("role") in CLICK_ROLES:
                        break
                    s2 = lbl(x)
                    if s2 and len(s2) <= 24 and s2 not in lab and s2 not in ctx and s2 != "•":
                        ctx.append(s2)
            state = ""
            if role == "AXCheckBox":
                state = " =ticked" if str(r.get("value")) in ("1", "true", "True") else " =unticked"
            kind = {"AXLink": "link", "AXCheckBox": "toggle"}.get(role, role.removeprefix("AX").lower())
            idx = r.get("element_index")
            self.elements[idx] = SimpleNamespace(index=idx, role=role, label=lab, deep=True, meta=" · ".join(ctx[:4]))
            self._deep_ids.add(idx)
            lines.append(f"[{idx}] {kind} \"{self._hide(lab)[:90]}\"{state}"
                         + (" · " + " · ".join(self._hide(c) for c in ctx[:4]) if ctx else ""))
            if len(lines) >= max_lines:
                break
        addr = next((str(x.get("value") or "") for x in raw[:40] if x.get("role") == "AXTextField"
                     and re.search(r"address|url", lbl(x), re.I)), "")
        # rank only on a search-results page, not a watch page full of unrelated "related videos"
        qm = re.search(r"(?:search_query|[?&]q)=([^&]+)", addr)
        box = next((str(x.get("value") or "") for x in raw[:60] if x.get("role") in ("AXComboBox", "AXSearchField")
                    and str(x.get("value") or "").strip()), "")
        query = qm.group(1) if qm else box
        qwords = [w for w in re.split(r"(?:\+|%20|\s)+", query.lower()) if len(w) > 2]
        # rank on a search-results page only (Chrome sometimes shows just the domain in the address bar, so a
        # filled site search box also counts); never on a watch page full of related videos
        is_results = bool(re.search(r"results|search|[?&]q=", addr, re.I) or (box and not re.search(r"watch|/shorts/", addr)))
        ranked = self._rank_by_views(raw, lbl, is_title, qwords=qwords) if is_results and qwords else []
        if not lines and not ranked:
            return ""
        out = ""
        if lines:
            out += "\n\nFURTHER DOWN THE PAGE (same numbering; click N / ensure N work on these):\n" + "\n".join(lines)
        if ranked:
            out += "\n\nRESULTS BY VIEW COUNT (counted by code from the whole page, highest first):\n" + "\n".join(ranked)
        return out

    def _rank_by_views(self, raw, lbl, is_title, top: int = 3, qwords=()) -> list:
        """Result cards ranked by their view count, so "most viewed" is decided by code, not by a model skimming
        part of the page. Ads and cards without a count are skipped."""
        VIEWS = re.compile(r"^(\d[\d.,]*)\s*([KMB])?(?: views?)?$", re.I)
        mult = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}
        cards = []
        for i, r in enumerate(raw):
            if not is_title(r):
                continue
            if qwords and not any(w in lbl(r).lower() for w in qwords):
                continue          # search pages mix in unrelated popular videos; rank only real matches
            n, sponsored = None, False
            for x in raw[i + 1:i + 18]:
                if is_title(x):
                    break
                s2 = lbl(x)
                if s2 == "Sponsored":
                    sponsored = True
                m = VIEWS.match(s2)
                if n is None and m and x.get("role") not in CLICK_ROLES and (m.group(2) or "views" in s2.lower()):
                    n = float(m.group(1).replace(",", "")) * mult[(m.group(2) or "").upper()]
                    shown_n = s2
            if n and not sponsored and not any(c[2] == lbl(r) for c in cards):
                cards.append((n, r.get("element_index"), lbl(r), shown_n))
        cards.sort(key=lambda c: -c[0])
        self._top_ranked = (cards[0][1], cards[0][3], len(cards)) if len(cards) >= 2 else None
        rows = []
        for n, idx, lab, shown_n in cards[:top]:
            if idx not in self.elements:
                self.elements[idx] = SimpleNamespace(index=idx, role="AXLink", label=lab, deep=True, meta=shown_n)
                self._deep_ids.add(idx)
            rows.append(f"[{idx}] \"{self._hide(lab)[:80]}\" · {shown_n}")
        return rows if len(cards) >= 2 else []

    def open_link(self, text: str, limit: int = 6000) -> tuple[bool, str]:
        """Click the link/button/toggle whose label best matches `text` (exact > starts with > contains), searching
        the deep tree. The deep read is then the driver's newest snapshot, so its element_index is valid."""
        want = " ".join(text.lower().split())
        if len(want) < 3:
            return False, "refused: open needs at least a few words of the label"
        raw = self._deep(limit)
        best, rank, ties = None, 9, set()
        for r in raw:
            lab = " ".join(str(r.get("label") or "").lower().split())
            if r.get("role") not in CLICK_ROLES or want not in lab:
                continue
            k = 0 if lab == want else 1 if lab.startswith(want) else 2
            if k < rank:
                best, rank, ties = r, k, {lab}
            elif k == rank:
                ties.add(lab)
        if best is None:
            return False, f"nothing clickable containing {text!r}"
        if len(ties) > 1:
            return False, f"ambiguous: {len(ties)} different items match {text!r}; use click N"
        lab = str(best.get("label") or "")[:80]
        if RISKY.search(lab) or PUBLIC.search(lab) or best.get("role") == "AXCheckBox":
            return False, f"refused: {lab!r} needs click N / ensure N so it goes through the checks"
        raw_b = getattr(self.b, "_b", self.b)
        # The deep read is now the driver's newest snapshot: register its tokens so the click is accepted.
        raw_b._snapshot_tokens = {x["element_index"]: x["element_token"] for x in raw if x.get("element_token")}
        c = self.b.click(element=best["element_index"], delivery_mode="foreground", bring_to_front=True)
        if not c.ok:
            return False, f"click on {lab!r} failed: {c.message[:120]}"
        if best.get("role") == "AXCheckBox":
            was = "ticked" if str(best.get("value")) in ("1", "true", "True") else "unticked"
            lab += f" (toggle was {was}, now {'unticked' if was == 'ticked' else 'ticked'})"
        return True, self._hide(lab)

    def _fg_click(self, element: int):
        """Foreground click; if the driver cannot verify the window as frontmost (another Chrome window or a
        bubble had focus), bring the exact window forward once and retry."""
        c = self.b.click(element=element, delivery_mode="foreground", bring_to_front=True)
        if not c.ok and "bring_to_front" in (c.message or ""):
            # Usually an app tip bubble (e.g. Chrome "Memory Saver") is a separate untitled window that stays in
            # front. Close only such tips (their own close button, never "Turn On"/settings), then retry once.
            closed = self._close_tip_bubbles()
            try:
                self.b.bring_to_front(pid=self.pid, window_id=self.wid)
            except Exception:
                pass
            time.sleep(0.4)
            raw = self._deep()   # re-read so element tokens belong to the newest snapshot of our window
            rb = getattr(self.b, "_b", self.b)
            rb._snapshot_tokens = {x["element_index"]: x["element_token"] for x in raw if x.get("element_token")}
            c = self.b.click(element=element, delivery_mode="foreground", bring_to_front=True)
            if closed:
                c.message = f"(closed tip bubble: {closed}) " + (c.message or "")
        return c

    def _close_tip_bubbles(self) -> str:
        done = []
        for w in self.b.list_windows():
            if w.get("pid") != self.pid or w.get("window_id") == self.wid or (w.get("title") or "").strip():
                continue
            try:
                els = self.b.capture(mode="som", pid=self.pid, window_id=w["window_id"]).elements
            except Exception:
                continue
            btn = next((e for e in els if e.role == "AXButton" and re.fullmatch(r"close( help bubble)?|dismiss",
                                                                               (e.label or "").strip(), re.I)), None)
            if btn is not None and len(els) < 40:
                self.b.click(element=btn.index)
                done.append((els[0].label if els else "")[:40])
        if done:
            self.b.capture(mode="som", pid=self.pid, window_id=self.wid)   # back to our window's snapshot
        return ", ".join(done)

    def _resolve(self, idx: int):
        """Fresh deep read; find the element the planner meant (same role+label, preferring the same index) and
        make that snapshot current (register its tokens) so a click on it is accepted. None if gone/ambiguous."""
        want = self.elements.get(idx)
        raw = self._deep()
        if want is None:
            return None
        norm = lambda x: " ".join(str(x or "").split())
        same = [r for r in raw if r.get("role") == want.role and norm(r.get("label")) == norm(want.label)]
        hit = next((r for r in same if r.get("element_index") == idx), same[0] if len(same) == 1 else None)
        if hit is not None:
            rb = getattr(self.b, "_b", self.b)
            rb._snapshot_tokens = {x["element_index"]: x["element_token"] for x in raw if x.get("element_token")}
        return hit

    @staticmethod
    def _state(r) -> Optional[bool]:
        v = str(r.get("value")) if r is not None else ""
        return True if v in ("1", "true", "True") else False if v in ("0", "false", "False") else None

    def ensure(self, idx: int, on: bool) -> tuple[bool, str]:
        """Set a toggle to a state: fresh read, identity + state check, already-desired = no click, unknown =
        refuse, else click once and re-read to verify. Never retries blindly."""
        hit = self._resolve(idx)
        if hit is None:
            return False, "toggle not found on a fresh read (page changed?)"
        cur = self._state(hit)
        if cur is None:
            return False, "toggle state unknown; not clicking"
        if cur == on:
            return True, f"already {'on' if on else 'off'}; nothing clicked"
        c = self._fg_click(hit["element_index"])
        if not c.ok:
            return False, f"click failed: {c.message[:100]}"
        for _ in range(8):
            time.sleep(0.25)
            h2 = self._resolve(idx)
            if h2 is not None and self._state(h2) == on:
                return True, f"was {'on' if cur else 'off'}, now {'on' if on else 'off'} (verified)"
        return False, "clicked once but the new state could not be verified; not retrying"

    def switch_app(self, name: str) -> tuple[bool, str]:
        """Move the lane to the front window of another app (opening the app if it has no window)."""
        want = " ".join(name.lower().split())
        if len(want) < 3 or want not in (self._goal or "").lower():
            return False, f"refused: the GOAL does not name app {name!r}"

        def pick():
            ws = [w for w in self.b.list_windows() if not w.get("off_screen") and w.get("title") is not None]
            exact = [w for w in ws if str(w.get("app_name", "")).lower() == want]
            part = [w for w in ws if want in str(w.get("app_name", "")).lower()]
            apps = {str(w.get("app_name")) for w in part}
            cand = exact or (part if len(apps) == 1 else [])
            return sorted(cand, key=lambda w: w.get("z_index", 99))[0] if cand else None

        w = pick()
        if w is None:
            if isinstance(self.b, _Fenced):
                self.b.check()          # never launch an app while the user holds control
            subprocess.run(["open", "-a", name], capture_output=True, timeout=10)
            for _ in range(30):
                time.sleep(0.2)
                if (w := pick()) is not None:
                    break
            if isinstance(self.b, _Fenced):
                self.b.check()
        if w is None:
            return False, f"no single window for app {name!r}"
        self.pid, self.wid = w["pid"], w["window_id"]
        self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
        self.b.bring_to_front(pid=self.pid, window_id=self.wid)
        return True, f"{w.get('app_name')} — {w.get('title') or '(untitled)'}"

    def observe(self) -> str:
        if getattr(self.b, "_active_pid", None) != self.pid:
            self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
        vals = self._last_vals = self._values()
        c = self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
        els = [e for e in c.elements if e.role not in SKIP_ROLES and (e.label or e.role in TEXT_ROLES)]
        deep = {i: self.elements[i] for i in self._deep_ids if i in self.elements}
        self.elements = {e.index: e for e in c.elements}
        for i in getattr(self, "_secure_idx", ()) or ():
            e = self.elements.get(i)
            if e is not None and e.role == "AXTextField":
                e.role = "AXSecureTextField"           # Safari: AXTextField + subrole AXSecureTextField
        for i, e in deep.items():          # keep FURTHER DOWN items addressable between turns (re-resolved on click)
            self.elements.setdefault(i, e)
        lines, box = [], None
        # Pieces of a code are found in the read before this capture. Where both agree the row number decides; when the
        # page moved in between, or that read failed, every row with the role and text of a piece is hidden.
        same = lambda i: (e := self.elements.get(i)) is not None and (e.role, (e.label or "").strip()) == self._private_pieces[i]
        moved = set() if vals and all(map(same, self._private_pieces)) else set(self._private_pieces.values())
        for e in els:
            role = e.role.removeprefix("AX")
            if box is not None and e.role == "AXStaticText" and (not vals or (e.label or "") == box):
                box = None                     # the text item inside a private box (values unread: any text there)
                continue
            box = None
            if (e.role, (e.label or "").strip()) in moved or not moved and e.index in self._private_pieces:
                lines.append(f"[{e.index}] {role} \"{MASK}\"")
                continue
            val = vals.get((e.index, e.role, e.label or ""), vals.get((e.index, "AXTextField", e.label or "")))
            if e.role == "AXCheckBox" and val is not None:
                v = " =ticked" if str(val) in ("1", "true", "True") else " =unticked"
            elif self._is_private(e.index):   # never show a password, PIN or code: only whether it is filled
                box = str(val if val is not None else "")
                v = " =filled" if box and (box != (e.label or "") or not _caption_private(e.label)) else ""
            else:
                v = f" ={self._hide(val)[:80]}" if val not in (None, "") else ""
            lines.append(f"[{e.index}] {role} \"{self._hide(e.label)[:90]}\"{v}")
        title = self._window_title()
        if title:                          # which page this is (seen live: inbox and sign-up pages mixed up)
            lines.insert(0, f"WINDOW: \"{self._hide(title)[:120]}\"")
        view = self._view = "\n".join(lines)
        self.view_hash = hashlib.sha1(view.encode()).hexdigest()
        seen = getattr(self, "_seen_views", None)
        if seen is not None and (not seen or seen[-1][0] != self.view_hash):
            seen.append((self.view_hash, view.lower()))
            del seen[:-12]                 # the last dozen distinct screens of this run
        return view

    def _invented(self, el: int, value: str, res: "Result") -> str:
        """Why a value to type or choose is made up, or "" if it comes from the task. Every word of it must be in the
        user's goal, the current step, or something noted / found on the page this run. Seen live: a step-1 planner
        ran on into the birthday screen and chose January 1 2000; the task said August 12 1970."""
        goal = getattr(self, "_goal", "") or ""
        if not goal.strip():
            return ""
        e = self.elements.get(el)
        if e is not None and (_secret(e) or ADDRESS.search(e.label or "")):
            return ""                                   # passwords are never typed; addresses go through go
        is_menu = e is not None and e.role in ("AXPopUpButton", "AXComboBox", "AXMenuButton")
        if not is_menu and WRITE_ASK.search(goal):
            return ""                                   # the user asked for text the lane writes itself
        src = " ".join([goal, self._cur_goal or "", self._step or ""] +
                       [l for l in res.log if l.startswith(("note ", "find "))]).lower()
        if not is_menu:
            # A text value shown on an EARLIER screen of this run is from the page, not made up (seen live: the
            # sign-up code read off the Inbox was refused 4 times). Never for menus: an open menu shows every
            # option, which is how the January 2000 birthday was "found". The current screen never counts.
            src += " " + " ".join(v for h, v in (getattr(self, "_seen_views", None) or []) if h != self.view_hash)
        missing = [w for w in re.findall(r"[a-z0-9]+", value.lower())
                   if not re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", src)]
        if not missing:
            return ""
        return (f"{value!r} is not in the task ({', '.join(missing[:3])} not found). Never make up a value: use the "
                "exact one the task gives, or note it from the page first. If the task gives none for this field, "
                "this step is done: reply done.")

    def _window_title(self) -> str:
        try:
            for w in (self.b.list_windows() if hasattr(self.b, "list_windows") else []):
                if w.get("window_id") == self.wid:
                    return str(w.get("title") or "").strip()
        except Exception:
            pass
        return ""

    def settle(self, before: str, max_s: float = 2.0) -> tuple[str, bool]:
        """Poll until the view stops changing. Returns (view, changed)."""
        t0 = time.monotonic()
        view, last = self.observe(), None
        while time.monotonic() - t0 < max_s:
            if self.view_hash != before and self.view_hash == last:
                break
            if self.view_hash == before and time.monotonic() - t0 > 0.35:
                break
            last = self.view_hash
            time.sleep(0.08)
            view = self.observe()
        return view, self.view_hash != before

    # ---------- verified actions ----------
    def _front(self) -> bool:
        """Bring the lane's exact window to the front and confirm it is the app's front window, so a keystroke sent
        to the app lands in THIS window (seen live: cmd+w went to another Chrome window, nine times)."""
        try:
            self.b.bring_to_front(pid=self.pid, window_id=self.wid)
        except Exception:
            pass
        self._front_block = ""
        for _ in range(8):
            time.sleep(0.12)
            try:
                allw = [w for w in self.b.list_windows() if w.get("pid") == self.pid and not w.get("off_screen")]
            except Exception:
                return True                     # cannot tell: the effect check after the action still applies
            mine = [w for w in allw if (w.get("title") or "").strip() or w.get("window_id") == self.wid]
            if not mine:
                return True
            top = max(allw, key=lambda w: w.get("z_index", -1))                                   # higher = front
            if top.get("window_id") == self.wid:
                return True
            if max(mine, key=lambda w: w.get("z_index", -1)).get("window_id") == self.wid:
                # Seen live: Safari's password-suggestion list is an untitled little window above the page; a cmd+w
                # sent then closes the list, not the tab. Not dismissed here: on a save prompt, Escape = Don't Save.
                self._front_block = ("an untitled pop-up of the app (a menu, suggestion list or prompt) is in front "
                                     "of this window")
        return False

    def _tab_sig(self):
        """What a successful cmd+w must change: this window's existence/title or its tab strip."""
        try:
            mine = [w for w in self.b.list_windows() if w.get("pid") == self.pid]
        except Exception:
            return None
        cur = next((w for w in mine if w.get("window_id") == self.wid), None)
        tabs = None
        if cur is not None:
            try:
                c = self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
                tabs = tuple(e.label or "" for e in c.elements if e.role in ("AXTab", "AXRadioButton"))
            except Exception:
                tabs = None
        return (len(mine), cur is not None, (cur or {}).get("title"), tabs)

    def close_tab(self) -> tuple[bool, str]:
        """cmd+w on THIS window only, then prove a tab closed. If nothing changed, closing stops for the rest of the
        task (pressing again would hit whatever is in front)."""
        if not self._front():
            self._close_dead = True
            if getattr(self, "_front_block", ""):
                return False, f"{self._front_block}; cmd+w not pressed (it would hit the pop-up, not the tab)"
            return False, "could not bring this window to the front; cmd+w not pressed (it would close another tab)"
        before = self._tab_sig()
        r = self.b.key("cmd+w", delivery_mode="foreground")
        if not r.ok:
            return False, r.message
        closed = lambda a: (not a[1]) or a[2] != before[2] or (
            a[3] is not None and before[3] is not None and len(a[3]) < len(before[3]))
        after = None
        for _ in range(8):
            time.sleep(0.25)
            after = self._tab_sig()
            if before is not None and after is not None and closed(after):
                break
        if before is None or after is None:
            self._close_dead = True
            return False, "cmd+w pressed but the result could not be read; closing is stopped for this task"
        if closed(after):
            return True, "tab closed (verified)"
        self._close_dead = True
        if after[0] > before[0]:
            # Seen live: closing a page with a filled new password opens Safari's "save this password?" panel and
            # the tab stays open. Only this window closing / its title or tab strip changing counts as closed.
            return False, ("cmd+w did not close the tab: a new prompt window opened instead (e.g. the browser asking "
                           "to save a password); hand this to the user; closing is stopped for this task")
        return False, "cmd+w closed nothing (same window, same tabs); closing is stopped for this task"

    def go(self, url: str) -> tuple[bool, str]:
        """Open a web address in this browser tab through the address bar (cmd+l, type, return in the foreground)
        and check the page really moved there. Seen live: typing into Safari's 'smart search field' by element
        never reached the page, and the planner retyped it for a minute."""
        u = (url or "").strip().strip('"').strip()
        if not WEB_ADDR.match(u):
            return False, f"not a web address: {u[:60]!r}"
        full = u if re.match(r"https?://", u, re.I) else ("http://" if re.match(r"(localhost|\d+\.)", u) else "https://") + u
        host = re.sub(r"^https?://(www\.)?", "", full, flags=re.I).split("/")[0].split(":")[0].lower()
        if not self._front():
            return False, "could not bring this window to the front"
        title0 = next((w.get("title") for w in self.b.list_windows() if w.get("window_id") == self.wid), None)
        self.b.key("cmd+l", delivery_mode="foreground")
        time.sleep(0.15)
        r = self.b.type_text(text=full, delivery_mode="foreground")
        if not (r.ok or "Inserted" in (r.message or "")):
            self.b.key("escape", delivery_mode="foreground")
            return False, f"typing the address failed: {(r.message or '')[:100]}"
        time.sleep(0.1)
        self.b.key("return", delivery_mode="foreground")
        for _ in range(20):
            time.sleep(0.4)
            self.observe()
            addr = next((str(v) for (i, role, lab), v in (self._last_vals or {}).items()
                         if role in ("AXTextField", "AXComboBox") and ADDRESS.search(lab or "") and v), "")
            title = next((w.get("title") for w in self.b.list_windows() if w.get("window_id") == self.wid), None)
            if host in addr.lower() or (title and title != title0 and len(self.elements) > 8):
                return True, f"now at {addr or title}"[:120]
        return False, f"the page did not move to {host} (address bar shows {addr[:60]!r})"

    def _field_text(self, el: int) -> Optional[str]:
        """Read a text field back from a fresh driver read. Rich-text editors (X, Slack...) have no value; their text
        is in the static-text items right after the field. None = unreadable."""
        want = self.elements.get(el)
        try:
            raw = self._raw_gws(self.b._gws_args(), 15.0)
        except (HandedBack, HumanTookOver):
            raise
        except Exception:
            return None
        finally:
            try:
                self.b.capture(mode="som", pid=self.pid, window_id=self.wid)   # newest snapshot keeps tokens valid
            except (HandedBack, HumanTookOver):
                raise
            except Exception:
                pass
        if want is None:
            return None
        i = next((k for k, r in enumerate(raw) if r.get("element_index") == el and r.get("role") == want.role), None)
        if i is None:
            return None
        v = raw[i].get("value")
        if v is not None:
            return str(v)
        if raw[i].get("role") != "AXTextArea":
            return ""                   # a plain input with no value is empty (the next item is another label)
        parts = []
        for r in raw[i + 1:i + 60]:
            if r.get("role") not in ("AXStaticText", "AXLink", "AXGroup"):
                break
            if r.get("role") != "AXGroup":
                parts.append(str(r.get("label") or r.get("value") or ""))
        return " ".join(p for p in parts if p)

    def type_into(self, el: int, text: str) -> tuple[bool, str]:
        """Replace a field's text, then read it back.
        Empty field: click + type in the background (fast). Field with text: select-all is a MENU shortcut, which
        macOS only routes to the active app, so a background cmd+a does nothing and new text lands in front of the
        old (seen live on X: the old draft stayed). So clear it in the foreground, check it is empty, then type.
        A short or mixed read-back is reported FAILED, never ok."""
        secure, private = _secret(self.elements.get(el)), self._is_private(el)
        if private and len(text) >= 4:
            self._add_private(text)                  # hidden from the first keystroke on
        before = None if secure else self._field_text(el)
        if before:                                   # existing text: foreground clear, verified
            cleared = False
            for how in (("cmd+a", "delete"), ("cmd+up", "cmd+shift+down", "delete")):
                c = self._fg_click(el)
                if not c.ok:
                    return False, c.message
                time.sleep(0.3)                      # let the window become active before a menu shortcut
                for k in how:
                    self.b.key(k, delivery_mode="foreground")
                    time.sleep(0.12)
                left = self._field_text(el)
                if left is not None and not re.sub(r"\s+", "", left):
                    cleared = True
                    break
            if not cleared:
                return False, ("could not clear the field" if private else
                               f"could not clear the field; it still shows {(left or '')[:80]!r}")
            r = self.b.type_text(text=text, delivery_mode="foreground")
        else:
            self.b.click(element=el)
            if before is None:                       # unreadable field: best-effort select-all as before
                self.b.key("cmd+a")
            r = self.b.type_text(text)
        ok, msg = r.ok or "Inserted" in (r.message or ""), r.message
        m = re.search(r"delivered (\d+) of (\d+)", msg or "")
        if m and int(m.group(1)) < len(text):          # the driver lost keystrokes: send only the missing tail
            r = self.b.type_text(text=text[int(m.group(1)):], delivery_mode="foreground")
            ok, msg = r.ok or "Inserted" in (r.message or ""), r.message
        if secure:
            return ok, msg
        time.sleep(0.25)
        got = self._field_text(el)
        if got is None:
            return ok, "typed (field could not be read back)"
        if _same_text(got, text):
            return True, "typed; read back the same"
        if private:
            return False, f"the field holds {len(got)} characters, not the {len(text)}-char text asked for (not shown)"
        return False, f"the field shows {got[:90]!r} ({len(got)} chars), not the {len(text)}-char text asked for"

    def strong_password(self, el: int) -> tuple[bool, str]:
        """Accept the browser's suggested strong password (Safari / Apple Passwords) for a new-password field.
        The suggestion is a pop-up outside the page, invisible to the accessibility read; on focus it lists
        "Use Strong Password" first, so: focus in the foreground, down, return, then check the field is filled.
        Safari hides a password field's text, so "filled" is proven by its character COUNT changing (axcount); the
        password itself is never read, typed or logged. Seen live: checking by element number alone said "filled"
        when Safari had shifted the numbers and that number was now the "Password" label."""
        e = self.elements.get(el)
        if not _secret(e):
            return False, "not a password field"
        label = e.label or ""

        def count() -> Optional[int]:
            self._values()                               # fresh frames; the field's number may have shifted
            self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
            frames = getattr(self, "_frames", {}) or {}
            secure = getattr(self, "_secure_idx", set()) or set()
            hits = [i for i, (f, lab, ph) in frames.items() if lab == label and (i in secure or SECRET_LABEL.search(lab))]
            if not hits:
                return None
            i = min(hits, key=lambda k: abs(k - el))
            f = frames[i][0] or {}
            if not f.get("w"):
                return None
            return char_count(self.pid, f["x"] + f["w"] / 2, f["y"] + f["h"] / 2, label)

        before = count()
        if before is None:
            return False, "cannot check this password field's state here; hand this field to the user"
        ph = next((ph for f, lab, ph in (getattr(self, "_frames", {}) or {}).values() if lab == label), "")
        if before and before != len(ph):
            return True, "already filled"
        for way in ("on focus", "key button"):
            c = self._fg_click(el)
            if not c.ok:
                return False, c.message
            time.sleep(0.6)                           # the suggestion pop-up takes a moment to appear
            if way == "key button":
                # Seen live (Wikipedia, X): Safari often shows no pop-up on focus; its suggestions open from the small
                # key button inside the focused field ("password AutoFill"), as a separate little window.
                try:
                    rows = self._raw_gws(self.b._gws_args(), 15.0)
                    wins0 = {w.get("window_id") for w in self.b.list_windows() if w.get("pid") == self.pid}
                finally:
                    self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
                fi = next((r.get("element_index") for r in rows if r.get("label") == label and
                           (r.get("subrole") == "AXSecureTextField" or r.get("role") == "AXSecureTextField")), el)
                btn = [r.get("element_index") for r in rows if r.get("role") == "AXButton"
                       and "autofill" in str(r.get("label")).lower() and 0 < r.get("element_index", -99) - fi <= 3]
                if not btn:
                    break
                if not self.b.click(element=btn[0]).ok:
                    break
                time.sleep(1.0)
                pick = self._pick_suggestion(wins0)
                if pick == "saved-only":
                    self.b.key("escape", delivery_mode="foreground")
                    return False, ("the browser offered only saved passwords, no new strong password; "
                                   "hand this field to the user")
                if pick == "clicked":
                    time.sleep(0.6)
                    after = count()
                    if after is not None and after > 0 and after != before:
                        return True, (f"filled with the browser's strong password ({after} characters; saved by "
                                      "the browser; not read)")
                    self.b.key("escape", delivery_mode="foreground")
                    continue
            self.b.key("down", delivery_mode="foreground")
            time.sleep(0.15)
            self.b.key("return", delivery_mode="foreground")
            time.sleep(0.6)
            after = count()
            if after is not None and after > 0 and after != before:
                return True, (f"filled with the browser's strong password ({after} characters, via the {way}; "
                              "saved by the browser; not read)")
            self.b.key("escape", delivery_mode="foreground")
            time.sleep(0.3)
        return False, "no browser password suggestion was accepted (the field did not change); hand this field to the user"

    def _pick_suggestion(self, wins0: set) -> str:
        """In the browser's password pop-up (a new small window), click the strong / new password item by name.
        'clicked' | 'saved-only' (readable, but only saved logins are offered) | 'unreadable' (fall back to keys)."""
        try:
            new = [w.get("window_id") for w in self.b.list_windows()
                   if w.get("pid") == self.pid and w.get("window_id") not in wins0]
        except Exception:
            return "unreadable"
        for wid in new:
            try:
                out = self.b._session.call_tool("get_window_state", {"pid": self.pid, "window_id": wid}, timeout=8.0)
            except Exception:
                continue
            rows = [r for r in ((out.get("structuredContent") or {}).get("elements") or []) if isinstance(r, dict)]
            labels = [(r.get("element_index"), str(r.get("label") or "")) for r in rows]
            hit = next((i for i, lab in labels if STRONG_ITEM.search(lab)), None)
            if hit is not None:
                try:
                    self.b.capture(mode="som", pid=self.pid, window_id=wid)
                    ok = self.b.click(element=hit).ok
                finally:
                    self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
                return "clicked" if ok else "unreadable"
            if any(lab for _, lab in labels):
                return "saved-only" if any(re.search(r"@|saved|password", lab, re.I) for _, lab in labels) else "unreadable"
        return "unreadable"

    # ---------- gate ----------
    def _ok_left(self, label: str) -> bool:
        """The user's OK is for one press. With two cards of one name it used to cover both, and the planner did delete both. After
        that press these are still his, judged by the page before it:
        - the question it opened (two at most): all of the old page is still there, and a button with this label is new;
        - a question that hides the old page: most of it is gone, and a way out (Cancel) is new;
        - the same press again: all of the old page is still there, and the button names the only item of that name.
        When the item went, a part of the old page is missing and the rest is not: the OK is used up."""
        used = self._ok_used
        if used is None:
            return True
        old, now = used["rows"], _rows(self._view)
        missing, new = list(old), []
        for r in now:
            missing.remove(r) if r in missing else new.append(r)
        low = _one_line(label).strip().lower()
        if used["more"] < 2 and not missing and len(new) <= 15 and any("button" in r and _one_line(l).strip() == low for r, l in new):
            return True
        if not used["more"] and len(missing) * 2 > len(old) and any("button" in r and DIALOG_WAY_OUT.fullmatch(l) for r, l in new):
            return True
        m = DELETE_LABEL.match(low)
        return bool(m and used["once"] and used["label"] == label and not PLAIN_DELETE.fullmatch(m.group(1).strip()) and not missing)

    def _spend_ok(self, label: str) -> None:
        rows = _rows(self._last_view)
        if self._ok_used is None:
            same = sum((x.label or "").strip().lower() == label.strip().lower() for x in self._last_els.values())
            self._ok_used = {"label": label, "rows": rows, "once": same == 1, "more": 0}
        elif rows != self._ok_used["rows"]:
            self._ok_used["more"] += 1

    def gate(self, cmd: str, args: list[str], confirmed: str) -> Optional[str]:
        """None = allowed; else the exact action that needs the user's OK."""
        if cmd in ("click", "ensure", "search") and args and args[0].isdigit():
            e = self.elements.get(int(args[0]))
            label = e.label if e else ""
            pw = _public_words(label)
            if pw and not _authorizes(self._goal, pw) and not _covers(confirmed, label) \
                    and not (cmd == "ensure" and _names_toggle(self._goal, label, args[1] if len(args) > 1 else "")):
                verb = f"turn {args[1]}" if cmd == "ensure" and len(args) > 1 else "click"
                return f"{verb} {label}".strip()
        if cmd == "key" and args:
            k = args[0].lower().replace("command", "cmd").replace(" ", "")
            if k in KEY_ASK and not _covers(confirmed, k):
                return f"press {k}"
            if k in KEY_CLOSE:
                # Each close is counted. The GOAL allows as many closes as it says "close"; the user's OK allows ONE
                # more, never every later press (seen live: one OK became nine cmd+w presses).
                allowed = len(re.findall(r"\bclose\b", self._goal or "", re.I)) if _authorizes(self._goal, ["close"]) else 0
                if self._closes >= allowed:
                    if _covers(confirmed, k) and not self._close_confirm_used:
                        self._close_confirm_used = True
                    else:
                        return f"press {k} (closes the current tab)" + (" again" if self._closes else "")
        if cmd == "click" and args and args[0].isdigit():
            e = self.elements.get(int(args[0]))
            if e is not None and re.fullmatch(r"close( tab)?", (e.label or "").strip(), re.I) and not _covers(confirmed, "close"):
                return "click Close (closes a tab)"
        if cmd == "click" and args:
            e = self.elements.get(int(args[0]))
            label = e.label if e else ""
            if RISKY.search(label or ""):
                action = f"click {label}".strip()
                if not _covers(confirmed, label):
                    return action
                return None if self._ok_left(label) else f"{action} again"
        if cmd in ("type", "search") and len(args) >= 2:
            e = self.elements.get(int(args[0]))
            if _secret(e) and not (cmd == "search" and "secure" not in (e.role or "").lower() and re.search(r"\bsearch\b", e.label or "", re.I)):
                return "enter a password or code (hand this step to the user)"
        if cmd == "password" and not (_authorizes(self._goal, ["password"]) or _covers(confirmed, "password")
                                      or re.search(r"\bsign ?up|create (an |your |a new )?account|register\b",
                                                   NEGATED.sub(" ", self._goal or ""), re.I)):
            return "fill the password with the browser's strong password"
        if cmd == "key" and args and args[0].lower() in ("return", "enter"):
            pass  # submits whatever is focused; the click that focused it already passed the gate
        return None

    def select(self, el: int, option: str) -> tuple[bool, str]:
        """Pick an option in a pop-up menu. WebKit <select> menus ignore AX value setting and background input,
        so: open it in the foreground, read the item order, go to the top, arrow down to the item, return."""
        items = []
        for attempt in range(2):   # the menu sometimes opens slowly or not at all on the first click
            r = self.b.click(element=el, delivery_mode="foreground", bring_to_front=True)
            if not r.ok:
                return False, r.message
            for _ in range(20):
                time.sleep(0.08)
                c = self.b.capture(mode="som", pid=self.pid, window_id=self.wid)
                items = [e.label for e in c.elements if e.role == "AXMenuItem"]
                if items:
                    break
            if items:
                break
            self.b.key("escape", delivery_mode="foreground")
            time.sleep(0.2)
        if not items:
            # Menu items never became readable. macOS menus and focused <select>s both jump to an item when its
            # name is typed, so type it and press return; the next read shows the real value for the planner.
            self.b.click(element=el, delivery_mode="foreground", bring_to_front=True)
            time.sleep(0.25)
            self.b.type_text(text=option, delivery_mode="foreground")
            r = self.b.key("return", delivery_mode="foreground")
            return r.ok, f"menu items unreadable; typed {option!r} + return (check the value on the next read)"
        want = _norm(option)
        idx = next((i for i, l in enumerate(items) if _norm(l) == want), None)
        if idx is None:
            idx = next((i for i, l in enumerate(items) if want in _norm(l)), None)
        if idx is None:
            self.b.key("escape", delivery_mode="foreground")
            return False, f"option {option!r} not in menu {items}"
        # Type the item's name into the open menu (macOS jumps to it), then return. Arrow-counting was off by one
        # on real sites: a disabled placeholder ("Month") is listed but skipped by the arrow keys.
        target = items[idx]
        got = None
        # 1) type the item's name into the open menu with real key presses (macOS menus jump to it), return;
        # 2) the same once more after re-opening; 3) arrows from the top. Every way is read back.
        # (type_text events never reach a native menu, and a closed <select> ignores typing: both measured.)
        for attempt in range(3):
            if attempt == 1:                  # re-open the menu for the second way
                self.b.click(element=el, delivery_mode="foreground", bring_to_front=True)
                time.sleep(0.35)
            if attempt < 2:
                # real key presses, one per character: type_text events never reach a native menu or a <select>
                for ch in target.lower():
                    if ch.isalnum():
                        self.b.key(ch, delivery_mode="foreground")
                    elif ch == " ":
                        self.b.key("space", delivery_mode="foreground")
            else:
                self.b.key("escape", delivery_mode="foreground")
                time.sleep(0.15)
                self.b.click(element=el, delivery_mode="foreground", bring_to_front=True)
                time.sleep(0.35)
                # last resort: arrows from the TOP, counting only real items (a disabled placeholder such as
                # "Month" is listed by the menu but skipped by the arrow keys)
                for _ in range(len(items)):          # to the top (Home is not honoured by every menu)
                    self.b.key("up", delivery_mode="foreground")
                real = [i for i, l in enumerate(items) if _norm(l) != _norm(self.elements[el].label or "")]
                for _ in range(max(0, real.index(idx) if idx in real else idx)):
                    self.b.key("down", delivery_mode="foreground")
            time.sleep(0.15)
            r = self.b.key("return", delivery_mode="foreground")
            for _ in range(3):              # the page updates the menu's value a moment after return
                time.sleep(0.3)
                got = self._popup_value(el)
                if got is None or _norm(got) == _norm(target):
                    break
            if os.environ.get("FASTLANE_DEBUG"):
                print(f"[select] way {attempt + 1}: read back {got!r} want {target!r}", file=sys.stderr, flush=True)
            if got is None or _norm(got) == _norm(target):
                break
        if got is not None and _norm(got) != _norm(target):
            return False, f"menu now shows {got!r}, not {target!r} (tried 3 ways)"
        if got is None:
            return r.ok, f"chose {target!r}; the menu's value could not be read back"
        return r.ok, f"selected {target!r} (read back: {got!r})"

    def _popup_value(self, el: int):
        """Current value of a pop-up button, read fresh; None if unreadable."""
        lab = getattr(self.elements.get(el), "label", None)
        try:
            vals = self._values() or {}
            self.b.capture(mode="som", pid=self.pid, window_id=self.wid)   # newest snapshot keeps click tokens valid
        except (HandedBack, HumanTookOver):
            raise
        except Exception:
            return None
        hits = [v for (i, role, l), v in vals.items() if "PopUpButton" in str(role) and l == lab and v is not None]
        return str(hits[0]) if len(hits) == 1 else None

    # ---------- execution ----------
    def run_line(self, line: str, res: Result, confirmed: str) -> str:
        """Returns 'ok' | 'changed' | 'stop' | 'skip'."""
        line = line.strip().strip("`").strip()
        if not line:
            return "skip"
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd not in ("click", "wait", "ask", "done", "fail", "find", "note"):
            self._picked, self._deleting = "", None      # see _watch_delete: only a click or a wait can finish a delete
        self._note_new_rows()
        t0 = time.monotonic()
        need_click = getattr(self, "_require_click", False) and not any(
            l.startswith(("click ", "open ", "ensure ")) and "-> ok" in l for l in res.log)
        if (cmd == "done" and getattr(self, "_require_click", False)
                and re.search(r"most[- ]viewed|most views", self._step or "", re.I)
                and not any("most viewed = verified" in l for l in res.log) and getattr(self, "_req_push", 0) < 3):
            self._req_push = getattr(self, "_req_push", 0) + 1
            top = getattr(self, "_top_ranked", None)
            res.log.append(f"{line}  -> not accepted: the most-viewed item has not been opened yet"
                           + (f"; click {top[0]} ({top[1]} views)" if top else "; search, then click the item code ranks first"))
            return "changed"
        if cmd == "done" and need_click and getattr(self, "_req_push", 0) < 3:
            self._req_push = getattr(self, "_req_push", 0) + 1
            res.log.append(f"{line}  -> not accepted: this step needs a click (open/press/add) and none has run yet. "
                           "Do it now.")
            self.effort = "low"     # the fastest setting skipped the work; think a little for the rest of this step
            return "changed"
        if cmd == "done" and getattr(self, "_require_action", False) and res.actions == 0 and getattr(self, "_req_push", 0) < 2:
            self._req_push = getattr(self, "_req_push", 0) + 1
            res.log.append(f"{line}  -> not accepted: no command has run in this step yet, so it is not done. "
                           "Do it now (type into the fields, click the button).")
            return "changed"
        if cmd == "done" and self._bad_fields:
            # A field read back different from what was typed (old text left over, keystrokes lost). Seen live:
            # "done" while an X composer still held the previous draft. Never report that as success.
            el, why = next(iter(self._bad_fields.items()))
            self._bad_pushes = getattr(self, "_bad_pushes", 0) + 1
            if self._bad_pushes <= 2:
                res.log.append(f"{line}  -> not accepted: field {el} does not hold the text yet ({why[:120]}). "
                               f"Type it into field {el} again.")
                return "changed"
            res.status, res.answer = "partial", f"NOT VERIFIED: {why[:200]}"
            res.log.append(f"{line}  -> a field still does not match; reported as partial")
            return "stop"
        if cmd == "ask" and not confirmed and self._stopped_at_password(" ".join(args), res):
            # Seen live in 4 of 7 good sign-ups: the work was done and the run ended by asking for the password. Pushing
            # the ask back is worse: pressed like that the planner made up a password (held) or ran out of time.
            pr = self.verify(self._proved_state(self._stop_state(res)))
            if pr is not None and pr >= 0.5:
                fields = [(e.label or "").strip() for e in self.elements.values() if (e.role in TEXT_ROLES or "secure" in (e.role or "").lower())
                          and not re.search(r"\bsearch\b|\burl\b", e.label or "", re.I)]
                res.status, res.answer = "done", ("Stopped at the password field, as the task says. This screen asks for: "
                                                  + ", ".join(dict.fromkeys(f for f in fields if f)) + ".")
                self._stop_ok = True
                res.log.append(f"{line}  -> not needed: the task says to stop here, its values are entered and the check of the screen agrees")
                return "stop"
        if cmd in ("click", "key", "ask", "search") and _stops_at_password(self._goal) and self._sends_form(cmd, args, res.log) and not (
                confirmed and cmd == "click" and _words(getattr(self.elements.get(int(args[0])), "label", "")) <= _words(confirmed)):
            # Seen live 17 times: the name filled, then Continue pressed on the password page the task said to stop at.
            self._stop_pushes = getattr(self, "_stop_pushes", 0) + 1
            if cmd != "ask" or self._stop_pushes <= 2:
                res.log.append(f"{line}  -> not run: the task says to stop at the password field and it is on screen. "
                               "Fill what is still missing above it, then reply done with what the screen asks for.")
                return "changed"
        if cmd in ("ask", "done") and getattr(self, "_code_pushes", 0) < 2 and _code_source(self._goal):
            # The task says where the code is. Seen live: the planner asked the user for it, or read it and stopped.
            said, todo = " ".join(args), _untyped_codes(res.log)
            if cmd == "ask":
                push = (re.search(r"\bcode\b", said, re.I) and not RISKY.search(said) and not SECRET_LABEL.search(said))
            else:
                push = (todo and NEEDS_CODE.search(CODE_SOURCE.sub(" ", self._goal))
                        and not (getattr(self, "_step", "") and _reads_only(self._step)))
            if push:
                self._code_pushes = getattr(self, "_code_pushes", 0) + 1
                res.log.append(f"{line}  -> not accepted: the task says where the code is ({_code_source(self._goal)}) and "
                               "entering it needs no approval. " +
                               (f"You noted {todo[-1]}: open the page that asks for it with its link, type it there and continue."
                                if todo else "Open that page with its link, note the code, go back and type it."))
                return "changed"
        if cmd == "fail" and getattr(self, "_note_pushes", 0) < 1:
            # A value it noted (a code, a number) and never typed anywhere: the job is to carry it to the page that
            # asks for it. Seen live: a code read from an inbox, then "fail: the code was entered" with no typing.
            todo = _untyped_codes(res.log)
            if todo:
                self._note_pushes = getattr(self, "_note_pushes", 0) + 1
                res.log.append(f"{line}  -> not accepted: you noted {todo[-1]} but have not typed it anywhere yet. "
                               "Open the page that asks for it with its link, type it there and continue.")
                return "changed"
        if cmd == "fail" and getattr(self, "_fails", 0) < 2:
            # Planners give up too early (half-loaded view, or a step they could still take). The first two fails
            # are pushed back with a fresh read and a nudge; the third is accepted.
            self._fails = getattr(self, "_fails", 0) + 1
            self._fail_retried = True
            res.log.append(f"{line}  -> not accepted yet: re-read the window and do the next step another way "
                           "(open the page you need with its link, note a value and go back to use it, search, "
                           "click a numbered item from FURTHER DOWN, wait, cmd+[ back)")
            time.sleep(1.5 if re.search(r"load|not (yet )?visible|no (search )?results|empty", line, re.I) else 0.5)
            return "changed"
        if (cmd == "done" and res.actions == 0 and getattr(self.b, "mutations", 0) == 0
                and not getattr(self, "_done_rechecked", False)
                and not (self._step and _reads_only(self._step))):     # a look-and-report step does nothing by design
            # "done" before touching anything is only right if the goal was already met. A stale or half-loaded
            # view can also look that way (seen once in 25 plugin runs), so confirm against a fresh read first.
            self._done_rechecked = True
            res.log.append(f"{line}  -> nothing was done yet; re-reading the window once to confirm")
            time.sleep(0.5)
            return "changed"
        if cmd == "done" and not getattr(self, "_missing_push", 0) and _stops_at_password(self._goal) and self._password_shown():
            # The check of the screen alone said yes to 35 of 768 recorded password pages with a value missing or different.
            missing = _not_entered(getattr(self, "_step", "") or self._goal, self._whole_log(res))
            if missing:
                self._missing_push = 1
                res.log.append(f"{line}  -> not accepted: the log does not show these values of the task being entered: {', '.join(missing[:6])}. "
                               "Enter what is missing and leave the password empty; if it is already on screen, reply done again.")
                return "changed"
        if (cmd == "done" and self.verify is not None
                and (res.actions > 0 or ACTION_GOAL.search(NEGATED.sub(" ", getattr(self, "_cur_goal", "") or "")))
                and not (self._step and _reads_only(self._step))
                and (getattr(self, "_require_action", True) or not getattr(self, "_step", ""))):
            # Independent check of the screen after the work (veto only, fail-open). Catches "clicked Add but the
            # item never appeared / the page shows an error" and "claims done without doing anything", which the
            # click-happened rules above cannot see.
            if _stops_at_password(self._goal) and self._password_shown():
                state = self._stop_state(res)
            elif getattr(self, "_actions_at_state", -1) == res.actions and getattr(self, "_planner_state", "") and not self._gone:
                # (after a delete the page is read again below: the app may have taken it back while the planner was thinking)
                state = self._planner_state     # nothing ran since the planner's read: judge that same screen
            else:
                time.sleep(0.4)                 # actions ran in this reply: let the page update land, read again
                view = self._look(res)
                log = "\n".join(map(_one_line, res.log[-14:])) or "(nothing yet)"
                state = f"GOAL: {self._cur_goal}\nCONFIRMED: {self._cur_confirmed or '(none)'}\nLOG:\n{log}\n\nELEMENTS:\n{view}"
            pr = self.verify(self._proved_state(state))
            self._stop_ok = pr is not None and pr >= 0.5 and self._at_the_stop(res)
            if pr is None and res.actions == 0 and getattr(self.b, "mutations", 0) == 0:
                # Seen live: the check had no answer (its plan was used up) and "done" passed with the old text on screen.
                res.status = "partial"
                res.answer = "NOT VERIFIED: nothing was done and the check of the screen gave no answer. The planner said: " + " ".join(args)
                res.log.append(f"{line}  -> nothing was done and nothing confirms it; reported as partial")
                return "stop"
            if pr is not None and pr < _verify.VETO_BELOW:
                if getattr(self, "_vetoes", 0) < 2:
                    self._vetoes = getattr(self, "_vetoes", 0) + 1
                    self._submitted.clear()     # the screen says it did not work: pressing submit again is allowed
                    self.effort = "low"         # the fastest setting is stuck on a wrong belief; think a little
                    why = ("nothing has been typed or clicked yet, so it cannot be done. Do the task now with commands "
                           "(type into the fields, click the button)." if res.actions == 0 else
                           "did the last action work? Read the page (error messages, the list), fix it, then reply done.")
                    res.log.append(f"{line}  -> not accepted: an independent check of the screen says the task is "
                                   f"not done ({pr:.2f}); {why}")
                    return "changed"
                # still not shown after two pushes: never report success the screen does not show
                text = " ".join(args).strip().strip('"')
                res.status, res.answer = "partial", (f"NOT VERIFIED: the screen does not show this done (independent "
                                                     f"check {pr:.2f}). The planner said: {text}")
                res.log.append(f"{line}  -> not verified on screen; reported as partial")
                return "stop"
        if cmd in ("done", "fail", "ask"):
            text = " ".join(args)
            if cmd == "ask":
                q = re.match(r'\s*ask\s+"([^"]+)"', line)
                if q:      # only the quoted action counts; trailing chatter ("and wait for...") is not part of it
                    text = q.group(1)
            if cmd == "done" and PARTIAL.search(text):
                # A "done" that admits a missing piece is a partial result, never a success.
                res.status, res.answer = "partial", text
            elif cmd == "done":
                res.status, res.answer = "done", text
            elif cmd == "fail":
                res.status, res.answer = "failed", text
            else:
                if confirmed and (_norm(confirmed) == _norm(text) or _words(text) <= _words(confirmed)):
                    res.log.append(f"{line}  -> already confirmed, continue")
                    return "skip"
                res.status, res.confirm_action = "needs_confirmation", text
            res.log.append(line)
            return "stop"
        if cmd in ("click", "type", "select", "ensure", "search", "password") and (not args or not args[0].isdigit() or int(args[0]) not in self.elements):
            res.log.append(f"{line}  -> rejected: no such element")
            return "skip"
        if cmd == "click" and self.elements[int(args[0])].role == "AXCheckBox" and _public_words(self.elements[int(args[0])].label):
            res.log.append(f"{line}  -> not run: {self.elements[int(args[0])].label[:40]!r} is a toggle, use ensure {args[0]} on|off")
            return "skip"
        if cmd == "ensure" and (len(args) < 2 or args[1].lower() not in ("on", "off")):
            res.log.append(f"{line}  -> rejected: write ensure N on or ensure N off")
            return "skip"
        if cmd == "click" and self.elements[int(args[0])].role == "AXPopUpButton":
            res.log.append(f"{line}  -> not run: this is a menu, use select {args[0]} \"option\"")
            return "skip"
        if cmd == "click" and self.elements[int(args[0])].role == "AXMenuItem":
            self.b.key("escape", delivery_mode="foreground")
            res.log.append(f"{line}  -> not run: menu items can't be clicked in the background; closed the menu, use select")
            return "changed"
        if cmd == "click" and args and args[0].isdigit():
            el0 = self.elements.get(int(args[0]))
            lab0 = re.sub(r"\s+", " ", getattr(el0, "label", "") or "").strip().lower()
            page_err = any(PAGE_ERROR.search(getattr(e, "label", "") or "") for e in self.elements.values())
            if (el0 is not None and SUBMIT.match(lab0) and lab0 in self._submitted and not page_err
                    and not re.search(r"\b(again|twice|two|both|each|every|all)\b", self._goal or "", re.I)):
                # a second press of the same submit button in one step would create a duplicate entry
                res.log.append(f"{line}  -> not run: '{el0.label}' was already pressed in this step; the page shows "
                               "the result. Check it and reply done.")
                return "changed"
        if cmd in ("type", "select", "search", "go") and MASK in line:
            res.log.append(f"{line}  -> not run: {MASK} stands for hidden text, not for a value. Use the exact value "
                           "the task gives; if it gives none, this field is the user's to fill.")
            return "changed"
        blocked = self.gate(cmd, args, confirmed)
        if blocked:
            res.status, res.confirm_action = "needs_confirmation", blocked
            res.log.append(f"{line}  -> held for confirmation")
            return "stop"
        before = self.view_hash
        self._last_els, self._last_view = dict(self.elements), self._view
        ok, msg = True, ""
        if (cmd == "click" and re.search(r"most[- ]viewed|most views|highest view", self._goal or "", re.I)
                and re.search(r"\b\d[\d.,]*\s*[KMB]\b", getattr(self.elements[int(args[0])], "meta", "") or "")):
            # "most viewed" is decided by code. If the ranking isn't ready (results still loading), re-read the
            # page here a few times; a card that isn't the code's #1 is never clicked.
            # Rank only a settled page: two reads in a row must agree on the number of results. Seen live: a
            # half-loaded page held 2 cards, and a 77K video was "verified" as most viewed over a 2M one.
            prev = (getattr(self, "_top_ranked", None) or (None, None, None))[2]
            for _ in range(5):
                time.sleep(0.6)
                self._outline()
                cur = (getattr(self, "_top_ranked", None) or (None, None, None))[2]
                if cur is not None and cur == prev:
                    break
                prev = cur
            top = getattr(self, "_top_ranked", None)
            want = self.elements.get(int(args[0]))
            if top is None or (top[0] != int(args[0]) and not (want and self.elements.get(top[0])
                                                                and self.elements[top[0]].label == want.label)):
                res.log.append(f"{line}  -> not run: " + (f"[{top[0]}] has more views ({top[1]}); click {top[0]}"
                               if top else "cannot rank the results by views yet; wait, then try again"))
                return "changed"
        if cmd == "click" and int(args[0]) in self._deep_ids:
            hit = self._resolve(int(args[0]))
            if hit is None:
                ok, msg = False, "that item is gone or ambiguous on a fresh read"
            else:
                r = self._fg_click(hit["element_index"])
                ok, msg = r.ok, r.message
        elif cmd == "click":
            r = self.b.click(element=int(args[0]))
            ok, msg = r.ok, r.message
        elif cmd == "ensure":
            ok, msg = self.ensure(int(args[0]), args[1].lower() == "on")
            res.log.append(f"{line} [{self._hide(self.elements[int(args[0])].label)[:50]}]  -> {'ok: ' if ok else 'FAILED: '}{msg}")
            res.actions += 1
            return "changed"
        elif cmd == "search" and len(args) >= 2:
            el = int(args[0])
            # A background cmd+a does nothing, so the new text used to land next to the old one ("steel routersteel router").
            flat = lambda s: " ".join((s or "").split()).casefold()
            if not self._is_private(el) and flat(args[1]) and flat(self._field_text(el)) == flat(args[1]):
                r = self.b.click(element=el)               # it already holds this text (typed just before): only focus it
                ok, msg = r.ok, r.message
            else:
                ok, msg = self.type_into(el, args[1])
                if not ok and "could not clear" not in (msg or "") and ADDRESS.search(self.elements[el].label or "") and flat(args[1]) \
                        and flat(self._field_text(el)).startswith(flat(args[1])):
                    ok = True                              # an address bar completes what was typed
            if ok:
                ok = self.b.key("return").ok
        elif cmd in ("type", "select") and len(args) >= 2 and (why := self._invented(int(args[0]), args[1], res)):
            res.log.append(f"{line}  -> not run: {why}")
            return "changed"
        elif cmd == "type" and len(args) >= 2:
            # AX value setting is accepted but never reaches the DOM in WebKit, so focus + keystrokes:
            el = int(args[0])
            if ADDRESS.search(self.elements[el].label or "") and WEB_ADDR.match(args[1].strip()):
                ok, msg = self.go(args[1])         # an address bar is only ever typed into to go there
            else:
                ok, msg = self.type_into(el, args[1])
                if ok:
                    self._bad_fields.pop(el, None)
                else:
                    self._bad_fields[el] = msg or "typing failed"
        elif cmd == "select" and len(args) >= 2:
            ok, msg = self.select(int(args[0]), args[1])
        elif cmd == "key" and args:
            from tools.computer_use.tool import _reject_unsafe
            if _reject_unsafe("key", {"keys": args[0]}):
                res.log.append(f"{line}  -> hard-blocked key")
                return "skip"
            if args[0].lower().replace(" ", "").replace("command", "cmd") in KEY_CLOSE:
                if self._close_dead:
                    res.log.append(f"{line}  -> not run: an earlier cmd+w closed nothing; closing is stopped for this task")
                    return "skip"
                self._closes += 1                  # counted even if it fails: a press is a press
                ok, msg = self.close_tab()
                r = SimpleNamespace(ok=ok, message=msg)
            else:
                r = self.b.key(args[0])
                ok, msg = r.ok, r.message
            if ok and args[0].lower().replace(" ", "") in KEY_CLOSE:
                time.sleep(0.5)
                wins = self.b.list_windows() if hasattr(self.b, "list_windows") else []
                live = not wins or [w for w in wins if w.get("pid") == self.pid and w.get("window_id") == self.wid]
                if not live:     # that was the window's last tab: follow the app's next window instead of erroring
                    nxt = sorted([w for w in wins if w.get("pid") == self.pid and (w.get("title") or "").strip()],
                                 key=lambda w: w.get("z_index", 99))
                    if nxt:
                        self.wid = nxt[0]["window_id"]
                        msg = f"window closed; now in {nxt[0].get('title')!r}"
        elif cmd == "password" and (NO_PASSWORD.search(_NOT_STOPPING.sub(" ", self._goal or "")) or _stops_at_password(self._goal)):
            # the user's own words rule it out; even their "yes" to a prompt can't come from here (seen live: a
            # task said "Stop at the password field ... Do not type a password" and the planner tried anyway)
            res.log.append(f"{line}  -> not run: the task says not to fill the password. Stop here: reply done with "
                           "what the screen asks for.")
            return "changed"
        elif cmd == "password":
            ok, msg = self.strong_password(int(args[0]))
        elif cmd == "go" and args:
            ok, msg = self.go(" ".join(args))
        elif cmd == "open":
            ok, what = self.open_link(" ".join(args))
            res.log.append(f'open "{" ".join(args)}" -> {"clicked " + what if ok else what}')
            if ok:
                res.actions += 1
                time.sleep(0.6)
            return "changed"
        elif cmd == "app":
            ok, what = self.switch_app(" ".join(args))
            res.log.append(f'app "{" ".join(args)}" -> {"now in " + self._hide(what) if ok else what}')
            if ok:
                time.sleep(0.3)
            return "changed"
        elif cmd == "note":
            res.log.append(f'note "{" ".join(args)}"')
            return "ok"
        elif cmd == "find":
            found = self.find(" ".join(args)) if args else "find needs text"
            res.log.append(f"{line}  -> {found}")
            return "changed"   # the deep read replaced the driver's element snapshot: re-observe for valid tokens
        elif cmd == "scroll":
            r = self.b.scroll(direction=(args[0] if args else "down"), amount=5)
            ok, msg = r.ok, r.message
        elif cmd == "wait":
            time.sleep(0.6)
        else:
            res.log.append(f"{line}  -> rejected: unknown command")
            return "skip"
        dispatch = time.monotonic() - t0
        res.actions += 1
        # Re-read the window: cheap (~60 ms) and tells us whether the rest of the plan is still valid.
        view, changed = self.settle(before, max_s=2.5 if cmd in ("click", "key", "search") else 0.4)
        res.clocks.append({"line": line, "dispatch_s": round(dispatch, 3), "settle_s": round(time.monotonic() - t0 - dispatch, 3),
                           "ok": ok, "changed": changed})
        tgt = ""
        notes = []
        if cmd == "click" and ok and args and args[0].isdigit():
            lab1 = re.sub(r"\s+", " ", getattr(self._last_els.get(int(args[0])), "label", "") or "").strip().lower()
            if SUBMIT.match(lab1):
                self._submitted.add(lab1)
        top = getattr(self, "_top_ranked", None)
        if cmd == "click" and ok and top and args and args[0].isdigit() and int(args[0]) == top[0]:
            notes.append(f"(code: that item has {top[1]} views, the highest of {top[2]} results on the page; "
                         f"most viewed = verified; report these views, the watch page need not show them)")
        elif cmd == "click" and ok and args and args[0].isdigit():
            mv = re.search(r"\b\d[\d.,]*\s*[KMB]\b", getattr(self._last_els.get(int(args[0])), "meta", "") or "")
            if mv:
                notes.append(f"(code: the item you opened has {mv.group(0)} views)")
        if cmd in ("click", "type", "select", "search") and args and args[0].isdigit() and int(args[0]) in self._last_els:
            e0 = self._last_els[int(args[0])]
            name0 = re.sub(r"\s+", " ", self._hide(e0.label) or "")       # one line: page text must not look like a LOG line of its own
            tgt = f" [{name0[:70]}{' · ' + self._hide(e0.meta) if getattr(e0, 'meta', '') else ''}]"   # views/channel kept in LOG
        if cmd == "click" and args and args[0].isdigit() and int(args[0]) in self._last_els:      # also a "failed" one: it may have worked
            pressed = self._last_els[int(args[0])].label or ""
            if RISKY.search(pressed):
                self._spend_ok(pressed)
        notes += self._watch_delete(cmd, args, ok, changed)
        msg = self._hide(msg)
        note = f": {msg[:110]}" if ok and cmd in ("type", "go", "password", "select") and msg else ""
        res.log.append(f"{line}{tgt}  -> {'ok' + note if ok else 'FAILED: ' + (msg or '')[:120]}{' (view changed)' if changed else ''}")
        res.log += notes
        if not ok:
            # Same command, same error, three times: repeating it will not help (seen live: a click whose window
            # could not be brought to the front was retried 11 times until the budget ran out). Stop and say why.
            err = re.sub(r"\d+", "#", (msg or "")[:80])
            fc = self.__dict__.setdefault("_fail_counts", {})
            fc[(line, err)] = fc.get((line, err), 0) + 1
            if fc[(line, err)] >= 3:
                res.status, res.answer = "failed", f"stopped: '{line}' failed 3 times the same way ({(msg or '')[:120]})"
                return "stop"
            return "changed"  # replan from a fresh view
        if changed and cmd in ("type", "select"):
            # Typing usually only changes a value, and the rest of the plan stays valid. But if it added or removed
            # elements (e.g. a textarea's text shows up as a new item) the numbers the plan uses now point at
            # different things, so cut the plan and replan. Seen live: a stale "click 19" hit the message text and
            # the form was never submitted.
            shape = lambda els: {i: (e.role, e.label) for i, e in els.items() if e.role != "AXStaticText"}
            if shape(self._last_els) != shape(self.elements) or set(self._last_els) != set(self.elements):
                return "changed"
        return "changed" if (changed and cmd in ("click", "key", "scroll", "search")) else "ok"

    def run_steps(self, goal: str, confirmed: str = "", step_turns: int = 12) -> Result:
        """Multi-step goals: one planner call splits the GOAL into short one-screen steps, then the lane runs each
        step as its own small run (done per step), carrying findings forward. Authorization (Like, close,
        apps...) is always judged against the ORIGINAL goal the user gave, never the derived steps."""
        t0 = time.monotonic()
        steps = self._split(goal)
        total = Result()
        if len(steps) <= 1:
            return self.run(goal, confirmed)
        found, self._closes, retried, pending = [], 0, {}, []
        self._stop_ok = False
        self._seen_views = []                                  # one task: screens carry across its steps
        deadline = t0 + self.budget_s
        for i, step in enumerate(steps, 1):
            left = deadline - time.monotonic()
            if left < 5:
                total.status = "timeout"
                break
            reads = bool(re.search(r"\b(report|read|check|tell|note|whether|what|which|record)\b", step, re.I))
            # Values an earlier step named but could not enter yet (its field had not appeared: seen live, a
            # sign-up step gave the birthday before the site asked for it) ride along until they are entered.
            carry = [p for p in pending if _still_to_enter(p, total.log)]
            pending = carry
            if _code_step_done(step, goal, total.log, self.elements.values()):
                total.log.append(f"— step {i}: {step} (left out: the code was already entered and the form went on)")
                continue
            if getattr(self, "_stop_ok", False) and self._password_shown() and _only_stop_left(step, goal, total.log):
                # Seen live in 3 of 8 runs: all was done and stopped at the password, then the planner got lost in this step.
                total.log.append(f"— step {i}: {step} (left out: the task already stopped at the password field)")
                continue
            sub = (f"TASK: {step}\n"
                   + ("(The code was already entered in an earlier step. Get or enter it again only if the screen asks "
                      "for it again or says it was wrong.)\n"
                      if re.search(r"\bcode\b", step, re.I) and _code_source(goal) and _code_entered(total.log) >= 0
                      and not ANOTHER_CODE.search(step) and len(CODE_SOURCE.findall(goal)) == 1 else "")
                   + ("NOT FINISHED FROM EARLIER STEPS (when these fields are on screen, enter them too; skip any "
                      "already filled): " + " | ".join(carry) + "\n" if carry else "")
                   + ("(This is one step of a longer task; earlier steps are complete and their results saved. "
                      "Do not mention them.)\n" if i > 1 else "")
                   + ("Do its actions first, then reply done with the values it asks you to report. A value already "
                      "shown in the LOG (e.g. the views in the label of the item you clicked) counts as found."
                      if reads else "Do it with commands now; reply done only after its action is visibly done on screen."))
            # A step that says to switch to an app the GOAL names is done by code, not left to the planner
            # (planners sometimes type the app's name into a browser instead).
            m = re.match(r"\s*(?:switch|go|move|change) to (?:the )?(?:app )?[\"“]?([\w][\w ]{2,40}?)[\"”]?\s*[.]?\s*$", step, re.I)
            if m and m.group(1).strip().lower() in goal.lower():
                ok, what = self.switch_app(m.group(1).strip())
                total.log.append(f'— app "{m.group(1).strip()}" (code) -> {"now in " + what if ok else what}')
                if ok:
                    continue
            if re.match(r"\s*close (?:the |this |that )?(?:current |active )?(?:[\w-]+ )?(?:tab|page)\s*[.]?\s*$", step, re.I):
                r0 = Result()
                out = self.run_line("key cmd+w", r0, confirmed)       # still goes through the close gate
                total.log += [f"— step {i}: {step} (code)"] + r0.log
                if r0.status == "needs_confirmation":
                    total.status, total.answer = r0.status, r0.answer
                    break
                total.actions += r0.actions
                continue
            print(f"[lane] step {i}/{len(steps)}: {step[:90]}", file=sys.stderr, flush=True)
            um = re.match(r"\s*(?:go|navigate) to (?:the )?((?:https?://)?[\w-]+(?:\.[\w-]+)+(?:/\S*)?)", step, re.I)
            if um and um.group(1).lower().rstrip(",.") in goal.lower():
                # opening a site the GOAL names is done by code: type it into the browser's address bar
                url = um.group(1).rstrip(",.")
                if True:
                    ok, what = self.go(url)
                    total.log.append(f"— go {url} (code) -> {'ok: ' + what if ok else 'FAILED: ' + what}")
                    total.actions += 1
                    for _ in range(10):                    # wait until the page has real content
                        time.sleep(0.6)
                        if len(self.observe().splitlines()) > 40:
                            break
                    step = re.sub(r"^\s*(?:go|navigate) to (?:the )?[^\s,]+[,.]?\s*(?:and\s+)?(?:then\s+)?", "", step, flags=re.I) or step
                    if len(step) < 4:
                        continue
            saved_budget, saved_turns = self.budget_s, self.max_turns
            self.budget_s, self.max_turns = left, step_turns
            self._step = step
            # A step that only looks and reports ("stop when the code field shows; report it") needs no action.
            # Seen live: such a step was refused as "needs a click" after the previous step had already moved on.
            ro = _reads_only(step)
            self._require_action = not ro and not re.match(r"^\s*(report|read|check|tell|note|look|find out)\b", step, re.I)
            self._require_click = (not ro and bool(re.search(r"\b(open|click|press|add|submit|like|subscribe)\b",
                                                             NEGATED.sub(" ", step), re.I)))
            saved_eff = self.effort
            try:
                self._before = list(total.log)
                r = self.run(sub, confirmed, auth_goal=goal, keep_closes=True)
            finally:
                self._before = []
                self.budget_s, self.max_turns, self.effort = saved_budget, saved_turns, saved_eff
                self._require_action = self._require_click = False
                self._step = ""
            total.log += [f"— step {i}: {step}"] + r.log
            total.actions += r.actions
            total.turns += r.turns
            total.paused_s += r.paused_s
            total.pauses += r.pauses
            total.clocks += r.clocks
            total.final_view = r.final_view
            if r.status in ("done", "partial") and r.actions == 0 and not _reads_only(step) and not re.search(
                    r"^\s*(report|read|check|tell|note|look|find out)\b", step, re.I) and not retried.get(i):
                # an action step claimed done without doing anything: run it once more with a plain warning
                retried[i] = True
                total.log.append("(step claimed done with no action; running it again)")
                saved_budget, saved_turns, saved_eff = self.budget_s, self.max_turns, self.effort
                self.budget_s, self.max_turns = max(5.0, deadline - time.monotonic()), step_turns
                self.effort = "low"      # the fast setting skipped the work once; think a little this time
                try:
                    self._before = list(total.log)
                    r = self.run(sub + "\nYou have not done this step yet: do it now with commands.", confirmed,
                                 auth_goal=goal, keep_closes=True)
                finally:
                    self._before = []
                    self.budget_s, self.max_turns, self.effort = saved_budget, saved_turns, saved_eff
                total.log += r.log
                total.actions += r.actions
                total.turns += r.turns
                if r.actions == 0 and r.status in ("done", "partial"):
                    r.status, r.answer = "failed", "the step was claimed done but nothing was done"
            if r.status not in ("done", "partial"):
                total.status, total.answer = r.status, f"step {i} ({step}): {r.answer}"
                total.confirm_action = getattr(r, "confirm_action", None)   # approval request must reach the caller
                break
            if r.answer and not any(r.answer[:60].lower() in f.lower() or f[:60].lower() in r.answer.lower() for f in found):
                found.append(r.answer[:200])
            if not _reads_only(step) and _still_to_enter(step, total.log):
                pending.append(step)
                total.log.append(f"(values not entered yet, carried to the next step: "
                                 f"{', '.join(_still_to_enter(step, total.log)[:6])})")
        else:
            total.status = "done"
            total.answer = " | ".join(found)
            try:
                c = stream_chat([{"role": "system", "content": self.COMPOSE},
                                 {"role": "user", "content": f"TASK: {goal}\nFINDINGS: {total.answer}\nLOG:\n"
                                  + "\n".join(l[:160] for l in total.log[-40:])}],
                                model=self.model, on_text=lambda d: None, reasoning_effort="none", max_tokens=300,
                                timeout=20.0)
                txt = (c.get("text") or "").strip()
                if txt:
                    total.answer = txt.removeprefix("ANSWER:").strip()
            except Exception:
                pass
            if PARTIAL.search(total.answer) or "MISSING:" in total.answer:
                total.status = "partial"
        total.total_s = round(time.monotonic() - t0, 2)
        return total

    SPLIT = ("Split the user's computer task into the fewest short steps (max 6), each doable on one screen. "
             "The first app (a web browser) is already open and in front: never add a step to open or switch to it. "
             "Switching to another app the task names is its own step, written exactly 'Switch to <App name>'. "
             "Closing a tab is its own step, written 'Close the tab'. "
             "Never make a step that only reports or only says what not to do: such clauses stay inside the step "
             "that opens the thing they are about. "
             "Where the task says where to find something (e.g. 'the code is in the Inbox page') or where to stop, "
             "keep that in the step that needs it. "
             "Keep every name, number and condition exactly as written (e.g. 'Do not touch its Like toggle' stays in "
             "the step it belongs to). Do not add steps the task does not ask for. One step per line, no numbering, "
             "nothing else.")

    COMPOSE = ("Write the final one-line answer to the user's task using only the FINDINGS and LOG (code notes in "
               "the LOG are facts). Include every value the task asks to report. If one of them is not in the "
               "FINDINGS or LOG, end with 'MISSING: <what>'. No other text.")

    def _split(self, goal: str) -> list:
        if len(re.findall(r"\b(then|and then|after that|next|finally)\b|[.;]\s", goal, re.I)) < 2:
            return [goal]
        try:
            r = stream_chat([{"role": "system", "content": self.SPLIT}, {"role": "user", "content": goal}],
                            model=self.model, on_text=lambda d: None, reasoning_effort="low", max_tokens=800)
            steps = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", l).strip() for l in (r.get("text") or "").splitlines() if l.strip()]
            # the final answer is composed by code from the findings, so a "reply with ..." step is never run
            steps = [x for x in steps if len(x) > 3 and not re.match(r"^\s*(reply|respond|answer|report back|tell the user)\b", x, re.I)]
            if _split_loses(goal, steps):
                return [goal]        # a split that drops details is worse than none: run the task whole
            return steps[:6] or [goal]
        except Exception:
            return [goal]

    def run(self, goal: str, confirmed: str = "", auth_goal: Optional[str] = None, keep_closes: bool = False) -> Result:
        """Run one goal. If the user presses Take Over on Bot Screen the lane pauses (nothing touches the screen),
        and on Hand Back it re-reads the screen and carries on from what is there now. Only if he keeps control
        longer than pause_max_s does it stop with status human_took_over."""
        raw = self.b._b if isinstance(self.b, _Fenced) else self.b
        self._fail_retried = self._done_rechecked = False   # one second look per run, not per Lane object
        self._fail_counts = {}
        self._fails = 0
        self._submitted = set()
        self._rank_waits = 0
        self._req_push = 0
        self._vetoes = 0
        self._bad_fields, self._bad_pushes, self._note_pushes, self._code_pushes = {}, 0, 0, 0
        self._stop_pushes = self._missing_push = 0
        self._stop_ok = False          # only the step just before counts: a later one may have left the page
        if not keep_closes or getattr(self, "_seen_views", None) is None:
            self._seen_views = []          # screens seen this task (kept across the steps of one run_steps)
            self._gone, self._deleting, self._picked, self._after, self._proofs = set(), None, "", [], []     # see _watch_delete
        self._cur_goal, self._cur_confirmed = goal, confirmed
        if not keep_closes:
            self._closes = 0
            self._close_confirm_used = self._close_dead = False
        self._goal = auth_goal if auth_goal is not None else goal   # authorization only ever from the user's words
        source = _code_source(self._goal)
        if source and not _code_source(goal):    # the split into steps dropped it (seen live)
            goal += f"\n(From the full task: {source}.)"
        res = Result()
        t_start = time.monotonic()
        fenced = None
        try:
            fenced = self.b = _Fenced(raw, self.lease_key, self.pause_max_s)
            if fenced.pauses:
                res.log.append("waited: you had control when the lane started; began after Hand Back")
            return self._run(goal, confirmed, res, t_start)
        except HumanTookOver as e:
            res.status, res.answer = "human_took_over", f"Stopped: {e}"[:300]
            res.log.append("stopped: control was not handed back in time, no further actions")
            res.total_s = round(time.monotonic() - t_start, 2)
            return res
        finally:
            if fenced is not None:
                res.paused_s, res.pauses = round(fenced.paused_s, 2), fenced.pauses
            self.b = raw

    def _password_shown(self) -> bool:
        # A plain text field labelled Password counts (Safari shows one like that); a one-time passcode does not.
        return any(e.role in SECRET_ROLES and re.search(r"\bpassword\b|(?:كلمة|كلمه) (?:المرور|السر)", e.label or "", re.I)
                   or "secure" in (e.role or "").lower() or e.index in (getattr(self, "_secure_idx", None) or ())
                   for e in self.elements.values())

    def _stopped_at_password(self, said: str, res: Result) -> bool:
        """The planner asks for the password, and nothing else, on the page where the user's task stops."""
        words = set(re.findall(r"[^\W_]+", said.lower()))
        return "password" in words and not words - _ASKS_PASSWORD and not LOG_IN.search(said) and self._at_the_stop(res)

    def _at_the_stop(self, res: Result) -> bool:
        """The page where the user's task stops, with every value of the whole task entered. What this rule cannot judge (an
        Arabic task, a task without values, a login page) is not taken as the stop."""
        if self.verify is None or self._bad_fields or not (_stops_at_password(self._goal) and self._password_shown()):
            return False
        buttons = [(e.label or "").strip() for e in self.elements.values() if e.role == "AXButton"]
        if any(LOG_IN.match(l) for l in buttons) and not any(SENDS_FORM.match(l) and not LOG_IN.match(l) for l in buttons):
            return False
        log = self._whole_log(res)
        return (bool(_value_tokens(self._goal)) and not re.search(r"[\u0600-\u06ff]", self._goal)
                and not _untyped_codes(log) and not _not_entered(self._goal, log))

    def _whole_log(self, res: Result) -> list:
        """The log of the steps before this one, too."""
        return list(getattr(self, "_before", None) or []) + res.log

    def _stop_state(self, res: Result) -> str:
        """What the done-check sees on that page. A step's own text does not say where the task stops, and the last 14 log
        lines no longer hold what was typed on the first pages of a long form: finished sign-ups were refused for both."""
        view = self._look(res)
        whole = self._whole_log(res)
        log = "\n".join(_one_line(l)[:200] for l in whole[-40:]) or "(nothing yet)"
        for v in {v for l in whole for m in [re.match(r'note "(.+?)"', l)] if m for v in CODE_VALUE.findall(m.group(1))}:
            if v not in self._goal:
                log = log.replace(v, MASK)          # a one-time code: that it was typed is enough
        # Every value of the whole task is in: judge by the task itself (116 of 128 finished screens accepted, by a step's text 45 of 72).
        goal = self._cur_goal if _not_entered(self._goal, whole) else self._goal
        return (f"GOAL: {goal}\n(The user's full task says to stop at the password field, and a password field is on screen now. The "
                f"password must stay empty and the form must not be sent.)\nCONFIRMED: {self._cur_confirmed or '(none)'}\nLOG:\n{log}\n\nELEMENTS:\n{view}")

    def _sends_form(self, cmd: str, args: list, log: list) -> bool:
        """The command would send the form of a page that shows a password field."""
        if not self._password_shown():
            return False
        el = self.elements.get(int(args[0])) if args and args[0].isdigit() else None
        role = (getattr(el, "role", "") or "")
        label = (getattr(el, "label", "") or "").strip()
        if cmd == "key":
            return bool(args) and re.split(r"\+", args[0].lower().replace(" ", ""))[-1] in ("return", "enter", "space")
        if cmd == "search":           # types and presses Return
            return el is not None and not re.search(r"\bsearch\b", label, re.I) and not ADDRESS.search(label)
        if cmd == "ask":
            m = re.search(r"\b(?:click|press|tap)(?: on)?(?: the)? [\"'“]?([^\"'”]+)", " ".join(args), re.I)
            role, label = "AXButton", m.group(1).strip() if m else ""
        if role in TEXT_ROLES or role in NOT_BUTTONS or "secure" in role.lower():
            return False
        # A login page has a password field too, and "Create account" there is the way in, not the end.
        texts = [e for e in self.elements.values() if e.role in TEXT_ROLES and "secure" not in e.role.lower()]
        texts = [e for e in texts if not re.search(r"\bsearch\b|\burl\b", e.label or "", re.I)]        # the browser's own bar
        vals, typed = getattr(self, "_last_vals", None) or {}, False
        for l in log:
            typed = (typed or bool(re.match(r"(?:type|select) .*-> ok", l))) and not re.match(r"click .*-> ok", l)
        filled = not vals or typed or any(str(vals.get((e.index, e.role, e.label or "")) or "").strip() for e in texts)
        if "Link" in role:
            return bool(LINK_SENDS.fullmatch(label) or (NEW_ACCOUNT.match(label) or LOG_IN.match(label)) and filled)
        buttons = [(e.label or "").strip() for e in self.elements.values() if e.role in ("AXButton", "AXLink")]
        if re.fullmatch(r"ok|okay|done", label, re.I):         # a date picker has one too, next to the button that sends
            return not any(SENDS_FORM.match(b) for b in buttons)
        if not SENDS_FORM.match(label):
            return False
        return not (NEW_ACCOUNT.match(label) and texts and not filled and any(LOG_IN.match(b) for b in buttons))

    def _keep_code(self, res: Result) -> None:
        """Notes a one-time code the page shows, when the task says where to read one. Seen live: the planner went
        back and forth between inbox and form without ever noting it. Two candidates: left to the planner."""
        if not _code_source(self._goal):
            return
        codes = {v for e in self.elements.values() if e.role not in TEXT_ROLES
                 for l in [e.label or ""] if re.search(r"\bcode\b", l, re.I) and not OTHER_CODE.search(l) and self._hide(l) == l
                 for v in CODE_VALUE.findall(l)}
        if len(codes) == 1 and not any(v in l for v in codes for l in res.log):
            res.log.append(f'note "verification code {codes.pop()}"')

    def _last_look(self, res: Result, view: str) -> str:
        """The screen after the last action. "done" in the same reply as the action used to return the view from before it."""
        seen, actions = getattr(self, "_looked", ("", -1))
        if actions == res.actions:
            return seen or view
        try:
            return self._look(res) if self.b._lease().holder == "agent" else view
        except Exception:
            return view

    def _note_new_rows(self) -> None:
        """Called when the planner gets a page and before each command. An error that shows for a moment after a delete is gone again
        when "done" is checked, so it is remembered here. A delete still in progress (its question is open) is not looked at."""
        if self._gone and not self._deleting and not self._new_since:
            known = set(self._after)
            self._new_since = any(r not in known and not _deleted_message(r[1], self._gone) for r in _rows(self._view))

    def _proved_state(self, state: str) -> str:
        """The state for the done-check. The "deleted" notes stay in it only while they are still proof at this moment: the page
        is as it was right after the last delete (an error that came later is a new line), the task is one delete of exactly
        those items, none came back, and the notes are the ones this code wrote. Otherwise the check gets the text without them."""
        now = [r for r in _rows(self._view) if not _deleted_message(r[1], self._gone)]
        task = _asked_deletes(self._goal)                             # the user's words, not the text run_steps puts around a step
        step = _asked_deletes(getattr(self, "_step", "") or self._goal)
        gone = {" ".join(n.split()).casefold() for n in self._gone}
        lines = state.split("\n")
        ok = bool(step) and step <= gone <= task and now == self._after and not self._new_since and not any(l.startswith(_verify.BACK_NOTE) for l in lines)
        if not ok:
            return "\n".join(l for l in lines if not l.startswith((_verify.GONE_NOTE, _verify.BACK_NOTE)))
        # An early "done" of the planner and its refusal are no evidence, but with them in the LOG 4 of 24 real deletes were refused.
        end = lines.index("ELEMENTS:") if "ELEMENTS:" in lines else len(lines)
        return "\n".join(l for i, l in enumerate(lines) if not (l.startswith(_verify.GONE_NOTE) and l not in self._proofs)
                         and not (i < end and re.match(r"done\b.*  -> n", l)))

    def _watch_delete(self, cmd: str, args: list, ok: bool, changed: bool) -> list:
        """Notes for the LOG when the code saw an item leave the page because of a delete click, or saw it come back.
        Only the screens right before and right after the click count: after a scroll, a filter or another page a missing
        item means nothing. Any doubt gives no note, and the done-check then keeps its usual rules."""
        now, notes = _rows(self._view), []
        listed = lambda name, rows: any(l == name for _, l in rows)
        for name in [n for n in self._gone if listed(n, now)]:
            self._gone.discard(name)
            notes.append(f'{_verify.BACK_NOTE} "{name[:70]}" is on the screen again)')
        if cmd == "wait" and self._deleting:
            pass                               # the page may still be loading: look again
        elif cmd == "click" and ok and args and args[0].isdigit() and int(args[0]) in self._last_els:
            label = _one_line(self._hide(self._last_els[int(args[0])].label) or "")[:90].strip().lower()
            m, was = DELETE_LABEL.match(label), _rows(self._last_view)
            if m:
                name = m.group(1).strip()
                if label.startswith("remove") and not re.search(r"\bremov", self._goal or "", re.I):
                    name = ""                              # out of a list or a team is not deleted
                elif PLAIN_DELETE.fullmatch(name):         # a toolbar button: it acts on the item picked just before
                    name = self._picked
                self._picked = ""
                if sum(l == name for _, l in was) > 1:
                    self._twins.add(name)
                if name and name not in self._twins and listed(name, was):
                    self._deleting = (name, was)
                elif not self._deleting:
                    return notes
            elif not (self._deleting and CONFIRM_LABEL.match(label)):
                self._picked, self._deleting = label, None
                return notes
        else:
            self._picked, self._deleting = "", None
            return notes
        if self._deleting and changed:
            name, was = self._deleting
            left = _left_page(name, was, now)
            if left is not None:
                self._gone.add(name)
                self._picked, self._deleting = "", None
                where = f' under the heading "{left[:50]}"' if left else ""
                self._after = [r for r in now if not _deleted_message(r[1], self._gone)]
                notes.append(f'{_verify.GONE_NOTE} "{name[:70]}"{where} was on the page right '
                             "before this and is gone right after it; nothing else on the page changed)")
                self._proofs.append(notes[-1])
        return notes

    def _look(self, res: Result) -> str:
        view = self._look_now(res)
        self._looked = (view, res.actions)
        return view

    def _look_now(self, res: Result) -> str:
        while True:
            try:
                view = self.observe()
                # FURTHER DOWN items come from a deep read made after observe(); _outline registers that snapshot's
                # tokens (same document-order numbering), and deep items are re-resolved by identity at click time.
                return view + self._outline()
            except HandedBack:
                self._picked, self._deleting = "", None      # what the user did is not known
                res.log.append("paused: the user took over; resumed after Hand Back, re-reading the screen")

    def _run(self, goal: str, confirmed: str, res: Result, t_start: float) -> Result:
        view = self._look(res)
        while res.turns < self.max_turns and res.status == "running":
            self._keep_code(res)
            if time.monotonic() - t_start - self.b.paused_s > self.budget_s:
                res.status = "timeout"
                break
            res.turns += 1
            log = "\n".join(map(_one_line, res.log[-14:])) or "(nothing yet)"
            msgs = [{"role": "system", "content": PLANNER},
                    {"role": "user", "content": f"GOAL: {goal}\nCONFIRMED: {confirmed or '(none)'}\nLOG:\n{log}\n\nELEMENTS:\n{view}"}]
            self._planner_state, self._actions_at_state = msgs[1]["content"], res.actions
            self._note_new_rows()
            if _DUMP:
                with open(_DUMP, "a") as fh:
                    fh.write(f"\n===== turn {res.turns} =====\n{msgs[1]['content']}\n")
            buf = [""]
            cut = threading.Event()
            outcome = ["ok"]
            took_over = [None]
            lock = threading.Lock()

            def handle(line: str):
                if cut.is_set():
                    return
                try:
                    o = self.run_line(line, res, confirmed)
                except HumanTookOver as e:
                    took_over[0] = e
                    outcome[0] = "stop"
                    cut.set()
                    return
                except HandedBack:
                    self._picked, self._deleting = "", None      # what the user did is not known
                    res.log.append("paused: the user took over; resumed after Hand Back, re-reading the screen")
                    outcome[0] = "changed"   # the rest of this plan was written for a screen that may be gone
                    cut.set()
                    return
                if o in ("changed", "stop"):
                    outcome[0] = o
                    cut.set()

            got = [0]

            def on_text(d: str):
                with lock:
                    got[0] += len(d.strip())
                    buf[0] += d
                    # the model sometimes glues two commands: `search 16 "Hermes Agent"key return` -> split them
                    buf[0] = _unglue(buf[0])
                    while "\n" in buf[0] and not cut.is_set():
                        line, buf[0] = buf[0].split("\n", 1)
                        handle(line)

            t_m = time.monotonic()
            r = None
            pauses_before = self.b.pauses
            try:
                for attempt in range(3):
                    try:
                        r = stream_chat(msgs, model=self.model, on_text=on_text, reasoning_effort=self.effort,
                                        stop_check=cut.is_set, max_tokens=1500, timeout=25.0)
                    except Exception as exc:
                        # The provider's prompt filter sometimes trips on page text (video descriptions, comments).
                        # Retry once with only the top of the view; never retry auth/network errors here.
                        if "did not emit a terminal response" in str(exc) and attempt < 2:
                            res.log.append("(planner stream broke; asked again)")
                            continue
                        if ("flagged" in str(exc) or "Request blocked" in str(exc)) and attempt == 0:
                            u = msgs[1]["content"]
                            msgs = [msgs[0], {"role": "user", "content": u[:u.find("FURTHER DOWN")] if "FURTHER DOWN" in u else u[:2500]}]
                            res.log.append("(page text tripped the provider filter; retried with the top of the page)")
                            continue
                        if "Request blocked" in str(exc) and attempt == 1:
                            time.sleep(2.0)          # seen as a short-lived provider-side block; one calm retry
                            res.log.append("(provider blocked the request; retried once after 2 s)")
                            continue
                        raise
                    res.tokens_in += r["usage"].get("input_tokens") or 0
                    res.tokens_out += r["usage"].get("output_tokens") or 0
                    if got[0] or (r.get("text") or "").strip() or cut.is_set() or attempt == 2:
                        break
                    # empty reply (model emitted blank messages): ask again at once instead of wasting a turn
                    msgs = [msgs[0], {"role": "user", "content": msgs[1]["content"] + "\n\nWrite the next command lines now."}]
                ttft = r["ttft"]
            except (InterruptedError, TimeoutError):
                ttft = None
            except Exception as exc:  # network / auth: surface, never pretend
                if took_over[0] is None and self.b.pauses > pauses_before:
                    ttft = None  # the stream died while we sat paused; just plan again from the fresh screen
                else:
                    res.status, res.answer = "error", f"planner call failed: {type(exc).__name__}: {exc}"[:300]
                    break
            res.model_s += time.monotonic() - t_m
            with lock:
                if not cut.is_set() and buf[0].strip():
                    handle(buf[0])
                    buf[0] = ""
            if took_over[0] is not None:
                raise took_over[0]
            res.clocks.append({"turn": res.turns, "ttft_s": ttft and round(ttft, 3), "turn_s": round(time.monotonic() - t_m, 3),
                               "out_tokens": (r.get("usage") or {}).get("output_tokens") if r else None,
                               "text_len": len(r.get("text") or "") if r else None})
            if r and not got[0] and not (r.get("text") or "").strip() and outcome[0] == "ok":
                res.log.append("(planner returned no commands; answer with commands only)")
            view = self._look(res) if outcome[0] != "stop" else view
            if res.status == "running" and outcome[0] == "ok" and not cut.is_set():
                # planner finished its lines without a page change and without done: loop with the same view
                pass
        if res.status == "running":
            res.status = "timeout"
        res.total_s = round(time.monotonic() - t_start, 2)
        res.model_s = round(res.model_s, 2)
        res.final_view = self._last_look(res, view)[:3000]
        return res
