# Mutation check: with the safety regex disabled, the safety tests MUST fail (proves they can catch a broken gate).
import re, runpy, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fastlane.lane as L
L.RISKY = re.compile(r"(?!x)x")
try:
    runpy.run_path(os.path.join(os.path.dirname(__file__), "test_lane_offline.py"), run_name="__main__")
except SystemExit as e:
    print("MUTANT exit", e.code, "(expected 1)")
