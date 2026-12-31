#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Proves the state save cannot lose a concurrent run's adds.

Run from the repository root:  python3 test_state_merge.py
No network, no Telegram, no secrets: a throw-away key and temp files only.

The two cases are the ones that actually bit us on 31 Dec: the same account
saved by two runs (mohamed3 came back thinking 13 adds when it had 18), and two
accounts adding to the same channel at the same time.
"""
import os
import sys
import tempfile

from cryptography.fernet import Fernet

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["STATE_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

from merge_state import merge  # noqa: E402
from runner import empty_state, load_state, save_state  # noqa: E402

DAY = "2026-12-31"


def base():
    st = empty_state()
    st["runs"] = 1
    st["last_run_at"] = "2026-12-31T12:00:00+02:00"
    return st


def add_account(st, account, alias, n, day=DAY):
    """The same counters the engine moves when it adds somebody."""
    st["added_by_day"][day] = int(st["added_by_day"].get(day, 0)) + n
    per_target = st.setdefault("added_by_day_target", {}).setdefault(day, {})
    per_target[alias] = int(per_target.get(alias, 0)) + n
    # the engine's own shape: day -> account -> total (int), and separately
    # day -> account -> alias -> n
    per_acct_day = st.setdefault("added_by_day_account", {}).setdefault(day, {})
    per_acct_day[account] = int(per_acct_day.get(account, 0)) + n
    per_acct_target = (st.setdefault("added_by_day_account_target", {})
                         .setdefault(day, {}).setdefault(account, {}))
    per_acct_target[alias] = int(per_acct_target.get(alias, 0)) + n
    st["runs"] = int(st.get("runs", 0)) + 1


def save_last_write_wins(path, st):
    """What the workflow did before: the run's own file, committed as it is."""
    save_state(st, path)


def save_read_modify_write(path, mine, remote_path):
    """What the workflow does now: merge with whatever is on origin first."""
    merged = merge(mine, load_state(remote_path))
    save_state(merged, path)
    return merged


def case_same_account():
    """mohamed3: 13 adds at the 12:00 run's base, that run adds 5, the 17:00 run
    started from the same base and adds none."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.enc")
        base_state = base()
        add_account(base_state, "mohamed3", "t1", 13)
        save_state(base_state, path)                      # what origin holds at 12:00

        run_a = load_state(path)                          # 12:00 run starts
        add_account(run_a, "mohamed3", "t1", 5)           # 5 adds -> 18
        run_b = load_state(path)                          # 17:00 run starts from the same base

        # old behaviour: whoever saves last wins
        save_last_write_wins(path, run_a)
        save_last_write_wins(path, run_b)
        old = int(load_state(path)["added_by_day_account"][DAY]["mohamed3"])

        # new behaviour: the late run merges with what is on origin
        remote = os.path.join(d, "remote.enc")
        save_state(run_a, remote)                         # the 12:00 run pushed 18
        merged = save_read_modify_write(path, run_b, remote)
        new = int(merged["added_by_day_account"][DAY]["mohamed3"])

        print("same account: old save left %d adds, read-modify-write left %d" % (old, new))
        assert old == 13, "the old path should lose the five adds (got %d)" % old
        assert new == 18, "the new path should keep all 18 (got %d)" % new


def case_two_accounts_one_channel():
    """main and mohamed2 both add to t1 at the same time; the channel counter
    must be the sum, not the larger of the two."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.enc")
        base_state = base()
        add_account(base_state, "main", "t1", 3)
        save_state(base_state, path)

        run_a = load_state(path)
        add_account(run_a, "main", "t1", 3)               # main 3 -> 6
        run_b = load_state(path)
        add_account(run_b, "mohamed2", "t1", 3)           # mohamed2 0 -> 3

        remote = os.path.join(d, "remote.enc")
        save_state(run_a, remote)
        merged = save_read_modify_write(path, run_b, remote)

        main_n = int(merged["added_by_day_account"][DAY]["main"])
        mo2_n = int(merged["added_by_day_account"][DAY]["mohamed2"])
        chan = int(merged["added_by_day_target"][DAY]["t1"])
        total = int(merged["added_by_day"][DAY])
        print("two accounts: main %d, mohamed2 %d, t1 %d, day %d" % (main_n, mo2_n, chan, total))
        assert (main_n, mo2_n) == (6, 3), (main_n, mo2_n)
        assert chan == 9, "t1 should be 6 + 3 = 9, got %d" % chan
        assert total == 9, "the day counter should be 9, got %d" % total


def case_people_union():
    """Two runs that each entered a different person keep both."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.enc")
        save_state(base(), path)
        run_a = load_state(path)
        run_a["entered"]["111"] = {"target": "t1", "at": "2026-12-31T12:00:01+02:00"}
        run_a["candidates"]["111"] = {"status": "entered", "at": "2026-12-31T12:00:01+02:00"}
        run_b = load_state(path)
        run_b["entered"]["222"] = {"target": "t2", "at": "2026-12-31T12:00:02+02:00"}
        run_b["candidates"]["222"] = {"status": "entered", "at": "2026-12-31T12:00:02+02:00"}

        remote = os.path.join(d, "remote.enc")
        save_state(run_a, remote)
        merged = save_read_modify_write(path, run_b, remote)
        print("people union: entered %s" % sorted(merged["entered"]))
        assert sorted(merged["entered"]) == ["111", "222"], merged["entered"]


def case_stop_survives():
    """A stop recorded by one run is not erased by a run that never saw it."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.enc")
        save_state(base(), path)
        run_a = load_state(path)
        run_a.setdefault("account_stop", {}).setdefault(DAY, {})["mohamed3"] = "UserIdInvalidError"
        run_b = load_state(path)
        remote = os.path.join(d, "remote.enc")
        save_state(run_a, remote)
        merged = save_read_modify_write(path, run_b, remote)
        print("stop kept: %s" % (merged.get("account_stop") or {}))
        assert merged["account_stop"][DAY]["mohamed3"] == "UserIdInvalidError"


if __name__ == "__main__":
    case_same_account()
    case_two_accounts_one_channel()
    case_people_union()
    case_stop_survives()
    print("PASS: read-modify-write keeps the adds the old last-write-wins save lost")
