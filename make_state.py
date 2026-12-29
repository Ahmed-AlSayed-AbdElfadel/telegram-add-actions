#!/usr/bin/env python3
# Creates an initial empty encrypted state.enc using STATE_ENCRYPTION_KEY from the environment.
# Run once locally (never commit the key):  STATE_ENCRYPTION_KEY=... python3 make_state.py
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runner import empty_state, load_state, save_state

if not os.environ.get("STATE_ENCRYPTION_KEY"):
    raise SystemExit("STATE_ENCRYPTION_KEY is not set")
path = os.environ.get("STATE_PATH", "state.enc")
if os.path.exists(path) and open(path, "rb").read().strip():
    raise SystemExit("state.enc already exists and is not empty; refusing to overwrite")
save_state(empty_state(), path)
print("created empty encrypted state at", path)
