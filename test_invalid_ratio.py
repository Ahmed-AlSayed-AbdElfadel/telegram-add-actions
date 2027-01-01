#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Proves the two guards no longer punish the same event twice.

Run from the repository root:  python3 test_invalid_ratio.py

1 Jan, mohamed3's first run back: 3 adds from 9 attempts, stopped by the
attempt/add ratio. Six of those attempts were UserIdInvalidError on accounts
that had deleted themselves - the invalid-id guard had already decided they say
nothing about mohamed3 ("hash map check after an invalid id -> healthy"), and
then the ratio counted them against it anyway.

The threshold is untouched: it still stops on six or more attempts against three
or fewer adds when the failures belong to the account.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runner import attempt_counts_against_account, attempts_over_budget  # noqa: E402


def counted(error_name, map_ok, n):
    """How many of n failed invites count against the account."""
    return sum(1 for _ in range(n) if attempt_counts_against_account(error_name, map_ok))


def case_today():
    adds = 3
    # today's run, old counting: every failed invite counted
    old_attempts = adds + 6
    # new counting: the six dead users are the pool's problem
    dead = 6 - counted("UserIdInvalidError", True, 6)      # 0 of them count
    new_attempts = adds + 6 - dead
    print("today: old attempts %d -> stop %s | new attempts %d -> stop %s"
          % (old_attempts, attempts_over_budget(old_attempts, adds),
             new_attempts, attempts_over_budget(new_attempts, adds)))
    assert attempts_over_budget(old_attempts, adds) is True, "old behaviour stopped the run"
    assert attempts_over_budget(new_attempts, adds) is False, "new behaviour lets a healthy account run"
    assert new_attempts == 3


def case_real_failures_still_stop():
    adds = 3
    for error in ("FloodWaitError", "PeerFloodError", "UserPrivacyRestrictedError",
                  "ChatWriteForbiddenError", "RPCError"):
        assert attempt_counts_against_account(error, True) is True, error
    attempts = adds + 6
    print("six real failures: attempts %d -> stop %s" % (attempts, attempts_over_budget(attempts, adds)))
    assert attempts_over_budget(attempts, adds) is True, "real failures must still stop the run"


def case_unhealthy_map_still_stops():
    # if the account's own hashes do NOT resolve, the invalid id is our data and
    # it does count: the map-not-healthy path is untouched
    assert attempt_counts_against_account("UserIdInvalidError", False) is True
    attempts = 3 + 6
    print("dead ids with an unhealthy map: attempts %d -> stop %s"
          % (attempts, attempts_over_budget(attempts, 3)))
    assert attempts_over_budget(attempts, 3) is True


def case_threshold_edges():
    assert attempts_over_budget(5, 1) is False
    assert attempts_over_budget(6, 1) is True
    assert attempts_over_budget(6, 3) is False   # exactly double is not "more than double"
    assert attempts_over_budget(7, 3) is True
    assert attempts_over_budget(6, 4) is False
    assert attempts_over_budget(10, 5) is False
    print("threshold edges unchanged: 5/1 no, 6/1 yes, 6/3 no (exactly double), 7/3 yes, 6/4 no")


if __name__ == "__main__":
    case_today()
    case_real_failures_still_stop()
    case_unhealthy_map_still_stops()
    case_threshold_edges()
    print("PASS: dead candidates no longer count as attempts; real failures still stop the run")
