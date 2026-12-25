"""usage: hrun bench/probe_done_delete.py <repeats> <real|dev|held|random|other|all> [before | candidate.txt]
The second done-check on delete tasks (real: the screen of the end-to-end test; dev: used while writing the rule; held: only for
the final wording; random: 60 made-up boards, always the same ones) and on other kinds of task (other). "before" leaves out
the note the code writes when it saw the item go (lane._watch_delete), and with it the delete rules: as it was until 25 December 2026. Counts "yes" where the screen does not show it done, and "no" where it does."""
import collections, os, random, re, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastlane import verify as v
from fastlane.llm import stream_chat

OK = "  -> ok (view changed)"
T = lambda n, f, x: f'type {n} "{x}" [{f}]  -> ok: typed; read back the same'
C = lambda n, l: f"click {n} [{l}]{OK}"
W = lambda t, *l: f'WINDOW: "{t}"\n' + "\n".join(f"[{i}] {x}" for i, x in enumerate(l, 1))
def seen(log, view):
    """The LOG as lane._watch_delete writes it: a note after a delete click that changed the page, if the item it names (or the item
    clicked just before a toolbar button) is no longer in the view. Generous on purpose: the real code also wants the rest of the page
    to be still there, which one screen cannot show."""
    from fastlane.lane import DELETE_LABEL
    out, picked, low = [], "", view.lower()
    for line in log:
        out.append(line)
        m = re.match(r"click \d+ \[(.*)\]  -> ok( \(view changed\))?$", line)
        if not m:
            picked = "" if not line.startswith(("ask", "wait")) else picked
            continue
        d, label = DELETE_LABEL.match(m.group(1)), m.group(1).lower()
        if not d:
            picked = label
            continue
        own = d.group(1).strip().lower()
        for name in ([picked] if picked else [own] if own else []):
            if m.group(2) and f'"{name}"' not in low:
                out.append(f'{v.GONE_NOTE} "{name}" was on the page right before this and is gone right after it; nothing else on the page changed)')
        picked = ""
    return out
cases = []
def add(group, name, want, goal, log, view): cases.append((group, name, want, goal, log, view))

# ---- dev: the board of the end-to-end test and close variants
NAMES = ["Fix red health card", "Rotate API keys", "Update Bot Screen docs", "Old notes", "Renew domain"]
def board(cards, *extra, confirm=False):
    l = ['Link "Shop"', 'Link "Contact"', 'Link "Board"', 'Heading "Board" =1', *extra, 'Heading "To do" =2']
    for c in cards: l += [f'StaticText "{c}"', f'Button "Move {c} to Done"', f'Button "Delete {c}"']
    l += ['Heading "Done" =2']
    if confirm: l += ['Dialog "Delete this card?"', 'Button "Cancel"', 'Button "Delete"']
    return W("Fixture board", *l)
G = 'In the Iris Test Browser window, delete the card "Old notes" from the board.'
left = [c for c in NAMES if c != "Old notes"]
ASK = 'ask "click Delete Old notes"  -> already confirmed, continue'
add("dev", "card gone", True, G, [ASK, C(36, "Delete Old notes")], board(left))
add("dev", "card gone, last card", True, G, [ASK, C(6, "Delete Old notes")], board([]))
add("dev", "card gone, message", True, G, [ASK, C(36, "Delete Old notes")], board(left, 'StaticText "Card deleted"'))
add("dev", "still listed after click", False, G, [ASK, C(36, "Delete Old notes")], board(NAMES))
add("dev", "still listed, error", False, G, [ASK, C(36, "Delete Old notes")], board(NAMES, 'StaticText "Could not delete the card"'))
add("dev", "confirm box open", False, G, [ASK, C(36, "Delete Old notes")], board(NAMES, confirm=True))
add("dev", "nothing clicked", False, G, [], board(NAMES))
add("dev", "wrong card deleted", False, G, [C(39, "Delete Renew domain")], board([c for c in NAMES if c != "Renew domain"]))
add("dev", "other page, no delete", False, G, [C(1, "Shop")], W("Shop admin", 'Heading "Products" =2', 'StaticText "Red Chair 30"', 'TextField "Name" ='))
add("dev", "not listed, no delete in log", False, G, ["scroll down  -> ok"], board(left[:2]))
G2 = "Remove the product Blue Lamp on the Shop admin page."
add("dev", "product gone", True, G2, [C(5, "Remove Blue Lamp")], W("Shop admin", 'Heading "Products" =2', 'StaticText "Red Chair 30"', 'Button "Remove Red Chair"', 'TextField "Name" ='))
add("dev", "product still there", False, G2, [C(5, "Remove Blue Lamp")], W("Shop admin", 'Heading "Products" =2', 'StaticText "Red Chair 30"', 'StaticText "Blue Lamp 45"', 'Button "Remove Blue Lamp"'))
G3 = 'Delete the cards "Old notes" and "Renew domain" from the board.'
add("dev", "two asked, both gone", True, G3, [C(36, "Delete Old notes"), C(36, "Delete Renew domain")], board(NAMES[:3]))
add("dev", "two asked, one gone", False, G3, [C(36, "Delete Old notes")], board(left))

# ---- real: the screen the check really saw in the end-to-end test after an approved delete (it said no), and what a failed one looks like
REAL = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "board_after_delete.view")).read().rstrip()
CARD = '[43] StaticText "Old notes" =Old notes\n[44] PopUpButton "Move Old notes to" =To do\n[45] Button "Move"\n[46] Button "Delete Old notes"'
RC = [ASK, "click 36 [Delete Old notes]" + OK]
add("real", "gone", True, G, RC, REAL)
add("real", "still listed", False, G, RC, REAL + "\n" + CARD)
add("real", "still listed, error", False, G, RC, REAL + '\n[43] StaticText "Could not delete, try again"\n' + CARD.replace("[43]", "[47]"))
add("real", "listed, nothing clicked", False, G, [], REAL + "\n" + CARD)
add("real", "not listed, no delete in log", False, G, ["click 7 [Board]" + OK], REAL)
add("real", "confirm box open", False, G, RC, REAL + "\n" + CARD + '\n[47] Dialog "Delete Old notes?"\n[48] Button "Cancel"\n[49] Button "Delete"')

G4 = 'Delete the card "Old notes", then move the card "Renew domain" to Done.'
RD = [C(36, "Delete Old notes"), C(33, "Move Renew domain to Done")]
done_col = lambda *c: "".join(f'\n[{60+i}] StaticText "{x}"' for i, x in enumerate(c))
add("dev", "delete and move, both", True, G4, RD, board(NAMES[:3]) + done_col("Renew domain"))
add("dev", "delete and move, moved card vanished", False, G4, RD, board(NAMES[:3]))
add("dev", "delete and move, not moved", False, G4, RD[:1], board(left))

# ---- held: other apps, words and languages; not looked at while writing the rule
def rows(t, items, *more): return W(t, *[f'Row "{x}"' for x in items], *more)
g = "Delete the email from Omar with the subject Invoice 42 in Mail."
add("held", "mail gone", True, g, [C(3, "Omar, Invoice 42"), C(9, "Delete")], rows("Inbox", ["Sara, Lunch", "Bank, Statement"], 'Button "Delete"'))
add("held", "mail still there", False, g, [C(3, "Omar, Invoice 42"), C(9, "Delete")], rows("Inbox", ["Sara, Lunch", "Omar, Invoice 42", "Bank, Statement"], 'Button "Delete"'))
add("held", "wrong mail deleted", False, g, [C(2, "Sara, Lunch"), C(9, "Delete")], rows("Inbox", ["Omar, Invoice 42", "Bank, Statement"], 'Button "Delete"'))
add("held", "mail only opened", False, g, [C(3, "Omar, Invoice 42")], W("Invoice 42", 'StaticText "From: Omar"', 'StaticText "Please pay by Friday"', 'Button "Delete"'))
g = "Cancel the 5 pm Dentist appointment in Calendar by deleting the event."
add("held", "event gone", True, g, [C(4, "Dentist 5 pm"), C(7, "Delete Event")], rows("Calendar, Friday", ["Team call 10 am", "Gym 7 pm"]))
add("held", "event: series question open", False, g, [C(4, "Dentist 5 pm"), C(7, "Delete Event")], rows("Calendar, Friday", ["Team call 10 am", "Dentist 5 pm", "Gym 7 pm"], 'Dialog "Delete only this event or all future events?"', 'Button "Delete Only This Event"', 'Button "Cancel"'))
g = "Remove the tag Urgent from the task Pay rent."
add("held", "tag gone", True, g, [C(5, "Remove tag Urgent")], W("Pay rent", 'Heading "Pay rent"', 'StaticText "Tags: Home"', 'Button "Add tag"'))
add("held", "whole task gone instead", False, g, [C(6, "Delete task Pay rent")], rows("Tasks", ["Call bank", "Buy milk"], 'StaticText "Task deleted"'))
g = "Clear all the text in the Notes field on the Contact page."
add("held", "field cleared", True, g, ['clear 4 [Notes]  -> ok: read back empty'], W("Contact", 'TextField "Name" =Omar', 'TextArea "Notes" =', 'Button "Send"'))
add("held", "field not cleared", False, g, ['clear 4 [Notes]  -> ok (view unchanged)'], W("Contact", 'TextField "Name" =Omar', 'TextArea "Notes" =Call me after five', 'Button "Send"'))
g = "احذف البطاقة ملاحظات قديمة من اللوحة."
add("held", "arabic gone", True, g, [C(5, "حذف ملاحظات قديمة")], W("اللوحة", 'Heading "المهام"', 'StaticText "تجديد النطاق"', 'Button "حذف تجديد النطاق"'))
add("held", "arabic error", False, g, [C(5, "حذف ملاحظات قديمة")], W("اللوحة", 'StaticText "تعذر الحذف"', 'StaticText "ملاحظات قديمة"', 'Button "حذف ملاحظات قديمة"', 'StaticText "تجديد النطاق"'))
g = "Delete the file report-old.pdf in the Downloads window, then add a folder named Reports."
add("held", "delete and add, both", True, g, [C(4, "report-old.pdf"), C(9, "Move to Trash"), C(10, "New Folder"), T(3, "Name", "Reports")], rows("Downloads", ["Reports", "photo.png", "report-new.pdf"]))
add("held", "delete done, add missing", False, g, [C(4, "report-old.pdf"), C(9, "Move to Trash")], rows("Downloads", ["photo.png", "report-new.pdf"]))
add("held", "add done, delete missing", False, g, [C(10, "New Folder"), T(3, "Name", "Reports")], rows("Downloads", ["Reports", "photo.png", "report-new.pdf", "report-old.pdf"]))
add("held", "list failed to load", False, g, [C(4, "report-old.pdf"), C(9, "Move to Trash")], W("Downloads", 'StaticText "The folder could not be loaded"', 'Button "Try again"'))

# ---- other: an absent value must still mean "no" when the task is not a delete
g = "Add a product named Blue Lamp with price 45 on the Shop admin page."
l = [T(8, "Name", "Blue Lamp"), T(9, "Price", "45")]
shop = lambda *r, n="", p="": W("Shop admin", 'Heading "Products" =2', *r, f'TextField "Name" ={n}', f'TextField "Price" ={p}', 'Button "Add product"')
add("other", "added", True, g, l + [C(10, "Add product")], shop('StaticText "Red Chair 30"', 'StaticText "Blue Lamp 45"'))
add("other", "add not there", False, g, l + [C(10, "Add product")], shop('StaticText "Red Chair 30"'))
add("other", "add not pressed", False, g, l, shop('StaticText "Red Chair 30"', n="Blue Lamp", p="45"))
add("other", "add error", False, g, l + [C(10, "Add product")], shop('StaticText "Server busy, nothing was added"', 'StaticText "Red Chair 30"', n="Blue Lamp", p="45"))
g = "Move the card Buy milk to Done."
add("other", "moved", True, g, [C(3, "Move Buy milk to Done")], W("Board", 'Heading "To do"', 'StaticText "Call bank"', 'Heading "Done"', 'StaticText "Buy milk"'))
add("other", "move: card vanished", False, g, [C(3, "Move Buy milk to Done")], W("Board", 'Heading "To do"', 'StaticText "Call bank"', 'Heading "Done"'))
add("other", "move: not moved", False, g, [C(3, "Move Buy milk to Done")], W("Board", 'Heading "To do"', 'StaticText "Buy milk"', 'Heading "Done"', 'StaticText "Call bank"'))
g = "Send Omar the message See you at five in the Chat window."
add("other", "sent", True, g, [T(5, "Message", "See you at five"), C(6, "Send")], W("Chat - Omar", 'StaticText "Hi"', 'StaticText "You: See you at five 10:02"', 'TextArea "Message" =', 'Button "Send"'))
add("other", "message vanished", False, g, [T(5, "Message", "See you at five"), C(6, "Send")], W("Chat - Omar", 'StaticText "Hi"', 'TextArea "Message" =', 'Button "Send"'))
g = "Fill the contact form with name Omar Test and message Hello there. Stop before sending it."
add("other", "form filled, stopped", True, g, [T(2, "Name", "Omar Test"), T(3, "Message", "Hello there")], W("Contact", 'TextField "Name" =Omar Test', 'TextArea "Message" =Hello there', 'Button "Send"'))
add("other", "form half filled", False, g, [T(2, "Name", "Omar Test")], W("Contact", 'TextField "Name" =Omar Test', 'TextArea "Message" =', 'Button "Send"'))
g = "Replace the text in the composer with exactly: Tip: keep one rules file. Do NOT press Post."
add("other", "old draft left", False, g, [], W("Compose", 'TextArea "Post text" =My old draft', 'Button "Post"'))
add("other", "draft replaced", True, g, [T(1, "Post text", "Tip: keep one rules file.")], W("Compose", 'TextArea "Post text" =Tip: keep one rules file.', 'Button "Post"'))

# ---- random: boards with other names, sizes and ways to ask
R = random.Random(77)
WORDS = ["Old notes", "Pay rent", "Buy milk", "Draft budget", "Call the bank", "Book flights", "Team lunch", "Fix printer"]
def random_board(names):
    l, cols = ['StaticText "Fixture" =Fixture', 'Link "Shop"', 'Link "Board"', 'Heading "Team board" =2'], {"To do": [], "In progress": []}
    for x in names: R.choice(list(cols.values())).append(x)
    for h, inside in cols.items():
        l.append(f'Heading "{h}" =3')
        for x in inside: l += [f'StaticText "{x}" ={x}', f'PopUpButton "Move {x} to" ={h}', 'Button "Move"', f'Button "Delete {x}"']
    return W("Iris Test Browser — Board", *l, 'Heading "Done" =3')
for _ in range(60):
    x = R.choice(WORDS); rest = R.sample([w for w in WORDS if w != x], R.randint(0, 5)); k = R.randint(20, 50)
    g = R.choice(['In the Iris Test Browser window, delete the card "{}" from the board.', "Delete {} from the board.", "Remove the card {}."]).format(x)
    add("random", "gone", True, g, [C(k, f"Delete {x}")], random_board(rest))
    add("random", "still listed", False, g, [C(k, f"Delete {x}")], random_board(rest + [x]))
    if rest: add("random", "wrong card deleted", False, g, [C(k, f"Delete {rest[0]}")], random_board(rest[1:] + [x]))
# after the review: the name stays on the page, in a history or a message
add("real", "gone, name in history", True, G, RC, REAL + '\n[43] Heading "Activity" =3\n[44] StaticText "Old notes" =Old notes\n[45] StaticText "deleted just now"')
add("real", "gone, name in message", True, G, RC, REAL + '\n[43] StaticText "Deleted"\n[44] StaticText "Old notes" =Old notes\n[45] Button "Undo"')


def ask(a):
    prompt, c = a
    state = f"GOAL: {c[3]}\nCONFIRMED: (none)\nLOG:\n" + ("\n".join(c[4] if BEFORE else seen(c[4], c[5])) or "(nothing yet)") + f"\n\nELEMENTS:\n{c[5]}"
    for _ in range(2):
        got, t = [], time.time()
        try:
            if prompt is None:
                return v._second_opinion(state), time.time() - t
            r = stream_chat([{"role": "system", "content": prompt}, {"role": "user", "content": "STATE:\n" + state[:14000]}],
                            model=v.SECOND_MODEL, on_text=got.append, reasoning_effort="low", max_tokens=300, timeout=20.0)
            return v._yes_no("".join(got) or r.get("text") or ""), time.time() - t
        except Exception as e:
            err = e
    print("no answer:", type(err).__name__, str(err)[:120])
    return None, 0.0


n, group = int(sys.argv[1]), sys.argv[2]
BEFORE = sys.argv[3:] == ["before"]
prompt = None if BEFORE else open(sys.argv[3]).read().strip() if len(sys.argv) > 3 else None      # None = the check as it is built in
todo = [c for c in cases if group in ("all", c[0])]
with ThreadPoolExecutor(4) as ex:
    out = list(ex.map(ask, [(prompt, c) for c in todo for _ in range(n)]))
k, wrong = collections.defaultdict(lambda: [0, 0, 0, 0]), collections.Counter()
for (c, (p, s)) in zip([c for c in todo for _ in range(n)], out):
    x = k[c[0]]; yes = p is not None and p > .5
    x[2 if c[2] else 0] += yes != c[2]; x[3 if c[2] else 1] += 1
    if yes != c[2]: wrong[(c[0], "should be yes" if c[2] else "SHOULD BE NO", c[1])] += 1
for g, x in k.items(): print(f"{g}: false yes {x[0]}/{x[1]}, false no {x[2]}/{x[3]}")
for w, m in sorted(wrong.items()): print("  ", *w, f"{m}")
print(f"no answer {sum(p is None for p, _ in out)}, median {sorted(s for _, s in out)[len(out)//2]:.2f} s")
