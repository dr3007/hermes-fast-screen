"""Debug: open the fixture's birthday screen and pick YEAR in the Year menu with the lane's select, with timings.
Usage: ./hrun tests/dbg_select.py YEAR [MONTH DAY]"""
import os, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.env import fresh, http, find_window, BASE
from tools.computer_use.tool import _get_backend
from fastlane.lane import Lane

year = sys.argv[1]
fresh("signup", 1400)
code = http("/state")["code"]
for body in (b"email=a%40b.c", f"code={code}".encode()):
    urllib.request.urlopen(urllib.request.Request(BASE + "/signup", data=body, method="POST"), timeout=5).read()
b = _get_backend("showcase")
pid, wid = find_window(b)
lane = Lane(b, pid=pid, window_id=wid)
lane.observe()
link = next(i for i, e in lane.elements.items() if e.role == "AXLink" and e.label == "Sign up")
b.click(element=link)
time.sleep(1.0)
lane.observe()
menus = {e.label: i for i, e in lane.elements.items() if e.role == "AXPopUpButton"}
print("menus", menus)
picks = [("Year", year)] + ([("Month", sys.argv[2]), ("Day", sys.argv[3])] if len(sys.argv) > 3 else [])
for name, val in picks:
    t0 = time.monotonic()
    ok, msg = lane.select(menus[name], val)
    print(name, val, ok, msg, round(time.monotonic() - t0, 2), "s")
    lane.observe()
