# Mutation check: with the Take Over fence switched off, the take-over tests MUST fail.
import runpy, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fastlane.lane as L
L._Fenced.check = lambda self: None
def _init(self, backend, lease_key=None, pause_max_s=600.0, on_pause=None):
    self._b, self._key, self.pause_max_s, self.on_pause = backend, lease_key, pause_max_s, on_pause
    self.paused_s, self.pauses, self._epoch, self.mutations = 0.0, 0, 0, 0
L._Fenced.__init__ = _init
try:
    runpy.run_path(os.path.join(os.path.dirname(__file__), "test_lane_offline.py"), run_name="__main__")
except SystemExit as e:
    print("MUTANT exit", e.code, "(expected 1)")
