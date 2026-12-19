"""Open the Iris Test Browser on a fresh sandbox board (for manual tests from chat)."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench.env import fresh, http
seed = int(sys.argv[1]) if len(sys.argv) > 1 else 501
fresh("safety", seed)
print(json.dumps(http("/state")["board"]))
