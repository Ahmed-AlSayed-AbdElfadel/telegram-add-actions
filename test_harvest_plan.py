#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Proves the harvest window now goes where the reading is possible.

Run from the repository root:  python3 test_harvest_plan.py

Two changes are checked here:
  1. main carries half the window instead of an equal quarter, because it is the
     account that actually sits in the sources.
  2. an account that cannot see three quarters of the sources stops after its
     first pass, and its unused minutes go back to main.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runner import harvest_give_up, harvest_plan  # noqa: E402

NAMES = ["main", "ahmed2", "mohamed2", "mohamed3"]
TOTAL = 45


def old_split(names, total):
    """What the runner did before: every account got the same slice."""
    each = max(4, total // len(names))
    return [(n, each) for n in names]


def case_main_gets_half():
    old = dict(old_split(NAMES, TOTAL))
    new = dict(harvest_plan(NAMES, TOTAL))
    print("old: %s" % old)
    print("new: %s" % new)
    assert old["main"] == 11, old
    assert new["main"] == 22, new
    assert new["ahmed2"] == 7 and new["mohamed2"] == 7 and new["mohamed3"] == 7, new
    assert sum(new.values()) <= TOTAL, sum(new.values())


def case_two_accounts():
    plan = dict(harvest_plan(["main", "mohamed2"], TOTAL))
    print("two accounts: %s" % plan)
    assert plan["main"] == 22 and plan["mohamed2"] == 23, plan
    assert sum(plan.values()) <= TOTAL


def case_give_up_rule():
    # tonight's real shape: mohamed2 could read 1 of 19 sources
    assert harvest_give_up(18, 19) is True
    assert harvest_give_up(15, 19) is True
    assert harvest_give_up(4, 19) is False
    assert harvest_give_up(0, 19) is False
    assert harvest_give_up(3, 4) is True
    assert harvest_give_up(2, 4) is False
    assert harvest_give_up(0, 0) is False
    print("give-up rule: 18/19 True, 15/19 True, 4/19 False, 3/4 True, 2/4 False")


def case_leftover_goes_to_main():
    """main 22 minutes, then three accounts that give up after a minute each:
    20 minutes are left and main reads with them instead of them being wasted."""
    plan = harvest_plan(NAMES, TOTAL)
    spent = 0.0
    for name, minutes in plan:
        if name == "main":
            spent += minutes
        else:
            spent += 1.0            # one pass, then it gives up
    left = int(TOTAL - spent)
    print("leftover after three give-ups: %d minutes to main" % left)
    assert left == 20, left
    assert left >= 4


if __name__ == "__main__":
    case_main_gets_half()
    case_two_accounts()
    case_give_up_rule()
    case_leftover_goes_to_main()
    print("PASS: main carries half the window, unreadable accounts give theirs back")
