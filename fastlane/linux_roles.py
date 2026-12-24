"""Linux AT-SPI role and secret normalisation for the fast lane (T8a).

Pure and offline: no driver, no screen, no network. The lane calls these helpers once per read so that

* AT-SPI role spellings (``"push button"``, ``"password text"``) become the macOS AX vocabulary the
  lane already branches on (``AXButton``, ``AXSecureTextField``, ...), and
* a password value never survives ingestion. A secret row keeps only ``filled``/not-filled (or nothing
  when the driver exposes no content-bearing field); an unknown role hides its content entirely;
  every other key is emptied, whatever the key is called, and every kept key is **rebuilt by type**
  so a driver key this module has never seen cannot smuggle content through an allow-listed name.

Rebuild rule for a secret/unknown row (nothing but numbers and real bools survive, and only under
known names):

* ``frame`` is rebuilt from its numeric axes only — booleans, strings, NaN/inf and non-numeric
  entries are dropped; an empty result is ``{}``.
* ``index``/``element_index``, ``depth`` and ``parent_index`` survive only as real ``int`` (a
  ``bool`` is not an int here).
* ``flags`` and the named state keys (``checked``, ``enabled``, ``selected``, ``focused``, ...) survive
  only as real ``bool``.
* ``element_token`` survives only when it has the form the real 0.21.0 rows carry
  (``"s<snapshot>:<index>"``, or ``None`` for an older driver); ``token`` and ``element_key`` have no
  established form in the review or in the recorded rows, so they are emptied on secret/unknown rows.
  Cost to the caller: a secret row cannot be clicked by token (or by ``element_key``) on Linux, but
  keeps ``element_index``/``index``, and a secret row is not writable anyway (typing is held), so the
  only loss is token-based stale-detection clicks on a password row.
* a key whose *name* is the secret (or contains it) is dropped entirely: real rows never carry
  runtime content in a key name, and dropping it costs nothing.
* every other key is emptied to ``""`` (the constant both cross-run reviews prefer), including nested
  dicts/lists, so no unseen key can leak.

``surface="darwin"`` is identity (the same list and the same objects) so Mac parity is untouched.
Any surface other than ``"darwin"``/``"linux"`` raises ``ValueError``.
"""

from __future__ import annotations

import dataclasses
import math
import re
import unicodedata
from typing import Any, Optional

__all__ = [
    "SECRET_DISPLAY_LABEL",
    "SECRET_DISPLAY_VALUE",
    "SECRET_LABEL",
    "normal_form",
    "role_alias_table",
    "canonical_role",
    "is_secret_row",
    "is_writable_row",
    "filled_marker",
    "normalize_rows",
    "normalize_elements",
]

SECRET_DISPLAY_LABEL = "password field"
SECRET_DISPLAY_VALUE = "\u2022\u2022\u2022\u2022"

# ---------------------------------------------------------------- caption rule (Linux)
# Applied to text-capable roles only (AXTextField/AXTextArea/AXComboBox), after canonical_role,
# and to every caption field a row carries (label, name, placeholder): a driver does not always
# expose the same caption in all three, and a shown secret goes into a model prompt and a log
# while a hidden ordinary field only costs a slower lane path, so doubt hides.
#
#   normal form  NFKC, diacritics and tatweel (U+0640) gone, hamza letters and ة/ه and ى/ي in one
#               form, lower case, `_` and `-` as spaces, camelCase cut apart. Read only by rules.
#   rule 1  always secret: the round-3 list plus the bare word `secret`,
#           access/security/recovery/encryption/signing/license key,
#           two-step/two-factor/2-step verification, التحقق بخطوتين, كلمات like كلمة,
#           مفتاح|مفاتيح + سري|سرية|أمان|تحقق|وصول|تشفير
#   rule 2  `code|codes` (AR `رمز`/`كود`/`رموز`/`أكواد`) secret unless the qualifier belongs to
#           it and nothing about signing in follows: directly before in English, directly after
#           in Arabic, or `code of|for [the|your|this] QUALIFIER` with nothing directly before
#           `code` and only number/name/code, digits or a bracket after the qualifier
#   rule 3  `token` secret unless followed by `of`
#   rule 4  `pin` secret as a noun, ordinary when followed by this|it|to|the
#
# Arabic words (point 2) match a listed word exactly after و ف ب ك ل and ال (also لل) come off
# their front, repeatedly, and at most one of ك ي ه ها نا كم comes off their end; ت and س are
# not prefixes. What is left over never makes a word match.
# Whole words only, any case; digits glued to a word (6-digit, 2FA); hyphen/underscore as word
# separators (access_token, one-time-code); plurals.
# `postcode`, `barcode`, `encode`, `decode` are single words and stay visible: only a standalone
# `code` token triggers rule 2.
_AR_DIACRITICS = re.compile(
    r"[\u0610-\u061A\u064B-\u065F\u0670\u0640\u06D6-\u06ED]"
)
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_AR_UNIFY = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي",
                          "ؤ": "و", "ة": "ه"})
_AR_WORD = re.compile(r"[\u0600-\u06FF]")
# Point 2: these come off a word's front, repeatedly, and at most one of these off its end.
_AR_PREFIX_STEPS = ("لل", "ال", "و", "ف", "ب", "ك", "ل")
_AR_SUFFIX_STEPS = ("ها", "نا", "كم", "ك", "ي", "ه")
# Round 8: the broken plurals of the rule-1 words that the suffix steps cannot reach.
_AR_PLURAL_FORMS = {"ارقام": "رقم", "اسرار": "سر"}


_APOSTROPHE_MAP = {ord(c): "'" for c in "\u2019\u2018\u02bc\u00b4\u0060\u2032\uff07"}


def normal_form(text: str) -> str:
    """The one caption form every rule reads (T8-R5 point 1).

    NFKC, diacritics and tatweel (U+0640) gone, hamza letters and ة/ه and ى/ي in one form,
    lower case, ``_`` and ``-`` as spaces, camelCase cut apart (``clientSecret`` ->
    ``client secret``). Idempotent; the rules never read the raw caption.
    """

    if not isinstance(text, str):
        text = str(text)
    # Every apostrophe is the plain one from here on (before NFKC, which takes some of them apart).
    s = unicodedata.normalize("NFKC", text.translate(_APOSTROPHE_MAP))
    s = _AR_DIACRITICS.sub("", s)
    s = s.translate(_AR_UNIFY)
    # camelCase is cut before the case fold, so it still sees the upper-case letter.
    # An acronym glued to a capitalised word splits (OTP Code -> otp code, 2FA Code -> 2 fa
    # code). The acronym run needs two capitals and the word two letters, so a plural "s" on
    # an acronym ("OTPs") is not cut as if it were a word; a digit before an acronym splits
    # too, so "2FACode" becomes "2 FA Code" and not "2 facode".
    s = re.sub(r"(?<=\d)(?=[A-Z]{2,}[a-z])", " ", s)
    # Capitals before a small known word are cut before that word ("APIkey" -> "API key", not
    # "AP Ikey"). Look-behinds of fixed length, so a long run of capitals is read once.
    s = re.sub(r"(?<=[A-Z]{2})(?=(?:codes?|keys?|values?|fields?|numbers?)(?![a-z]))", " ", s)
    s = re.sub(r"(?<=[A-Z]{2})(?=[A-Z][a-z]{2})", " ", s)
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s)
    s = s.lower()
    s = re.sub(r"[_-]", " ", s)
    s = s.translate(_AR_DIGITS)
    return re.sub(r"\s+", " ", s).strip()


def _strip_one_suffix(word: str) -> str:
    """At most one of ك ي ه ها نا كم off the end (point 2)."""

    for step in _AR_SUFFIX_STEPS:
        if len(word) > len(step) and word.endswith(step):
            return word[:-len(step)]
    return word


def _arabic_forms(word: str) -> frozenset:
    """Every form ``word`` can take under point 2, the identity included.

    The prefix and the single suffix are exact operations: a word is a listed word only when one
    of these forms equals a listed word, never because something is left over.
    """

    forms = {word}
    current = word
    for _ in range(4):
        stripped = current
        for step in _AR_PREFIX_STEPS:
            if stripped.startswith(step):
                stripped = stripped[len(step):]
                break
        if stripped == current:
            break
        current = stripped
        forms.add(current)
        forms.add(_strip_one_suffix(current))
    forms.add(_strip_one_suffix(word))
    expanded = set(forms)
    for form in list(forms):
        singular = _AR_PLURAL_FORMS.get(form)
        if singular:
            expanded.add(singular)
    return frozenset(form for form in expanded if form)


def _token_forms(token: str) -> frozenset:
    """The forms a caption token can take: Arabic words under point 2, English as it is."""

    if _AR_WORD.search(token):
        return _arabic_forms(token)
    return frozenset((token,))


# The closed qualifier lists (round 4, unchanged), written in the normal form (ة -> ه, أ -> ا):
# Arabic qualifiers stand after a code word, English ones stand before it (point 4).
_AR_QUALIFIERS = frozenset({
    "بريدي", "بريد", "خصم", "كوبون", "دوله", "مدينه", "منطقه", "منتج", "فرع", "عمله",
})
_EN_QUALIFIERS = frozenset({
    "promo", "promotion", "coupon", "discount", "voucher", "gift", "referral", "invite",
    "postal", "post", "zip", "country", "area", "dial", "dialling", "dialing", "city", "region",
    "currency", "language", "product", "item", "article", "colour", "color", "dress",
    "source", "bar", "qr", "tax", "branch", "sort", "swift", "airport", "flight",
    "course", "department", "error", "status",
})
_AR_CODE_WORDS = frozenset({"رمز", "كود", "رموز", "أكواد", "اكواد"})
_CODE_WORDS = frozenset({"code", "codes"}) | _AR_CODE_WORDS
_QUALIFIERS = _EN_QUALIFIERS | _AR_QUALIFIERS
_PIN_ORDINARY_FOLLOWED = frozenset({"this", "it", "to", "the"})
# `card`/`number` may stand between an English qualifier and the code word ("gift card code").
_CARD_INTERMEDIARY = frozenset({"card", "number"})
_LONE_KALIMAT = frozenset({"كلمه", "كلمات"})
# Point 2: a word about signing in after a code word defeats the ordinary reading. The phrases
# `log in`/`sign in`/`log on`/`sign on` are two tokens, so they are checked as a pair; `log`/`in`
# alone do not. T8-R7 point 1 adds `signin`, `signon`, `logon`, `authentication`,
# `authenticate`, `auth` and the Arabic `مصادقة`, `توثيق`.
_EN_SIGN_IN_WORDS = frozenset({
    "login", "access", "verification", "verify", "confirm", "confirmation", "unlock",
    "portal", "account", "sms", "email",
    # T8-R7 point 1: the words this round adds.
    "signin", "signon", "logon", "authentication", "authenticate", "auth",
})
_EN_SIGN_IN_PHRASES = (("log", "in"), ("sign", "in"), ("log", "on"), ("sign", "on"))
_AR_SIGN_IN_WORDS = frozenset({
    "دخول", "تسجيل", "تحقق", "تاكيد", "تفعيل", "فتح", "حساب",
    # T8-R7 point 1: Arabic (the token forms are the stems, e.g. مصادقه -> مصادق).
    "مصادقة", "مصادق", "توثيق",
})
# Point 1: after the qualifier of `code of|for [the|your|this] QUALIFIER` only these may follow.
_CODE_OF_FOLLOW_WORDS = frozenset({"number", "name", "code"})


# T8-R9 point 1: every apostrophe the caption rule treats as a quote — at a word edge and
# before s. One set for the token edges and the possessive, so they cannot drift.
_APOSTROPHES = "'’‘ʼ´`′＇"
_POSSESSIVE_RE = re.compile(r"\b(\w+)[" + re.escape(_APOSTROPHES) + r"]s\b")

# Rule 1 + rule 3, English, as phrases. Every word of a phrase may be singular or plural
# (T8-R9 point 3), so a word is an alternation of its singular and its plural and the phrase is
# the alternation of all of them. `pass` keeps its trailing digits ("Password123"); `token` is
# refused when `of` follows it; `pin` is handled separately because its ordinary form depends
# on the next word, not on a regex lookahead.
_EN_SECRET_GROUPS = (
    # (word specs, tail); a spec is a fixed word/fragment or an alternation of words, and a
    # two-word tuple is just that word's singular and plural.
    (("pass", ("word", "words", "code", "codes", "phrase", "phrases", "key", "keys")), r"\d*"),
    ((("otp", "otps", "totp", "totps"),), ""),
    ((("pwd", "pwds", "passwd", "passwds", "pswd", "pw", "pword", "passw", "passwrd"),), r"\d*"),
    ((("one", "ones"), ("time", "times"), ("code", "codes")), ""),
    ((r"(?:\d+|six|five|four|three)", ("digit", "digits"), ("code", "codes")), ""),
    ((("2", ("fa", "fas"))), ""),
    ((("2", ("fa", "fas"), ("code", "codes"))), ""),
    ((("two", "twos"), ("factor", "factors"), ("code", "codes")), ""),
    (("2", ("factor", "factors"), ("verification", "verifications")), ""),
    ((("authenticator", "authenticators"), ("code", "codes")), ""),
    ((("access", "accesses"), ("code", "codes")), ""),
    ((("verification", "verifications"), ("code", "codes", "number", "numbers")), ""),
    ((("security", "securities"), ("code", "codes", "number", "numbers")), ""),
    ((("cvv", "cvvs", "cvc", "cvcs"),), r"\d*"),
    ((("secret", "secrets"), ("key", "keys")), ""),
    ((("api", "apis"), ("key", "keys")), ""),
    ((("private", "privates"), ("key", "keys")), ""),
    ((("access", "accesses"), ("key", "keys")), ""),
    ((("security", "securities"), ("key", "keys")), ""),
    ((("recovery", "recoveries"), ("key", "keys")), ""),
    ((("encryption", "encryptions"), ("key", "keys")), ""),
    ((("signing", "signings"), ("key", "keys")), ""),
    ((("license", "licenses"), ("key", "keys")), ""),
    ((("two", "twos"), ("step", "steps"), ("verification", "verifications")), ""),
    ((("two", "twos"), ("factor", "factors"), ("verification", "verifications")), ""),
    ((("two", "twos", "2"), ("factor", "factors"), ("authentication", "authentications")), ""),
    ((("2", ("step", "steps"), ("verification", "verifications"))), ""),
    ((("recovery", "recoveries"), ("phrase", "phrases", "code", "codes", "word", "words")), ""),
    ((("seed", "seeds", "backup", "backups", "mnemonic", "mnemonics"),
      ("phrase", "phrases", "word", "words")), ""),
    ((("token", "tokens"),), r"(?!\s*of\b)"),
)


def _secret_alt(spec):
    """One word slot: a fixed word/fragment or an alternation of words (singular | plural)."""

    if isinstance(spec, str):
        return spec
    return "(?:" + "|".join(spec) + ")"


def _secret_phrase(*specs, tail=""):
    """A rule-1 phrase with every word optionally plural, in the normal form's spacing."""

    return r"\s*".join(_secret_alt(spec) for spec in specs) + tail


_EN_SECRET_BODY = "|".join(
    _secret_phrase(*specs, tail=tail) for specs, tail in _EN_SECRET_GROUPS
)

# Point 3, Arabic: `كلمات` like `كلمة`, `مفتاح|مفاتيح` with one of سري|سرية|أمان|تحقق|وصول|تشفير,
# and التحقق بخطوتين. Each pattern is a run of listed words (point 2), so the article and the
# prefixes come off through the token forms, not through a regex over the raw caption. The table
# is written in the ordinary spelling and put through the normal form, so it matches the input.
def _ar_table(*patterns: tuple) -> tuple:
    """The phrase table in the normal form (ة -> ه, أ/إ/آ -> ا, ى -> ي)."""

    table = []
    for pattern in patterns:
        table.append(tuple(
            word.replace("ة", "ه").replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
            .replace("ى", "ي")
            for word in pattern
        ))
    return tuple(table)


_AR_SECRET_PHRASES = _ar_table(
    ("كلمة", "مرور"), ("كلمة", "سر"), ("كلمة", "سرية"), ("كلمة", "أمان"),
    ("كلمة", "تحقق"), ("كلمة", "وصول"), ("كلمة", "تشفير"), ("كلمة", "دخول"),
    ("كلمات", "مرور"), ("كلمات", "سر"), ("كلمات", "سرية"), ("كلمات", "أمان"),
    ("كلمات", "تحقق"), ("كلمات", "وصول"), ("كلمات", "تشفير"), ("كلمات", "دخول"),
    ("رمز", "بطاقة"), ("رمز", "بطاقة", "سري"), ("رمز", "بطاقة", "سرية"),
    ("كود", "بطاقة"), ("كود", "بطاقة", "سري"),
    ("رقم", "بطاقة"), ("رقم", "بطاقة", "سري"),
    ("رقم", "سري"), ("رقم", "سرية"), ("رقم", "تحقق"), ("رقم", "أمان"), ("رقم", "دخول"),
    ("مفتاح", "سري"), ("مفتاح", "سرية"), ("مفتاح", "أمان"), ("مفتاح", "تحقق"),
    ("مفتاح", "وصول"), ("مفتاح", "تشفير"),
    ("مفاتيح", "سري"), ("مفاتيح", "سرية"), ("مفاتيح", "أمان"), ("مفاتيح", "تحقق"),
    ("مفاتيح", "وصول"), ("مفاتيح", "تشفير"),
    ("مفاتح", "سري"), ("مفاتح", "سرية"), ("مفاتح", "أمان"), ("مفاتح", "تحقق"),
    ("مفاتح", "وصول"), ("مفاتح", "تشفير"),
    ("تحقق", "بخطوتين"),
)

SECRET_LABEL = re.compile(r"(?<!\w)(?:" + _EN_SECRET_BODY + r")(?!\w)", re.I)

_UNKNOWN = "AXUnknown"
_SECURE = "AXSecureTextField"
_TEXT_CAPABLE = frozenset({"AXTextField", "AXTextArea", "AXComboBox"})
_CHECKABLE = frozenset({"AXCheckBox", "AXRadioButton"})

# Keys a secret or unknown row is allowed to keep at all. Everything else is emptied, whatever its
# name and whatever it holds (including nested dicts and lists), so a driver key this module has
# never seen cannot leak content. Keys the module has never seen are safe by default.
_ALLOWED_KEYS = frozenset({
    "role", "label", "value", "secret", "filled", "writable", "known",
    "index", "element_index", "element_token", "element_key", "token",
    "frame", "depth", "parent_index", "flags",
})

# State booleans carry no content; a bool under any other name is still emptied, because the
# rule is "whatever its name" and only the named state keys may survive.
_STATE_BOOL_KEYS = frozenset({
    "checked", "enabled", "selected", "focused", "focusable", "editable", "read_only",
    "readonly", "visible", "sensitive", "interactive", "expanded", "collapsed",
    "in_web_content", "modal", "invalid", "indeterminate", "mixed", "busy", "state",
})

_INDEX_KEYS = frozenset({"index", "element_index"})
_DEPTH_KEYS = frozenset({"depth"})
_PARENT_KEYS = frozenset({"parent_index"})
_NO_FORM_KEYS = frozenset({"token", "element_key"})

# The real element_token form recorded in the 0.21.0 rows: "s<snapshot-hex>:<index>". None means
# "no token" (older drivers), which is also the real shape.
_ELEMENT_TOKEN_RE = re.compile(r"^s[0-9a-fA-F]+:\d+$")

# String fields that can carry content. On a secret/unknown row a key named after any of these
# (or containing one) is dropped, because real rows never name a key after runtime content.
_CONTENT_TEXT_KEYS = (
    "value", "name", "label", "description", "placeholder", "title", "text", "help",
    "tooltip", "subrole", "hint",
)


def _content_texts(row: dict) -> tuple[str, ...]:
    """Every non-empty string content in a row, top-level and nested, for key-name scrubbing."""

    texts = []
    seen = set()

    def walk(value: Any, depth: int) -> None:
        if depth > 8:
            return
        if isinstance(value, str):
            if len(value) >= 6 and value not in seen:
                seen.add(value)
                texts.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item, depth + 1)

    walk(row, 0)
    return tuple(texts)


def _named_after_secret(key: str, texts: tuple[str, ...]) -> bool:
    """True when ``key`` is or contains a content string; real rows never have such a key."""

    if not texts:
        return False
    for text in texts:
        if len(text) >= 6 and (key == text or text in key):
            return True
    return False


def _rebuild_frame(value: Any, texts: tuple[str, ...]) -> Any:
    """Keep only the numeric axes of a frame: no bool, no NaN/inf, no content, no secret-named key."""

    if not isinstance(value, dict):
        return ""
    kept = {}
    for key, item in value.items():
        if not isinstance(key, str) or _named_after_secret(key, texts):
            continue
        if type(item) in (int, float) and math.isfinite(item):
            kept[key] = item
    return kept


def _rebuild_kept(key: str, value: Any, texts: tuple[str, ...]) -> Any:
    """Rebuild one allow-listed key on a secret/unknown row, or "" to drop it."""

    if key in _INDEX_KEYS or key in _DEPTH_KEYS or key in _PARENT_KEYS:
        return value if type(value) is int else ""
    if key == "flags" or key in _STATE_BOOL_KEYS:
        return value if type(value) is bool else ""
    if key == "frame":
        return _rebuild_frame(value, texts)
    if key == "element_token":
        if value is None:
            return None
        if isinstance(value, str) and _ELEMENT_TOKEN_RE.match(value):
            return value
        return ""
    if key in _NO_FORM_KEYS:
        # No established form for token/element_key in the review or the recorded rows: empty them.
        return ""
    # role/label/value/secret/filled/writable/known are overwritten by the normalised constants.
    return value


def _redact(row: dict, role: str, label: str, value: str, secret: bool,
            filled: Optional[bool], writable: bool, known: bool) -> dict:
    """Copy a row keeping only allow-listed keys, each rebuilt by type, plus the constants."""

    texts = _content_texts(row)
    out = {}
    for key, item in row.items():
        if not isinstance(key, str) or _named_after_secret(key, texts):
            continue  # a key named after content cannot occur in real rows; dropping costs nothing
        if key in _ALLOWED_KEYS:
            out[key] = _rebuild_kept(key, item, texts)
        elif key in _STATE_BOOL_KEYS:
            out[key] = item if type(item) is bool else ""
        else:
            out[key] = ""
    out["role"] = role
    out["label"] = label
    out["value"] = value
    out["secret"] = secret
    out["filled"] = filled
    out["writable"] = writable
    out["known"] = known
    return out


_ALIASES = {
    # buttons and links
    "button": "AXButton",
    "push button": "AXButton",
    "toggle button": "AXButton",
    "link": "AXLink",
    # tabs and menus
    "page tab": "AXTab",
    "tab": "AXTab",
    "menu item": "AXMenuItem",
    # choices
    "check box": "AXCheckBox",
    "radio button": "AXRadioButton",
    "combo box": "AXComboBox",
    "pop up": "AXPopUpButton",
    "popup menu": "AXPopUpButton",
    # text
    "entry": "AXTextField",
    "text": "AXTextArea",
    "password text": "AXSecureTextField",
    "password": "AXSecureTextField",
    # static text
    "label": "AXStaticText",
    "static": "AXStaticText",
    "static text": "AXStaticText",
    "heading": "AXHeading",
    # containers
    "panel": "AXGroup",
    "frame": "AXGroup",
    "group": "AXGroup",
    "page pane": "AXGroup",
    "app panel": "AXGroup",
    "window": "AXWindow",
    "dialog": "AXWindow",
    "document": "AXWebArea",
    "web area": "AXWebArea",
    "document web": "AXWebArea",
    "scroll pane": "AXScrollArea",
    "scroll bar": "AXScrollArea",
    "tool bar": "AXToolbar",
    "menu bar": "AXMenuBar",
    "menu": "AXMenuBar",
    "image": "AXImage",
    "icon": "AXImage",
    "graphic": "AXImage",
}

def role_alias_table() -> dict:
    """Raw AT-SPI role spelling -> canonical AX role (lowercase keys, trimmed on lookup)."""

    return dict(_ALIASES)


def canonical_role(raw_role: Any) -> str:
    """Canonical AX role for a raw role name; unknown/empty -> ``AXUnknown``.

    Trimmed and lowercased, so ``"Push Button "`` and ``"PASSWORD TEXT"`` resolve. Anything that is
    not an AT-SPI spelling (including an AX name and an underscore variant such as
    ``"password_text"``) is ``AXUnknown`` and content-suppressed. ``normalize_rows`` is idempotent:
    a row that already carries the normalised flags keeps its AX role.
    """

    if not isinstance(raw_role, str):
        return _UNKNOWN
    return _ALIASES.get(raw_role.strip().lower(), _UNKNOWN)


def _row_label(row: dict) -> str:
    """The caption a row carries: ``label``, else ``name`` (what a driver with no caption puts there)."""

    value = row.get("label") or row.get("name") or ""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _filled_marker_raw(row: dict) -> Optional[bool]:
    """True/False from the calibrated content field (``value``), None when the driver exposes none.

    A placeholder-equal value counts as empty. Only ``value`` is read by default: whether the driver
    also copies the typed text into ``name``/``label`` is probe P3's call, and claiming "filled" from
    a caption would be a guess.
    """

    if "value" not in row:
        return None
    value = row.get("value")
    if value is None:
        return False
    if not isinstance(value, str):
        value = str(value)
    placeholder = row.get("placeholder")
    if isinstance(placeholder, str) and placeholder and value == placeholder:
        return False
    return value != ""


def _tokens_with_spans(text: str) -> tuple:
    """The words of a caption with their raw spans, edge punctuation stripped.

    The spans are what lets a bracket be read as a bracket: the stripped token of
    ``(optional)`` is just ``optional``, so a token list alone cannot tell it from a word.
    """

    tokens, spans = [], []
    for match in re.finditer(r"\S+", text):
        token = match.group(0).strip(".,!?;:()'\"“”«»" + _APOSTROPHES)
        if token:
            tokens.append(token)
            spans.append(match.span())
    return tokens, spans


def _tokens(s: str) -> list:
    """Words with edge punctuation dropped, so ``(code)`` and ``code.`` are the word ``code``."""

    return _tokens_with_spans(s)[0]


def _pin_is_secret(tokens: list) -> bool:
    """Rule 4: `pin`/`pins` as a noun, except when the next word is this|it|to|the.

    Round 8: a possessive (`pin's`) is never the ordinary `pin this/it/to/the` form.
    """

    for i, tok in enumerate(tokens):
        if tok.endswith("'s"):
            if tok[:-2] in ("pin", "pins"):
                return True
            continue
        if tok in ("pin", "pins"):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if nxt not in _PIN_ORDINARY_FOLLOWED:
                return True
    return False


def _arabic_secret_phrase(forms: list) -> bool:
    """Point 3: a run of listed Arabic words (كلمات like كلمة, مفتاح + سري|... , بخطوتين)."""

    for pattern in _AR_SECRET_PHRASES:
        size = len(pattern)
        for i in range(len(forms) - size + 1):
            if all(pattern[k] in forms[i + k] for k in range(size)):
                return True
    return False


def _follows_sign_in(plain: list, forms: list, i: int) -> bool:
    """Point 2: a word about signing in after the code word at i defeats the ordinary reading."""

    for j in range(i + 1, len(plain)):
        if forms[j] & _EN_SIGN_IN_WORDS or forms[j] & _AR_SIGN_IN_WORDS:
            return True
        if j + 1 < len(plain) and (plain[j], plain[j + 1]) in _EN_SIGN_IN_PHRASES:
            return True
    return False


def _matching_bracket(text: str, start: int) -> int:
    """The offset of the bracket that closes the one at ``start``, or -1 when it is unclosed."""

    if start >= len(text) or text[start] not in "([":
        return -1
    close = ")" if text[start] == "(" else "]"
    depth = 0
    for k in range(start, len(text)):
        if text[k] == text[start]:
            depth += 1
        elif text[k] == close:
            depth -= 1
            if depth == 0:
                return k
    return -1


def _has_secret_word(text: str, plain: list, forms: list) -> bool:
    """Rule 1's secret bodies and words, on input that is already in the normal form.

    Round 8: a plural (`secrets`, `API keys`) and a possessive (`secret's`) count like the
    singular. The possessive is read before the words are cut, so `client secrets' value` and
    `كلمات المرور's` are the same caption as their possessive-less form; the leftover never
    makes an ordinary word secret.
    """

    possessive = _POSSESSIVE_RE.sub(r"\1", text)
    if possessive != text:
        text = possessive
        plain = _tokens(text)
        forms = [_token_forms(tok) for tok in plain]

    if SECRET_LABEL.search(text):
        return True
    if "secret" in plain or "secrets" in plain:
        return True
    if _arabic_secret_phrase(forms):
        return True
    if any(f == "سر" or f == "أسرار" for group in forms for f in group):
        return True
    return len(plain) == 1 and bool(forms[0] & _LONE_KALIMAT)


def _bracket_holds_secret(inner: str) -> bool:
    """True when a bracket holds a secret word or a word of point 1, so it cannot be skipped.

    Point 2 lets a bracket after the qualifier stand in for no following word, but a bracket
    that itself names a secret or a word about signing in must not open the ordinary reading:
    doubt hides.
    """

    text = normal_form(inner)
    plain, _spans = _tokens_with_spans(text)
    forms = [_token_forms(tok) for tok in plain]
    if _has_secret_word(text, plain, forms):
        return True
    if _code_word_is_secret(plain, forms, _tokens_with_spans(text)[1], text):
        # A code word that is secret by rule 2 on its own keeps the bracket from being skipped
        # (T8-R9 point 2); an ordinary code word such as (promo code) does not.
        return True
    for j in range(len(plain)):
        if forms[j] & _EN_SIGN_IN_WORDS or forms[j] & _AR_SIGN_IN_WORDS:
            return True
        if j + 1 < len(plain) and (plain[j], plain[j + 1]) in _EN_SIGN_IN_PHRASES:
            return True
    return False


def _tail_after_qualifier(plain: list, spans: list, text: str, from_index: int) -> bool:
    """Point 1: from the token after the qualifier, only number|name|code, digits and a
    bracketed group may follow.

    The bracket is read at its raw position, so its contents are not following words; a bracket
    holding a secret word or a word of point 1 does not close the phrase. Round 8: the whole
    bracket is skipped, also when several words stand in it. Doubt hides.
    """

    k = from_index
    while k < len(plain):
        raw = text[spans[k][0]:spans[k][1]]
        if raw[:1] in "([":
            close = _matching_bracket(text, spans[k][0])
            if close < 0 or _bracket_holds_secret(text[spans[k][0] + 1:close]):
                return False
            # Every token that starts at or before the closing bracket is part of the bracket.
            k += 1
            while k < len(plain) and spans[k][0] <= close:
                k += 1
            continue
        tok = plain[k]
        if tok in _CODE_OF_FOLLOW_WORDS or tok.isdigit():
            k += 1
            continue
        return False
    return True


def _code_word_ordinary(plain: list, forms: list, i: int, spans: list, text: str) -> bool:
    """Point 4: the qualifier must belong to this code word.

    English: directly before it, or `card|number` between the qualifier and it ("gift card
    code"), and nothing about signing in may follow. Arabic: directly after it ("رمز الدولة"),
    again with nothing about signing in after. Or `code of|for [the|your|this] QUALIFIER` with
    no other word directly before `code` and nothing but number/name/code, digits or a bracket
    after the qualifier. Everything else with a code word is secret (doubt hides).
    """

    if _AR_WORD.search(plain[i]):
        return (i + 1 < len(forms)
                and bool(forms[i + 1] & _AR_QUALIFIERS)
                and not _follows_sign_in(plain, forms, i))
    if i >= 1 and bool(forms[i - 1] & _EN_QUALIFIERS):
        return not _follows_sign_in(plain, forms, i)
    if (i >= 2 and bool(forms[i - 1] & _CARD_INTERMEDIARY)
            and bool(forms[i - 2] & _EN_QUALIFIERS)):
        return not _follows_sign_in(plain, forms, i)
    if (i == 0 and len(plain) >= 4 and plain[1] in ("of", "for")
            and plain[2] in ("the", "your", "this")
            and bool(forms[3] & _EN_QUALIFIERS)
            and _tail_after_qualifier(plain, spans, text, 4)):
        return True
    return False


def _code_word_is_secret(plain: list, forms: list, spans: list, text: str) -> bool:
    """Point 4: every code word must be ordinary, or the caption is secret (doubt hides)."""

    for i, word in enumerate(forms):
        if plain[i].endswith("'s"):                    # `code's` is the code word itself
            word = _token_forms(plain[i][:-2])
        if word & _CODE_WORDS and not _code_word_ordinary(plain, forms, i, spans, text):
            return True
    return False


# A name written as one word (`confirmpassword`, `OTPCODE`, `pin1`) is read as its spaced twin.
# The words it may be cut into: those of the rules above, the ordinary qualifiers (so that
# `zipcode` is `zip code` and stays ordinary) and the usual words round a login field.
_TWIN_WORDS = (
    frozenset(w for specs, _tail in _EN_SECRET_GROUPS for spec in specs
              for w in ((spec,) if isinstance(spec, str) else spec) if w.isalpha())
    | frozenset(w for w in _CODE_WORDS if w.isascii()) | _EN_QUALIFIERS | _EN_SIGN_IN_WORDS
    | frozenset("""pin pins secret secrets password passwords passcode passcodes passphrase mfa in on
        sign log factor step new old my your the enter current confirm repeat again user admin app
        client account bank card wallet master session refresh bearer device pairing activation
        activate reset secure key keys number numbers phrase word words digits value field id
        phone name text wifi""".split())
)
_TWIN_LONGEST = max(map(len, _TWIN_WORDS))
_TWIN_TOKEN_RE = re.compile(r"[^\W\d_]+\d*")
# Whatever stands before them, these endings name a secret (`acmetoken`, `clientsecret`).
_TWIN_TAIL_RE = re.compile(r"(?<=\w)(?:password|passwd|pwd|passcode|passphrase|secret|token)s?$")
# Arabic without the space before the article: `رمزالتحقق` is `رمز التحقق`.
_TWIN_ARABIC_RE = re.compile(r"\b((?:ال)?(?:رمز|رموز|كود|اكواد|كلمه|كلمات|رقم|مفتاح|مفاتيح))(?=ال\w)")

# In the twin every bracket reads like a round one, and a sign that joins two words like a space
# (`[pincode]`, `user[pin]`, `login.code`, `otp#1`).
_TWIN_SIGNS = str.maketrans(
    {**dict.fromkeys("[{<", " ("), **dict.fromkeys("]}>", ") "), **dict.fromkeys("#*=|/\\.+~&@^%$", " ")})
# Any other signs between two word characters stand alone (`pincode(required)`, `PIN:(4)`), not an
# apostrophe: `code's` is read by the possessive rule.
_TWIN_INNER_RE = re.compile(rf"(?<=\w)([^\w\s{re.escape(_APOSTROPHES)}]+)(?=\w)")


def _twin_of_word(word: str) -> str:
    """`word` cut into words of _TWIN_WORDS, the longest first; unchanged if that is not possible."""

    tail = _TWIN_TAIL_RE.search(word)
    if tail:
        return word[:tail.start()] + " " + tail.group(0)
    # cut[i]: the length of the word to take at i so that the rest can be cut as well
    size = len(word)
    cut = [0] * size + [1]
    for i in range(size - 1, -1, -1):
        for n in range(min(_TWIN_LONGEST, size - i), 0, -1):
            if cut[i + n] and word[i:i + n] in _TWIN_WORDS:
                cut[i] = n
                break
    if not cut[0]:
        return word
    parts, i = [], 0
    while i < size:
        parts.append(word[i:i + cut[i]])
        i += cut[i]
    return " ".join(parts)


def _spaced_twin(text: str) -> str:
    """The caption with every one-word name cut into its words and digits after a word cut off."""

    def twin(match) -> str:
        token = match.group(0)
        word = token.rstrip("0123456789")
        digits = token[len(word):]
        return _twin_of_word(word) + (" " + digits if digits else "")

    text = _TWIN_INNER_RE.sub(r" \1 ", text.translate(_TWIN_SIGNS))
    text = _TWIN_ARABIC_RE.sub(r"\1 ", text)
    return _TWIN_TOKEN_RE.sub(twin, text)


def _plain_sign(char: str, invisible: str) -> str:
    """The plain form of one character that is not ASCII; letters and digits stay."""
    if char in _ARABIC_SIGNS:
        return _ARABIC_SIGNS[char]
    if char in _KEPT_SIGNS or char.isalnum():
        return char
    kind = unicodedata.category(char)
    if kind == "Cf" or "\ufe00" <= char <= "\ufe0f" or char == "\u20e3":
        return invisible  # a direction mark, a zero-width space, a soft hyphen, the tail of an emoji
    if kind in ("Ps", "Pe"):
        return "(" if kind == "Ps" else ")"
    return " " if kind[0] in "PS" else char


_ARABIC_SIGNS = {"\u060c": ",", "\u061b": ";", "\u061f": "?", "\u06d4": "."}
_KEPT_SIGNS = frozenset("\u201c\u201d\u00ab\u00bb" + _APOSTROPHES)


def _plain_signs(text: str, invisible: str = "") -> str:
    """Signs of other scripts as plain ones, dashes, bullets and emoji as a space.

    A name reads the same with any of them beside it (`PIN\u061f`, a lock before `PIN`).
    """
    if text.isascii():
        return text
    return re.sub(r"\s+", " ", "".join(c if c.isascii() else _plain_sign(c, invisible) for c in text)).strip()


def _caption_is_secret(caption: str) -> bool:
    """The T8-R5 caption rule for one caption string (points 1-4).

    The caption goes through the normal form once; every rule reads only that. If the caption is
    ordinary as it stands, its spaced twin is read as well: that can only hide more.
    """

    if not isinstance(caption, str):
        caption = str(caption)
    raw = normal_form(caption)
    text = _plain_signs(raw)
    texts = [text]
    if not raw.isascii():
        # an invisible mark inside a word joins (`pass|word`) or separates (`PIN|required`)
        apart = _plain_signs(raw, " ")
        if apart != text:
            texts.append(apart)
    for text in texts:
        if _text_is_secret(text):
            return True
        twin = _spaced_twin(text)
        if twin != text and _text_is_secret(twin):
            return True
    return False


def _text_is_secret(text: str) -> bool:
    """Rules 1 to 4 on a caption in the normal form."""

    if not text:
        return False
    plain, spans = _tokens_with_spans(text)
    forms = [_token_forms(tok) for tok in plain]
    if not forms:
        return False

    # rule 1: the English secret bodies (password/OTP/key families), the bare word `secret`,
    # the Arabic phrases, and a lone كلمة/كلمات.
    if _has_secret_word(text, plain, forms):
        return True

    # rule 2: a code word is secret unless the qualifier belongs to it.
    if _code_word_is_secret(plain, forms, spans, text):
        return True

    # rule 4 (`pin` as a noun); rule 3's `token ... of` is already in the English body.
    return _pin_is_secret(plain)


_CAPTION_KEYS = ("label", "name", "placeholder", "description", "title", "help")


def _row_captions(row: dict) -> list:
    """The caption fields of a row, in order: label, name, placeholder, description, title, help.

    A caption that is not text is read as str(...) (point 5), so a list holding a secret word
    still hides; None is not a caption.
    """

    caps = []
    for key in _CAPTION_KEYS:
        value = row.get(key)
        if value is None:
            continue
        text = value if isinstance(value, str) else str(value)
        if text and text not in caps:
            caps.append(text)
    return caps


def _secret_from_raw(row: dict, canon: str) -> bool:
    """A row holds a secret when it is a secure field or a text field/area/combo box whose caption
    (any of label/name/placeholder) names a password. The contract applies the caption rule to
    text-capable roles only; an unknown role is hidden by its own rule whatever its caption says.
    """

    if canon == _SECURE:
        return True
    return canon in _TEXT_CAPABLE and any(_caption_is_secret(c) for c in _row_captions(row))


def _writable_ok(row: dict, canon: str) -> bool:
    if canon not in _TEXT_CAPABLE:
        return False
    if row.get("enabled") is False:
        return False
    if row.get("editable") is False:
        return False
    if row.get("read_only") is True:
        return False
    return True


_AX_ROLES = frozenset(_ALIASES.values())


def _canonical_of(row: dict) -> str:
    """Canonical role for a raw or normalised row.

    Normalised rows already carry an AX role from the vocabulary (``AXTextField`` etc.); those are
    kept rather than re-read through the AT-SPI table, so a second pass cannot turn them unknown.
    ``canonical_role`` itself stays strict (an AX name is not an AT-SPI spelling).
    """

    role = row.get("role")
    if isinstance(role, str) and role in _AX_ROLES:
        return role
    return canonical_role(role)


def is_secret_row(row: dict) -> bool:
    """True when the row carries a password.

    Works on raw driver rows and on normalised ones (a normalised secret row carries ``secret=True``).
    This is the Linux classifier: on darwin the lane uses its own ``_secret`` and the normalisers
    below are identity, so nothing here changes Mac behaviour.
    """

    if not isinstance(row, dict):
        return False
    if all(key in row for key in ("secret", "writable", "known")) and isinstance(row.get("secret"), bool):
        return row["secret"]
    canon = _canonical_of(row)
    return _secret_from_raw(row, canon)


def is_writable_row(row: dict) -> bool:
    """True only for a non-secret, enabled text field/area/combo box.

    Unknown roles are not writable (typing is held), and check boxes are not writable.
    """

    if not isinstance(row, dict):
        return False
    canon = _canonical_of(row)
    if canon not in _TEXT_CAPABLE:
        return False
    if is_secret_row(row):
        return False
    return _writable_ok(row, canon)


def filled_marker(row: dict) -> Optional[bool]:
    """True / False / None for a secret (or any) row.

    ``None`` means the driver exposed no content-bearing field, so "filled" is unknown and the view
    must not claim it. A normalised row answers from its own ``filled`` (which may itself be None).
    """

    if not isinstance(row, dict):
        return None
    if "filled" in row and "writable" in row and "known" in row:
        return row["filled"]
    return _filled_marker_raw(row)


def _normalize_row(row: dict) -> dict:
    canon = _canonical_of(row)
    label = _row_label(row)
    secret = _secret_from_raw(row, canon)
    had_value = "value" in row
    value = row.get("value") if had_value else None
    checked = row.get("checked") if isinstance(row.get("checked"), bool) else None
    # A bool ``checked`` on a checkable role is the state and the value is derived from it. The
    # normalised "0"/"1" must therefore be accepted too, or a second pass would read a derived
    # value as content and recompute a different ``filled`` (not idempotent).
    check_state = (canon in _CHECKABLE and checked is not None
                   and value in (None, "", "0", "1"))
    if check_state:
        # So observe/_state can read ticked/unticked from the value alone.
        value = "1" if checked else "0"

    if secret:
        if (canon == _SECURE and label == SECRET_DISPLAY_LABEL
                and row.get("value") in ("", SECRET_DISPLAY_VALUE)
                and all(key in row for key in ("secret", "filled", "writable", "known"))):
            # Already masked by a previous pass: keep its filled answer, not the mask.
            filled = row["filled"]
        else:
            filled = _filled_marker_raw(row)
        return _redact(row, _SECURE, SECRET_DISPLAY_LABEL,
                       SECRET_DISPLAY_VALUE if filled is True else "",
                       True, filled, False, True)

    if canon == _UNKNOWN:
        return _redact(row, _UNKNOWN, "", "", False, None, False, False)

    filled = checked if check_state else (_filled_marker_raw(row) if had_value else None)
    out = dict(row)
    out["role"] = canon
    out["label"] = label
    out["value"] = value
    out["secret"] = False
    out["filled"] = filled
    out["writable"] = _writable_ok(row, canon)
    out["known"] = True
    return out


def _is_row_object(row: Any) -> bool:
    """True for an element object: a dataclass or any object with element fields.

    A plain value is not a row: None, text and a number carry no element to normalise.
    """

    return not isinstance(row, (dict, str, bytes, int, float, bool, list, tuple, set,
                               frozenset, type(None)))


def normalize_rows(rows: list, surface: str) -> list:
    """Normalise driver rows for the target surface.

    ``darwin`` returns the input list unchanged (same objects). ``linux`` returns new row dicts
    with canonical roles, a constant secret label/value, ``secret``/``filled``/``writable``/``known`` and
    content stripped from secret and unknown rows — every kept key rebuilt by type (see the module
    docstring). An object is treated as in ``normalize_elements``. Anything that is not a dict or
    an object (None, text, a number) is left out of the result. An unknown surface raises
    ``ValueError``.
    """

    name = _surface(surface)
    if name == "darwin":
        return rows
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(_normalize_row(row))
        elif _is_row_object(row):
            out.append(_normalize_element(row))
        # Anything else (None, text, a number) is left out of the result.
    return out


def _element_row(element: Any) -> dict:
    """A plain dict view of an element, including whatever its ``attributes`` carry."""

    value = getattr(element, "value", None)
    if value is None and isinstance(getattr(element, "attributes", None), dict):
        value = element.attributes.get("value")
    row = {
        "index": getattr(element, "index", None),
        "role": getattr(element, "role", None),
        "label": getattr(element, "label", "") or "",
        "value": value,
    }
    if row["index"] is None and getattr(element, "element_index", None) is not None:
        row["index"] = element.element_index
    for key in ("enabled", "checked", "selected", "frame", "actions", "description", "name",
                "placeholder", "help", "tooltip", "text", "title", "subrole", "editable",
                "read_only", "element_token", "element_key", "token", "flags", "depth",
                "parent_index", "secret", "filled", "writable", "known"):
        if key not in row and hasattr(element, key):
            row[key] = getattr(element, key)
    attributes = getattr(element, "attributes", None)
    if isinstance(attributes, dict):
        for key, item in attributes.items():
            if key not in row:
                row[key] = item
    return row


def _clean_attributes(attributes: Any, norm: dict, texts: tuple[str, ...]) -> dict:
    """Rebuild an element's ``attributes`` for a secret/unknown row; copy it for ordinary rows."""

    if not isinstance(attributes, dict):
        return attributes
    if norm["known"] and not norm["secret"]:
        return dict(attributes)
    kept = {}
    for key, item in attributes.items():
        if not isinstance(key, str) or _named_after_secret(key, texts):
            continue
        if key in _ALLOWED_KEYS or key in _STATE_BOOL_KEYS:
            kept[key] = _rebuild_kept(key, item, texts)
        else:
            kept[key] = ""
    kept["value"] = norm["value"]
    kept["secret"] = norm["secret"]
    kept["filled"] = norm["filled"]
    kept["writable"] = norm["writable"]
    kept["known"] = norm["known"]
    return kept


def _dataclass_kwargs(element: Any, fields: list, norm: dict, texts: tuple[str, ...]) -> dict:
    """Constructor kwargs for a normalised dataclass element, with content blanked."""

    kwargs = {f.name: getattr(element, f.name) for f in fields}
    ordinary = norm["known"] and not norm["secret"]
    if ordinary:
        # Ordinary element: driver fields and attributes pass through unchanged (unchanged ordinary
        # rows); only the normalised role/label/value are written back.
        for key in ("role", "label", "value", "name", "description", "placeholder",
                    "help", "tooltip", "text", "title", "subrole", "hint", "element_token"):
            if key in kwargs and key in norm:
                kwargs[key] = norm[key]
        attributes = kwargs.get("attributes")
        if isinstance(attributes, dict):
            kwargs["attributes"] = dict(attributes)
        return kwargs
    # Secret/unknown: rebuild every field the class actually has by type, so a raw token, flag or
    # axis on the element itself cannot survive either (the real UIElement has element_token and
    # attributes but no value field; its content lives in attributes).
    for key in ("role", "label", "value", "name", "description", "placeholder",
                "help", "tooltip", "text", "title", "subrole", "hint", "element_token",
                "element_key", "token", "flags", "depth", "parent_index", "index"):
        if key in kwargs and key in norm:
            kwargs[key] = norm[key]
    for field in fields:
        name = field.name
        if name in ("secret", "filled", "writable", "known"):
            kwargs[name] = norm[name]
        elif name in _ALLOWED_KEYS or name in _STATE_BOOL_KEYS:
            kwargs[name] = norm[name] if name in norm else _rebuild_kept(name, kwargs.get(name), texts)
    kwargs["attributes"] = _clean_attributes(kwargs.get("attributes"), norm, texts)
    return kwargs


def _normalize_element(element: Any) -> Any:
    if isinstance(element, dict):
        row = dict(element)
        if "index" not in row and "element_index" in row:
            row["index"] = row["element_index"]
        return _NormalElement(_normalize_row(row))

    if hasattr(element, "__dataclass_fields__"):
        fields = list(dataclasses.fields(element))
        raw_row = _element_row(element)
        norm = _normalize_row(raw_row)
        texts = _content_texts(raw_row)
        kwargs = _dataclass_kwargs(element, fields, norm, texts)
        try:
            built = type(element)(**kwargs)
        except TypeError:
            # The class has no field for a normalised value/flag: build with its own fields and
            # attach what it can hold; a dict view if it cannot hold them.
            base = {k: v for k, v in kwargs.items()
                    if k not in ("secret", "filled", "writable", "known")}
            try:
                built = type(element)(**base)
            except TypeError:
                # A dataclass without an `attributes` field (or one that takes no keyword at
                # all): a dict view of the normalised row. Never an exception, never the input.
                return _NormalElement(norm)
        for key, val in (("role", norm["role"]), ("label", norm["label"]),
                         ("value", norm["value"]), ("secret", norm["secret"]),
                         ("filled", norm["filled"]), ("writable", norm["writable"]),
                         ("known", norm["known"])):
            if not hasattr(built, key):
                try:
                    setattr(built, key, val)
                except Exception:
                    return _NormalElement(norm)
        return built

    # Plain element objects: a normalised row that also reads as an element.
    return _NormalElement(_normalize_row(_element_row(element)))


def normalize_elements(elements: list, surface: str) -> list:
    """Normalise captured elements (``.index``/``.role``/``.label`` objects) for the target surface.

    ``darwin`` returns the input list unchanged. ``linux`` returns elements with canonical roles and
    constant secret labels/values, plus ``secret``/``filled``/``writable``/``known``; a normalised
    element also accepts item access (``e["role"]``). An unknown surface raises ``ValueError``.
    """

    name = _surface(surface)
    if name == "darwin":
        return elements
    return [_normalize_element(element) for element in elements]


class _NormalElement(dict):
    """A normalised row that also reads as an element (``e.role``, ``e["role"]``)."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _surface(surface: str) -> str:
    if not isinstance(surface, str):
        raise ValueError(f"surface must be 'darwin' or 'linux', got {surface!r}")
    name = surface.strip().lower()
    if name not in ("darwin", "linux"):
        raise ValueError(f"unknown surface: {surface!r}")
    return name