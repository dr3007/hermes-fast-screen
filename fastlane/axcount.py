"""How many characters a macOS text field holds, without reading them (AXNumberOfCharacters).

Safari hides a password field's text from the accessibility read, so "is it filled?" cannot be answered from its
value. The character COUNT is enough and never exposes the password. macOS only; returns None when unavailable."""
import ctypes
import ctypes.util

_AS = _CF = None


def _libs():
    global _AS, _CF
    if _AS is None:
        _AS = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        _CF = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
        _AS.AXUIElementCreateApplication.restype = ctypes.c_void_p
        _AS.AXUIElementCreateApplication.argtypes = [ctypes.c_int]
        _AS.AXUIElementCopyElementAtPosition.restype = ctypes.c_int
        _AS.AXUIElementCopyElementAtPosition.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_float,
                                                         ctypes.POINTER(ctypes.c_void_p)]
        _AS.AXUIElementCopyAttributeValue.restype = ctypes.c_int
        _AS.AXUIElementCopyAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        _CF.CFStringCreateWithCString.restype = ctypes.c_void_p
        _CF.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        _CF.CFStringGetCString.restype = ctypes.c_bool
        _CF.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        _CF.CFNumberGetValue.restype = ctypes.c_bool
        _CF.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        _CF.CFGetTypeID.restype = ctypes.c_ulong
        _CF.CFGetTypeID.argtypes = [ctypes.c_void_p]
        _CF.CFNumberGetTypeID.restype = ctypes.c_ulong
        _CF.CFRelease.argtypes = [ctypes.c_void_p]
    return _AS, _CF


def _attr(el, name: str):
    AS, CF = _libs()
    key = CF.CFStringCreateWithCString(None, name.encode(), 0x08000100)
    out = ctypes.c_void_p()
    try:
        err = AS.AXUIElementCopyAttributeValue(el, key, ctypes.byref(out))
    finally:
        CF.CFRelease(key)
    return out.value if err == 0 and out.value else None


def _str(ref):
    AS, CF = _libs()
    buf = ctypes.create_string_buffer(256)
    return buf.value.decode(errors="replace") if CF.CFStringGetCString(ref, buf, 256, 0x08000100) else ""


def char_count(pid: int, x: float, y: float, want_label: str = "") -> int | None:
    """Character count of the text field at screen point (x, y) in app ``pid``; None if no text field is there,
    the label does not match, or accessibility is unavailable. The field's text is never read."""
    try:
        AS, CF = _libs()
        app = AS.AXUIElementCreateApplication(pid)
        el = ctypes.c_void_p()
        if not app or AS.AXUIElementCopyElementAtPosition(app, x, y, ctypes.byref(el)) != 0 or not el.value:
            return None
        try:
            role = _attr(el.value, "AXRole")
            role_s = _str(role) if role else ""
            if role:
                CF.CFRelease(role)
            if role_s not in ("AXTextField", "AXSecureTextField"):
                return None
            if want_label:
                names = []
                for a in ("AXTitle", "AXDescription", "AXPlaceholderValue"):
                    r = _attr(el.value, a)
                    if r:
                        names.append(_str(r))
                        CF.CFRelease(r)
                if not any(want_label.lower() in n.lower() for n in names if n):
                    return None
            n = _attr(el.value, "AXNumberOfCharacters")
            if not n:
                return None
            try:
                if CF.CFGetTypeID(n) != CF.CFNumberGetTypeID():
                    return None
                v = ctypes.c_long()
                return int(v.value) if CF.CFNumberGetValue(n, 4, ctypes.byref(v)) else None   # 4 = kCFNumberSInt64Type
            finally:
                CF.CFRelease(n)
        finally:
            CF.CFRelease(el.value)
            CF.CFRelease(app)
    except Exception:
        return None
