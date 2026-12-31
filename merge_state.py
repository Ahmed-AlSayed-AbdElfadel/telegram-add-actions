#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-modify-write merge for the encrypted state.

A run writes the whole state when it ends. When two runs finish close together
the later file used to replace the earlier one, so the adds the first run had
recorded disappeared and the account came back thinking it still had room it had
already spent. That is what made mohamed3 report 13 adds today when it had 18.

This merges the run's own state with whatever is on origin at save time:
counters only move forward, person maps are unions, and the global counters are
recomputed from the per-account ones so two accounts adding to the same channel
at the same time are both counted.

Usage:  python3 merge_state.py OUT LOCAL REMOTE
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runner import empty_state, load_state, save_state  # noqa: E402

UID_MAPS = ("candidates", "entered", "not_entered", "already_entered",
            "in_our_groups", "gender")


def _at(rec):
    return str(rec.get("at") or "") if isinstance(rec, dict) else ""


def _merge_uid_map(a, b):
    """Union of two person maps; when both hold the same person the later record
    wins whole, because merging field by field could leave someone marked both
    skipped and entered."""
    out = dict(a or {})
    for uid, rec in (b or {}).items():
        cur = out.get(uid)
        if cur is None or _at(rec) >= _at(cur):
            out[uid] = rec
    return out


def _merge_counts(a, b):
    """Numeric counters: every key keeps the larger value, recursively."""
    out = dict(a or {})
    for k, v in (b or {}).items():
        if isinstance(v, dict):
            out[k] = _merge_counts(out.get(k) or {}, v)
        else:
            out[k] = max(int(out.get(k) or 0), int(v or 0))
    return out


def _merge_lists(a, b):
    out = list(a or [])
    for x in b or []:
        if x not in out:
            out.append(x)
    return out


def _sum_alias(per_account_day):
    """day -> account -> alias -> n  becomes  day -> alias -> n."""
    out = {}
    for day, accts in (per_account_day or {}).items():
        for _acct, aliases in (accts or {}).items():
            for alias, n in (aliases or {}).items():
                d = out.setdefault(day, {})
                d[alias] = d.get(alias, 0) + int(n or 0)
    return out


def _sum_half(per_account_half):
    """day -> account -> half -> alias -> n  becomes  day -> half -> alias -> n."""
    out = {}
    for day, accts in (per_account_half or {}).items():
        for _acct, halves in (accts or {}).items():
            for half, aliases in (halves or {}).items():
                d = out.setdefault(day, {}).setdefault(half, {})
                for alias, n in (aliases or {}).items():
                    d[alias] = d.get(alias, 0) + int(n or 0)
    return out


def _merge_stop(a, b):
    """day -> account -> note: the union of both sides."""
    out = {}
    for src in (a or {}, b or {}):
        for day, accts in src.items():
            d = out.setdefault(day, {})
            for acct, note in (accts or {}).items():
                d[acct] = note
    return out


def merge(local, remote):
    st = empty_state()
    st.update(local or {})
    for k in UID_MAPS:
        st[k] = _merge_uid_map(local.get(k), remote.get(k))
    for k in ("added_by_day", "added_by_day_target", "added_by_half",
              "added_by_day_account", "added_by_day_account_target",
              "added_by_half_account"):
        st[k] = _merge_counts(local.get(k), remote.get(k))
    st["account_stop"] = _merge_stop(local.get("account_stop"), remote.get("account_stop"))
    hashes = {}
    for src in (remote.get("hashes") or {}, local.get("hashes") or {}):
        for acct, m in src.items():
            hashes.setdefault(acct, {}).update(m or {})
    st["hashes"] = hashes
    st["known_ids"] = _merge_lists(remote.get("known_ids"), local.get("known_ids"))
    # The channel-wide counters cannot be merged by max: two accounts adding to
    # the same channel from the same base would count once. Recompute them from
    # the per-account counters, and never let them move backwards.
    for day, aliases in _sum_alias(st.get("added_by_day_account_target")).items():
        d = st["added_by_day_target"].setdefault(day, {})
        for alias, n in aliases.items():
            d[alias] = max(int(d.get(alias) or 0), n)
    for day, halves in _sum_half(st.get("added_by_half_account")).items():
        d = st["added_by_half"].setdefault(day, {})
        for half, aliases in halves.items():
            h = d.setdefault(half, {})
            for alias, n in aliases.items():
                h[alias] = max(int(h.get(alias) or 0), n)
    for day, accts in (st.get("added_by_day_account") or {}).items():
        # day -> account -> n (the engine's own shape), but tolerate the
        # day -> account -> alias -> n shape too: the day total is the sum of
        # every account, so two accounts adding at once are both counted
        total = 0
        for v in (accts or {}).values():
            if isinstance(v, dict):
                total += sum(int(n or 0) for n in v.values())
            else:
                total += int(v or 0)
        st["added_by_day"][day] = max(int(st["added_by_day"].get(day) or 0), total)
    cp_l = local.get("checkpoint") or {}
    cp_r = remote.get("checkpoint") or {}
    st["checkpoint"] = cp_l if str(cp_l.get("at") or "") >= str(cp_r.get("at") or "") else cp_r
    st["runs"] = max(int(local.get("runs") or 0), int(remote.get("runs") or 0))
    st["last_run_at"] = max(str(local.get("last_run_at") or ""),
                            str(remote.get("last_run_at") or "")) or None
    st["known_day"] = max(str(local.get("known_day") or ""),
                          str(remote.get("known_day") or "")) or None
    st["version"] = max(int(local.get("version") or 1), int(remote.get("version") or 1))
    return st


def main(argv):
    if len(argv) != 4:
        raise SystemExit("usage: merge_state.py OUT LOCAL REMOTE")
    out_path, local_path, remote_path = argv[1], argv[2], argv[3]
    local = load_state(local_path)
    remote = load_state(remote_path)
    merged = merge(local, remote)
    save_state(merged, out_path)
    print("merged state: %d person(s) entered, runs %s -> %s"
          % (len(merged.get("entered") or {}), local.get("runs"), merged.get("runs")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
