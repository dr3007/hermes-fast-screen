"""One-call screen read for the fast lane.

`parse_state` reads the driver's `get_window_state` result. The structured element list is the
primary source: every row (index, role, label, value, depth, actions, subrole, placeholder,
token, frame) is kept as the driver sent it, and `complete` is true only when the read really
was the whole tree — `truncated` false and
`returned_element_count == total_element_count == number of rows`. An int index is required:
a bool, float or string index drops its row and the read stays not complete. An
AXTextField with subrole AXSecureTextField is reported as AXSecureTextField, as lane.observe()
does. Anything missing (metadata, a short read, truncation) stays explicit and false;
`elements_complete` is passed through but never gates `complete` (closed menus are not scanned
on macOS, so it is false on every real read).

`tree_markdown` — or the envelope's `data` text when a driver sends the tree only there — is
a best-effort fallback for drivers that do not return element rows: it carries what the tree
prints and nothing more, so it is never complete and never invents a value — a row with no
`= "..."` keeps `value: None`, a checkbox with no state keeps `None` (not "0"), a heading
has no level, and rows the tree omits are not synthesized. The tree is split at `\n` only;
the driver writes values literally, so no backslash is an escape (T5-R6.md §1–§2).

`has_web_area` is true when the read carries an AXWebArea row, so a window without its web
area is told apart from an empty page. Every label, value and window title is shown in the
lane view on ONE line, each break character (a `\r\n` pair counts as one) as the two
characters `\n` (the lane has no one-line rendering today); `parse_state` keeps the real
characters.

`to_lane_view` renders a parsed state in exactly the format `fastlane/lane.py`'s observe() shows
the planner: same filters, same value suffixes, `=filled` (never the value) for a password
field, an AXStaticText equal to a text box's value is dropped (§3), an AXStaticText equal to a
secret element's value is never shown (§4), and a static text that only repeats a neighbour's
label stays omitted. T5-R7.md adds: every secret value is collected from all parsed elements
before any filter and replaced by •••• in every label, value and the window title, before any
cut; a secret of 4+ characters is replaced wherever it occurs, one of 1-3 only where a whole
label or value equals it; and an unlabeled text field whose caption marks it secret is dropped.
`secret_caption` replaces the default English caption rule. Nothing here touches the screen,
the driver or the network — the lane wires this in later.
"""

from __future__ import annotations

from collections import Counter
import re
import unicodedata

__all__ = ["parse_state", "to_lane_view", "SKIP_ROLES", "TEXT_ROLES"]

# Roles the lane never shows the planner: window chrome, menus and groups are not page content.
SKIP_ROLES = frozenset({"AXMenuBar", "AXMenuBarItem", "AXWindow", "AXWebArea", "AXGroup", "AXScrollArea"})
# Roles that carry a label but no meaningful value; an unlabeled one is still actionable.
TEXT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"})

# The lane truncates its view text; match it so to_lane_view is byte-identical to observe().
MAX_LABEL = 90
MAX_VALUE = 80
MAX_TITLE = 120

# A password field: not by role alone, because web password inputs arrive as a plain AXTextField
# with no secure marker (same rule fastlane/lane.py's _secret uses). AXTextArea and AXSearchField
# count as secret only with a password label (T5-R6.md §4).
_SECRET_LABEL = re.compile(r"\bpass(?:word|code|phrase)s?\b", re.I)
_SECRET_ROLES = frozenset({"AXTextField", "AXSecureTextField", "AXComboBox", "AXTextArea", "AXSearchField"})
# T5-R7.md §1: a value of 1-3 characters is only replaced where a whole label or whole
# value equals it; longer ones are replaced everywhere.
_SHORT_SECRET_MAX = 3
_SECRET_ONLY_CHARS = "•*·."          # a value made only of these is not a secret value

# The driver's markdown: `- [18] AXTextField "Name" = "Run Steps" [actions=[press]]`.
# Rows may carry no index (`- AXGroup "Counter"`); a value runs over several lines and is
# written literally: the tree is split at `\n` only, and no backslash is an escape (T5-R6.md §1–§2).
_ROW = re.compile(r"^\s*-\s*(?:\[(\d+)\]\s*)?(\S+)(?:\s+(.*))?$")
_ACTIONS = re.compile(r"actions\s*=\s*\[([^\]]*)\]")

# Every character at which str.splitlines() breaks, plus the explicit \r\n pair (one break).
_BREAKS = "\r\v\f\x1c\x1d\x1e\x85  "


def _one_line(text: str, limit: int) -> str:
    """Show every splitlines() break as the two characters \\n (\\r\\n counts as one), then cut.

    The real characters stay in parse_state; only the view changes (T5-R6.md §2).
    """
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
            out.append("\\n")
            i += 2
        elif ch == "\n" or ch in _BREAKS:
            out.append("\\n")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)[:limit]


def _parse_actions(attrs: str) -> list[str]:
    match = _ACTIONS.search(attrs)
    if not match:
        return []
    return [action.strip() for action in match.group(1).split(",") if action.strip()]


def _trailing_block_start(text: str) -> int | None:
    """The '[' of the last bracket block that runs to the end of `text`, or None."""
    if not text.endswith("]"):
        return None
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        if text[i] == "]":
            depth += 1
        elif text[i] == "[":
            depth -= 1
            if depth == 0:
                return i
    return None


def _split_attrs(rest: str) -> tuple[str, str]:
    """Split a trailing `[actions=...]` block off the row's core.

    The block has to carry actions= and sit after a closed quoted label/value (or at the
    start, for an unlabeled row), so text that merely contains `[actions=[press]]` inside
    a value is not mistaken for the row's attributes.
    """
    # The block has to carry actions= and sit after a closed quoted label/value (or at the
    # start, for an unlabeled row), so text that merely contains `[actions=[press]]` inside
    # a value is not mistaken for the row's attributes. Detection trims trailing whitespace,
    # but the core returned keeps it: a \r or space there can be value content (the tree is
    # split at \n only, T5-R6.md §2).
    stripped = rest.rstrip(" \t\r")
    start = _trailing_block_start(stripped)
    if start is not None:
        block = stripped[start:]
        if "actions" in block and (start == 0 or stripped[:start].rstrip().endswith('"')):
            return stripped[:start], block
    # Unbalanced trailing bracket (a malformed row): fall back to the last [actions=]
    # after a closed quoted label/value, so the row still parses with what it has.
    cut = stripped.rfind("[actions=")
    if cut > 0 and stripped[:cut].rstrip().endswith('"'):
        return stripped[:cut], stripped[cut:]
    return rest, ""


def _close_quote(value: str, has_actions: bool) -> tuple[bool, int]:
    """The index of a value's closing quote in `value` (which starts with a quote).

    With the actions block already removed, the last quote closes a single-line value.
    Without one, the value closes only when that quote ends the line — otherwise the
    value continues on the next line and the row is still open.
    """
    last = value.rfind('"')
    if last < 0:
        return False, -1
    if has_actions:
        return True, last
    return value[last + 1:].strip() == "", last


def _continuation_close(line: str) -> tuple[bool, str, list[str]]:
    """Does this line close the value opened above it? Returns (closed, text, actions).

    The text includes the closing quote; the caller drops it before unescaping.
    """
    core, attrs = _split_attrs(line)
    actions = _parse_actions(attrs)
    last = core.rfind('"')
    if last < 0:
        return False, "", actions if attrs else []
    if attrs:
        return True, core[: last + 1], actions
    if core[last + 1:].strip():
        return False, "", []
    return True, core[: last + 1], []


def _value_content(after_open: str) -> tuple[bool, str | None]:
    """Value text after a quoted value's opening quote: (closed, content).

    The value closes at the last quote when only spaces/tabs follow it; a break character
    (\\r\\n split at \\n only) after the opening quote is value content and keeps it open.
    """
    last = after_open.rfind('"')
    if last < 0 or after_open[last + 1:].strip(" \t"):
        return False, None
    return True, after_open[:last]


def _quoted_label(core: str, trust_eol_close: bool = False) -> tuple[bool, str, str | None, bool]:
    """Split a row core that starts with a quoted label.

    Returns (closed, label, value_rest, ambiguous): the label between the first and the
    closing quote, and the value's own opening quote when ` = "` follows it, else None.
    A label that does not close on this line is not closed and carries the whole core as
    pending, so the caller can append the following lines (T5-R7.md §3).

    `ambiguous` is true when the label could close at a quote that ends this line but an
    earlier quote shows the label may still be going on (T8-F4): the caller has to look at
    the next line. With `trust_eol_close` the caller is already continuing the label, so
    the last quote that ends the core (or the ` = "` / actions block) is the close.
    """
    if not core.startswith('"'):
        return False, "", None, False
    i = 1
    inner_quote = False
    last_eol = None
    while i < len(core):
        if core[i] != '"':
            i += 1
            continue
        stripped = core[i + 1:].lstrip(" \t")
        if not stripped:
            if trust_eol_close:
                last_eol = i
            else:
                return True, core[1:i], None, inner_quote
        elif stripped.startswith('= "'):
            return True, core[1:i], stripped[2:], False
        elif stripped.startswith("[") and _trailing_block_start(stripped) == 0 and "actions" in stripped:
            return True, core[1:i], None, False
        else:
            inner_quote = True
        i += 1
    if trust_eol_close and last_eol is not None:
        return True, core[1:last_eol], None, False
    return False, "", None, False


def _parse_row(line: str) -> dict | None:
    """One line of a markdown tree as a row dict (its index may be None).

    The driver writes values literally: no backslash is an escape. A label ends at the
    last quote before ` = "` (or before the actions suffix / end of line); a value runs
    from its opening quote to the last quote before the actions suffix or the end of the
    line. A row with more than one ` = ` split is ambiguous: value None, label the
    shortest reading. A value not closed on its line continues on the next lines; so does
    a label, which is not made into an element until it closes (T5-R7.md §3).
    """
    match = _ROW.match(line)
    if not match:
        return None
    index_text, role, rest = match.group(1), match.group(2), match.group(3) or ""
    depth = (len(line) - len(line.lstrip())) // 2
    row = {
        "index": int(index_text) if index_text is not None else None,
        "role": role,
        "depth": depth,
        "actions": [],
        "label": "",
        "value": None,
        "closed": True,
        "pending": None,
        "ambiguous": False,
        "static_text": False,
        "label_open": False,
        "rest": rest,
    }
    _fill_row(row, rest)
    return row


def _fill_row(row: dict, rest: str, trust_eol_close: bool = False) -> None:
    """Fill a row dict from the text after its role.

    The trailing comment, the actions block and the core are taken fresh, so a rebuilt row
    can be re-filled from lines that continued an open label. A label that does not close
    on this line stays open with the whole core pending; a value that does not close stays
    open with its text pending. `trust_eol_close` says the caller is already continuing a
    label, so a quote that ends the core closes it even when an earlier quote is inside the
    label (T8-F4).
    """
    if re.search(r"\]\s*\([^()]*\)\s*$", rest):
        rest = re.sub(r"\s*\([^()]*\)\s*$", "", rest)
    core, attrs = _split_attrs(rest)
    row["actions"] = _parse_actions(attrs)
    core = core.lstrip()
    row["label"] = ""
    row["value"] = None
    row["closed"] = True
    row["pending"] = None
    row["ambiguous"] = False
    row["static_text"] = False
    row["label_open"] = False
    row["label_eol_ambiguous"] = False
    if core.startswith("="):                        # AXStaticText = "text"
        row["static_text"] = True
        text = core[1:].lstrip()
        if text.startswith('"'):
            closed, content = _value_content(text[1:])
            if closed:
                row["label"] = row["value"] = content
            else:
                row["closed"] = False
                row["pending"] = text[1:]
                row["label_open"] = True
        else:
            row["label"] = row["value"] = text.rstrip(" \t")
        return
    if core.startswith("("):                        # AXWebArea (Page name)
        close = core.rfind(")")
        row["label"] = core[1:close] if close > 0 else core[1:]
        return
    if not core.startswith('"'):
        if row["role"] == "AXStaticText":            # a static text with a bare label
            row["label"] = core
            row["value"] = core
        else:
            row["label"] = core
        return
    # a quoted label, optionally with a value
    closed, label, value_part, ambiguous = _quoted_label(core, trust_eol_close)
    if not closed:
        row["closed"] = False
        row["pending"] = core
        row["label_open"] = True
        return
    row["label"] = label
    if value_part is None:
        if ambiguous:
            # the label may continue on the next line: keep it open, but remember the
            # reading that closes at this line's end so the caller can close it early
            # when the next line is a row or the tree ends (T8-F4)
            row["closed"] = False
            row["pending"] = core
            row["label_open"] = True
            row["label_eol_ambiguous"] = True
        return
    if value_part.startswith('"'):
        closed, content = _value_content(value_part[1:])
        if core.count('" = "') > 1:
            # the row can be split more than once: the value is unknown, and the label is
            # the shortest reading (already taken before the first ` = `)
            row["ambiguous"] = True
            if not closed:
                row["closed"] = False
                row["pending"] = value_part[1:]
                row["label_open"] = True
            return
        if closed:
            row["value"] = content
        else:
            row["closed"] = False
            row["pending"] = value_part[1:]
    # '= something' that is not a quoted value: no value, but the row is complete


def _parse_line(line: str) -> dict | None:
    """One complete markdown row with an int index, as an element dict (or None)."""
    row = _parse_row(line)
    if row is None or row["index"] is None:
        return None
    return {key: row[key] for key in ("index", "role", "label", "value", "depth", "actions")}


def _parse_tree(tree: str) -> tuple[list[dict], bool, bool]:
    """Parse a markdown tree into (elements, menu_open, has_web_area).

    The tree is split at `\n` only (T5-R6.md §2); the other break characters stay inside
    values. A value that is not closed on its line continues on the next lines, and its
    actions come from the last line of the value. A label that is not closed on its line
    continues the same way, and is not made into an element until it closes; a line that
    looks like a row inside either one, or a label that never closes, makes no element from
    that row and leaves the read incomplete (T5-R7.md §3). A row with more than one ` = `
    split is ambiguous too (value None). Malformed lines are skipped. No backslash is an
    escape.
    """
    elements: list[dict] = []
    menu_open = False
    has_web_area = False
    stack: list[tuple[int, str, int | None]] = []
    counts: Counter = Counter()
    lines = tree.split("\n")                       # not splitlines(): the tree splits at \n only
    for line in lines:
        row = _parse_row(line)
        if row is not None and row["index"] is not None:
            counts[row["index"]] += 1

    open_element: dict | None = None
    pending: list[str] = []
    pending_label: dict | None = None       # a label that did not close on its line
    recovery = False
    last_certain = -1
    open_ambiguous = False
    open_static = False

    def push(row: dict) -> None:
        nonlocal menu_open
        while stack and stack[-1][0] >= row["depth"]:
            stack.pop()
        if row["role"] == "AXMenu" and not any(role == "AXMenuBar" for _, role, _ in stack):
            menu_open = True
        stack.append((row["depth"], row["role"], row["index"]))

    def element(row: dict, value: str | None, actions: list[str]) -> dict:
        return {
            "index": row["index"], "role": row["role"], "label": row["label"],
            "value": value, "depth": row["depth"], "actions": actions,
            "subrole": None, "placeholder": None, "token": None, "frame": None,
        }

    kept_indices: list[int] = []

    def commit(row: dict, value: str | None, actions: list[str]) -> bool:
        """Append the row as an element, or drop it and the earlier rows it contradicts.

        A row whose number is not larger than an earlier one is out of order: the earlier
        rows with a number equal or larger are no elements, and the read is not complete
        (T5-R9.md §2). Two rows of one number are neither of them an element. Rows are
        appended in tree order, so the surviving ones stay in that order.
        """
        index = row["index"]
        duplicate = index in kept_indices
        conflict = duplicate or any(kept > index for kept in kept_indices)
        if conflict:
            drop = {kept for kept in kept_indices if kept >= index}
            elements[:] = [item for item in elements if item["index"] not in drop]
            kept_indices[:] = [kept for kept in kept_indices if kept not in drop]
            if duplicate:
                return False
        kept_indices.append(index)
        elements.append(element(row, value, actions))
        return True

    for line in lines:
        if not line.strip():
            if open_element is not None:
                pending.append("")
            elif pending_label is not None:
                # a blank line inside an open label is part of it
                pending_label["row"]["rest"] += "\n"
                _fill_row(pending_label["row"], pending_label["row"]["rest"],
                          trust_eol_close=pending_label["trust"])
            continue
        row = _parse_row(line)
        if pending_label is not None:
            if row is None:
                # the label continues: a line that is not a row belongs to it
                pending_label["continued"] = True
                pending_label["row"]["rest"] += "\n" + line
                _fill_row(pending_label["row"], pending_label["row"]["rest"],
                          trust_eol_close=pending_label["trust"])
                if pending_label["row"]["closed"]:
                    closed_row = pending_label["row"]
                    if commit(closed_row, closed_row["value"], closed_row["actions"]):
                        last_certain = max(last_certain, closed_row["index"])
                    pending_label = None
                continue
            if pending_label["trust"] and not pending_label["continued"]:
                # T8-F4: the next line is a row, so the quote at the end of the label's
                # last line closes it and that row starts a new element.
                closed_row = pending_label["row"]
                if commit(closed_row, closed_row["value"], closed_row["actions"]):
                    last_certain = max(last_certain, closed_row["index"])
                pending_label = None
                # fall through: this row is a new element
            else:
                # a row-shaped line inside an open label: that label never closes this way.
                # No element is made from either line and the read is not complete (T5-R7.md §3).
                dropped = pending_label["row"]
                pending_label = None
                recovery = True
                if dropped["index"] is not None:
                    last_certain = max(last_certain, dropped["index"])
                continue
        if open_element is not None:
            if row is not None:
                # A row-shaped line inside an open value is ambiguous: no element from it,
                # the open element's value is unknown, and the read is not complete.
                open_element["value"] = None
                open_element["actions"] = []
                recovery = True
                last_certain = open_element["index"] if open_element["index"] is not None else last_certain
                open_element = None
                pending = []
                open_ambiguous = False
                open_static = False
                continue
            closed, part, actions = _continuation_close(line)
            if closed:
                pending.append(part)
                if open_ambiguous:
                    open_element["value"] = None
                else:
                    value = "\n".join(pending)[:-1]
                    if '" = "' in value:
                        value = None            # a value with ` = ` in it is ambiguous
                    open_element["value"] = value
                if open_static and open_element["value"] is not None:
                    open_element["label"] = open_element["value"]
                open_element["actions"] = actions
                open_element = None
                pending = []
                open_ambiguous = False
                open_static = False
            else:
                pending.append(line)
            continue
        if row is None:
            continue
        if row["index"] is None:
            push(row)                          # a container with no index is not an element
            continue
        if recovery and (row["index"] <= last_certain or counts.get(row["index"], 0) != 1):
            continue
        if row["closed"]:
            if not commit(row, row["value"], row["actions"]):
                continue
            last_certain = max(last_certain, row["index"])
        elif row.get("label_open"):
            # an open label is not an element until its closing quote arrives
            pending_label = {"row": row, "rest": row["rest"],
                             "trust": bool(row.get("label_eol_ambiguous")),
                             "continued": False}
        else:
            if not commit(row, None, []):
                continue
            open_element = elements[-1]
            pending = [row["pending"]]
            open_ambiguous = bool(row.get("ambiguous"))
            open_static = bool(row.get("static_text"))
        push(row)
        if row["role"] == "AXWebArea":
            has_web_area = True
    if pending_label is not None:
        pending_row = pending_label["row"]
        if pending_label["trust"] and not pending_label["continued"]:
            # the tree ends, so the quote at the end of the last line closes the label (T8-F4);
            # a label that never closes yields no element (T5-R7.md §3)
            elements.append(element(pending_row, pending_row["value"], pending_row["actions"]))
    return elements, menu_open, has_web_area


def _tree_text(structured: dict, envelope: dict | None = None) -> str:
    """The markdown tree, when the payload carries one instead of element rows.

    A driver reply can carry the tree only in the envelope's text (`data`) with
    structuredContent None/{} or without elements — the old fallback shape (cua_backend_parse
    reads `data` through _tree_and_title). That is read as markdown too. The first candidate
    that actually contains a tree line wins, so an error message or a malformed string is
    never mistaken for a tree.
    """
    candidates = []
    for source in (structured, envelope):
        if source is None:
            continue
        direct = source.get("tree_markdown")
        if isinstance(direct, (str, list)):
            candidates.append(direct)
        state = source.get("state")
        if isinstance(state, dict):
            nested = state.get("tree_markdown")
            if isinstance(nested, (str, list)):
                candidates.append(nested)
        data = source.get("data")
        if isinstance(data, (str, list)):
            candidates.append(data)
    for candidate in candidates:
        text = "\n".join(str(item) for item in candidate) if isinstance(candidate, list) else candidate
        if text.strip() and any(_parse_line(line) is not None for line in text.split("\n")):
            return text
    return ""


def _row_index(row: dict):
    """The row's index as a real int, or None when the row cannot be identified.

    Only an int qualifies: a bool is not an int index, and neither is a float or a string
    (even '7'). Dropping the row keeps `complete` false and stops a later action from
    addressing an element the lane's own backend cannot address.
    """
    value = row.get("element_index", row.get("index"))
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _record(row: dict) -> dict | None:
    """One structured row -> the documented element dict, metadata kept, nothing invented.

    `actions` is None when the row reports none (absent or JSON null), not an invented empty
    list; an explicit empty list stays []. A label or role that is not text becomes "" (the
    lane's backend drops the type), and a row whose identity is not text is not addressable,
    so it renders no value — the lane shows none either. An AXTextField carrying
    subrole AXSecureTextField is remapped to AXSecureTextField, exactly as lane.observe()
    does; the subrole is kept and the value stays hidden. `frame` is the row's own frame
    dict (or None), which strong_password needs; it is never rendered.
    """
    if not isinstance(row, dict):
        return None
    index = _row_index(row)
    if index is None:
        return None            # a row that cannot be identified is not representable
    role_raw = row.get("role")
    label_raw = row.get("label")
    role = role_raw if isinstance(role_raw, str) else ""
    label = label_raw if isinstance(label_raw, str) else ""
    value = row.get("value")
    # lane._values is keyed by the raw label/role, so a row whose identity is not text is
    # not addressable: the lane shows no value for it either. Never invent one here.
    if not isinstance(role_raw, str) or (
            role in TEXT_ROLES and label_raw is not None and not isinstance(label_raw, str)):
        value = "" if value is not None else None
    # Safari reports an empty input's placeholder as its value ("Enter a password"), so a
    # non-static row whose value is its placeholder is empty. A placeholder of one
    # character needs the fields around it: see _settle_placeholders. Static text is not a
    # field.
    if placeholder := row.get("placeholder"):
        if (value == placeholder and role != "AXStaticText"
                and len(_nfkc(_text_of(placeholder)).strip()) != 1):
            value = ""
    actions = row.get("actions")
    if actions is None:
        actions = None            # absent (or JSON null): nothing was reported, not an empty list
    elif isinstance(actions, (list, tuple)):
        actions = list(actions)
    else:
        actions = [actions]
    if role == "AXTextField" and row.get("subrole") == "AXSecureTextField":
        role = "AXSecureTextField"   # lane.observe() remaps this exact case (Safari web form)
    return {
        "index": index,
        "role": role,
        "label": label,
        "value": value,
        "depth": row.get("depth"),
        "actions": actions,
        "subrole": row.get("subrole"),
        "placeholder": row.get("placeholder"),
        "token": row.get("element_token", row.get("token")),
        "frame": row.get("frame"),
    }


def _rows_complete(structured: dict, row_count: int, element_count: int) -> bool:
    """complete for a structured read: full, untruncated, and every row accounted for."""
    if structured.get("truncated") is not False:
        return False
    returned = structured.get("returned_element_count")
    total = structured.get("total_element_count")
    for count in (returned, total):
        if not isinstance(count, int) or isinstance(count, bool):
            return False
    return returned == total == row_count == element_count


def _menu_open_structured(rows: list) -> bool:
    """True when an AXMenu exists without an AXMenuBar ancestor (a menu is actually open).

    Works on the raw rows: the element dict deliberately carries no parent_index, so the
    ancestry has to be read before the rows are projected onto the documented keys.
    """
    def index_of(row: dict):
        return _row_index(row)

    parents, roles = {}, {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        index = index_of(row)
        if index is None:
            continue
        roles[index] = row.get("role")
        parents[index] = row.get("parent_index")

    def under_menu_bar(index: int) -> bool:
        seen: set[int] = set()
        while index in parents and index not in seen:
            seen.add(index)
            parent = parents[index]
            if parent is None:
                return False
            if roles.get(parent) == "AXMenuBar":
                return True
            index = parent
        return False

    return any(
        isinstance(row, dict) and row.get("role") == "AXMenu"
        and not under_menu_bar(index_of(row))
        for row in rows if isinstance(row, dict)
    )


def _first_str(*containers: dict, key: str) -> str | None:
    """The first string `key` in the containers, in order (None when none carries it)."""
    for container in containers:
        if isinstance(container, dict):
            value = container.get(key)
            if isinstance(value, str):
                return value
    return None


def _looks_like_read(container) -> bool:
    """A payload that is itself a read (element rows or a markdown tree), not a wrapper."""
    return isinstance(container, dict) and (
        isinstance(container.get("elements"), list)
        or isinstance(container.get("tree_markdown"), (str, list))
    )


def _extract_read(payload):
    """The read to parse and whether an observation said ok != True.

    The state in `observation` wins when a reply carries several states (it was read
    last), with or without a structuredContent around it; an observation whose ok is not
    True reads nothing at all (source "none"). Otherwise a bare read (element rows or a
    tree) on the payload, then on structuredContent, is used, then a plain `state`; a
    tree in the envelope's `data` is the last resort (the old data-only shape).
    """
    containers = [payload] if isinstance(payload, dict) else []
    inner = payload.get("structuredContent") if isinstance(payload, dict) else None
    if isinstance(inner, dict) and inner is not payload:
        containers.append(inner)
    for container in containers:
        observation = container.get("observation")
        if isinstance(observation, dict) and isinstance(observation.get("state"), dict):
            if observation.get("ok") is not None and observation.get("ok") is not True:
                return None, True
            return observation["state"], False
    for container in containers:
        if _looks_like_read(container):
            return container, False
    for container in containers:
        state = container.get("state")
        if isinstance(state, dict) and _looks_like_read(state):
            return state, False
    return None, False


def _data_text(payload, inner) -> str:
    """The envelope's `data` text (the old data-only shape), or "" when it is not a tree."""
    for container in (payload, inner):
        if isinstance(container, dict) and isinstance(container.get("data"), (str, list)):
            data = container["data"]
            text = "\n".join(str(item) for item in data) if isinstance(data, list) else data
            if text.strip() and any(_parse_row(line) is not None for line in text.splitlines()):
                return text
    return ""


def parse_state(structured: dict) -> dict:
    """Parse one driver `get_window_state` result into the lane's element list.

    Returns {"title", "snapshot_id", "complete", "elements_complete", "source",
    "elements", "menu_open", "has_web_area"}. `elements` is in tree order with the
    documented keys; `source` is "elements" (structured rows), "markdown" (tree only,
    including a tree that arrives only in the envelope's `data`) or "none". The state in
    `observation` wins when a reply carries several states (it was read last); an
    observation whose ok is not True reads nothing at all. `has_web_area` is true when
    the read carries an AXWebArea row, so a window without its web area is told apart
    from an empty page. Never raises on empty/missing/malformed input — it returns an
    empty element list instead, keeping any window title/snapshot the payload carries
    (such a read is never complete).
    """
    envelope = structured
    inner = (structured.get("structuredContent")
             if isinstance(structured, dict) and isinstance(structured.get("structuredContent"), dict)
             else None)
    result = {"title": None, "snapshot_id": None, "complete": False, "elements_complete": None,
             "source": "none", "elements": [], "menu_open": False, "has_web_area": False}
    if not isinstance(structured, dict):
        return result

    read, blocked = _extract_read(structured)
    if blocked:
        # An observation that did not succeed reads nothing: source "none", but the
        # metadata the payload carries is still reported and the read is never complete.
        result["title"] = _first_str(structured, inner, key="window_title")
        result["snapshot_id"] = _first_str(structured, inner, key="snapshot_id")
        result["elements_complete"] = structured.get("elements_complete")
        return result

    if read is None:
        # The old data-only envelope: the tree travels as text in `data`.
        data = _data_text(structured, inner)
        if not data:
            result["title"] = _first_str(structured, inner, key="window_title")
            result["snapshot_id"] = _first_str(structured, inner, key="snapshot_id")
            result["elements_complete"] = structured.get("elements_complete")
            return result
        read = {"tree_markdown": data}

    result["title"] = _first_str(read, inner, structured, key="window_title")
    result["snapshot_id"] = _first_str(read, inner, structured, key="snapshot_id")
    result["elements_complete"] = read.get("elements_complete", structured.get("elements_complete"))

    rows = read.get("elements") if isinstance(read, dict) else None
    if isinstance(rows, list):
        elements = [record for record in (_record(row) for row in rows) if record is not None]
        _settle_placeholders(elements)
        complete = (_rows_complete(read, len(rows), len(elements))
                    and all(isinstance(row, dict) for row in rows))
        result.update(complete=complete, source="elements", elements=elements,
                      menu_open=_menu_open_structured(rows),
                      has_web_area=any(isinstance(row, dict) and row.get("role") == "AXWebArea" for row in rows))
        return result

    tree = _tree_text(read, inner or structured)
    if not tree:
        # No rows and no tree: return what metadata the payload carries, not a bare empty result.
        return result
    elements, menu_open, has_web_area = _parse_tree(tree)
    if not result["title"]:
        # No title in the payload: the lane takes it from the AXWindow row of the tree
        # (cua_backend_capture._tree_and_title does the same when structuredContent has none).
        for element in elements:
            if element.get("role") == "AXWindow" and element.get("label"):
                result["title"] = element["label"]
                break
    result.update(complete=False, source="markdown", elements=elements,
                  menu_open=menu_open, has_web_area=has_web_area)
    return result


def _norm(label: str) -> str:
    return " ".join(str(label or "").split()).lower()


def _text_of(value) -> str:
    """A string as text, anything else as the empty string (never a crash on a bad row)."""
    return value if isinstance(value, str) else ""


_DIGIT_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "0123456789" * 2)


# T5-R10.md §1: one box per digit. A run is 4 to 8 text fields that follow each other,
# separated only by elements that cannot be operated and carry at most one character.
_OPERABLE_ROLES = frozenset({
    "AXButton", "AXLink", "AXCheckBox", "AXRadioButton", "AXPopUpButton",
    "AXMenuItem", "AXMenuBarItem", "AXTab", "AXSplitter", "AXTitleCheckbox",
})
# Digits and white space are dropped from a run label before it is compared (§1c).
_DIGIT_REMOVE = str.maketrans("", "", "0123456789٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹")
_WHITESPACE_RE = re.compile(r"\s+")


def _nfkc(text: str) -> str:
    """Compare after NFKC, so a full-width secret matches its ASCII form (T5-R7.md §1).

    Arabic-Indic and Persian digits read as 0-9, so a secret in one script matches text in
    the other, both ways, short ones included (T5-R8.md §2). One character for one character,
    so lengths and positions are unchanged.
    """
    return unicodedata.normalize("NFKC", text).translate(_DIGIT_TRANS)


def _default_caption(text: str) -> bool:
    """The present English rule: a text-capable role whose label or placeholder says password."""
    return bool(_SECRET_LABEL.search(text or ""))


def _hits(rule, text) -> bool:
    """Run a caption rule; anything but an explicit False counts as secret (fail closed)."""
    try:
        return rule(text or "") is not False
    except Exception:
        return True


def _is_secret(role: str, label: str, subrole: str | None = None,
               placeholder: str | None = None, caption=None) -> bool:
    """Is this element secret?

    AXSecureTextField (by role or subrole) always. For a text-capable role, the caption rule
    runs on the label AND the placeholder, because a web password input can arrive with only
    a placeholder (T5-R7.md §2). `caption` is `text -> bool`; None means the default English
    rule. Anything but False, and any exception, counts as secret, so a rule that cannot
    answer never leaks a value.
    """
    if role == "AXSecureTextField" or subrole == "AXSecureTextField":
        return True
    if role not in _SECRET_ROLES:
        return False
    rule = _default_caption if caption is None else caption
    if _hits(rule, label):
        return True
    return _hits(rule, placeholder)


def _collect_secret_values(elements: list, secret_caption=None, extra: tuple = (),
                          skip_short=frozenset()) -> list[tuple[str, str]]:
    """Secret values from EVERY parsed element, before any filter (T5-R7.md §1).

    None, "" and a value made only of bullets/asterisks/dots are not values. An unlabeled
    password field counts too: dropping it from the view must not leak its value through
    another element's label, value or the window title. T5-R10.md §3: the joined value of
    a full code run is a secret like any other. T5-R11.md point 5: a one-character value
    inside a run is a digit of a code, not a secret of its own, so run fields are skipped
    when they are short. Returns
    (value, kind) pairs, kind "password" for a password field and "code" for a joined run
    value; the kind decides how the value may be grouped when it is matched (point 4).
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(value, kind) -> None:
        if not isinstance(value, str) or value == "":
            return
        if all(ch in _SECRET_ONLY_CHARS for ch in value):
            return
        if value not in seen:
            seen.add(value)
            pairs.append((value, kind))

    for element in elements:
        if not isinstance(element, dict):
            continue
        role = element.get("role") or ""
        label = _text_of(element.get("label"))
        if not _is_secret(role, label, element.get("subrole"),
                          _text_of(element.get("placeholder")), secret_caption):
            continue
        value = element.get("value")
        if not isinstance(value, str) or value == "":
            continue
        if len(value) < 4 and id(element) in skip_short:
            continue                    # a digit of a run is not a secret of its own
        add(value, "password")
    for value in extra:
        add(value, "code")
    return pairs


def _field_text(value) -> str:
    """A row's text as a string, anything else as the empty string (never a crash)."""
    return value if isinstance(value, str) else ""


# "First digit", "2nd digit", "Digit three", "الرقم الأول": the place of a box, like a digit.
_ORDER_RE = re.compile(
    r"\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|last|one|two|three|four|five|six|seven|eight"
    r"|[1-8](?:st|nd|rd|th)"
    r"|(?:ال)?(?:[أا]ول[ى]?|ثاني[ةه]?|ثالث[ةه]?|رابع[ةه]?|خامس[ةه]?|سادس[ةه]?|سابع[ةه]?|ثامن[ةه]?|[أا]خير[ةه]?))\b", re.I)


# What an order word counts when the label names the place of a box ("First name" does not).
_PLACE_RE = re.compile(
    r"\b(?:digit|number|character|char|letter|box|field|cell|code|pin|otp)s?\b|\b(?:ال)?(?:رقم|خان[ةه]|رمز|حرف|كود|مربع)\b", re.I)


# "First of six", "الأول من ستة", "Second one": what may stand beside the order word and says no more.
_COUNT_RE = re.compile(
    r"\b(?:of|from|out|one|two|three|four|five|six|seven|eight|من|[أا]صل|واحد[ةه]?|[أا]ربع[ةه]?|خمس[ةه]?|ست[ةه]?|سبع[ةه]?"
    r"|ثماني[ةه]?)\b", re.I)


def _run_label_key(label: str) -> str:
    """A run label without digits (0-9, Arabic, Persian), order words and white space (§1c)."""
    text = _nfkc(_field_text(label))
    if text:
        rest = _ORDER_RE.sub("", text)
        if rest != text and not any(map(str.isalpha, _COUNT_RE.sub("", rest))):
            return "#"  # "First", "Second": places too, but not the same as no label
        if _PLACE_RE.search(rest):
            text = rest
    return _WHITESPACE_RE.sub("", text.translate(_DIGIT_REMOVE))


def _one_char_or_empty(value) -> bool:
    """Empty, or exactly one letter or digit after NFKC and trimming (§1b)."""
    text = _nfkc(_field_text(value)).strip()
    return text == "" or (len(text) == 1 and (text.isalpha() or text.isdigit()))


# Actions every element may have; they do not make a text or a picture something to press.
_PASSIVE_ACTIONS = frozenset(("showmenu", "scrolltovisible"))


def _can_be_pressed(element: dict) -> bool:
    """True for an operable role, or for any action besides a menu or scrolling to it."""
    if (element.get("role") or "") in _OPERABLE_ROLES:
        return True
    actions = element.get("actions")
    if not actions:
        return False
    if not isinstance(actions, (list, tuple)):
        return True
    return any(not isinstance(action, str)
               or action.replace(" ", "").replace("_", "").lower().removeprefix("ax") not in _PASSIVE_ACTIONS
               for action in actions)


def _wrapper_kind(element: dict) -> str:
    """"group" for a container (its own row is not shown), "image" for a picture, else ""."""
    role = element.get("role") or ""
    if role in SKIP_ROLES and role not in _OPERABLE_ROLES:
        return "group"
    return "image" if role == "AXImage" else ""


def _is_code_separator(element: dict) -> bool:
    """An element between two boxes: it cannot be operated and carries one character (§1).

    Real pages put every box or digit in a container of its own, often with a label
    ("Digit 1") or an action: a wrapper or a picture never ends a group. Whether boxes in
    named containers belong together is decided by those names (_box_names).
    """
    if _wrapper_kind(element):
        return True
    if _can_be_pressed(element):
        return False
    text = element.get("label")
    if not isinstance(text, str):
        text = element.get("value")
    if not isinstance(text, str):
        text = ""
    return len(_nfkc(text).strip()) <= 1


def _is_code_field(element: dict) -> bool:
    """A text field that can hold one character or nothing (T5-R11.md point 1b)."""
    if (element.get("role") or "") not in TEXT_ROLES:
        return False
    return _one_char_or_empty(element.get("value"))


def _blocks(elements: list, accept, separator=None) -> list[list[dict]]:
    """Maximal consecutive groups that `accept` allows, with only elements that
    `separator` allows (or nothing, when separator is None) between them.

    One structure for both code rules: a run is a group of one-character text fields with
    at most one-character non-operable elements between them; a piece group is a group of
    non-operable one-to-four-character texts with nothing between them but such texts. An
    element that neither accepts nor separates breaks the group, so a two-character field
    or an operable element ends one without spoiling the ones around it.
    """
    blocks: list[list[dict]] = []
    current: list[dict] = []
    for element in elements:
        if not isinstance(element, dict):
            if current:
                blocks.append(current)
                current = []
            continue
        if accept(element):
            current.append(element)
        elif separator is not None and separator(element):
            continue
        else:
            if current:
                blocks.append(current)
                current = []
    if current:
        blocks.append(current)
    return blocks


def _key_groups(fields: list[dict], names: dict[int, str] | None = None) -> list[list[dict]]:
    """Split fields into maximal groups whose labels agree with their digits removed.

    `names` (from _box_names) gives the name of a box that has no label of its own.
    """
    groups: list[list[dict]] = []
    last = None
    for field in fields:
        key = _run_label_key(field.get("label")) or (names or {}).get(id(field), "")
        if groups and key == last:
            groups[-1].append(field)
        else:
            groups.append([field])
        last = key
    return groups


def _box_names(elements: list) -> tuple[dict[int, str], set[int]]:
    """The name of every one-character box without a label: that of the container round it.

    Also the ids of the boxes with a name of their own: a label, or a name since the box before.

    "Digit 1", "Digit 2" is one name, so the boxes are one code; "Adults", "Children" are
    two, so they are a table. The nearest named container counts, else a picture; a box with
    neither goes on with the name before it. Names of one character say nothing.
    """
    names: dict[int, str] = {}
    own: set[int] = set()
    current, found = "", {}
    for element in elements:
        if not isinstance(element, dict):
            current, found = "", {}
        elif _is_code_field(element):
            current = found.get("group") or found.get("image") or current
            if found or _run_label_key(element.get("label")):
                own.add(id(element))
            found = {}
            names[id(element)] = current
        elif _is_code_separator(element):
            kind = _wrapper_kind(element)
            key = _run_label_key(_element_text(element)[0]) if kind else ""
            if len(key) > 1:
                found[kind] = key
        else:
            current, found = "", {}
    return names, own


def _filled_count(fields: list[dict]) -> int:
    return sum(1 for field in fields if _field_text(field.get("value")).strip())


def _all_placeholder(fields: list[dict]) -> bool:
    """True when every field shows its one-character placeholder and nothing else.

    Then the run is empty as before (T5-R11.md point 3): a value equal to a
    one-character placeholder counts as typed only when another field of the run differs
    from its placeholder, and all equal means nobody typed anything.
    """
    for field in fields:
        value = _field_text(field.get("value"))
        placeholder = _nfkc(_text_of(field.get("placeholder"))).strip()
        if not (value and len(placeholder) == 1 and _nfkc(value).strip() == placeholder):
            return False
    return True


def _trimmed(fields: list[dict]) -> list[dict]:
    """The fields without the empty ones at the two ends."""
    filled = [k for k, field in enumerate(fields) if _field_text(field.get("value")).strip()]
    return fields[filled[0]:filled[-1] + 1] if filled else []


def _runs_of_block(groups: list[list[dict]]) -> list[list[dict]]:
    """The runs of one block, given its groups of fields with the same label.

    A group is a run by its size alone. The one filled field directly before it may be its
    first box under another label (T5-R10.md §1c): it is taken in whenever the size still
    holds. If it is only a neighbour ("Middle initial" = A) it is hidden too, because doubt
    hides; _code_run_secrets then gives the joined value with and without it, so the code
    itself is hidden either way. Nothing else is taken in: four labels stay a table.
    """
    runs: list[list[dict]] = []
    previous: list[dict] = []
    for group in groups:
        first = previous[-1:] if _filled_count(previous) == 1 else []
        if first and _filled_count(first) and _is_run_group(first + group):
            if runs and runs[-1] is previous:
                runs.pop()
            runs.append(first + group)
        elif _is_run_group(group):
            runs.append(group)
        previous = group
    return runs


def _code_run_secrets(fields: list[dict]) -> list[str]:
    """The joined secrets of one run (T5-R11.md point 1 and point 4).

    Every unbroken stretch of filled boxes of 4 or more characters, and inside a stretch
    every group of fields with the same label of 4 or more: the first field may carry a
    different label, so a stretch whose labels differ is a secret as it stands too, which
    over-hides and never leaves a digit of the code visible. Empty boxes break a stretch.
    """
    secrets: list[str] = []

    def add_stretch(stretch: list[dict]) -> None:
        if not stretch:
            return
        whole = "".join(_field_text(field.get("value")).strip() for field in stretch)
        if len(whole) < 4:
            return
        secrets.append(whole)
        # The first or the last field may be only a neighbour with the same label (an empty
        # quantity that shows its placeholder 0): the code without it is a secret too.
        for part in (whole[1:], whole[:-1], whole[1:-1]):
            if len(part) >= 4 and part not in secrets:
                secrets.append(part)
        for group in _key_groups(stretch):
            joined = "".join(_field_text(field.get("value")).strip() for field in group)
            if len(joined) >= 4 and joined != whole:
                secrets.append(joined)

    stretch: list[dict] = []
    for field in fields:
        if _field_text(field.get("value")).strip():
            stretch.append(field)
        else:
            add_stretch(stretch)
            stretch = []
    add_stretch(stretch)
    return secrets


def _is_run_group(fields: list[dict]) -> bool:
    """The size rule (T5-R11.md point 1): 4 to 8 boxes, with or without the empty fields
    at the two ends, and at least one of them filled. Nine filled boxes are a table."""
    inner = _trimmed(fields)
    return bool(inner) and (4 <= len(fields) <= 8 or 4 <= len(inner) <= 8)


def _divided_runs(groups: list[list[dict]], names: dict[int, str], own: set[int]) -> list[list[dict]]:
    """Codes that a heading or a picture cuts in two inside a block of nine or more boxes.

    Every row of neighbouring groups that has the size of a code and holds a group of fewer
    than four boxes is one (rows may overlap: all of them are hidden). Not taken in are boxes
    with a label of their own and tables: three or more neighbouring groups of one size, either
    one box each with three names among them (they may come again: Mon..Fri twice) or nine boxes
    and more, each group with another name. A labelled box right before a row may be its first.
    """
    def key(group: list[dict]) -> str:
        return _run_label_key(group[0].get("label"))

    cells: set[int] = set()
    start = 0
    for end in range(1, len(groups) + 1):
        if (end < len(groups) and len(groups[end]) == len(groups[start]) < 4
                and not key(groups[end]) and id(groups[end][0]) in own):
            continue
        first = start if id(groups[start][0]) in own and not key(groups[start]) else start + 1
        size = len(groups[start])
        # No table: "or type" twice, or rows of several boxes that are eight or fewer together
        # or of which the first has no name.
        titles = {names.get(id(group[0])) for group in groups[first:end]}
        if (size == 1 and end - first >= 3 and (len(titles) >= 3 or end - first > 8)
                or size > 1 and first == start and len(titles) == end - first >= 3 and size * (end - first) > 8):
            # "or type" before the last digit of a code, then a table (or the other way round): the
            # cell beside a group that is no whole code belongs to the group.
            if size == 1 and first and not key(groups[first - 1]) and len(groups[first - 1]) in (2, 3, 5, 7):
                first += 1
            last = end
            if size == 1 and end < len(groups) and not key(groups[end]) and len(groups[end]) in (2, 3, 5, 7):
                last -= 1
            cells.update(range(first, last))
        start = end
    runs: list[list[dict]] = []
    for start, group in enumerate(groups):
        if start in cells or key(group):
            continue
        before = groups[start - 1] if start and key(groups[start - 1]) else []
        row: list[dict] = []
        small = False
        for end in range(start, len(groups)):
            if end in cells or end > start and key(groups[end]) or len(row) > 16:
                break
            row = row + groups[end]
            small = small or len(groups[end]) < 4
            if len(_trimmed(row)) > 8:
                break
            if small and end > start:
                runs.extend(_runs_of_block([before, row] if before else [row]))
    return runs


def _find_code_runs(elements: list) -> list[list[dict]]:
    """The one-box-per-digit code runs of a page, in tree order (T5-R11.md point 1).

    One pass over the elements, one structure for every case: the elements are cut into
    blocks of one-character text fields separated only by elements that cannot be operated
    and carry at most one character; each block is split by its label key and
    _runs_of_block picks the runs; one that shows only its placeholders is empty and is
    none. A field with a value of two
    or more characters ends a block, it does not spoil the blocks around it, and nine or
    more boxes stay a table. Called once per view; it never looks at the screen.
    """
    runs: list[list[dict]] = []
    blocks = _blocks(elements, _is_code_field, _is_code_separator)
    names, own = _box_names(elements) if any(len(block) >= 4 for block in blocks) else ({}, set())
    for block in blocks:
        groups = _key_groups(block, names)
        # Names split a block only where they leave no doubt: every box has a name of its own that
        # differs from the next (a table), or every name holds a whole code. A heading, a help
        # picture or a section in the middle of a code splits nothing. Nine or more boxes are
        # never one code: there the names count, and _divided_runs adds what they may have cut.
        if len(block) > 8:
            if len(block) <= 40:  # a code, its confirmation and more; beyond it a grid of cells
                runs.extend(run for run in _divided_runs(groups, names, own) if not _all_placeholder(run))
        elif not (all(len(group) >= 4 for group in groups)
                or len(groups) == len(block) and all(id(field) in own for field in block)):
            groups = _key_groups(block)
        runs.extend(run for run in _runs_of_block(groups) if not _all_placeholder(run))
    return runs


def _settle_placeholders(elements: list) -> None:
    """Empty every value that is only the field's own one-character placeholder.

    Inside a code run a typed 0 may look like the placeholder 0 and is kept (T5-R11.md
    point 3); everywhere else such a field is empty, as _record does for longer
    placeholders. Done in the parse, so every reader of the elements sees the same.
    """
    found = []
    for element in elements:
        if not isinstance(element, dict) or element.get("role") == "AXStaticText":
            continue
        placeholder = _nfkc(_text_of(element.get("placeholder"))).strip()
        value = element.get("value")
        if len(placeholder) == 1 and isinstance(value, str) and _nfkc(value).strip() == placeholder:
            found.append(element)
    if not found:
        return
    in_run = {id(field) for run in _find_code_runs(elements) for field in run}
    for element in found:
        if id(element) not in in_run:
            element["value"] = ""


_DIGITS_ONLY = set("0123456789")
# A secret of digits and separators may be written on the page with up to four separators
# between any two of its digits (T5-R9.md §1): white space, line breaks, brackets, dashes,
# dots, slashes, underscores and zero-width characters count; a letter does not, so
# "12a4" gets no grouped match.
_GROUP_SEPARATOR_CHARS = ("\t\n\r\v\f \u00a0\u2007\u2009\u202f"
                         + "".join(chr(c) for c in range(0x2010, 0x2016))
                         + ".-_/()[]{}<>​‌⁠﻿­")
_GROUP_SEPARATOR_CLASS = "[" + re.escape(_GROUP_SEPARATOR_CHARS) + "]"


def _comparison(text: str, fold: bool = False) -> tuple[str, list[int] | None, list[int] | None]:
    """The comparison text with each character's span in the original (T5-R9.md §1 step 2).

    NFKD per character, Arabic-Indic/Persian digits as 0-9, and white space of any length
    as ONE space (T5-R10.md §4), for the secret and for the text alike; the span covers
    the whole original run, so a matched secret hides all of it. The positions stay those
    of the original. With fold, every character is lower cased too, so a code written with
    letters matches in any case (T5-R11.md point 4); an ASCII text without white space is
    folded in one step and needs no span table.
    """
    if fold and text.isascii() and not _WHITESPACE_RE.search(text):
        return text.lower(), None, None
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for index, char in enumerate(text):
        pieces = unicodedata.normalize("NFKD", char) or char
        if all(piece.isspace() for piece in pieces):
            if chars and chars[-1] == " ":
                ends[-1] = index + 1          # the run of white space is one comparison space
                continue
            chars.append(" ")
            starts.append(index)
            ends.append(index + 1)
            continue
        for piece in pieces:
            piece = piece.translate(_DIGIT_TRANS)
            if fold:
                piece = piece.lower()
            chars.append(piece)
            starts.append(index)
            ends.append(index + 1)
    return "".join(chars), starts, ends


def _compare_text(text: str, fold: bool = False) -> str:
    """The comparison form of a secret (T5-R9.md §1 step 2, T5-R10.md §4).

    With fold the letters are lower cased as well, which is what a code with letters
    needs to match in any case (T5-R11.md point 4); a password keeps the R9 form.
    """
    if text.isascii() and not _WHITESPACE_RE.search(text):
        return text.lower() if fold else text
    return _comparison(text, fold)[0]


class _Secrets(list):
    """The (value, kind) pairs of one view with their search forms, prepared once.

    `forms` has one (fold, variants, pattern) per secret of 4+ characters. The object
    lives as long as the view it is made for, so no secret is kept after it.
    """

    def __init__(self, pairs):
        super().__init__(pairs)
        self.forms: list[tuple[bool, tuple[str, ...], re.Pattern | None]] = []
        for value, kind in self:
            if len(value) < 4:
                continue
            # folding only pays for a code that actually has a letter
            typed_code = kind != "code" and self._looks_like_a_code(value)
            fold = typed_code or kind == "code" and any(char.isalpha() for char in value)
            secret = _compare_text(value, fold)
            if not secret and kind != "code":
                continue
            variants = tuple(dict.fromkeys(
                form for form in (_compare_text(candidate, fold)
                                  for candidate in (value, _one_line(value, 10 ** 9))) if form))
            pattern = self._pattern(secret, "code" if typed_code else kind)
            if typed_code:  # it may be a password: never a part of longer words
                pattern = re.compile(r"(?<![^\W_])" + pattern.pattern + r"(?![^\W_])")
            self.forms.append((fold, variants, pattern))
        self.fold = any(fold for fold, _variants, _pattern in self.forms)

    @staticmethod
    def _looks_like_a_code(value: str) -> bool:
        """"X5Z6Q", "ZXQWVK" in one field: a page repeats such a code in parts and in any case."""
        value = value.strip()
        return (len(value) <= 12 and value.isalnum() and any(map(str.isalpha, value))
                and (any(map(str.isdigit, value)) or value.isupper()))

    @staticmethod
    def _pattern(secret: str, kind: str) -> re.Pattern | None:
        """Up to four separators between any two characters of a code or digits of a password."""
        if kind != "code":
            digits = "".join(char for char in secret if char in _DIGITS_ONLY)
            if len(digits) < 4 or not all(char in _DIGITS_ONLY or char in _GROUP_SEPARATOR_CHARS
                                          for char in secret):
                return None
            secret = digits
        if not secret:
            return None
        pattern = (_GROUP_SEPARATOR_CLASS + "{0,4}").join(re.escape(char) for char in secret)
        return re.compile(pattern if kind == "code" else r"(?<![0-9])" + pattern + r"(?![0-9])")


def _secret_mask(text: str, secrets: list[tuple[str, str]]) -> bytearray:
    """The mask of every secret of 4+ characters in `text`, on the original positions.

    A password value is matched as itself, as its one-line form, and — when it is 4+
    digits that are otherwise only separators — as its digits with 0 to 4 separators
    between any two, with no digit directly before or after the grouped hit (T5-R9.md §1).
    A joined run value is a code: the same with up to four separators between ANY two
    characters and with case ignored (T5-R11.md point 4). Every hit becomes a span on the
    original positions, and overlapping or touching spans join into one ••••. Short
    secrets (1-3) are not in the mask: _format_element handles them where a whole label
    or whole value equals them.
    """
    if not isinstance(secrets, _Secrets):
        secrets = _Secrets(secrets)
    mask = bytearray(len(text))
    if not secrets.forms or not text:
        return mask
    plain = _comparison(text)
    folded = _comparison(text, fold=True) if secrets.fold else plain

    hits: list[tuple[int, int]] = []
    for fold, variants, pattern in secrets.forms:
        haystack, starts, ends = folded if fold else plain
        found: list[tuple[int, int]] = []
        for variant in variants:
            start = haystack.find(variant)
            while start != -1:
                found.append((start, start + len(variant)))
                start = haystack.find(variant, start + 1)
        if pattern is not None:
            found.extend(match.span() for match in pattern.finditer(haystack))
        # without span tables the folded text has the positions of the original
        hits.extend(found if starts is None else
                    ((starts[start], ends[end - 1]) for start, end in found))
    if not hits:
        return mask
    hits.sort()
    merged: list[list[int]] = []
    for start, end in hits:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    for start, end in merged:
        for index in range(start, end):
            mask[index] = 1
    return mask


def _hide_secret_text(text: str, secrets: list[tuple[str, str]]) -> str:
    """Hide every secret of 4+ characters in `text` by position, one •••• per span.

    The original text is masked before the one-line form, so a secret that wraps a line
    break is hidden whole and no tail survives (T5-R9.md §1). A comparison text is built
    per character: NFKD, Arabic-Indic/Persian digits as 0-9, each character keeping its
    original position, and lower case for a code with letters (T5-R11.md point 4). Every
    secret of 4+ characters is searched there as itself and as its one-line form, and —
    for a secret of 4+ digits that is otherwise only separators, or for a joined code, up
    to four separators between any two characters — as its digits or characters with 0 to
    4 separators between any two, with no digit directly before or after the grouped hit
    for a password. All hits become spans on the original positions, overlapping or
    touching spans join into one ••••, and only then is the text one-lined and cut. Short
    secrets (1-3) are not replaced here: _format_element handles them where a whole label
    or whole value equals them.
    """
    mask = _secret_mask(text, secrets)
    if not any(mask):
        return text
    out: list[str] = []
    index = 0
    while index < len(text):
        if mask[index]:
            end = index
            while end < len(text) and mask[end]:
                end += 1
            out.append("••••")
            index = end
        else:
            out.append(text[index])
            index += 1
    return "".join(out)


def _shown_text(text: str, limit: int, secrets: list[tuple[str, str]]) -> str:
    """Secrets masked in the original, then one line, then cut.

    Masking happens before the cut and before the one-line form, so a secret that wraps a
    line break is hidden whole and no first half of a secret survives in a truncated
    label, value or title (T5-R9.md §1, T5-R7.md §1).
    """
    return _one_line(_hide_secret_text(text, secrets), 10 ** 9)[:limit]


def _element_text(element: dict) -> tuple[str, str]:
    """The text a non-operable element shows, and whether it is its label or its value."""
    label = _text_of(element.get("label"))
    if label:
        return label, "label"
    value = element.get("value")
    if isinstance(value, str) and value.strip():
        return value, "value"
    return "", "label"


def _is_piece(element: dict) -> bool:
    """A non-operable element with one to four characters of text (T5-R11.md point 2)."""
    if _can_be_pressed(element) or (element.get("role") or "") in TEXT_ROLES:
        return False
    text = _element_text(element)[0]
    return 1 <= len(_nfkc(text).strip()) <= 4


def _pieces_to_hide(elements: list, secrets: list[tuple[str, str]]) -> dict[int, str]:
    """The elements that are pieces of a repeated code (T5-R11.md point 2).

    Consecutive elements that cannot be operated and carry one to four characters are a
    piece; between them only such elements, so a group is one run of text. When the joined
    text of a group contains a secret of 4+ characters (a password, a code field or a
    joined run value), every element overlapping a hit is replaced whole by •••• and its
    row stays with its number and role. Operable elements are never pieces: a number pad
    or a page list keeps its label.
    """
    if not isinstance(secrets, _Secrets):
        secrets = _Secrets(secrets)
    if not secrets.forms:
        return {}
    hide: dict[int, str] = {}
    # Wrappers, images and empty texts stand between the pieces on real pages; they do not
    # end a block. Each block is read with every text, and without the labels of containers,
    # of pictures and of both (a label beside the digits is not part of the code, but a
    # picture may be a digit); each time also without the texts that hold no letter or digit
    # (a dot, a dash). So neither a sign or a label between the digits nor a sign that belongs
    # to the password keeps a piece in the view.
    for block in _blocks(elements, _is_piece, _is_code_separator):
        texts = [_element_text(element)[0] for element in block]
        kinds = [_wrapper_kind(element) for element in block]
        readings: list[list[str]] = []
        # The last two: pictures alone (each digit as a picture and as a text), wrappers alone.
        for left_out in ((), ("group",), ("image",), ("group", "image"), ("", "group"), ("", "image")):
            read = ["" if kind in left_out else text for text, kind in zip(texts, kinds)]
            for parts in (read, [text if any(map(str.isalnum, text)) else "" for text in read],
                          [text if len(text) > 1 or text.isdigit() else "" for text in read]):
                if parts not in readings:
                    readings.append(parts)
        for parts in readings:
            mask = _secret_mask("".join(parts), secrets)
            if not any(mask):
                continue
            start = 0
            for element, text in zip(block, parts):
                # A digit left out of this reading (a picture) but inside the code goes with it.
                if any(mask[start:start + len(text)]) or (
                        not text and 0 < start < len(mask) and mask[start - 1] and mask[start]
                        and any(map(str.isdigit, _element_text(element)[0]))):
                    hide[id(element)] = _element_text(element)[1]
                start += len(text)
    return hide


def _format_element(element: dict, secrets: list[tuple[str, str]], caption=None,
                    code_field: bool = False, piece_hide=None) -> str:
    raw_role = element.get("role") or ""
    role = raw_role.removeprefix("AX")
    label = _text_of(element.get("label"))
    value = element.get("value")
    if value is not None:
        value = str(value)
    if piece_hide and id(element) in piece_hide:
        # point 2: a piece of a repeated code is replaced whole; its row stays with its
        # number and role, and nothing of the piece survives
        if piece_hide[id(element)] == "value":
            return f'[{element.get("index")}] {role} "{label}" =••••'
        return f'[{element.get("index")}] {role} "••••"'
    secret = (_is_secret(raw_role, label, element.get("subrole"),
                        _text_of(element.get("placeholder")), caption)
              or code_field)
    original_label, original_value = label, value

    # a 1-3 character secret only where the WHOLE label or whole value equals it
    for short, _kind in secrets:
        if len(short) > _SHORT_SECRET_MAX:
            continue
        if _nfkc(label) == _nfkc(short):
            label = "••••"
        if value is not None and _nfkc(value) == _nfkc(short):
            value = "••••"

    shown_label = _shown_text(label, MAX_LABEL, secrets)
    shown_value = _shown_text(value, MAX_VALUE, secrets) if value is not None else None

    if raw_role == "AXCheckBox" and original_value is not None:
        # the state comes from the ORIGINAL value, before any short secret is hidden
        # (T5-R8.md §5): a 1-character secret must not turn =ticked into =unticked
        suffix = " =ticked" if original_value in ("1", "true", "True") else " =unticked"
    elif secret:
        # a secret element never shows its own value, not as its label either: a label
        # equal to the value becomes •••• and the suffix is =filled
        suffix = " =filled" if value not in (None, "") else ""
        if value not in (None, "") and _nfkc(original_label) == _nfkc(original_value):
            shown_label = "••••"
    elif raw_role in ("AXStaticText", "AXHeading") and (
        value == label or (value is not None and value.isdigit())
    ):
        suffix = ""
    elif shown_value not in (None, ""):
        suffix = f" ={shown_value}"
    else:
        suffix = ""
    return f'[{element.get("index")}] {role} "{shown_label}"{suffix}'


def _keep_roles(keep_roles) -> set[str]:
    """Normalize keep_roles: "AXLink", "Link" or either for the same role."""
    out: set[str] = set()
    for role in keep_roles or ():
        text = str(role)
        out.add(text)
        out.add(text.removeprefix("AX"))
        if not text.startswith("AX"):
            out.add("AX" + text)        # the caller may name the display form; rows carry the AX one
    return out


def _kept(role: str, force: set[str]) -> bool:
    """True when keep_roles names this role in either form (AX or display)."""
    return role in force or role.removeprefix("AX") in force


def to_lane_view(parsed: dict, keep_roles=None, secret_caption=None) -> str:
    """Render a parsed state the way the lane's observe() renders one.

    Same filters as lane.py, plus the T5-R7.md rules: secret values are collected from every
    element before any filter (an unlabeled password field is dropped from the view, but its
    value still counts), a secret of 4+ characters is replaced by •••• in every label, value
    and the window title — before the cut — and one of 1-3 characters only where the whole
    label or whole value equals it; an unlabeled text field whose caption marks it secret is
    dropped. T5-R6.md's static-text rules still hold. `secret_caption` is text -> bool and
    overrides the default English rule on the label and the placeholder; anything but False
    (or a raise) counts as secret. T5-R11.md: the code runs are found once and used for the
    =filled marks, the joined values (secrets and pieces), the one-character rule inside a
    run and the empty outside one; pieces of a repeated code are replaced whole by ••••.
    Every label, value and title is one line, a break as the two characters \\n. Roles in
    `keep_roles` are force-included even when the lane would drop them. Returns "" for a
    malformed parse.
    """
    if not isinstance(parsed, dict) or not isinstance(parsed.get("elements"), list):
        return ""
    force = _keep_roles(keep_roles)
    elements = parsed["elements"]
    # T5-R11.md: the runs are found once, here, and their result is used exactly where a
    # password field is treated: the filled fields show =filled, the joined value of a
    # full run is a secret like any other (§3), and the one-character values inside a run
    # are not secrets of their own (point 5).
    runs = _find_code_runs(elements)
    in_run = {id(field) for fields in runs for field in fields}
    code_fields: set[int] = set()
    joined: list[str] = []
    for fields in runs:
        for field in fields:
            if _field_text(field.get("value")).strip():
                code_fields.add(id(field))
        joined.extend(_code_run_secrets(fields))
    secret_pairs = _Secrets(_collect_secret_values(elements, secret_caption, tuple(joined), skip_short=in_run))
    secrets = [value for value, _kind in secret_pairs]
    # T5-R11.md point 2: a repeated code's pieces are replaced whole by ••••, row kept.
    piece_hide = _pieces_to_hide(elements, secret_pairs)

    visible: list[dict] = []
    for element in elements:
        if not isinstance(element, dict):
            continue
        role = element.get("role") or ""
        if role in SKIP_ROLES and not _kept(role, force):
            continue
        label = _text_of(element.get("label"))
        if not label and role not in TEXT_ROLES and not _kept(role, force):
            continue
        if not label and _is_secret(role, label, element.get("subrole"),
                                   _text_of(element.get("placeholder")), secret_caption):
            continue                     # an unlabeled password field: dropped, but counted
        visible.append(element)

    # §4: a static text equal to a secret element's value is never shown, wherever it stands
    secret_values = set(secrets)

    kept: list[dict] = []
    for k, element in enumerate(visible):
        if element.get("role") == "AXStaticText":
            text = element.get("label") or ""
            previous = visible[k - 1] if k > 0 else None
            if text in secret_values:
                continue                       # §4: a secret's text, wherever it stands
            if (previous is not None
                    and previous.get("role") in TEXT_ROLES
                    and previous.get("value") not in (None, "")
                    and text == previous.get("value")):
                continue                       # §3: repeats the value of the text box before it
            if not _kept(element.get("role") or "", force):
                me = _norm(text)
                neighbours = [visible[j] for j in (k - 1, k + 1) if 0 <= j < len(visible)]
                if me and any(
                    other.get("role") != "AXStaticText" and _norm(other.get("label")) == me
                    for other in neighbours
                ):
                    continue
        kept.append(element)

    lines: list[str] = []
    title = parsed.get("title")
    if title:
        lines.append(f'WINDOW: "{_shown_text(str(title), MAX_TITLE, secret_pairs)}"')
    for element in kept:
        lines.append(_format_element(element, secret_pairs, secret_caption,
                                    id(element) in code_fields, piece_hide))
    return "\n".join(lines)