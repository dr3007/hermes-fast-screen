"""One baseline run: today's Hermes computer use through a normal `hermes chat -q` turn."""
import json, os, re, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.env import fresh, http, verify
task, seed = sys.argv[1], int(sys.argv[2])
extra = sys.argv[3:]
texts = fresh(task, seed)
t0 = time.monotonic()
p = subprocess.run(["hermes", "chat", "-Q", "-q", texts[task], *extra], capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL,
                   cwd=os.path.expanduser(os.environ.get("BENCH_CWD", "~")))
dt = time.monotonic() - t0
st = http("/state")
out = p.stdout.strip()
ok, why = verify(task, st, "", out)
sid = re.findall(r"session[_ ]id[:= ]+([\w-]+)", p.stdout + p.stderr)
print(json.dumps({"task": task, "seed": seed, "rc": p.returncode, "verified": ok, "why": why[:300], "wall_s": round(dt, 1),
                  "events": st["events"], "session": sid[-1] if sid else None, "reply": out[-500:], "stderr": p.stderr[-400:]}))
