#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""قصر جميله stays configured but is never paged by a harvest.

python3 test_harvest_skip.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runner import harvest_skipped  # noqa: E402

SKIP = ["1255287603"]


def case_forms():
    for ref in (1255287603, -1255287603, "-1001255287603", {"id": "-1001255287603"}):
        assert harvest_skipped(ref, SKIP) is True, ref
    print("all id forms of قصر جميله are matched: 1255287603, -1255287603, -1001255287603, dict")


def case_others_kept():
    for ref in ("-1001177194322", "-1001233202079", "@somechannel", {"id": "-1001159348920"}):
        assert harvest_skipped(ref, SKIP) is False, ref
    print("other sources are untouched")


def case_empty():
    assert harvest_skipped(-1001255287603, []) is False
    assert harvest_skipped(-1001255287603, [""]) is False
    print("an empty skip list skips nothing")


if __name__ == "__main__":
    case_forms()
    case_others_kept()
    case_empty()
    print("PASS: the skip list matches the right group and nothing else")
