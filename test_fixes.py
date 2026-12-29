#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end tests for runner.py, driven against a stubbed telethon.

Run from the repository root:   python3 test_fixes.py
Needs only what requirements.txt already installs (cryptography). No network,
no Telegram, no secrets: every test drives the real run_live() against a fake
client, and every state file is written inside a throw-away temp directory.
"""
import asyncio
import contextlib
import json
import io
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _install_fake_telethon():
    """Put a minimal telethon in sys.modules so nothing real is imported."""

    def mod(name):
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    telethon = mod("telethon")
    sessions = mod("telethon.sessions")
    mod("telethon.tl")
    mod("telethon.tl.functions")
    channels = mod("telethon.tl.functions.channels")
    users = mod("telethon.tl.functions.users")
    tl_types = mod("telethon.tl.types")

    class TelegramClient:                      # replaced per test
        def __init__(self, *a, **k):
            raise RuntimeError("stub not patched")

    class StringSession:
        def __init__(self, s=""):
            self.s = s

    class InviteToChannelRequest:
        def __init__(self, channel=None, users=None):
            self.channel = channel
            self.users = users

    class GetUsersRequest:
        def __init__(self, users=None):
            self.users = users

    class InputUser:
        def __init__(self, user_id=None, access_hash=None):
            self.user_id = user_id
            self.access_hash = access_hash

    class UserStatusOnline:
        pass

    class UserStatusRecently:
        pass

    class UserStatusLastWeek:
        pass

    class UserStatusLastMonth:
        pass

    class UserStatusOffline:
        def __init__(self, was_online=None):
            self.was_online = was_online

    class User:
        def __init__(self, uid, access_hash=1, bot=False, deleted=False,
                     first_name="Mariam", last_name="", status=None):
            self.id = uid
            self.access_hash = access_hash
            self.bot = bot
            self.deleted = deleted
            self.first_name = first_name
            self.last_name = last_name
            self.status = status if status is not None else UserStatusRecently()

    class Channel:
        def __init__(self, cid, username=None):
            self.id = cid
            self.username = username
            self.access_hash = 99

    class Chat:
        def __init__(self, cid):
            self.id = cid
            self.access_hash = 98

    class ChannelParticipantsAdmins:
        pass

    telethon.TelegramClient = TelegramClient
    sessions.StringSession = StringSession
    channels.InviteToChannelRequest = InviteToChannelRequest
    users.GetUsersRequest = GetUsersRequest
    for name, obj in list(locals().items()):
        if name in ("InputUser", "UserStatusOnline", "UserStatusRecently",
                    "UserStatusLastWeek", "UserStatusLastMonth",
                    "UserStatusOffline", "User", "Channel", "Chat",
                    "ChannelParticipantsAdmins"):
            setattr(tl_types, name, obj)
    return telethon


telethon = _install_fake_telethon()
from telethon.tl.types import (Channel, User, UserStatusRecently,  # noqa: E402
                               UserStatusOffline, UserStatusLastWeek)

# everything the run touches lives in a temp dir, never in the checkout
os.chdir(tempfile.mkdtemp(prefix="tgadd-tests-"))

from cryptography.fernet import Fernet

KEY = Fernet.generate_key().decode()
os.environ["STATE_ENCRYPTION_KEY"] = KEY
os.environ["TG_API_ID"] = "12345"
os.environ["TG_API_HASH"] = "0123456789abcdef0123456789abcdef"
os.environ["TG_SESSION"] = "1BVtsOKstub"

import runner  # noqa: E402


# ---- error classes whose NAMES drive the code's branches -------------------
class ChatAdminRequiredError(Exception):
    pass


class ChannelPrivateError(Exception):
    pass


class FloodWaitError(Exception):
    pass


class PeerFloodError(Exception):
    pass


class UserAlreadyParticipantError(Exception):
    pass


# ---- fake client -----------------------------------------------------------
class FakeClient:
    def __init__(self, entities, members, invite_error=None):
        self.entities = entities          # ref -> entity
        self.members = members            # source id -> [User]
        self.invite_error = invite_error  # (target username, Exception) or None
        self.invites = []
        self.read_calls = []
        self.status_calls = []
        self.by_id = {}
        for _lst in members.values():
            for _u in _lst:
                self.by_id[getattr(_u, "id", None)] = _u

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return User(1)

    async def get_contacts(self):
        return []

    async def iter_dialogs(self, limit=None, folder=None):
        if False:
            yield None

    async def get_entity(self, ref):
        key = str(ref)
        if key in self.entities:
            return self.entities[key]
        raise ValueError(f"cannot resolve {ref}")

    async def iter_participants(self, ent, filter=None, limit=None):
        if filter is not None:      # admins read
            self.read_calls.append(("admins", ent.id))
            if getattr(self, "admins_error", None):
                raise self.admins_error
            return
            yield
        if getattr(self, "members_error", None):
            raise self.members_error
        for u in self.members.get(ent.id, []):
            yield u

    async def iter_messages(self, ent, limit=None):
        if False:
            yield None

    async def __call__(self, request):
        if type(request).__name__ == "GetUsersRequest":
            ids = [u.user_id for u in request.users]
            self.status_calls.append(ids)
            return [self.by_id[i] for i in ids if i in self.by_id]
        users = [u.user_id for u in request.users]
        target = getattr(request.channel, "username", None)
        self.invites.append((target, users))
        if self.invite_error and self.invite_error[0] == target:
            raise self.invite_error[1]
        return True


def make_settings():
    return {
        "sources": [{"id": "-1001"}, {"id": "-1002"}],
        "targets": [
            {"key": "t1", "channel_id": "@t1", "per_day": 10, "per_run_count": 2,
             "sources": ["-1001"], "interval_min_sec": 0, "interval_max_sec": 0},
            {"key": "t2", "channel_id": "@t2", "per_day": 10, "per_run_count": 2,
             "sources": ["-1002"], "interval_min_sec": 0, "interval_max_sec": 0},
        ],
        "run": {"max_minutes": 15},
        "scan": {"max_participants": 3, "scan_messages": 0, "scan_recent_messages": False},
    }


ORIG_ASK = None


def run_case(name, client, seed=None, gemini=None, settings=None, deadline=None, choice=None):
    """One run against one client, or against a list of them for the
    multi-account tests (the runner builds one client per session in order)."""
    # load_state/save_state bind STATE_PATH as a default argument at import
    # time, so the real file the module uses is its module-level value.
    d = tempfile.mkdtemp()
    runner.STATE_PATH = os.path.join(d, "state.enc")
    for p in (os.path.join(os.getcwd(), "state.enc"), "state.enc"):
        try:
            os.remove(p)
        except OSError:
            pass
    global ORIG_ASK
    if ORIG_ASK is None:
        ORIG_ASK = runner.ask_gemini
    runner.ask_gemini = gemini if gemini is not None else ORIG_ASK
    if seed is not None:
        st_seed = runner.empty_state()
        seed(st_seed)
        runner.save_state(st_seed, os.path.join(os.getcwd(), "state.enc"))
    if isinstance(client, (list, tuple)):
        _clients = list(client)
        _seen = {"n": 0}

        def _factory(*a, **k):
            i = min(_seen["n"], len(_clients) - 1)
            _seen["n"] += 1
            return _clients[i]

        telethon.TelegramClient = _factory
        # the main account always comes from TG_SESSION; the rest go in TG_SESSIONS
        os.environ["TG_SESSION"] = "sess1"
        os.environ["TG_SESSIONS"] = json.dumps(
            [{"name": f"a{i+2}", "session": f"sess{i+2}"} for i in range(len(_clients) - 1)])
    else:
        telethon.TelegramClient = lambda *a, **k: client
        os.environ.pop("TG_SESSIONS", None)
    orig_deadline = runner.make_deadline
    orig_random = runner.random
    # the tests describe a 10:00 Cairo run; without this they flip to "evening"
    # whenever the suite is run after the split hour, which is a clock, not a bug
    orig_day_half = runner.day_half
    fixed = __import__("datetime").datetime.now(runner.CAIRO).replace(hour=10, minute=0, second=0, microsecond=0)
    runner.day_half = lambda settings, now=None: orig_day_half(settings, fixed)
    if deadline is not None:
        runner.make_deadline = deadline
    if choice is not None:
        runner.random = types.SimpleNamespace(choice=choice, uniform=orig_random.uniform)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = asyncio.run(runner.run_live(settings or make_settings()))
    finally:
        runner.make_deadline = orig_deadline
        runner.random = orig_random
        runner.day_half = orig_day_half
    out = buf.getvalue()
    st = runner.load_state(os.path.join(os.getcwd(), "state.enc"))
    print(f"\n===== {name}: exit={rc}")
    print(out.strip())
    return rc, out, st, client


fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
        print(f"  FAIL: {msg}")
    else:
        print(f"  ok: {msg}")


# ---- A: a channel that refuses us must not kill the run --------------------
ents = {"-1001": Channel(1001), "-1002": Channel(1002),
        "@t1": Channel(11, "t1"), "@t2": Channel(12, "t2")}
members = {1001: [User(101, 501)], 1002: [User(201, 601)]}
c = FakeClient(ents, members, invite_error=("t1", ChatAdminRequiredError("admin required")))
rc, out, st, c = run_case("A target-level error on t1", c, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0 instead of 3")
check(("t2", [201]) in c.invites, "t2 was still attempted after t1 failed")
check("201" in st["entered"], "the t2 person is recorded as entered")
check("101" not in st["not_entered"], "the t1 person is not blamed for the channel error")
check("target t1 skipped: ChatAdminRequiredError; the other channels continue" in out,
      "the skip is logged against t1")

# ---- B: FloodWait in a read phase must stop the run ------------------------
c = FakeClient(ents, members)
c.admins_error = FloodWaitError("A wait of 300 seconds is required (caused by GetParticipantsRequest)")
rc, out, st, c = run_case("B FloodWait during source read", c)
check(rc == 3, "run exits 3")
check(c.invites == [], "no invite was attempted after the read flood")
check("stop: FloodWaitError during source s1 admins read: A wait of 300 seconds is required"
      in out, "the verbatim flood line is logged")

# ---- C: PeerFlood on an invite still stops everything ----------------------
c = FakeClient(ents, members, invite_error=("t1", PeerFloodError("Too many requests")))
rc, out, st, c = run_case("C PeerFlood on invite", c, choice=lambda seq: seq[0])
check(rc == 3, "run exits 3")
check(all(t != "t2" for t, _ in c.invites), "t2 was never attempted")
check(st["not_entered"].get("101", {}).get("reason") == "stop:PeerFloodError",
      "the person is marked stop:PeerFloodError")
check("stop: warning-level error PeerFloodError on target t1; run ended" in out,
      "the warning line is logged")

# ---- D: clean run still works ---------------------------------------------
c = FakeClient(ents, members)
rc, out, st, c = run_case("D clean run", c)
check(rc == 0, "run exits 0")
check(sorted(st["entered"]) == ["101", "201"], "both people recorded as entered")
check(sum(st["added_by_day_target"][runner.cairo_today()].values()) == 2,
      "the per-target day counters add up to the two adds")
check(sum((st["added_by_half"][runner.cairo_today()].get("morning") or {}).values()) == 2,
      "and the morning half counter agrees")

# ---- E: ChannelPrivateError also only skips the target ---------------------
c = FakeClient(ents, members, invite_error=("t1", ChannelPrivateError("private")))
rc, out, st, c = run_case("E ChannelPrivateError on t1", c, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0")
check(("t2", [201]) in c.invites, "t2 still ran")


# ---- F: one shared pool: a t2-sourced candidate feeds t1 -----------------
def seed_f(st):
    # harvested earlier from t2's source only
    runner.upsert_candidate(st, {"id": "201", "access_hash": 601,
                                 "source": runner.source_key("-1002"), "msgs": 5,
                                 "name": "مريم", "seen": "active", "seen_why": "recently"})

class QuietClient(FakeClient):
    """-1001 harvests nobody; -1002 still has its member."""
    async def iter_participants(self, ent, filter=None, limit=None):
        if filter is not None:
            return
            yield
        if ent.id == 1001:
            return
            yield
        for u in self.members.get(ent.id, []):
            yield u

c = QuietClient(ents, members)
rc, out, st, c = run_case("F shared pool feeds t1", c, seed=seed_f, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0")
check(("t1", [201]) in c.invites, "t1 took the candidate harvested for t2")
check(all(t != "t2" for t, _ in c.invites), "t2 did not add the same person again in the same run")

# ---- G: old positional tags stay usable in a shared pool -----------------
def seed_g(st):
    runner.upsert_candidate(st, {"id": "301", "access_hash": 701, "source": "s1", "msgs": 5})
    runner.upsert_candidate(st, {"id": "302", "access_hash": 702, "source": "s2", "msgs": 4})

c = FakeClient(ents, {1001: [User(301, 701)], 1002: []})
rc, out, st, c = run_case("G legacy state", c, seed=seed_g, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0 with legacy tags in state (no crash)")
check(("t1", [301]) in c.invites, "the legacy-tagged person was added")
check(set(st["candidates"]["301"]["sources"]) >= {"s1", "-1001"},
      "the real source key was added next to the old tag")


# ---- gender filter -------------------------------------------------------
class CallCounter:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.names = answer, error, []

    def __call__(self, name, timeout=12):
        self.names.append(name)
        if self.error:
            raise self.error
        return self.answer


# H: a female name in the dictionary is added, no Gemini call
g = CallCounter(answer="female")
c = FakeClient(ents, {1001: [User(401, 801, first_name="مريم", last_name="سيد")], 1002: []})
rc, out, st, c = run_case("H female name added", c, gemini=g, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0")
check(("t1", [401]) in c.invites, "the female candidate was invited")
check(g.names == [], "the dictionary settled it; Gemini was never asked")

# I: a male name in the dictionary is skipped and logged with the verdict
g = CallCounter(answer="female")
c = FakeClient(ents, {1001: [User(402, 802, first_name="أحمد", last_name="محمد")], 1002: []})
rc, out, st, c = run_case("I male name skipped", c, gemini=g)
check(rc == 0, "run exits 0")
check(all(402 not in u for _, u in c.invites), "the male candidate was not invited")
check(st["not_entered"].get("402", {}).get("reason") == "skip:gender:male",
      "marked skip:gender:male")
check("skipped uid 402 (gender male by dictionary)" in out, "the skip is logged with the id and the verdict")
check("أحمد" not in out, "the log carries no name")
check(g.names == [], "Gemini was not asked about a dictionary name")

# J: an unknown name that Gemini calls unclear is skipped and cached
g = CallCounter(answer="unclear")
c = FakeClient(ents, {1001: [User(403, 803, first_name="Xyzzyq")], 1002: []})
rc, out, st, c = run_case("J gemini unclear", c, gemini=g)
check(rc == 0, "run exits 0")
check(all(403 not in u for _, u in c.invites), "the unclear candidate was not invited")
check(g.names == ["Xyzzyq"], "Gemini was asked once")
check(st["gender"].get("403", {}).get("v") == "unclear", "the unclear verdict is cached")
check(st["not_entered"].get("403", {}).get("reason") == "skip:gender:unclear", "marked skip:gender:unclear")

# K: a Gemini failure skips the candidate for this run but keeps him pending
g = CallCounter(error=RuntimeError("ResourceExhausted"))
c = FakeClient(ents, {1001: [User(404, 804, first_name="Qqqqqz")], 1002: []})
rc, out, st, c = run_case("K gemini failure", c, gemini=g)
check(rc == 0, "run exits 0")
check(all(404 not in u for _, u in c.invites), "the candidate was not invited")
check("held uid 404 (gender unclear, gemini-error:RuntimeError)" in out, "the hold is logged with the reason")
check("Qqqqqz" not in out, "the held log carries no name")
check("404" not in st["not_entered"], "not permanently marked, so a later run can ask again")
check("404" not in st["gender"], "no verdict cached on failure")

# L: a cached verdict means no second call for the same id
def seed_l(st):
    runner.upsert_candidate(st, {"id": "405", "access_hash": 805, "msgs": 5,
                                 "source": runner.source_key("-1001"), "name": "Zzzzzz"})
    st["gender"]["405"] = {"v": "female", "by": "gemini", "name": "Zzzzzz", "at": "x"}

g = CallCounter(error=RuntimeError("must not be called"))
c = FakeClient(ents, {1001: [User(405, 805, first_name="Zzzzzz")], 1002: []})
rc, out, st, c = run_case("L cached verdict", c, seed=seed_l, gemini=g, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0")
check(("t1", [405]) in c.invites, "the cached-female candidate was invited")
check(g.names == [], "the cached verdict prevented a second Gemini call")

# M: missing key behaves like any other Gemini failure (held, not added)
def seed_m(st):
    runner.upsert_candidate(st, {"id": "406", "access_hash": 806, "msgs": 5,
                                 "source": runner.source_key("-1001"), "name": "Wwwwwq"})

def no_key(name, timeout=12):
    raise RuntimeError("GEMINI_API_KEY is not set")

c = FakeClient(ents, {1001: [User(406, 806, first_name="Wwwwwq")], 1002: []})
rc, out, st, c = run_case("M no key", c, seed=seed_m, gemini=no_key)
check(rc == 0, "run exits 0")
check(all(406 not in u for _, u in c.invites), "nothing added without a verdict")
check("held uid 406 (gender unclear, gemini-error:RuntimeError)" in out, "held and logged")
check("Wwwwwq" not in out, "the held log carries no name")


# ---- over-scan: skips must not eat the quota -----------------------------
def settings_quota(n=2, per_day=10):
    return {
        "sources": [{"id": "-1001"}],
        "targets": [{"key": "t1", "channel_id": "@t1", "per_day": per_day,
                     "per_run_count": n, "sources": ["-1001"],
                     "interval_min_sec": 0, "interval_max_sec": 0}],
        "run": {"max_minutes": 15},
        "scan": {"max_participants": 50, "scan_messages": 0, "scan_recent_messages": False},
    }

# N: four male names in front of two female ones, quota 2 -> two real adds
males = [User(501, 901, first_name="أحمد"), User(502, 902, first_name="محمد"),
         User(503, 903, first_name="Khaled"), User(504, 904, first_name="Mostafa")]
females = [User(505, 905, first_name="مريم"), User(506, 906, first_name="Salma")]
c = FakeClient(ents, {1001: males + females, 1002: []})
rc, out, st, c = run_case("N overscan fills the quota past skips", c, settings=settings_quota(2))
check(rc == 0, "run exits 0")
check(len([u for _, u in c.invites]) == 2, f"exactly 2 invites, got {[u for _, u in c.invites]}")
check(sorted(u for _, u in c.invites for u in u) == [505, 506], "the two female candidates were added")
check(sum(1 for v in st["not_entered"].values() if v.get("reason") == "skip:gender:male") == 4,
      "all four male candidates were skipped")
check("added ok #2 today 2 (2 this morning, 0 left)" in out, "the run reports the quota filled")

# O: fewer eligible people than the quota -> add what exists, exit clean
c = FakeClient(ents, {1001: [User(511, 911, first_name="أحمد"), User(512, 912, first_name="Salma")], 1002: []})
rc, out, st, c = run_case("O pool smaller than quota", c, settings=settings_quota(5))
check(rc == 0, "run exits 0")
check([u for _, u in c.invites] == [[512]], f"only the eligible person was added, got {c.invites}")
check("done: added this run 1" in out, "the run closes cleanly with its real count")

# P1: an expired budget stops the run before any invite
c = FakeClient(ents, {1001: females, 1002: []})
rc, out, st, c = run_case("P1 deadline already passed", c, settings=settings_quota(2),
                          deadline=lambda settings: time.monotonic() - 1)
check(rc == 0, "run exits 0")
check(c.invites == [], "nothing was invited")
check("stop: time budget reached" in out, "the deadline stopped the run")

# P2: a queue full of slow skips still stops on the deadline instead of spinning
class SlowGemini:
    def __init__(self):
        self.calls = 0
    def __call__(self, name, timeout=12):
        self.calls += 1
        time.sleep(0.2)
        return "unclear"

many = [User(600 + i, 700 + i, first_name=f"Qqq{i}zz") for i in range(20)]
g = SlowGemini()
c = FakeClient(ents, {1001: many, 1002: []})
t0 = time.time()
rc, out, st, c = run_case("P2 slow skips stop on the deadline", c, settings=settings_quota(5),
                          gemini=g, deadline=lambda settings: time.monotonic() + 1.5)
elapsed = time.time() - t0
check(rc == 0, "run exits 0")
check(c.invites == [], "nothing was added, every name was unclear")
check("stop: time budget reached" in out, "the deadline stopped the run")
check(elapsed < 6, f"the run stopped instead of spinning ({elapsed:.1f}s, {g.calls} Gemini calls)")


# ---- compounds, unisex, and the target-resolution flood ------------------
def seed_none(st):
    pass

# Q: نور الدين is a male compound, not the female token نور
g = CallCounter(answer="female")
c = FakeClient(ents, {1001: [User(701, 931, first_name="نور", last_name="الدين")], 1002: []})
rc, out, st, c = run_case("Q compound male name", c, gemini=g)
check(rc == 0, "run exits 0")
check(all(701 not in u for _, u in c.invites), "نور الدين was not invited")
check(st["not_entered"].get("701", {}).get("reason") == "skip:gender:male",
      "نور الدين marked skip:gender:male")
check("skipped uid 701 (gender male by dictionary)" in out, "logged as male by dictionary")
check("نور الدين" not in out, "the log carries no name")
check(g.names == [], "Gemini was never asked")

# R: عبد الله is male
c = FakeClient(ents, {1001: [User(702, 932, first_name="عبد", last_name="الله")], 1002: []})
rc, out, st, c = run_case("R abd compound", c, gemini=CallCounter(answer="female"))
check(all(702 not in u for _, u in c.invites), "عبد الله was not invited")
check(st["not_entered"].get("702", {}).get("reason") == "skip:gender:male", "marked male")

# S: نور on its own is unisex -> unclear -> skipped, no Gemini call
g = CallCounter(answer="female")
c = FakeClient(ents, {1001: [User(703, 933, first_name="نور")], 1002: []})
rc, out, st, c = run_case("S unisex name alone", c, gemini=g)
check(all(703 not in u for _, u in c.invites), "نور alone was not invited")
check(st["not_entered"].get("703", {}).get("reason") == "skip:gender:unclear", "marked unclear")
check("skipped uid 703 (gender unclear by dictionary)" in out, "logged as unclear by dictionary")
check("نور" not in out, "the log carries no name")
check(g.names == [], "Gemini was not asked about a dictionary unisex name")

# T: مريم is still added
c = FakeClient(ents, {1001: [User(704, 934, first_name="مريم")], 1002: []})
rc, out, st, c = run_case("T female name still added", c, gemini=CallCounter(answer="male"),
                          choice=lambda seq: seq[0])
check(("t1", [704]) in c.invites, "مريم was invited")

# U: a FloodWait while resolving the target channel stops the run
class FloodOnTarget(FakeClient):
    async def get_entity(self, ref):
        if str(ref) == "@t1":
            raise FloodWaitError("A wait of 120 seconds is required (caused by ResolveUsernameRequest)")
        return await super().get_entity(ref)

c = FloodOnTarget(ents, {1001: [User(705, 935, first_name="مريم")], 1002: []})
rc, out, st, c = run_case("U flood on target resolution", c)
check(rc == 3, "run exits 3")
check(c.invites == [], "no invite was attempted")
check("stop: FloodWaitError during target t1 resolve: A wait of 120 seconds is required" in out,
      "the verbatim flood line is logged")


# ---- activity filter: recently active only -------------------------------
import datetime as _dt

def _offline(days):
    return UserStatusOffline(_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days))

# V: female and recently active -> added
u = User(801, 941, first_name="مريم", status=UserStatusRecently())
c = FakeClient(ents, {1001: [u], 1002: []})
rc, out, st, c = run_case("V female and recently active", c, choice=lambda seq: seq[0])
check(rc == 0, "run exits 0")
check(("t1", [801]) in c.invites, "the recently active woman was invited")
check(c.status_calls and c.status_calls[0] == [801], "one batched last-seen call for the target's picks")

# W: female but last seen 10 days ago -> held out of the pool, never invited
u = User(802, 942, first_name="سلمى", status=_offline(10))
c = FakeClient(ents, {1001: [u], 1002: []})
rc, out, st, c = run_case("W female but stale", c)
check(all(802 not in x for _, x in c.invites), "the stale candidate was not invited")
check("1 stale held back" in out, "the pool line counts what it held back")
check("802" not in st["not_entered"],
      "stale is not a permanent skip: they may be active on a later run")

# X: female with a hidden last seen -> added anyway (his call)
u = User(803, 943, first_name="مريم")
u.status = None          # what Telegram sends when last-seen is restricted
c = FakeClient(ents, {1001: [u], 1002: []})
rc, out, st, c = run_case("X female but hidden", c, choice=lambda seq: seq[0])
check(("t1", [803]) in c.invites, "the hidden last-seen candidate was invited")
check("803" not in st["not_entered"], "hidden is not a skip")

# Y: male and recently active -> still skipped, by gender
u = User(804, 944, first_name="أحمد", status=UserStatusRecently())
c = FakeClient(ents, {1001: [u], 1002: []})
rc, out, st, c = run_case("Y male but active", c)
check(all(804 not in x for _, x in c.invites), "the active man was not invited")
check(st["not_entered"].get("804", {}).get("reason") == "skip:gender:male", "skipped by gender, not activity")

# Z: harvest reports the last-seen buckets so the hidden rate is measured, not guessed
u1 = User(811, 951, first_name="مريم", status=UserStatusRecently())
u2 = User(812, 952, first_name="سلمى", status=_offline(9))
u3 = User(813, 953, first_name="هدى")
u3.status = None
c = FakeClient(ents, {1001: [u1, u2, u3], 1002: []})
rc, out, st, c = run_case("Z bucket counts in the log", c)
check("source s1: last seen active 1, stale 1, hidden 1 of 3" in out, "the per-source bucket counts are logged")
check(sorted(x for _, xs in c.invites for x in xs) == [811, 813],
      f"the active and the hidden woman were added, the stale one was not: {c.invites}")
check("1 stale held back" in out, "the stale one is held back by the pool")


# ---- AA: added to t1 already -> never t1 again, but t2 is fine ----------
def seed_aa(st):
    runner.upsert_candidate(st, {"id": "201", "access_hash": 601,
                                 "source": runner.source_key("-1001"), "msgs": 5})
    runner.mark_entered(st, "201", "t1")

c = FakeClient(ents, {1001: [User(201, 601)], 1002: [User(201, 601)]})
rc, out, st, c = run_case("AA one person one group, ever", c, seed=seed_aa)
check(rc == 0, "run exits 0")
check(c.invites == [], "nobody was invited: the only candidate is already in a channel")
check(runner.targets_added(st, "201") == {"t1"}, "still recorded against t1 alone")

# ---- AB: already a member of t1 -> not t1, but t2 is fine ---------------
c = FakeClient(ents, {11: [User(201, 601)], 1001: [User(201, 601)], 1002: []})
rc, out, st, c = run_case("AB already in one of our groups", c)
check(rc == 0, "run exits 0")
check(c.invites == [], "somebody already in one of his channels is not offered to another")
check("t1" in runner.targets_present(st, "201"), "the membership is recorded per target")

# ---- AC: the shared pool size is logged --------------------------------
c = FakeClient(ents, {1001: [User(901, 911, first_name="مريم"), User(902, 912, first_name="سلمى")],
                      1002: [User(903, 913, first_name="هدى")]})
two = {
    "sources": [{"id": "-1001"}, {"id": "-1002"}],
    "targets": [
        {"key": "t1", "channel_id": "@t1", "per_day": 10, "per_run_count": 1,
         "sources": ["-1001"], "interval_min_sec": 0, "interval_max_sec": 0},
        {"key": "t2", "channel_id": "@t2", "per_day": 10, "per_run_count": 1,
         "sources": ["-1002"], "interval_min_sec": 0, "interval_max_sec": 0},
    ],
    "run": {"max_minutes": 15},
    "scan": {"max_participants": 50, "scan_messages": 0, "scan_recent_messages": False},
}
rc, out, st, c = run_case("AC pool spans every source", c, settings=two)
check("pool: scanned 3 across 2 source(s), 3 eligible" in out,
      "one pool, built from both source groups at once")
check(len(c.invites) == 2, f"two places, two adds: {c.invites}")


# ---- per-target enabled flag --------------------------------------------
def settings_enabled(enabled_t1, quota_t2=2, quota_t1=5):
    return {
        "sources": [{"id": "-1001"}, {"id": "-1002"}],
        "targets": [
            {"key": "t1", "channel_id": "@t1", "enabled": enabled_t1, "per_day": 10,
             "per_run_count": quota_t1, "sources": ["-1001"],
             "interval_min_sec": 0, "interval_max_sec": 0},
            {"key": "t2", "channel_id": "@t2", "per_day": 10, "per_run_count": quota_t2,
             "sources": ["-1002"], "interval_min_sec": 0, "interval_max_sec": 0},
        ],
        "run": {"max_minutes": 15},
        "scan": {"max_participants": 50, "scan_messages": 0, "scan_recent_messages": False},
    }

women = [User(951, 961, first_name="مريم"), User(952, 962, first_name="سلمى")]

# AD: t1 disabled -> it adds nothing but its harvest feeds t2
c = FakeClient(ents, {1001: women, 1002: []})
rc, out, st, c = run_case("AD disabled target feeds the pool", c, settings=settings_enabled(False))
check(rc == 0, "run exits 0")
check(all(t != "t1" for t, _ in c.invites), "the disabled target added nobody")
check([x for _, x in c.invites] == [[951], [952]],
      f"t2 added both candidates harvested from t1's sources: {c.invites}")
check("target t1: disabled, its sources still feed the pool" in out,
      "the disabled target is logged as feeding the pool only")

# AE: a disabled target is never even resolved, so its channel cannot break the run
class FloodOnTarget2(FloodOnTarget):
    pass

c = FloodOnTarget2(ents, {1001: women, 1002: []})
rc, out, st, c = run_case("AE disabled target never resolved", c, settings=settings_enabled(False))
check(rc == 0, "a FloodWait on the disabled target's channel did not stop the run")
check([x for _, x in c.invites] == [[951], [952]], "t2 still added")
check("stop: FloodWaitError" not in out, "no flood stop was triggered")

# AF: the per-target summary line
check("target t2: summary enabled=True half=morning added=2 left_this_morning=0" in out,
      "t2 summary has the counts")

# AG: enabled again -> t1 adds, t2 gets what is left
c = FakeClient(ents, {1001: women, 1002: []})
rc, out, st, c = run_case("AG target re-enabled", c,
                          settings=settings_enabled(True, quota_t2=1, quota_t1=1),
                          choice=lambda seq: seq[0])
check(rc == 0, "run exits 0")
check(c.invites == [("t1", [951]), ("t2", [952])],
      f"t1 took one, t2 got the other: {c.invites}")
check("target t1: summary enabled=True" in out, "t1 summary says enabled")


# AH: a disabled target listed AFTER the enabled one still feeds it in the
# same run, because disabled targets are harvested first
def settings_order():
    return {
        "sources": [{"id": "-1001"}, {"id": "-1002"}],
        "targets": [
            {"key": "t1", "channel_id": "@t1", "per_day": 10, "per_run_count": 2,
             "sources": ["-1001"], "interval_min_sec": 0, "interval_max_sec": 0},
            {"key": "t2", "channel_id": "@t2", "enabled": False, "per_day": 10,
             "per_run_count": 2, "sources": ["-1002"],
             "interval_min_sec": 0, "interval_max_sec": 0},
        ],
        "run": {"max_minutes": 15},
        "scan": {"max_participants": 50, "scan_messages": 0, "scan_recent_messages": False},
    }

c = FakeClient(ents, {1001: [], 1002: women})
rc, out, st, c = run_case("AH disabled target listed second", c, settings=settings_order())
check(rc == 0, "run exits 0")
check("target t2: disabled, its sources still feed the pool" in out, "t2 is the disabled one")
check([x for _, x in c.invites] == [[951], [952]],
      f"the enabled target took both candidates from the disabled one's source: {c.invites}")
check(all(t != "t2" for t, _ in c.invites), "the disabled target added nobody")


# ---- exclusions: source admins and people he knows ----------------------
class WithAdmins(FakeClient):
    def __init__(self, *a, admin_ids=(), **k):
        super().__init__(*a, **k)
        self.admin_ids = set(admin_ids)

    async def iter_participants(self, ent, filter=None, limit=None):
        if filter is not None:                     # the admins read
            for u in self.members.get(ent.id, []):
                if u.id in self.admin_ids:
                    yield u
            return
        for u in self.members.get(ent.id, []):
            yield u

# AI: an admin of a source group is never harvested
c = WithAdmins(ents, {1001: [User(971, 981, first_name="مريم"),
                             User(972, 982, first_name="سلمى")], 1002: []},
               admin_ids={971})
rc, out, st, c = run_case("AI source admin excluded", c, choice=lambda seq: seq[0])
check("971" not in st["candidates"], "the source admin was never added to the pool")
check("972" in st["candidates"], "the ordinary member was")
check([x for _, x in c.invites] == [[972]], f"only the non-admin was invited: {c.invites}")

# AJ: somebody in his contacts, or who has him in theirs, is excluded
u1 = User(973, 983, first_name="مريم"); u1.contact = True
u2 = User(974, 984, first_name="سلمى"); u2.mutual_contact = True
u3 = User(975, 985, first_name="هدى")
c = FakeClient(ents, {1001: [u1, u2, u3], 1002: []})
rc, out, st, c = run_case("AJ contacts excluded", c, choice=lambda seq: seq[0])
check("973" not in st["candidates"], "his own contact was not harvested")
check("974" not in st["candidates"], "somebody who has him in their contacts was not harvested")
check([x for _, x in c.invites] == [[975]], f"only the stranger was invited: {c.invites}")

# AK: morning run stops at the morning number, evening run at the evening one
def split_settings(split_hour):
    return {
        "sources": [{"id": "-1001"}],
        "targets": [{"key": "t1", "channel_id": "@t1", "per_day": 5,
                     "morning": 1, "evening": 2, "sources": ["-1001"],
                     "interval_min_sec": 0, "interval_max_sec": 0}],
        "run": {"max_minutes": 15, "day_split_hour": split_hour},
        "scan": {"max_participants": 50, "scan_messages": 0, "scan_recent_messages": False},
    }

many_women = [User(980 + i, 990 + i, first_name="مريم") for i in range(4)]
c = FakeClient(ents, {1001: many_women, 1002: []})
rc, out, st, c = run_case("AK morning half", c, settings=split_settings(15),
                          choice=lambda seq: seq[0])
check(len(c.invites) == 1, f"the morning run added exactly the morning number: {c.invites}")
check("half=morning" in out, "the run knew it was the morning half")

c = FakeClient(ents, {1001: many_women, 1002: []})
rc, out, st, c = run_case("AK evening half", c, settings=split_settings(0),
                          choice=lambda seq: seq[0])
check(len(c.invites) == 2, f"the evening run added exactly the evening number: {c.invites}")
check("half=evening" in out, "the run knew it was the evening half")

# AL: the harvest stops at the pool target instead of walking every source
def small_pool():
    st = settings_quota(5)
    st["run"]["pool_target"] = 1
    st["sources"] = [{"id": "-1001"}, {"id": "-1002"}]
    st["targets"][0]["sources"] = ["-1001"]
    return st

c = FakeClient(ents, {1001: [User(991, 991, first_name="مريم")],
                      1002: [User(992, 992, first_name="سلمى")]})
rc, out, st, c = run_case("AL pool target stops the harvest", c, settings=small_pool())
check("stop harvesting: 1 usable women already in the pool" in out,
      "the harvest stopped once the pool target was met")
check("source s2" not in out, "the second source was never read")

# ---- AM: round-robin across three channels, in the configured cycle ------
def rr_settings(start=0):
    tgt = []
    for key, ch in (("t1", "@t1"), ("t2", "@t2"), ("t3", "@t3")):
        tgt.append({"key": key, "channel_id": ch, "per_day": 10, "per_run_count": 2,
                    "sources": ["-1001"], "interval_min_sec": 0, "interval_max_sec": 0})
    return {
        "sources": [{"id": "-1001"}],
        "targets": tgt,
        "run": {"max_minutes": 15, "round_robin": ["t1", "t3", "t2"], "round_robin_start": start},
        "scan": {"max_participants": 1, "scan_messages": 0, "scan_recent_messages": False},
    }


def seed_rr(st):
    for i, name in enumerate(["مريم", "سلمى", "هدى", "دعاء", "رانيا", "منى"], start=1):
        runner.upsert_candidate(st, {"id": str(900 + i), "access_hash": 800 + i,
                                     "source": runner.source_key("-1001"), "msgs": 5,
                                     "name": name, "seen": "active", "seen_why": "recently"})


ents3 = {"-1001": Channel(1001), "@t1": Channel(11, "t1"),
         "@t2": Channel(12, "t2"), "@t3": Channel(13, "t3")}

c = FakeClient(ents3, {1001: []})
rc, out, st, c = run_case("AM round-robin", c, seed=seed_rr, settings=rr_settings(0))
order = [t for t, _ in c.invites]
check(rc == 0, "round-robin: run exits 0")
_cycle = (["t1", "t3", "t2"] * 3)[:len(order)]
check(len(order) >= 5 and order == _cycle,
      f"one channel after another in the configured cycle: {order}")
check("round-robin order today: t1 -> t3 -> t2" in out, "the rotation is logged")

# ---- AN: the cycle starts at a different channel when the day rotates ----
c = FakeClient(ents3, {1001: []})
rc, out, st, c = run_case("AN round-robin rotation", c, seed=seed_rr, settings=rr_settings(1))
order = [t for t, _ in c.invites]
check(rc == 0, "rotation: run exits 0")
check(order[:3] == ["t3", "t2", "t1"], f"a rotated start begins at t3: {order}")
check("round-robin order today: t3 -> t2 -> t1" in out, "the rotated order is logged")


# ---- AO: a stored pool is drawn on; the sources are not scanned again -----
def seed_pool(st, per_source, sources=("-1001", "-1002"), start=9000):
    """A pool already harvested and stored, every one of them a known woman."""
    uid = start
    for src in sources:
        for _ in range(per_source):
            uid += 1
            st["candidates"][str(uid)] = {"access_hash": 500 + uid, "sources": [src],
                                          "msgs": 1, "status": "pending",
                                          "seen": "hidden", "name": "Mariam"}
            st["gender"][str(uid)] = {"v": "female", "by": "dictionary"}
    return uid


c = FakeClient(ents, members)
rc, out, st, c = run_case("AO stored pool, no scan", c, seed=lambda s: seed_pool(s, 35))
check(rc == 0, "run exits 0")
check(("admins", 1001) not in c.read_calls and ("admins", 1002) not in c.read_calls,
      "no source group was scanned: the stored pool was enough")
check("no source group scanned this run" in out, "the decision is logged")
check(len(st["entered"]) >= 2, "people came out of the stored pool")

# ---- AQ: below the low water mark the run scans everything again ---------
def low_settings():
    s = make_settings()
    s["run"]["pool_low_water"] = 100
    return s


c = FakeClient(ents, members)
rc, out, st, c = run_case("AQ low water scans", c, seed=lambda s: seed_pool(s, 35),
                          settings=low_settings())
check(rc == 0, "run exits 0")
check(("admins", 1001) in c.read_calls and ("admins", 1002) in c.read_calls,
      "the whole pool is refreshed when it is below the low water mark")
check("below low water 100; scanning the sources" in out, "the low-water reason is logged")


# ---- AR: two accounts take turns, and the pool stays shared ---------------
def two_clients(members_map=None, invite_error=None):
    a = FakeClient(ents, members_map or members, invite_error=invite_error)
    b = FakeClient(ents, members_map or members, invite_error=invite_error)
    return [a, b]


a, b = two_clients()
rc, out, st, _ = run_case("AR two accounts rotate", [a, b])
check(rc == 0, "two accounts: run exits 0")
invited = [u for _, us in a.invites for u in us] + [u for _, us in b.invites for u in us]
check(len(invited) == len(set(invited)), "no person was invited twice across the two accounts")
check(bool(a.invites) and bool(b.invites), f"both accounts added somebody: {len(a.invites)} and {len(b.invites)}")
check(all(st["entered"][str(u)].get("account") in ("main", "a2") for u in invited),
      "each add records which account made it")
check("accounts in this run: 2 (main, a2)" in out, "the run logs both accounts")

# ---- AS: each account has its own daily cap ------------------------------
def one_each():
    s = make_settings()
    s["run"]["accounts_per_day"] = 1
    return s


a, b = two_clients()
rc, out, st, _ = run_case("AS per-account cap", [a, b], settings=one_each())
total = sum(len(us) for _, us in a.invites) + sum(len(us) for _, us in b.invites)
check(rc == 0, "per-account cap: run exits 0")
check(total == 2, f"one add per account and no more: {total}")
check(len(a.invites) <= 1 and len(b.invites) <= 1, "neither account went over its own cap")


# ---- AT: a flood on one account does not stop the other -------------------
class FloodingClient(FakeClient):
    async def __call__(self, request):
        if type(request).__name__ == "GetUsersRequest":
            return await super().__call__(request)
        raise PeerFloodError("too many requests")


a = FakeClient(ents, members)
b = FloodingClient(ents, members)
rc, out, st, _ = run_case("AT one account floods", [a, b])
check(rc == 0, "one flooded account does not end the run")
check("account a2: PeerFloodError" in out, "the flood is logged against the account that hit it")
check(len(a.invites) >= 1, f"the healthy account kept adding: {a.invites}")
check(str(st.get("account_stop", {}).get(runner.cairo_today(), {}).get("a2", "")).startswith("PeerFlood"),
      "the flooded account is marked out for the day")

# ---- AU: when every account is out, the run ends -------------------------
a = FloodingClient(ents, members)
b = FloodingClient(ents, members)
rc, out, st, _ = run_case("AU every account floods", [a, b])
check(rc == 3, "with every account out the run exits 3")
check("stop: warning-level error PeerFloodError" in out, "the stop is logged")
check(out.count("that account is out for today") == 2, "both accounts were marked out")

print("\n===== RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAILURES")
for f in fails:
    print("  -", f)
sys.exit(1 if fails else 0)
