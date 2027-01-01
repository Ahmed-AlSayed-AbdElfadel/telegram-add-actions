#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Headless GitHub Actions runner adapted from the local telegram-add v3.0.

Review-only package. No Telegram connection happens unless you run it
without --selftest / --check-settings and provide the env secrets yourself.

Secrets (environment / GitHub Secrets only, never in this repo):
  TG_API_ID             Telegram api_id (digits)
  TG_API_HASH           Telegram api_hash
  TG_SESSION            Telethon StringSession string for an already-authorized account
  STATE_ENCRYPTION_KEY  Fernet key (python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")

State at rest: state.enc (Fernet-encrypted JSON). The program decrypts it
to plain text in memory at runtime, updates it after EVERY add outcome,
re-encrypts, and atomically replaces state.enc. If the encryption key is
missing/wrong the run stops BEFORE connecting to Telegram.

Logs are redacted: no names, usernames, phone numbers, access hashes, group
ids or session material are ever printed. Only counts, Telegram user ids,
target aliases (t1, t2...), gender verdicts, error class names and timing are
logged, so a public run log exposes nobody. The names themselves live only in
the encrypted state.

Run limits:
  - Internal budget capped at 13 minutes (clean stop at 12:30) so the
    runner always closes itself before the GitHub step timeout (14 min,
    job timeout 15 min), whatever run.max_minutes says (max 15).
  - Entities resolve from a one-time dialogs cache (incl. archived chats),
    because a fresh session cannot resolve bare numeric group ids alone.
  - Stop the whole run at the first Telegram warning-level error
    (anything that is not a person-level error listed below).
  - Person-level errors skip only that person and continue.
  - Every candidate is tagged with the real source it was harvested from,
    so a target only matches people from that target's own sources.
  - Invites are paced by a random delay per invite from
    [interval_min_sec, interval_max_sec] when present (fallback: interval_sec).
  - A target keeps working through its queue until it has really added
    per_run_count people: skips do not use up the quota, so the queue is
    over-scanned (SCAN_FACTOR) and bounded by the pool that exists.
  - Only women are added. The name is checked against a local dictionary
    first, then Gemini is asked one question; male or unclear is skipped and
    never added. The verdict is cached per user id in the encrypted state.
    Compound male names (... الدين، عبد ...) are settled as male before any
    single token is looked at, and names used for both sexes are unclear.
  - Only people who still use Telegram are added: online, "recently", or a
    last-seen inside STATUS_MAX_DAYS (3 days). A last-seen the user hides is
    accepted, because most people hide it; only a last-seen that is visible
    AND older than that is skipped. One batched users call per target
    refreshes the statuses of the candidates about to be judged.
  - One person, one group, ever. The pool is shared but selection is not:
    anybody already added to any of the channels is out of the pool for good.
  - One pool of usable women (women by name, not stale, not a source admin,
    not one of his contacts) lives in the encrypted state and is shared by
    every channel, so a run draws on it instead of re-scanning the same groups
    every day. A scan is the exception: it happens only when the pool has
    fewer than run.pool_low_water usable women left (default 60). A scan stops
    at run.pool_target usable women or run.scan_limit people scanned.
  - Each person is added to one of the enabled channels picked at random, not
    one source per channel.
  - One or more accounts, rotated inside the run. Every account has its own
    client, its own access hashes, its own pacing and its own daily cap
    (run.accounts_per_day, default 20). The pool and the "added once, never
    again" record are shared, so two accounts never add the same person. A
    flood or warning takes out the account that hit it for the rest of the
    day; the run only ends when every account is out.
  - A target can be switched off with "enabled": false. Its sources still
    feed the pool; it just adds nobody. Not an error, and its quota is not
    validated.
  - Caps are per channel and per half of the day: "morning" and "evening" on
    each target, with run.day_split_hour (default 15:00 Cairo) deciding which
    half a run belongs to. Without those keys per_run_count is used as before.

Settings format matches the Wabi control panel export (settings.json).
"""
import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CAIRO = ZoneInfo("Africa/Cairo")
STATE_PATH = os.environ.get("STATE_PATH", "state.enc")

PERSON_LEVEL_ERRORS = {
    "UserPrivacyRestrictedError",
    "UserNotMutualContactError",
    "UserKickedError",
    "UserBannedInChannelError",
    "InputUserDeactivatedError",
    "UserChannelsTooMuchError",
    "UsersTooMuchError",
    "ChatMemberAddFailedError",
    "UserIdInvalidError",
}
ALREADY_ERRORS = {"UserAlreadyParticipantError"}

# Errors that belong to the receiving channel, not to the person being added.
# A target that refuses us is skipped for this run; the other targets still run.
TARGET_LEVEL_ERRORS = {
    "ChatAdminRequiredError",
    "ChannelPrivateError",
    "ChannelInvalidError",
    "ChatWriteForbiddenError",
    "ChatForbiddenError",
    "ChatRestrictedError",
}


class RunStopped(Exception):
    """A warning-level Telegram error that must end the whole run."""


def is_flood(name):
    return name == "FloodWaitError" or name.startswith("Flood")


def check_read_error(e, where):
    """A FloodWait is a pace warning, not a restriction: wait the seconds
    Telegram asks for and carry on. Anything else in the flood family
    (PeerFlood, FloodPremiumWait on a restricted account) still stops the run."""
    name = type(e).__name__
    if "FloodWait" in name:
        wait = int(getattr(e, "seconds", 0) or 0)
        wait = min(max(wait, 1), 600)
        log(f"wait: Telegram asked for {wait} s during {where}; waiting, not stopping")
        left = wait
        while left > 0:
            time.sleep(min(left, 30))
            left -= 30
        return
    if is_flood(name):
        raise RunStopped(f"stop: {name} during {where}: {e}")


def log(msg):
    print(f"[{datetime.now(CAIRO):%H:%M:%S}] {msg}", flush=True)


def cairo_today():
    return datetime.now(CAIRO).strftime("%Y-%m-%d")


def now_iso():
    return datetime.now(CAIRO).isoformat(timespec="seconds")


# ------------------------------------------------------------------ state
def empty_state():
    return {
        "version": 1,
        "candidates": {},        # uid -> {access_hash, sources:[], msgs, status, target, reason, at}
        "entered": {},           # uid -> {target, at}          (who entered via this program)
        "not_entered": {},       # uid -> {reason, at}          (skipped / could not enter)
        "already_entered": {},   # uid -> {at}                  (entered before; never re-added)
        "in_our_groups": {},     # uid -> {groups:[alias], at}  (already in our groups/channels)
        "added_by_day": {},      # YYYY-MM-DD (Cairo) -> count  (today's count + history)
        "added_by_day_target": {},  # YYYY-MM-DD -> alias -> count (per-target daily cap)
        "added_by_half": {},     # YYYY-MM-DD -> morning|evening -> alias -> count
        "gender": {},            # uid -> {v: female|male|unclear, by: dictionary|gemini, name, at}
        "known_ids": [],         # contacts / private-chat users: never added
        "known_day": None,
        "runs": 0,
        "last_run_at": None,
    }


def _fernet():
    from cryptography.fernet import Fernet

    key = os.environ.get("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("STATE_ENCRYPTION_KEY is not set")
    return Fernet(key.encode())


def load_state(path=STATE_PATH):
    if not os.path.exists(path):
        return empty_state()
    f = _fernet()
    raw = open(path, "rb").read().strip()
    if not raw:
        return empty_state()
    data = json.loads(f.decrypt(raw).decode("utf-8"))
    merged = empty_state()
    merged.update(data if isinstance(data, dict) else {})
    return merged


def save_state(st, path=STATE_PATH):
    f = _fernet()
    blob = f.encrypt(json.dumps(st, ensure_ascii=False).encode("utf-8"))
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(blob)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def added_today(st):
    return int(st.get("added_by_day", {}).get(cairo_today(), 0))


def added_today_target(st, alias, account=None):
    """Adds to one channel today. With an account, only that account's own
    adds count: each account carries its own 10/5/5 split of the day."""
    if account:
        by = (st.get("added_by_day_account_target") or {}).get(cairo_today()) or {}
        return int((by.get(account) or {}).get(alias, 0))
    by_day = st.get("added_by_day_target") or {}
    return int((by_day.get(cairo_today()) or {}).get(alias, 0))


def targets_added(st, uid):
    """Which of our channels this person has already been added to."""
    rec = st["entered"].get(str(uid)) or {}
    targets = rec.get("targets")
    if isinstance(targets, list):
        return set(targets)
    return {rec["target"]} if rec.get("target") else set()


def targets_present(st, uid):
    """Which of our channels this person is already a member of."""
    rec = st["in_our_groups"].get(str(uid)) or {}
    return set(rec.get("groups") or [])


async def map_healthy(client, held, sample=3):
    """Is this account's own hash map still good?

    One failed invite cannot tell a deleted person from a bad hash: Telegram
    answers the same way for both. A few hashes the account already holds can:
    if they still resolve, the map is fine and the invalid id was the person."""
    from telethon.tl.functions.users import GetUsersRequest
    from telethon.tl.types import InputUser as _InputUser
    uids = list((held or {}).keys())[:max(1, sample)]
    if not uids:
        return False
    for uid in uids:
        try:
            got = await client(GetUsersRequest([_InputUser(int(uid), int(held[uid]))]))
        except Exception:
            continue
        try:
            if got and getattr(got[0], "id", None):
                return True
        except Exception:
            if got:
                return True
    return False


def write_alert_file(account, alias, error, adds_before, cp, extra=""):
    """The alert, as a file in the repository, at a fixed path.

    A watcher reads this and relays it; the file is the delivery path that
    matters, so it is written on the spot and committed by the stop step."""
    import json as _json
    payload = {
        # Cairo, like every other time in this tool: a UTC stamp here read as
        # "two hours late" by whoever looked at the file
        "ts": datetime.now(CAIRO).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "account": account,
        "target": alias,
        "error": str(error),
        "added_before_stop": int(adds_before or 0),
        "state_saved_at": (cp or {}).get("at"),
        "checkpoint": cp or {},
        "note": extra,
        "source": "telegram-add-actions",
    }
    try:
        os.makedirs("alerts", exist_ok=True)
        with open(os.path.join("alerts", "latest.json"), "w", encoding="utf-8") as fh:
            _json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        log("alert file: alerts/latest.json written")
    except Exception as e:
        log(f"alert file: could not write ({type(e).__name__})")
    return payload


def write_checkpoint(st, account, alias=None, uid=None, half=None, note=""):
    """Where this account stopped, written after every add and on every stop.

    Small enough to write every time, and enough to resume from: who, where,
    today's counts per channel, the last person attempted and when."""
    day = cairo_today()
    st["checkpoint"] = {
        "account": account,
        "day": day,
        "target": alias,
        "last_uid": str(uid) if uid is not None else None,
        "half": half,
        "per_channel": dict((st.get("added_by_day_channel") or {}).get(day, {}).get(account, {}) or {}),
        "account_today": int((st.get("added_by_day_account") or {}).get(day, {}).get(account, 0)),
        "at": datetime.now(CAIRO).strftime("%Y-%m-%d %H:%M:%S"),
        "note": note,
    }
    save_state(st)
    return st["checkpoint"]


def resume_note(st, account):
    """Say out loud where a previous run stopped, so a resume is auditable."""
    cp = (st.get("checkpoint") or {})
    if not cp or cp.get("day") != cairo_today() or cp.get("account") != account:
        return None
    log(f"resuming {account} from the checkpoint: stopped at {cp.get('at')} on target "
        f"{cp.get('target')} after {cp.get('account_today')} adds today "
        f"({cp.get('note') or 'no note'})")
    return cp


async def send_alert(client, text, settings=None):
    """One short message to Ahmed's own Telegram when a run stops.

    It goes to his DM, not to a group: the alert chat is his own account, and an
    account that is itself his sends to its own saved messages. Never let a
    failed alert hide the stop itself."""
    chat = ((settings or {}).get("run") or {}).get("alert_chat") or os.environ.get("ALERT_CHAT")
    if client is None:
        log("alert: no client, so the stop was only logged")
        return False
    try:
        me = await client.get_me()
        target = "me" if str(me.id) == str(chat) else int(chat)
    except Exception:
        target = "me"
    try:
        await client.send_message(target, text)
        log(f"alert: sent to {target}")
        return True
    except Exception as e:
        log(f"alert: could not send ({type(e).__name__}); the stop is still in the log")
        return False


def mark_entered(st, uid, target_alias, half=None, account=None):
    uid = str(uid)
    rec = st["entered"].get(uid)
    rec = dict(rec) if isinstance(rec, dict) else {}
    targets = rec.get("targets")
    if not isinstance(targets, list):
        targets = [rec["target"]] if rec.get("target") else []
    first_time = target_alias not in targets
    if first_time:
        targets.append(target_alias)
    rec.update({"target": target_alias, "targets": targets, "at": now_iso()})
    if account:
        rec["account"] = account
    st["entered"][uid] = rec
    st["already_entered"][uid] = {"at": now_iso()}
    st["not_entered"].pop(uid, None)
    cand = st["candidates"].setdefault(uid, {})
    cand.update({"status": "entered", "target": target_alias, "at": now_iso()})
    if first_time:
        day = cairo_today()
        st["added_by_day"][day] = int(st["added_by_day"].get(day, 0)) + 1
        per_target = st.setdefault("added_by_day_target", {}).setdefault(day, {})
        per_target[target_alias] = int(per_target.get(target_alias, 0)) + 1
        if account:
            per_acct = (st.setdefault("added_by_day_account_target", {})
                          .setdefault(day, {}).setdefault(account, {}))
            per_acct[target_alias] = int(per_acct.get(target_alias, 0)) + 1
            if half:
                per_acct_half = (st.setdefault("added_by_half_account", {})
                                   .setdefault(day, {}).setdefault(account, {}))
                slot_a = per_acct_half.setdefault(half, {})
                slot_a[target_alias] = int(slot_a.get(target_alias, 0)) + 1
        if half:
            by_half = st.setdefault("added_by_half", {}).setdefault(day, {})
            slot = by_half.setdefault(half, {})
            slot[target_alias] = int(slot.get(target_alias, 0)) + 1


def mark_not_entered(st, uid, reason):
    uid = str(uid)
    st["not_entered"][uid] = {"reason": reason, "at": now_iso()}
    cand = st["candidates"].setdefault(uid, {})
    cand.update({"status": "skipped", "reason": reason, "at": now_iso()})


def mark_already(st, uid, groups=None):
    uid = str(uid)
    rec = st["in_our_groups"].setdefault(uid, {"groups": [], "at": now_iso()})
    for g in groups or []:
        if g not in rec["groups"]:
            rec["groups"].append(g)
    st["already_entered"][uid] = {"at": now_iso()}
    cand = st["candidates"].setdefault(uid, {})
    cand.update({"status": "already", "at": now_iso()})


# ---------------------------------------------------------------- gender
# Only women are added. Names come in Arabic script or Latin spelling, so a
# name is normalized before it is looked up. The dictionary settles the common
# names; anything it cannot settle goes to Gemini for one short question, and
# anything still unclear is skipped. Nothing is ever added on an unknown.
def norm_name(raw):
    """Normalize a name for lookup: no harakat, no tatweel, unified alef,
    ya, taa marbuta and hamza carriers, lower case, letters only."""
    s = unicodedata.normalize("NFKC", str(raw or ""))
    out = []
    for ch in s:
        o = ord(ch)
        if 0x064B <= o <= 0x065F or o == 0x0670 or ch == "\u0640":
            continue
        if ch in "أإآٱ":
            ch = "ا"
        elif ch == "ى":
            ch = "ي"
        elif ch == "ة":
            ch = "ه"
        elif ch == "ؤ":
            ch = "و"
        elif ch == "ئ":
            ch = "ي"
        out.append(ch)
    return "".join(c for c in "".join(out).lower() if c.isalpha())


FEMALE_NAMES = {n for n in (norm_name(x) for x in """
مريم مريمه ماريا ماري فاطمه عائشه خديجه ساره سلمي ياسمين اميره هبه هدي هند دينا
رانيا رنا ريم رضوي رحمه شيماء شروق صفاء صفا سمر سناء سوزان سهي سهام شيرين عبير
علياء عليا غاده فرح فيروز كارمن كريمه لبنى لمياء ليلى ماجده مارينا مروه منى منال
مها ملك مي ميار ميساء ناديه نادين نجلاء ندى نرمين نهى نهله نيفين هاله هيام وفاء
ولاء يارا يسرا يقين اسماء اسراء ايمان ايه الاء امينه انوار امل بثينه بسنت بسمه
بلقيس رقيه سعاد سعديه سحر شاديه صابرين صفيه عزه عفاف فاتن فايزه فردوس فريده كوثر
لطيفه مادلين منه نعمه نورهان هيفاء وداد اروى رغد رغده روان رهام ريماس زينب زينه
سجى سلوى سوسن شذي صباح ضحى علا غرام لمار نسرين نور نورة هدير وسام ياقوت
mariam maryam mariem mary maria fatma fatima aisha ayesha khadija khadeeja sara
sarah salma salwa yasmin yasmine jasmine amira amirah heba hiba hoda huda hend
hind dina rania rana reem rim radwa rahma shaimaa shaima shorouk safaa safa samar
sanaa sana suzan susan soha seham siham sherine shirin abeer abir alia alya ghada
ghadah farah fayrouz fairuz carmen karima lobna lubna lamia layla laila leila magda
marina marwa mona menna mena maha malak mai may mayar maysaa nadia nadeen nadine
naglaa nada nermin nermeen nehal nahla niven nevine hala hana hanaa hania hayam
wafaa walaa yara yosra yusra asmaa esraa israa iman emaan aya ayah amina amany
amani basma basant rawan reham samia nour noor noura nora zeinab zaynab zeina rasha
dalia heidi yasmina nesma nesreen nisreen shahd doaa hager hagar hajar mennatallah
nourhan rodaina rowan sabreen safiya somaya sumaya tahani yasmeen yomn yomna
""".split()) if n}
MALE_NAMES = {n for n in (norm_name(x) for x in """
محمد احمد محمود مصطفى علي عمر خالد يوسف ابراهيم حسن حسين طارق كريم عمرو سيد سعيد
سمير شريف شادي صلاح ضياء عادل عبدالله عبدالرحمن عبدالرحيم عبدالعزيز عصام علاء عمار
فادي فتحي فؤاد كمال مازن مجدي محسن مدحت مراد مروان مصعب معاذ منصور مؤمن نبيل ناصر
هاني هشام وائل وليد ياسر يحيى زياد سامي سامح سيف رمضان رامي بلال انس اسامه ادهم
امجد تامر جمال حاتم حمدي رضا رافت سعد شعبان صبري عاطف عماد غانم فارس كامل لؤي
مؤنس محجوب ياسين اياد باسل جاسر حازم حمزه سليمان شاكر صالح طلعت عبدالفتاح عثمان
عرفه عصمت فوزي ماجد مالك مختار مسعود مشعل منير موسى ناجي نادر نورالدين هيثم وجدي
يونس
mohamed mohammed muhammad mohammad ahmed ahmad mahmoud mostafa mustafa ali omar
omer khaled khalid youssef yousef yusuf yusef ibrahim ebrahim hassan hussein
hussain tarek tarik karim kareem amr sayed saeed samir sherif sharif shadi salah
diaa adel adil abdullah abdallah abdulrahman abdelrahman essam ammar fady fadi
fathy fouad kamal mazen magdy mohsen medhat morad murad marwan mossab moaz mounir
mansour momen nabil nasser nassar hany hani hesham wael walid yasser yaser yehia
yahia ziad zeyad samy sameh seif ramadan ramy belal bilal anas osama usama adham
amgad tamer gamal jamal hatem hamdy reda raafat saad shaban sabry atef aziz emad
ghanem fares kamel louay mahgoub haitham nader younis younes saleh sultan islam
""".split()) if n}

# Names genuinely used for both men and women. A bare one of these is unclear,
# so it is skipped rather than guessed at.
UNISEX_NAMES = {n for n in (norm_name(x) for x in """
نور ملك اسلام جهاد صفا وسام رغد سند فخر نصر هدايه
nour noor malak islam jihad safa wisam wesam raghad sanad fakhr
""".split()) if n}
# A name ending in one of these is a male compound: نور الدين، شمس الدين،
# سيف الدين، عماد الدين، محيي الدين، جمال الدين، علاء الدين، بهاء الدين،
# تقي الدين، عز الدين، عبد الله، عبد الرحمن ...
COMPOUND_MALE_TAILS = {"الدين", "الله", "الرحمن"}

# Free tier only, same models the rest of the setup uses (3.5 Flash Lite first,
# 3.1 Flash Lite when the first is out of quota).
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
GENDER_PROMPT = (
    "What is the gender of this personal first name? "
    "Answer with exactly one word: female, male, or unclear.\n"
    "Name: {name}\n"
    "Answer:"
)


def name_tokens(name):
    parts = re.split(r"[^0-9A-Za-z\u0600-\u06FF]+", str(name or ""))
    return [t for t in (norm_name(p) for p in parts) if t]


def dict_gender(name):
    """'female', 'male', 'unclear' or None (not in the dictionary).

    Whole-name forms are checked before single tokens, so 'نور الدين' is a
    male compound while 'نور' on its own is unisex and therefore unclear."""
    toks = name_tokens(name)
    if not toks:
        return None
    full = "".join(toks)
    # compounds: ... الدين / الله / الرحمن, and عبد + anything
    if len(toks) >= 2 and toks[-1] in COMPOUND_MALE_TAILS:
        return "male"
    if full.startswith("عبد") and len(full) > 3:
        return "male"
    # the whole name first, then the first two tokens joined
    for form in (full, "".join(toks[:2])):
        if form in UNISEX_NAMES:
            return "unclear"
        if form in FEMALE_NAMES:
            return "female"
        if form in MALE_NAMES:
            return "male"
    # only then the single tokens, unisex before female or male
    for tok in toks:
        if tok in UNISEX_NAMES:
            return "unclear"
        if tok in FEMALE_NAMES:
            return "female"
        if tok in MALE_NAMES:
            return "male"
    return None


def parse_gender_answer(text):
    """Gemini must answer one word; anything else counts as unclear."""
    for tok in re.findall(r"[a-z]+", str(text or "").lower())[:3]:
        if tok in ("female", "girl", "woman", "f"):
            return "female"
        if tok in ("male", "boy", "man", "m"):
            return "male"
    return "unclear"


def ask_gemini(name, timeout=12):
    """One short question, one word back. Raises on any failure."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    import google.generativeai as genai

    genai.configure(api_key=key)
    last = None
    for model_name in GEMINI_MODELS:
        try:
            model = genai.GenerativeModel(model_name)
            resp = model.generate_content(
                GENDER_PROMPT.format(name=name),
                generation_config={"temperature": 0, "max_output_tokens": 8},
                request_options={"timeout": timeout},
            )
            return parse_gender_answer(getattr(resp, "text", ""))
        except Exception as e:                      # quota, 404, timeout, block
            last = e
    raise RuntimeError(type(last).__name__ if last is not None else "no model")


# Telegram's own "recently" bucket means about the last two to three days, so
# anything it still calls "recently" counts as active, and an explicit last-seen
# inside this many days counts too. Weeks would let in people who never open it.
STATUS_MAX_DAYS = 3


def status_bucket(status, now=None):
    """('active' | 'stale' | 'hidden', why) from a Telethon UserStatus.

    'hidden' is what a user who restricts last-seen looks like from outside:
    Telegram simply does not send the field."""
    name = type(status).__name__ if status is not None else ""
    now = now or datetime.now(timezone.utc)
    if name == "UserStatusOnline":
        return "active", "online"
    if name == "UserStatusRecently":
        return "active", "recently"
    if name == "UserStatusOffline":
        was = getattr(status, "was_online", None)
        if was is None:
            return "hidden", "offline without a time"
        if getattr(was, "tzinfo", None) is None:
            was = was.replace(tzinfo=timezone.utc)
        days = (now - was).total_seconds() / 86400.0
        when = f"last seen {days:.1f} days ago"
        return ("active" if days <= STATUS_MAX_DAYS else "stale"), when
    if name in ("UserStatusLastWeek", "UserStatusLastMonth"):
        return "stale", name
    return "hidden", name or "no status"


async def refresh_status(client, cands):
    """One batched users call per target: refresh last-seen for the candidates
    about to be judged, so the verdict is never days old."""
    from telethon.tl.functions.users import GetUsersRequest
    from telethon.tl.types import InputUser

    users = []
    for uid, cand in cands:
        if cand.get("access_hash"):
            try:
                users.append(InputUser(user_id=int(uid), access_hash=int(cand["access_hash"])))
            except Exception:
                continue
    if not users:
        return 0
    try:
        res = await client(GetUsersRequest(users))
    except Exception as e:
        check_read_error(e, "last-seen refresh")
        log(f"last-seen refresh failed: {type(e).__name__}")
        return 0
    return res


def apply_status(cands, users):
    """Fold a GetUsers answer back onto the candidates."""
    by_id = {}
    for u in users or []:
        uid = getattr(u, "id", None)
        if uid is not None:
            by_id[str(uid)] = u
    n = 0
    for uid, cand in cands:
        u = by_id.get(uid)
        if u is None:
            continue
        seen, why = status_bucket(getattr(u, "status", None))
        cand["seen"], cand["seen_why"], cand["seen_at"] = seen, why, now_iso()
        n += 1
    return n


def gender_for(st, uid, cand):
    """(verdict, how). Verdict is female / male / unclear. how says where the
    verdict came from: dictionary, gemini, cache, or why there is none."""
    uid = str(uid)
    cache = st.setdefault("gender", {})
    hit = cache.get(uid)
    if isinstance(hit, dict) and hit.get("v") in ("female", "male", "unclear"):
        return hit["v"], hit.get("by", "cache")
    name = str(cand.get("name") or "").strip()
    if not name:
        return "unclear", "no-name"
    verdict = dict_gender(name)
    if verdict:
        cache[uid] = {"v": verdict, "by": "dictionary", "name": name, "at": now_iso()}
        return verdict, "dictionary"
    try:
        verdict = ask_gemini(name)
    except Exception as e:
        return "unclear", "gemini-error:" + type(e).__name__
    cache[uid] = {"v": verdict, "by": "gemini", "name": name, "at": now_iso()}
    return verdict, "gemini"


# --------------------------------------------------------------- settings
def validate_settings(s):
    errors = []
    if not isinstance(s, dict):
        return ["settings must be a JSON object"]
    targets = s.get("targets")
    if not isinstance(targets, list) or not targets:
        errors.append("targets: at least one receiving group/channel is required")
        targets = []
    for i, t in enumerate(targets):
        if not isinstance(t, dict):
            errors.append(f"targets[{i}]: must be an object")
            continue
        if not str(t.get("channel_id") or "").strip():
            errors.append(f"targets[{i}].channel_id is required (id or @username)")
        if not target_enabled(t):
            # a disabled target adds nobody, so its quota is irrelevant
            continue
        has_half = t.get("morning") is not None or t.get("evening") is not None
        if not has_half:
            try:
                n = int(t.get("per_run_count"))
                if n <= 0:
                    errors.append(f"targets[{i}].per_run_count must be > 0")
            except Exception:
                errors.append(f"targets[{i}].per_run_count must be a number")
        for _half in ("morning", "evening"):
            if t.get(_half) is None:
                continue
            try:
                if int(t[_half]) < 0:
                    errors.append(f"targets[{i}].{_half} must be >= 0")
            except Exception:
                errors.append(f"targets[{i}].{_half} must be a number")
        _pd = t.get("per_day", t.get("perDay"))
        if _pd is not None:
            try:
                if int(_pd) <= 0:
                    errors.append(f"targets[{i}].per_day must be > 0")
            except Exception:
                errors.append(f"targets[{i}].per_day must be a number")
        try:
            iv = int(t.get("interval_sec", 60))
            if iv < 0:
                errors.append(f"targets[{i}].interval_sec must be >= 0")
        except Exception:
            errors.append(f"targets[{i}].interval_sec must be a number")
        _iv_lo = t.get("interval_min_sec")
        _iv_hi = t.get("interval_max_sec")
        if _iv_lo is not None or _iv_hi is not None:
            try:
                _lo_v = float(_iv_lo) if _iv_lo is not None else float(_iv_hi)
                _hi_v = float(_iv_hi) if _iv_hi is not None else float(_iv_lo)
                if _lo_v < 0 or _hi_v < _lo_v:
                    errors.append(f"targets[{i}].interval_min_sec/max_sec must satisfy 0 <= min <= max")
            except Exception:
                errors.append(f"targets[{i}].interval_min_sec/max_sec must be numbers")
    run = s.get("run") or {}
    try:
        mm = int(run.get("max_minutes", 15))
        if mm <= 0 or mm > 60:
            # 20 adds at the 121-130 s pacing need about 42 minutes, so the
            # ceiling allows one account to do its whole day in one slot.
            errors.append("run.max_minutes must be between 1 and 60")
    except Exception:
        errors.append("run.max_minutes must be a number")
    return errors


def target_aliases(settings):
    out = []
    for i, t in enumerate(settings.get("targets") or []):
        key = str(t.get("key") or "").strip()
        out.append(key if key else f"t{i+1}")
    return out


def resolve_sources(settings, idx):
    t = (settings.get("targets") or [])[idx]
    srcs = t.get("sources")
    if isinstance(srcs, list) and srcs:
        return srcs
    glob = settings.get("sources")
    return glob if isinstance(glob, list) else []


def source_key(ref):
    """Canonical key for a configured source (a group id or an @username).

    Candidates are tagged with this, so a target only ever matches people
    harvested from that target's own sources."""
    if isinstance(ref, dict):
        ref = ref.get("id")
    s = str(ref if ref is not None else "").strip()
    if not s:
        return None
    if s.lstrip("-").isdigit():
        return s
    return "@" + s.lstrip("@").lower()


def is_legacy_source(value):
    """Older state tagged candidates with positional aliases (s1, s2, ...)
    that mean nothing across targets. Those entries are kept and never
    matched; a candidate re-harvested from a real source gets its key added."""
    s = str(value or "")
    return len(s) > 1 and s[0] == "s" and s[1:].isdigit()


def candidate_sources(cand):
    """The real source keys a candidate was harvested from."""
    out = set()
    for raw in cand.get("sources") or []:
        if is_legacy_source(raw):
            continue
        key = source_key(raw)
        if key:
            out.add(key)
    return out


# ------------------------------------------------------------------ run



def make_deadline(settings):
    mm = int((settings.get("run") or {}).get("max_minutes", 15))
    # Cap the internal budget at 38 min so the runner always finishes and saves
    # state before GitHub kills the step (the workflow allows 40 min, job 45).
    effective = min(mm, 38)
    budget = max(60, effective * 60 - 60)  # reserve ~60s to save state and exit
    return time.monotonic() + budget


def deadline_passed(deadline):
    return time.monotonic() >= deadline


async def sleep_chunked(seconds, deadline):
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if deadline_passed(deadline):
            return False
        left = end - time.monotonic()
        if left <= 0:
            return True
        await asyncio.sleep(min(5.0, left))


def invite_delay(t):
    # a run may carry its own pace, so the gap is not the same every session
    lo = os.environ.get("RUN_PACE_MIN") or t.get("interval_min_sec")
    hi = os.environ.get("RUN_PACE_MAX") or t.get("interval_max_sec")
    if lo is not None or hi is not None:
        lo_v = float(lo) if lo is not None else float(hi)
        hi_v = float(hi) if hi is not None else float(lo)
        if hi_v < lo_v:
            lo_v, hi_v = hi_v, lo_v
        return random.uniform(max(0.0, lo_v), max(0.0, hi_v))
    try:
        return float(t.get("interval_sec", 60))
    except Exception:
        return 60.0


def person_row(u, source_alias, msgs=0, admin=0):
    if u is None or getattr(u, "bot", False) or getattr(u, "deleted", False):
        return None
    # never anybody he knows: his contact list, or somebody who has him
    if getattr(u, "contact", False) or getattr(u, "mutual_contact", False):
        return None
    uid = getattr(u, "id", None)
    ah = getattr(u, "access_hash", None)
    if uid is None or ah is None:
        return None
    name = " ".join(x for x in (getattr(u, "first_name", "") or "",
                                getattr(u, "last_name", "") or "") if x).strip()
    seen, seen_why = status_bucket(getattr(u, "status", None))
    return {"id": str(uid), "access_hash": int(ah), "source": source_alias,
            "msgs": int(msgs), "admin": int(admin), "name": name,
            "seen": seen, "seen_why": seen_why, "seen_at": now_iso()}


def upsert_candidate(st, row):
    uid = row["id"]
    fresh = uid not in st["candidates"]
    cand = st["candidates"].setdefault(uid, {"sources": [], "msgs": 0, "status": "pending"})
    if fresh:
        cand["first_at"] = now_iso()
    cand["access_hash"] = row["access_hash"]
    if row.get("name"):
        cand["name"] = row["name"]
    if row.get("seen"):
        cand["seen"] = row["seen"]
        cand["seen_why"] = row.get("seen_why")
        cand["seen_at"] = row.get("seen_at")
    # A candidate stored by an older version may have no source list at all;
    # setdefault is what keeps the whole source read from dying on that KeyError.
    srcs = cand.setdefault("sources", [])
    if row["source"] not in srcs:
        srcs.append(row["source"])
    cand["msgs"] = max(int(cand.get("msgs", 0)), int(row.get("msgs", 0)))
    if cand.get("status") in (None,):
        cand["status"] = "pending"
    return cand


# How many candidates to look at for every person a target may still add.
# A male or unclear name is a skip, not an add, so the queue is over-scanned by
# this factor and never past the candidate pool that actually exists.
SCAN_FACTOR = 4


def target_enabled(t):
    """A target is on unless it says otherwise, so settings written before
    this flag existed keep working. Accepts a real boolean or a string from a
    hand-edited file."""
    v = t.get("enabled", True)
    if isinstance(v, str):
        return v.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(v)


def half_cap(t, half):
    """The number this target may add in the morning or the evening half.

    Falls back to per_run_count so settings written before the split keep
    working unchanged."""
    v = t.get(half)
    if v is None:
        v = t.get("per_run_count")
    try:
        return max(0, int(v))
    except Exception:
        return 0


def added_in_half(st, alias, half, account=None):
    if account:
        by = (st.get("added_by_half_account") or {}).get(cairo_today()) or {}
        return int(((by.get(account) or {}).get(half) or {}).get(alias, 0))
    day = (st.get("added_by_half") or {}).get(cairo_today()) or {}
    return int((day.get(half) or {}).get(alias, 0))


def day_half(settings, now=None):
    """morning before run.day_split_hour (default 15:00 Cairo), evening after."""
    try:
        split = int((settings.get("run") or {}).get("day_split_hour", 15))
    except Exception:
        split = 15
    now = now or datetime.now(CAIRO)
    return "morning" if now.hour < split else "evening"


def quota_for(st, settings, idx, half, aliases, account=None):
    """How many this target may still add in this half of the day.

    With an account, the count is that account's own: every account has its own
    per_day and per-half places, so four accounts are four separate budgets."""
    t = settings["targets"][idx]
    alias = aliases[idx]
    left = half_cap(t, half) - added_in_half(st, alias, half, account)
    per_day = t.get("per_day", t.get("perDay"))
    if per_day is not None:
        try:
            left = min(left, int(per_day) - added_today_target(st, alias, account))
        except Exception:
            pass
    return max(0, left)


def all_sources(settings):
    """Every source group, the global list and every target's own list, once."""
    seen, out = set(), []
    refs = list(settings.get("sources") or [])
    for t in settings.get("targets") or []:
        refs.extend(t.get("sources") or [])
    for ref in refs:
        key = source_key(ref)
        if key and key not in seen:
            seen.add(key)
            out.append(ref)
    return out


def harvest_skipped(ref, skip):
    """Whether a configured source is on the harvest skip list.

    Tokens are matched on the digits of the id, so 1255287603, -1255287603 and
    -1001255287603 all name the same supergroup. Sources stay configured for the
    add runs; this only keeps a harvest from paging a group whose members are
    almost never addable (قصر جميله: 22% have usernames, about 5% are plausibly
    female, so a 10,000-member page buys a few hundred women).
    """
    key = (source_key(ref) or "").lstrip("-")
    for t in skip or []:
        t = str(t).strip().lstrip("-")
        if t and t in key:
            return True
    return False


def gender_cached(st, uid, cand):
    """The verdict already known for this person, without asking Gemini."""
    hit = (st.get("gender") or {}).get(str(uid))
    if isinstance(hit, dict) and hit.get("v") in ("female", "male", "unclear"):
        return hit["v"]
    return dict_gender(cand.get("name") or "")


def eligible_candidates(st, settings):
    """The whole pool, best first. One person, one group, ever: anybody already
    added to any of the channels, or already in one of them, is out."""
    known = set(str(x) for x in st.get("known_ids") or [])
    skipped = set(x for x, v in st["not_entered"].items()
                  if str(v.get("reason", "")).startswith("skip:"))
    out = []
    for uid, cand in st["candidates"].items():
        if uid in st["entered"] or uid in st["in_our_groups"]:
            continue
        if uid in skipped or uid in known:
            continue
        if cand.get("status") == "skipped":
            continue
        if not cand.get("access_hash"):
            continue
        if cand.get("seen") == "stale":
            continue
        out.append((uid, cand))
    out.sort(key=lambda kv: (-int(kv[1].get("msgs", 0)), int(kv[0])))
    return out


def new_women_today(st, settings):
    """Women whose first appearance in the pool was today (Cairo)."""
    day = cairo_today()
    n = 0
    for uid, cand in st.get("candidates", {}).items():
        fa = str(cand.get("first_at") or "")[:10]
        if fa == day and gender_cached(st, uid, cand) == "female":
            n += 1
    return n


def usable_women(st, settings):
    """How many of the pool are already known to be women (dictionary or a
    cached Gemini verdict). Unknown names stay in the pool and are settled when
    they come up for an invite."""
    return sum(1 for uid, cand in eligible_candidates(st, settings)
               if gender_cached(st, uid, cand) == "female")


async def refresh_known(client, st):
    from telethon.tl.types import User

    ids = set()
    try:
        for u in await client.get_contacts():
            if getattr(u, "id", None) is not None:
                ids.add(str(u.id))
    except Exception as e:
        check_read_error(e, "contacts read")
        log(f"known contacts read failed: {type(e).__name__}")
    try:
        async for d in client.iter_dialogs(limit=1500):
            if isinstance(d.entity, User):
                ids.add(str(d.entity.id))
    except Exception as e:
        check_read_error(e, "dialogs read")
        log(f"known dialogs read failed: {type(e).__name__}")
    if ids:
        merged = set(str(x) for x in st.get("known_ids") or []) | ids
        st["known_ids"] = sorted(merged, key=lambda x: int(x) if x.isdigit() else x)
    st["known_day"] = cairo_today()
    return len(ids)


async def refresh_members(client, entity, st, alias, settings):
    limit = int((settings.get("scan") or {}).get("target_scan_limit", 5000))
    n = 0
    try:
        async for u in client.iter_participants(entity, limit=limit):
            if getattr(u, "id", None) is None:
                continue
            mark_already(st, u.id, [alias])
            n += 1
    except Exception as e:
        check_read_error(e, f"target {alias} members refresh")
        log(f"target {alias} members refresh failed: {type(e).__name__}")
    return n


def _marked_peer_id(ent):
    eid = getattr(ent, "id", None)
    if eid is None:
        return None
    eid = int(eid)
    kind = type(ent).__name__
    if kind == "Channel":
        return -(10 ** 12 + eid)
    if kind == "Chat":
        return -eid
    return eid


def cached_entity(cache, ref):
    if not cache:
        return None
    s = str(ref).strip()
    if not s:
        return None
    if s in cache:
        return cache[s]
    try:
        n = int(s)
    except ValueError:
        uname = s.lstrip("@").lower()
        for ent in cache.values():
            if str(getattr(ent, "username", "") or "").lower() == uname:
                return ent
        return None
    variants = {str(n), str(abs(n))}
    if str(n).startswith("-100"):
        variants.add(str(int(str(n)[4:])))
    if n > 0:
        variants.add(str(-(10 ** 12 + n)))
        variants.add(str(-n))
    for v in variants:
        if v in cache:
            return cache[v]
    return None


async def build_entity_cache(client, deadline=None):
    # A fresh session has no entity cache, so get_entity(bare numeric id)
    # alone fails even for groups the account belongs to. Read the dialog
    # list once and map every peer-id form to its entity (with access_hash).
    cache = {}
    seen_ids = set()
    for folder in (None, 1):
        try:
            async for d in client.iter_dialogs(limit=5000, folder=folder):
                if deadline is not None and deadline_passed(deadline):
                    break
                ent = getattr(d, "entity", None)
                if ent is None or getattr(ent, "id", None) is None:
                    continue
                marked = _marked_peer_id(ent)
                if marked is not None:
                    cache[str(marked)] = ent
                    seen_ids.add(marked)
                cache[str(ent.id)] = ent
        except Exception as e:
            check_read_error(e, "entity cache")
            log(f"entity cache read failed: {type(e).__name__}")
            break
    log(f"entity cache: {len(seen_ids)} dialog entit(ies) read")
    return cache


async def harvest_source(client, src, alias, st, settings, me_id, deadline, entity_cache=None,
                         account=None, stats=None):
    from telethon.tl.types import ChannelParticipantsAdmins

    scan = settings.get("scan") or {}
    max_p = int(scan.get("max_participants", 300))
    skey = source_key(src) or alias   # the real source, not a positional alias
    ent = cached_entity(entity_cache, src)
    if ent is None:
        try:
            ent = await client.get_entity(src)
        except Exception as e:
            # Cannot resolve this source: skip it and continue with the
            # remaining sources instead of ending the whole run.
            check_read_error(e, f"source {alias} resolve")
            # A bare numeric id only resolves for an account that is in the
            # group, so for a new account this is normally "not a member yet",
            # not a broken source. Say which it is.
            who = account or "main"
            if stats is not None:
                stats["unreadable"] = int(stats.get("unreadable", 0)) + 1
                if type(e).__name__ == "ValueError":
                    stats["not_member"] = int(stats.get("not_member", 0)) + 1
            if type(e).__name__ == "ValueError":
                log(f"source {alias} skipped: {who} is not in it (no entity for this account)")
            else:
                log(f"source {alias} skipped: cannot resolve for {who}: {type(e).__name__}")
            return 0
    admins = set()
    try:
        async for u in client.iter_participants(ent, filter=ChannelParticipantsAdmins, limit=200):
            if getattr(u, "id", None) is not None:
                admins.add(str(u.id))
    except Exception as e:
        check_read_error(e, f"source {alias} admins read")
    found = 0
    seen_counts = {}
    # Paged and resumable: 200 members per page, and the page position is saved
    # per account and source, so a run that stops for time carries on next time
    # instead of re-reading the source from the top. The pace is Ahmed's: about
    # 100 members a minute, so a 2,000-member source takes roughly 20 minutes.
    try:
        from telethon.tl.functions.channels import GetParticipantsRequest
        from telethon.tl.types import ChannelParticipantsSearch
        _paged = True
    except Exception:
        GetParticipantsRequest = ChannelParticipantsSearch = None
        _paged = False
    # a real TelegramClient is callable; the offline stub is not
    _paged = _paged and callable(client)
    # GetParticipantsRequest only accepts a channel. An ordinary group (Chat)
    # needs the full-chat call, which iter_participants already does, so those
    # sources take the simple path instead of failing with a TypeError.
    try:
        from telethon.tl.types import Channel as _ChannelType
        if ent is not None and not isinstance(ent, _ChannelType):
            _paged = False
    except Exception:
        pass
    prog = st.setdefault("scan_progress", {}).setdefault(account or "main", {})
    offset = int(prog.get(str(skey), 0) or 0)
    if offset:
        log(f"source {alias}: resuming at member {offset}")
    try:
        if not _paged:
            async for u in client.iter_participants(ent, limit=max_p):
                if deadline_passed(deadline):
                    break
                await asyncio.sleep(0.5)
                if getattr(u, "id", None) is None or str(u.id) == str(me_id) or str(u.id) in admins:
                    continue
                row = person_row(u, skey, admin=1 if str(u.id) in admins else 0)
                if row:
                    if account:
                        st.setdefault("hashes", {}).setdefault(account, {})[str(u.id)] = u.access_hash
                    upsert_candidate(st, row)
                    found += 1
                    _k = row.get("seen", "hidden")
                    seen_counts[_k] = seen_counts.get(_k, 0) + 1
            offset = max_p
        while _paged and offset < max_p:
            if deadline_passed(deadline):
                log(f"source {alias}: time budget reached at member {offset}; progress saved")
                break
            res = await client(GetParticipantsRequest(
                channel=ent, filter=ChannelParticipantsSearch(''), offset=offset,
                limit=200, hash=0))
            users = list(getattr(res, "users", []) or [])
            if not users:
                prog[str(skey)] = 0        # the end of this source: next pass starts over
                break
            for _i, u in enumerate(users):
                # a steady one member every 0.5 s, not a burst then a pause
                if deadline_passed(deadline):
                    prog[str(skey)] = offset + _i
                    save_state(st)
                    log(f"source {alias}: time budget reached at member {offset + _i}; progress saved")
                    return found
                await asyncio.sleep(0.5)
                if getattr(u, "id", None) is None or str(u.id) == str(me_id) or str(u.id) in admins:
                    continue
                row = person_row(u, skey, admin=1 if str(u.id) in admins else 0)
                if row:
                    if account:
                        # An access hash only works for the account that fetched
                        # it, so every account keeps its own map.
                        st.setdefault("hashes", {}).setdefault(account, {})[str(u.id)] = u.access_hash
                    upsert_candidate(st, row)
                    found += 1
                    _k = row.get("seen", "hidden")
                    seen_counts[_k] = seen_counts.get(_k, 0) + 1
            offset += len(users)
            prog[str(skey)] = offset
            save_state(st)
            total = int(getattr(res, "count", 0) or 0)
            if offset >= max_p or (total and offset >= total):
                prog[str(skey)] = 0
                break
            if deadline_passed(deadline):
                log(f"source {alias}: time budget reached at member {offset}; progress saved")
                break
    except Exception as e:
        check_read_error(e, f"source {alias} participants read")
        import traceback as _tb
        _where = (_tb.format_exc().strip().splitlines() or [""])[-1]
        log(f"source {alias} participants read failed: {type(e).__name__}: {e} "
            f"| at {_where}")
    if seen_counts:
        log(f"source {alias}: last seen active {seen_counts.get('active', 0)}, "
            f"stale {seen_counts.get('stale', 0)}, hidden {seen_counts.get('hidden', 0)} "
            f"of {found}")
    if bool(scan.get("scan_recent_messages", True)) and not deadline_passed(deadline):
        counts = {}
        try:
            async for m in client.iter_messages(ent, limit=int(scan.get("scan_messages", 200))):
                u = getattr(m, "sender", None)
                if u is None:
                    try:
                        u = await m.get_sender()
                    except Exception as e:
                        check_read_error(e, f"source {alias} message sender")
                        u = None
                if u is None or getattr(u, "id", None) is None:
                    continue
                counts[str(u.id)] = counts.get(str(u.id), 0) + 1
            for uid, cnt in counts.items():
                if uid == str(me_id) or uid in admins:
                    continue
                cand = st["candidates"].get(uid)
                if cand:
                    cand["msgs"] = max(int(cand.get("msgs", 0)), cnt)
        except Exception as e:
            check_read_error(e, f"source {alias} messages read")
            log(f"source {alias} messages read failed: {type(e).__name__}")
    return found


def load_accounts():
    """The Telegram accounts this run may use.

    TG_SESSION is the main account and is always used when it is set. TG_SESSIONS
    holds extra accounts: a JSON list of {"name": ..., "session": ...} objects or
    plain session strings, appended after the main one (a session that is already
    in the list is never added twice). With TG_SESSIONS unset this is exactly the
    single-account behaviour. The session strings are secrets and are never
    logged."""
    raw = (os.environ.get("TG_SESSIONS") or "").strip()
    out = []
    one = (os.environ.get("TG_SESSION") or "").strip()
    if one:
        out.append({"name": "main", "session": one})
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            raise SystemExit("TG_SESSIONS is not valid JSON")
        if isinstance(data, dict):
            data = [data]
        for i, item in enumerate(data):
            if isinstance(item, str):
                sess = item.strip()
                name = f"acct{i+1}"
            elif isinstance(item, dict):
                sess = str(item.get("session") or "").strip()
                name = str(item.get("name") or f"acct{i+1}")
            else:
                continue
            if sess and all(sess != a["session"] for a in out):
                out.append({"name": name, "session": sess})
    # TG_ACCOUNT runs one account only: the schedule gives each account its own
    # slot, so the adds never all happen at the same moment. Unset or "all"
    # keeps the old behaviour of using every account in the run.
    want = (os.environ.get("TG_ACCOUNT") or "").strip().lower()
    if want and want not in ("all", "*"):
        out = [a for a in out if a["name"].lower() == want]
    return out


def daily_plan(settings, day=None):
    """The day's allocation for one account, seeded by the date.

    The same date always gives the same plan, so a day can be audited from the
    log, but consecutive days differ so no channel sees the same number every
    day. Per account per day: t1 12 or 14, t2 6 or 8, t3 6 or 8, which puts the
    day's total across four accounts between 96 and 112 with each channel within
    about 20% of its usual share."""
    day = day or cairo_today()
    # hashlib, not random: the runner swaps random out in some paths and the
    # plan must never depend on that
    import hashlib
    seed = int(hashlib.sha256(("alloc-" + day).encode()).hexdigest(), 16)
    # every combination that keeps four accounts between 96 and 112 a day:
    # t1 12 or 14, t2 6 or 8, t3 6 or 8, never the 14/8/8 top (that is 120)
    combos = [(12, 6, 6), (12, 6, 8), (12, 8, 6), (12, 8, 8),
              (14, 6, 6), (14, 6, 8), (14, 8, 6)]
    a, b, c = combos[seed % len(combos)]
    return {"t1": a, "t2": b, "t3": c}


def apply_daily_plan(settings):
    """Put today's plan into the settings so every quota uses it.

    Only when run.variable_daily_plan is on: a fixed split stays exactly as
    written, which is what the tests and any hand-set configuration expect."""
    if not ((settings.get("run") or {}).get("variable_daily_plan")):
        return None
    plan = daily_plan(settings)
    for t in settings.get("targets") or []:
        key = t.get("key")
        if key in plan:
            t["per_day"] = plan[key]
            t["per_run_count"] = max(1, plan[key] // 2)
            t["morning"] = plan[key]
            t["evening"] = plan[key]
    return plan


async def run_live(settings):
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.functions.channels import InviteToChannelRequest
    from telethon.tl.types import InputUser

    # an account coming back slowly carries its own, smaller numbers: the
    # override is applied here so every quota below already sees it
    _ov = ((settings.get("run") or {}).get("account_overrides") or {})
    _one = [a["name"] for a in load_accounts()]
    if len(_one) == 1 and _ov.get(_one[0]):
        o = _ov[_one[0]]
        run_cfg = settings.setdefault("run", {})
        if o.get("accounts_per_day"):
            run_cfg["accounts_per_day"] = int(o["accounts_per_day"])
        for t in settings.get("targets") or []:
            per = (o.get("targets") or {}).get(t.get("key")) or {}
            if per.get("per_day"):
                t["per_day"] = int(per["per_day"])
                t["morning"] = int(per["per_day"])
                t["evening"] = int(per["per_day"])
            if per.get("per_run_count"):
                t["per_run_count"] = int(per["per_run_count"])
        log(f"account override for {_one[0]}: "
            + ", ".join(f"{t['key']} {t['per_run_count']}/run {t['per_day']}/day" for t in settings["targets"])
            + f", ceiling {run_cfg.get('accounts_per_day')}")
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    accounts_spec = load_accounts()
    if not api_id.isdigit() or not api_hash or not accounts_spec:
        if (os.environ.get("TG_ACCOUNT") or "").strip():
            log(f"stop: TG_ACCOUNT={os.environ.get('TG_ACCOUNT').strip()} matches no account in this run")
        else:
            log("stop: TG_API_ID / TG_API_HASH / TG_SESSION missing in env secrets")
        return 2

    plan = apply_daily_plan(settings)
    if plan:
        log(f"plan for {cairo_today()}: per account per day t1 {plan['t1']}, t2 {plan['t2']}, "
            f"t3 {plan['t3']} (per run {plan['t1'] // 2}/{plan['t2'] // 2}/{plan['t3'] // 2}); "
            f"day total {4 * sum(plan.values())} across four accounts")
    st = load_state()  # raises before any Telegram connection if key is bad
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        log("warning: GEMINI_API_KEY is not set; names outside the dictionary "
            "will be held, not added")
    deadline = make_deadline(settings)
    aliases = target_aliases(settings)
    st["runs"] = int(st.get("runs", 0)) + 1
    st["last_run_at"] = now_iso()

    accounts = []
    for spec in accounts_spec:
        acc = {"name": spec["name"], "client": None, "me": None, "cache": None,
               "last_invite": 0.0, "gap": 0.0, "stopped": None, "added": 0}
        try:
            aclient = TelegramClient(StringSession(spec["session"]), int(api_id), api_hash,
                                     device_model="Desktop", system_version="Windows 10")
            await aclient.connect()
            if not await aclient.is_user_authorized():
                log(f"account {acc['name']}: session is not authorized; skipped")
                try:
                    await aclient.disconnect()
                except Exception:
                    pass
                continue
            acc["client"] = aclient
            acc["me"] = await aclient.get_me()
            acc["cache"] = await build_entity_cache(aclient, deadline)
            accounts.append(acc)
        except RunStopped as e:
            log(f"account {acc['name']}: {e}; skipped")
    if not accounts:
        log("stop: no authorized account in this run (no login flow in Actions runner)")
        save_state(st)
        return 2
    log(f"accounts in this run: {len(accounts)} ({', '.join(a['name'] for a in accounts)})")
    # An access hash only works for the account that fetched it. Handing one
    # account another account's hashes makes every invite fail with
    # UserIdInvalidError, so each account adds only people it resolved itself,
    # and a harvest run on that account is what gives it people to add.
    client = accounts[0]["client"]
    me = accounts[0]["me"]
    entity_cache = accounts[0]["cache"]
    try:

        if st.get("known_day") != cairo_today():
            await refresh_known(client, st)
            save_state(st)
            log(f"known contacts refreshed: {len(st.get('known_ids') or [])}")

        added_run = 0
        invite_attempts = 0
        queued = set()
        # ---- phase 1: one pool, drawn from the state; scan only if low ------
        # The pool is not rebuilt every run. A run takes people out of the pool
        # stored in the encrypted state and scans the source groups only when
        # the pool has fewer than run.pool_low_water usable women left.
        sources = all_sources(settings)
        scan_limit = int((settings.get("run") or {}).get("scan_limit", 200000))
        pool_target = int((settings.get("run") or {}).get("pool_target", 500))
        low_water = int((settings.get("run") or {}).get("pool_low_water", 60))
        usable_stored = usable_women(st, settings)
        # The pool is shared by every channel, so the only reason to scan is a
        # pool that has run low. Nothing else triggers a scan.
        missing_hashes = [a["name"] for a in accounts if not st.get("hashes", {}).get(a["name"])]
        add_scan = bool((settings.get("run") or {}).get("add_runs_scan", True))
        if (usable_stored < low_water and add_scan) or missing_hashes:
            scan_refs = list(sources)
            if missing_hashes:
                log(f"pool: {usable_stored} usable women stored, but "
                    f"{', '.join(missing_hashes)} has no access hashes yet; scanning the sources")
            else:
                log(f"pool: {usable_stored} usable women stored, below low water "
                    f"{low_water}; scanning the sources")
        else:
            scan_refs = []
            if usable_stored < low_water:
                log(f"pool: {usable_stored} usable women stored, below low water "
                    f"{low_water}; add runs do not scan (the harvest runs do), so this "
                    f"run spends its whole window adding")
            else:
                log(f"pool: {usable_stored} usable women stored (low water {low_water}); "
                    f"no source group scanned this run")
        _seen = set()
        deduped = []
        for r in scan_refs:
            k = source_key(r)
            if k and k not in _seen:
                _seen.add(k)
                deduped.append(r)
        scan_refs = deduped
        scanned = 0
        for si, src in enumerate(scan_refs):
            ref = src.get("id") if isinstance(src, dict) else src
            if ref is None or str(ref).strip() == "":
                continue
            if deadline_passed(deadline):
                log("stop: time budget reached")
                break
            if scanned >= scan_limit:
                log(f"stop harvesting: scan limit {scan_limit} reached")
                break
            if usable_women(st, settings) >= pool_target:
                log(f"stop harvesting: {pool_target} usable women already in the pool")
                break
            first_pass = True
            for acc in accounts:
                if acc["stopped"]:
                    continue
                if deadline_passed(deadline):
                    break
                try:
                    n = await harvest_source(acc["client"], ref, f"s{si+1}", st, settings,
                                             acc["me"].id, deadline, acc["cache"],
                                             account=acc["name"])
                except RunStopped as e:
                    acc["stopped"] = str(e)
                    log(f"account {acc['name']}: {e}; this account is out for today")
                    continue
                if first_pass:
                    scanned += n
                    first_pass = False
                save_state(st)
                await asyncio.sleep(3)

        if all(a["stopped"] for a in accounts):
            log("stop: every account is out; run ended")
            save_state(st)
            return 3

        # ---- phase 2: the enabled channels, their room, their members ------
        half = day_half(settings)
        enabled_idx = [i for i, t in enumerate(settings["targets"]) if target_enabled(t)]
        remaining = {}
        ents = {}
        for i, t in enumerate(settings["targets"]):
            if i not in enabled_idx:
                log(f"target {aliases[i]}: disabled, its sources still feed the pool")
        catch_up = (os.environ.get("RUN_CATCH_UP") or "").strip() in ("1", "true", "yes")
        if catch_up:
            log("run mode: catch-up - each channel may use its whole remaining day "
                "quota in this run, so a missed earlier slot is made up here")
        run_left = {}
        for i in enabled_idx:
            alias = aliases[i]
            t = settings["targets"][i]
            remaining[alias] = max(quota_for(st, settings, i, half, aliases, a["name"]) for a in accounts)
            try:
                per_run = int(t.get("per_run_count") or 0)
            except Exception:
                per_run = 0
            if catch_up:
                run_left[alias] = remaining[alias]
            else:
                run_left[alias] = min(remaining[alias], per_run) if per_run > 0 else remaining[alias]
            if remaining[alias] <= 0:
                log(f"target {alias}: no places left this {half} for any account in this run "
                    f"(cap {half_cap(t, half)}, already {added_in_half(st, alias, half, accounts[0]['name'])})")
                continue
            ent = cached_entity(entity_cache, t["channel_id"])
            if ent is None:
                try:
                    ent = await client.get_entity(t["channel_id"])
                except Exception as e:
                    check_read_error(e, f"target {alias} resolve")
                    log(f"target {alias}: cannot resolve channel: {type(e).__name__}")
                    remaining[alias] = 0
                    continue
            ents[alias] = ent
            n_members = await refresh_members(client, ent, st, alias, settings)
            log(f"target {alias}: members marked already-in-our-group {n_members}; "
                f"{remaining[alias]} place(s) this {half}")

        # No channel borrows another's places: each one's run share comes from
        # its own day plan, so nothing here can hold the day under its total.
        log("run split this run: " + " / ".join(f"{a} {run_left.get(a, 0)}" for a in run_left)
            + f" (run #{st.get('runs')}, catch-up {bool(catch_up)})")

        # ---- phase 3: hand the pool out, one person, one channel -----------
        pool = eligible_candidates(st, settings)
        usable = sum(1 for uid, c in pool if gender_cached(st, uid, c) == "female")
        stale = sum(1 for c in st["candidates"].values() if c.get("seen") == "stale")
        log(f"pool: scanned {scanned} across {len(sources)} source(s), "
            f"{len(pool)} eligible, {usable} usable women, {stale} stale held back")
        live = [a for a in remaining if remaining[a] > 0 and a in ents]
        idx_by_alias = {aliases[i]: i for i in enabled_idx}

        # round-robin: a fixed cycle, one channel after another, and the cycle
        # starts at a different channel each day so the order does not look fixed
        cycle = [a for a in ((settings.get("run") or {}).get("round_robin") or []) if a in live]
        start = (settings.get("run") or {}).get("round_robin_start")
        if start is None:
            start = int(cairo_today().replace("-", "")) % len(cycle) if cycle else 0
        rr = {"i": int(start) % len(cycle) if cycle else 0}
        if cycle:
            log(f"round-robin order today: {' -> '.join(cycle[rr['i']:] + cycle[:rr['i']])}")

        def pick_alias(uid, room):
            """Next channel in the rotation with room that does not already hold this person.

            Without run.round_robin in settings the old random choice is kept."""
            if not cycle:
                return random.choice(room)
            n = len(cycle)
            for k in range(n):
                a = cycle[(rr["i"] + k) % n]
                if a in room and run_left.get(a, 0) > 0:
                    rr["i"] = (rr["i"] + k + 1) % n
                    return a
            return None

        # An access hash only works for the account that fetched it, so a run must
        # look at the people its own accounts can actually resolve first. Sorting
        # by resolvability does not drop anyone: the rest stay behind it in the pool.
        _bh = st.setdefault("hashes", {})
        _bnames = list(live) if live else []
        if _bnames:
            pool.sort(key=lambda kv: (
                0 if any(_bh.get(_n, {}).get(kv[0]) for _n in _bnames) else 1,
                -int(kv[1].get("msgs", 0)), int(kv[0])))
        batch = pool[:max(20, sum(remaining[a] for a in live) * SCAN_FACTOR)] if live else []
        if batch:
            apply_status(batch, await refresh_status(client, batch))

        added_run = 0
        invite_attempts = 0
        added_by_target = {}
        skipped_gender = 0
        skipped_activity = 0
        held = 0
        unresolvable = 0

        no_hash = 0

        no_quota = 0
        invalid_total = 0
        invalid_streak = 0
        hashes = st.setdefault("hashes", {})
        log("hashes held: " + ", ".join(
            f"{a['name']} {len(hashes.get(a['name'], {}) or {})}" for a in accounts))
        acct_day = st.setdefault("added_by_day_account", {}).setdefault(cairo_today(), {})
        for _acc in accounts:
            resume_note(st, _acc["name"])
        stop_day = st.setdefault("account_stop", {}).setdefault(cairo_today(), {})
        acct_cap = int((settings.get("run") or {}).get("accounts_per_day", 20))
        multi = len(accounts) > 1

        def acct_ready(acc):
            if acc["stopped"] or stop_day.get(acc["name"]):
                return False
            return int(acct_day.get(acc["name"], 0)) < acct_cap

        acct_rr = {"i": int(cairo_today().replace("-", "")) % len(accounts)}

        def pick_account(uid, t, alias=None):
            """The account that should send this invite.

            It must hold its own access hash for this person (a hash belongs to
            the account that fetched it) and be out of neither its own daily cap
            nor the day's stop list. Accounts take turns: the next one in the
            rotation that is ready now, otherwise the one whose own wait ends
            soonest."""
            n = len(accounts)
            options = []
            for k in range(n):
                idx = (acct_rr["i"] + k) % n
                acc = accounts[idx]
                if not acct_ready(acc):
                    continue
                if alias and quota_for(st, settings, idx_by_alias[alias], half, aliases, acc["name"]) <= 0:
                    continue
                h = hashes.get(acc["name"], {}).get(uid)
                if not h:
                    continue
                wait = 0.0
                if acc["last_invite"]:
                    wait = max(0.0, (acc["last_invite"] + acc["gap"]) - time.monotonic())
                options.append((idx, acc, wait, h))
            if not options:
                return None
            for idx, acc, wait, h in options:
                if wait <= 0.0:
                    acct_rr["i"] = (idx + 1) % n
                    return (acc, 0.0, h)
            idx, acc, wait, h = min(options, key=lambda x: x[2])
            acct_rr["i"] = (idx + 1) % n
            return (acc, wait, h)
        for uid, cand in batch:
            if not live:
                log("every enabled channel has filled its share of this half")
                break
            if deadline_passed(deadline):
                log("stop: time budget reached")
                break
            verdict, how = gender_for(st, uid, cand)
            if verdict != "female":
                if how == "no-name" or how.startswith("gemini-error"):
                    # No verdict: never add on an unknown, but leave the
                    # candidate pending so a later run can ask again.
                    held += 1
                    log(f"held uid {uid} "
                        f"(gender {verdict}, {how}); not added")
                else:
                    skipped_gender += 1
                    mark_not_entered(st, uid, "skip:gender:" + verdict)
                    save_state(st)
                    log(f"skipped uid {uid} "
                        f"(gender {verdict} by {how})")
                continue
            if (cand.get("seen") or "hidden") == "stale":
                skipped_activity += 1
                mark_not_entered(st, uid, "skip:activity:stale")
                save_state(st)
                log(f"skipped uid {uid} "
                    f"(activity stale: {cand.get('seen_why') or 'unknown'})")
                continue
            room = [a for a in live if a not in targets_present(st, uid)]
            if not room:
                continue
            alias = pick_alias(uid, room)
            t = settings["targets"][idx_by_alias[alias]]
            ent = ents.get(alias)
            if ent is None:
                continue
            pick = pick_account(uid, t, alias)
            if pick is None:
                unresolvable += 1
                # say why: no hash for this person, or no quota left for it
                _h = any(hashes.get(a["name"], {}).get(uid) for a in accounts)
                _q = any(quota_for(st, settings, idx_by_alias[alias], half, aliases, a["name"]) > 0
                         for a in accounts)
                if _h and not _q:
                    no_quota += 1
                else:
                    no_hash += 1
                continue
            acc, wait, acc_hash = pick
            if wait > 0 and not await sleep_chunked(wait, deadline):
                log("stop: time budget reached during interval")
                break
            acc["gap"] = invite_delay(t)
            acc["last_invite"] = time.monotonic()
            try:
                await acc["client"](InviteToChannelRequest(
                    channel=ent,
                    users=[InputUser(user_id=int(uid), access_hash=int(acc_hash))]))
                invite_attempts += 1
            except Exception as e:
                invite_attempts += 1
                name = type(e).__name__
                if name in ALREADY_ERRORS:
                    mark_already(st, uid, [alias])
                    save_state(st)
                    log(f"target {alias}: already participant, marked, continue")
                    continue
                if name in PERSON_LEVEL_ERRORS:
                    mark_not_entered(st, uid, "skip:" + name)
                    save_state(st)
                    log(f"target {alias}: person skipped ({name})")
                    if name == "UserIdInvalidError":
                        # Before blaming the account, check its map: if hashes it
                        # already holds still resolve, the invalid id was the
                        # person (deleted or closed to invites), not our data.
                        if not acc.get("map_checked"):
                            acc["map_checked"] = True
                            acc["map_ok"] = await map_healthy(acc["client"], hashes.get(acc["name"]))
                            log(f"account {acc['name']}: hash map check after an invalid id -> "
                                f"{'healthy' if acc['map_ok'] else 'not healthy'}")
                        if acc.get("map_ok"):
                            mark_not_entered(st, uid, "skip:gone")
                            save_state(st)
                            if not attempt_counts_against_account(name, True):
                                # the person is gone; do not let it count as an
                                # attempt against the account as well
                                invite_attempts = max(0, invite_attempts - 1)
                            log(f"target {alias}: uid {uid} is gone or closed to invites; "
                                f"marked, not counted against {acc['name']}")
                            continue
                        invalid_total += 1
                        invalid_streak += 1
                        log(f"account {acc['name']}: invalid id {invalid_total} this run, "
                            f"{invalid_streak} in a row, attempts {invite_attempts}, adds {added_run}")
                        if invalid_streak >= 3 or invalid_total >= 4:
                            acc["stopped"] = name
                            stop_day[acc["name"]] = name
                            cp = write_checkpoint(st, acc["name"], alias, uid, half, note=name + " pattern")
                            write_alert_file(acc["name"], alias,
                                             f"{name} {invalid_total} in the run, {invalid_streak} in a row",
                                             cp.get("account_today"), cp,
                                             extra="hashes not trusted")
                            log(f"account {acc['name']}: {name} pattern "
                                f"({invalid_streak} in a row, {invalid_total} in the run); "
                                f"that account is out for today")
                            log(f"OFF_ACCOUNT: {acc['name']}: {name} pattern, hashes not trusted")
                            await send_alert(acc["client"],
                                f"local_kit | وقف: {acc['name']} على {alias}\n"
                                f"{name} {invalid_total} مرة في التشغيل، {invalid_streak} ورا بعض\n"
                                f"اتضاف {cp.get('account_today')} النهاردة قبل الوقفة\n"
                                f"الحالة محفوظة عند {cp.get('at')} - الهاشات مش موثوقة، محتاج تصفير", settings)
                            if all(a["stopped"] or stop_day.get(a["name"]) for a in accounts):
                                log(f"stop: warning-level error {name} pattern on target {alias}; run ended")
                                return 3
                            continue
                    continue
                if name in TARGET_LEVEL_ERRORS:
                    remaining[alias] = 0
                    if alias in live:
                        live.remove(alias)
                    save_state(st)
                    log(f"target {alias} skipped: {name}; the other channels continue")
                    continue
                # A flood or a warning belongs to the account that hit it.
                acc["stopped"] = name
                stop_day[acc["name"]] = name
                cp = write_checkpoint(st, acc["name"], alias, uid, half, note=name)
                write_alert_file(acc["name"], alias, name, cp.get("account_today"), cp)
                log(f"account {acc['name']}: {name} on target {alias}; that account is out for today")
                await send_alert(acc["client"],
                    f"local_kit | وقف: {acc['name']} على {alias}\n"
                    f"{name}\n"
                    f"اتضاف {cp.get('account_today')} النهاردة قبل الوقفة\n"
                    f"الحالة محفوظة عند {cp.get('at')} - يرجع يكمّل من نفس المكان بعد ما تتصلح", settings)
                if all(a["stopped"] or stop_day.get(a["name"]) for a in accounts):
                    mark_not_entered(st, uid, "stop:" + name)
                    save_state(st)
                    log(f"stop: warning-level error {name} on target {alias}; run ended")
                    return 3
                continue
            invalid_streak = 0
            mark_entered(st, uid, alias, half, account=acc["name"])
            ch_day = st.setdefault("added_by_day_channel", {}).setdefault(cairo_today(), {})
            ch_day.setdefault(acc["name"], {})[alias] = int(ch_day.setdefault(acc["name"], {}).get(alias, 0)) + 1
            write_checkpoint(st, acc["name"], alias, uid, half, note="added")
            added_run += 1
            acc["added"] += 1
            acct_day[acc["name"]] = int(acct_day.get(acc["name"], 0)) + 1
            added_by_target[alias] = added_by_target.get(alias, 0) + 1
            remaining[alias] -= 1
            run_left[alias] = max(0, run_left.get(alias, 0) - 1)
            if remaining[alias] <= 0 or run_left[alias] <= 0:
                live.remove(alias)
            log(f"target {alias}: added ok #{added_run} today {added_today(st)} "
                f"({added_by_target[alias]} this {half}, {remaining[alias]} left)"
                + (f" by {acc['name']}" if multi else ""))
            # the storm signature: many more attempts than people added
            if attempts_over_budget(invite_attempts, added_run):
                log(f"stop: {invite_attempts} attempts for {added_run} adds is more than double; "
                    f"run ended before it becomes a flood")
                cp = write_checkpoint(st, acc["name"], alias, uid, half, note="attempt ratio")
                write_alert_file(acc["name"], alias,
                                 f"{invite_attempts} attempts for {added_run} adds",
                                 cp.get("account_today"), cp, extra="attempt/add ratio above double")
                return 3

        log(f"skips this run: gender {skipped_gender}, activity {skipped_activity}, "
            f"held {held}, no hash {no_hash}, no quota {no_quota}")
        log(f"attempts this run: {invite_attempts}, adds {added_run}, "
            f"invalid ids {invalid_total}")
        for acc in accounts:
            log(f"account {acc['name']}: added {acc['added']}, "
                f"today {int(acct_day.get(acc['name'], 0))}/{acct_cap}"
                + (f", stopped: {acc['stopped']}" if acc["stopped"] else ""))
        for i in enabled_idx:
            alias = aliases[i]
            log(f"target {alias}: summary enabled=True half={half} "
                f"added={added_by_target.get(alias, 0)} left_this_{half}={remaining.get(alias, 0)}")
        save_state(st)
        log(f"done: added this run {added_run}, today {added_today(st)}, entered total {len(st['entered'])}")
        return 0
    except RunStopped as e:
        log(str(e))
        save_state(st)
        return 3
    finally:
        for acc in accounts:
            if not acc.get("client"):
                continue
            try:
                await acc["client"].disconnect()
            except Exception:
                pass


# --------------------------------------------------------------- selftest
def selftest():
    from cryptography.fernet import Fernet

    os.environ["STATE_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    path = ".selftest-state.enc"
    try:
        st = load_state(path)
        assert added_today(st) == 0
        upsert_candidate(st, {"id": "111", "access_hash": 999, "source": source_key("@example_source"), "msgs": 3})
        upsert_candidate(st, {"id": "222", "access_hash": 888, "source": source_key("@example_source"), "msgs": 9})
        upsert_candidate(st, {"id": "333", "access_hash": 777, "source": source_key("@example_source"), "msgs": 1})
        mark_entered(st, "222", "t1")
        assert added_today(st) == 1 and "222" in st["entered"] and "222" in st["already_entered"]
        mark_entered(st, "222", "t1")  # same person must not double-count in pick logic
        mark_not_entered(st, "111", "skip:UserPrivacyRestrictedError")
        assert "111" in st["not_entered"]
        mark_already(st, "333", ["t1"])
        assert "333" in st["in_our_groups"]
        save_state(st, path)
        raw = open(path, "rb").read()
        assert b"222" not in raw and b"entered" not in raw  # ciphertext only
        st2 = load_state(path)
        assert st2["entered"].keys() == st["entered"].keys()
        assert added_today(st2) == 1, "same person marked twice must count once"
        settings = {"sources": [{"id": "@example_source"}],
                    "targets": [{"key": "t1", "channel_id": "@example_target", "per_run_count": 5, "interval_sec": 10}],
                    "run": {"max_minutes": 15}}
        q = eligible_candidates(st2, settings)
        assert all(uid not in st2["entered"] and uid not in st2["not_entered"] for uid, _ in q)
        assert not deadline_passed(time.monotonic() + 60)
        assert deadline_passed(time.monotonic() - 1)
        # internal deadline keeps a minute back from the configured budget
        _dl = make_deadline({"run": {"max_minutes": 15}})
        assert 13 * 60 < (_dl - time.monotonic()) <= 15 * 60 - 60 + 5
        _dl35 = make_deadline({"run": {"max_minutes": 35}})
        assert 33 * 60 < (_dl35 - time.monotonic()) <= 35 * 60 - 60 + 5
        # per-target daily cap: t1 already added 1 today (uid 222 above)
        assert added_today_target(st2, "t1") == 1
        upsert_candidate(st2, {"id": "444", "access_hash": 666, "source": source_key("@example_source"), "msgs": 5})
        upsert_candidate(st2, {"id": "555", "access_hash": 555, "source": source_key("@example_source"), "msgs": 4})
        _day_settings = {"sources": [{"id": "@example_source"}],
                         "targets": [{"key": "t1", "channel_id": "@example_target", "per_run_count": 5, "per_day": 2, "interval_sec": 10}],
                         "run": {"max_minutes": 15}}
        assert not validate_settings(_day_settings)
        assert quota_for(st2, _day_settings, 0, "morning", ["t1"]) == 1, \
            "the daily cap must leave only 1 of the 2 the morning allows"
        _st_o = empty_state()
        for _i in range(5):
            upsert_candidate(_st_o, {"id": str(900 + _i), "access_hash": 1,
                                     "source": source_key("@example_source"), "msgs": _i})
        _s_o = {"targets": [{"key": "t1", "channel_id": "@t1", "per_run_count": 2}],
                "sources": [{"id": "@example_source"}], "run": {"max_minutes": 15}}
        assert quota_for(_st_o, _s_o, 0, "morning", ["t1"]) == 2
        assert len(eligible_candidates(_st_o, _s_o)) == 5
        # halves: morning before the split hour, evening after; a target with
        # its own morning/evening numbers ignores per_run_count
        _s_half = {"targets": [{"key": "t1", "channel_id": "@t1", "per_day": 10,
                                "morning": 5, "evening": 5}],
                   "run": {"max_minutes": 15, "day_split_hour": 15}}
        _morning = datetime(2026, 12, 29, 10, 7, tzinfo=CAIRO)
        _evening = datetime(2026, 12, 29, 21, 27, tzinfo=CAIRO)
        assert day_half(_s_half, _morning) == "morning"
        assert day_half(_s_half, _evening) == "evening"
        assert half_cap(_s_half["targets"][0], "morning") == 5
        assert half_cap(_s_half["targets"][0], "evening") == 5
        assert quota_for(_st_o, _s_half, 0, "morning", ["t1"]) == 5
        mark_entered(_st_o, "900", "t1", "morning")
        assert quota_for(_st_o, _s_half, 0, "morning", ["t1"]) == 4
        assert quota_for(_st_o, _s_half, 0, "evening", ["t1"]) == 5, \
            "the morning adds must not eat the evening half"
        assert not validate_settings({"targets": [
            {"key": "t1", "channel_id": "@t1", "morning": 5, "evening": 5}]})
        assert validate_settings({"targets": [
            {"key": "t1", "channel_id": "@t1", "morning": -1}]})
        # enabled flag: missing means on, strings from a hand-edited file work,
        # and a disabled target never fails validation
        assert target_enabled({}) is True
        assert target_enabled({"enabled": True}) is True
        assert target_enabled({"enabled": False}) is False
        assert target_enabled({"enabled": "false"}) is False
        assert target_enabled({"enabled": "0"}) is False
        assert target_enabled({"enabled": "yes"}) is True
        assert not validate_settings({"targets": [
            {"key": "t1", "channel_id": "@t1", "enabled": False, "per_run_count": 0},
            {"key": "t2", "channel_id": "@t2", "per_run_count": 1}]})
        assert validate_settings({"targets": [
            {"key": "t1", "channel_id": "@t1", "enabled": False},
            {"key": "t2", "channel_id": "@t2", "per_run_count": 0}]})
        assert len(eligible_candidates(_st_o, _s_o)) == 4,             "the one added this morning is out of the pool for every channel"
        # gender: dictionary, normalization and one-word parsing (no network)
        assert dict_gender("مريم") == "female"
        assert dict_gender("أَحْمَد") == "male"
        assert dict_gender("احمد") == "male"
        assert dict_gender("Mariam") == "female"
        assert dict_gender("AHMED") == "male"
        assert dict_gender("أميرة محمد") == "female"
        assert dict_gender("نور الدين") == "male"
        assert dict_gender("شمس الدين") == "male"
        assert dict_gender("سيف الدين") == "male"
        assert dict_gender("جمال الدين") == "male"
        assert dict_gender("عبد الله") == "male"
        assert dict_gender("عبد الرحمن") == "male"
        assert dict_gender("عبدالرحمن") == "male"
        assert dict_gender("نور") == "unclear"
        assert dict_gender("Nour") == "unclear"
        assert dict_gender("ملك") == "unclear"
        assert dict_gender("نور الهدى") == "unclear"
        assert dict_gender("Xyzzyq") is None
        assert dict_gender("") is None
        assert parse_gender_answer("female") == "female"
        assert parse_gender_answer("Female.") == "female"
        assert parse_gender_answer("male") == "male"
        assert parse_gender_answer("I am not sure") == "unclear"
        assert parse_gender_answer("") == "unclear"
        # last seen: buckets, the 3-day line, and hidden
        class UserStatusOnline:
            pass

        class UserStatusRecently:
            pass

        class UserStatusLastWeek:
            pass

        class UserStatusOffline:
            def __init__(self, when):
                self.was_online = when

        _now = datetime.now(timezone.utc)
        assert status_bucket(UserStatusOnline())[0] == "active"
        assert status_bucket(UserStatusRecently())[0] == "active"
        assert status_bucket(UserStatusOffline(_now - timedelta(hours=6)))[0] == "active"
        assert status_bucket(UserStatusOffline(_now - timedelta(days=2, hours=23)))[0] == "active"
        assert status_bucket(UserStatusOffline(_now - timedelta(days=4)))[0] == "stale"
        assert status_bucket(UserStatusLastWeek())[0] == "stale"
        assert status_bucket(None)[0] == "hidden"
        assert status_bucket(UserStatusOffline(_now - timedelta(days=4)))[1].startswith("last seen 4.0 days")
        # cached verdicts are reused and never re-asked
        _st_g = empty_state()
        _st_g["gender"]["777"] = {"v": "female", "by": "gemini", "name": "Xyzzyq", "at": now_iso()}
        assert gender_for(_st_g, "777", {"name": "Xyzzyq"}) == ("female", "gemini")
        # one person, one group, ever
        assert source_key({"id": "-1001111"}) == "-1001111"
        assert source_key(" @Shop_Name ") == "@shop_name"
        assert source_key("@Shop_Name") == source_key("Shop_Name")
        _st3 = empty_state()
        upsert_candidate(_st3, {"id": "601", "access_hash": 1, "source": source_key("-1001111"), "msgs": 1})
        upsert_candidate(_st3, {"id": "602", "access_hash": 2, "source": source_key("-1002222"), "msgs": 2})
        upsert_candidate(_st3, {"id": "603", "access_hash": 3, "source": "s1", "msgs": 9})
        _s_a = {"targets": [{"key": "t1", "channel_id": "@t1", "per_run_count": 5,
                             "sources": ["-1001111"]}], "run": {"max_minutes": 15}}
        _pool = [u for u, _ in eligible_candidates(_st3, _s_a)]
        assert _pool == ["603", "602", "601"], _pool
        # added anywhere means out of the pool for every channel
        mark_entered(_st3, "603", "t2")
        assert "603" not in [u for u, _ in eligible_candidates(_st3, _s_a)]
        assert targets_added(_st3, "603") == {"t2"}
        # already a member of one of our channels also takes them out
        mark_already(_st3, "602", ["t2"])
        assert "602" not in [u for u, _ in eligible_candidates(_st3, _s_a)]
        # a source admin is never harvested (see person_row / harvest_source)
        assert person_row(type("U", (), {"id": 1, "access_hash": 2, "contact": True})(),
                          "s1") is None
        assert person_row(type("U", (), {"id": 1, "access_hash": 2, "mutual_contact": True})(),
                          "s1") is None
        assert person_row(type("U", (), {"id": 1, "access_hash": 2})(), "s1") is not None
        # unresolved / non-member source must be skipped, not crash the run
        class _FakeClient:
            async def get_entity(self, ref):
                raise ValueError("cannot resolve")
        _n = asyncio.run(harvest_source(_FakeClient(), "@missing", "s1", st2, {}, 999, time.monotonic() + 60))
        assert _n == 0
        # dialogs-cache resolution: a numeric channel id must resolve from
        # the cache even when get_entity alone cannot resolve it
        class _FakeEnt:
            def __init__(self, eid):
                self.id = eid
                self.username = None
        class _FakeUser:
            def __init__(self, uid, ah):
                self.id = uid
                self.access_hash = ah
                self.bot = False
                self.deleted = False
        _ent = _FakeEnt(1255659589)
        _cache = {"-1001255659589": _ent, "1255659589": _ent}
        assert cached_entity(_cache, "-1001255659589") is _ent
        assert cached_entity(_cache, 1255659589) is _ent
        assert cached_entity(_cache, "@nope") is None
        class _FakeMemberClient:
            async def get_entity(self, ref):
                raise ValueError("cannot resolve")
            async def iter_participants(self, ent, filter=None, limit=None):
                if filter is None:
                    yield _FakeUser(4242, 777)
            async def iter_messages(self, ent, limit=None):
                if False:
                    yield None
        _n2 = asyncio.run(harvest_source(_FakeMemberClient(), "-1001255659589", "s1", st2, {}, 999, time.monotonic() + 60, _cache))
        assert _n2 == 1 and "4242" in st2["candidates"]
        for _ in range(20):
            _d = invite_delay({"interval_min_sec": 40, "interval_max_sec": 70})
            assert 40 <= _d <= 70
        assert invite_delay({"interval_sec": 10}) == 10.0
        assert validate_settings({"targets": [{"channel_id": "@x", "per_run_count": 1, "interval_min_sec": 70, "interval_max_sec": 40}]})
        # one failed invite cannot tell a deleted person from a bad hash, so the
        # guard checks the account's own map first
        class _LiveClient:
            async def __call__(self, request):
                class _U:
                    id = 7
                return [_U()]

        class _DeadClient:
            async def __call__(self, request):
                raise ValueError("no user has id 1")

        held = {"1": 111, "2": 222, "3": 333}
        assert asyncio.run(map_healthy(_LiveClient(), held)) is True
        assert asyncio.run(map_healthy(_DeadClient(), held)) is False
        assert asyncio.run(map_healthy(_LiveClient(), {})) is False
        errs = validate_settings({"targets": [{"channel_id": "", "per_run_count": 0}]})
        assert errs, "invalid settings must be rejected"
        assert not validate_settings(settings)
        print("SELFTEST PASS: encrypted roundtrip, entered/not-entered/already marking, today counter, per-day cap, enabled flag, one person one group, morning/evening caps, gender dictionary (compounds, unisex) and verdict cache, last-seen buckets, source tagging, source-skip, dialogs-cache resolution, deadline, random invite pacing, settings validation")
        return 0
    finally:
        for p in (path, path + ".tmp"):
            try:
                os.remove(p)
            except OSError:
                pass


def check_settings(settings):
    errs = validate_settings(settings)
    if errs:
        for e in errs:
            print(f"SETTINGS ERROR: {e}")
        return 1
    aliases = target_aliases(settings)
    print(f"settings ok: {len(settings.get('sources') or [])} global source(s), "
          f"{len(settings.get('targets') or [])} target(s), "
          f"{len(settings.get('our_groups') or [])} our-group(s) listed")
    for i, t in enumerate(settings["targets"]):
        print(f"  {aliases[i]}: per_run_count={t.get('per_run_count')} per_day={t.get('per_day', t.get('perDay'))} interval_sec={t.get('interval_sec', 60)} interval_min_sec={t.get('interval_min_sec')} interval_max_sec={t.get('interval_max_sec')} "
              f"sources={len(resolve_sources(settings, i))}")
    print(f"  run.max_minutes={(settings.get('run') or {}).get('max_minutes', 15)}")
    return 0


# ---------------------------------------------------------------- harvest
async def run_test_alert(settings):
    """Send Ahmed one sample stop alert, so he sees the shape before it is real."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    specs = load_accounts()
    if not api_id.isdigit() or not api_hash or not specs:
        log("stop: TG_API_ID / TG_API_HASH / account missing in env secrets")
        return 2
    acc = specs[0]
    client = TelegramClient(StringSession(acc["session"]), int(api_id), api_hash,
                            flood_sleep_threshold=0)
    await client.connect()
    try:
        ok = await send_alert(client,
            "local_kit | رسالة تجربة - مفيش مشكلة حقيقية\n"
            f"لو حصلت: حساب {acc['name']} على t3\n"
            "PeerFloodError\n"
            "اتضاف 7 النهاردة قبل الوقفة\n"
            "الحالة محفوظة عند 11:52 - يرجع يكمّل من نفس المكان بعد ما تتصلح", settings)
        log(f"test alert: {'sent' if ok else 'not sent'}")
    finally:
        await client.disconnect()
    return 0


async def run_whoami(settings):
    """Print the Telegram identity behind each configured account: label, id and
    phone, so a label can be matched to a number without guessing."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    specs = load_accounts()
    if not api_id.isdigit() or not api_hash or not specs:
        log("stop: TG_API_ID / TG_API_HASH / account missing in env secrets")
        return 2
    for acc in specs:
        client = TelegramClient(StringSession(acc["session"]), int(api_id), api_hash,
                                flood_sleep_threshold=0)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                log(f"account {acc['name']}: session is not authorized")
                continue
            me = await client.get_me()
            log(f"account {acc['name']}: id {me.id}, phone +{me.phone or '?'}, "
                f"name {getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".rstrip())
        finally:
            await client.disconnect()
    return 0


async def run_hash_audit(settings, sample=20):
    """Check that each account's stored access hashes still resolve for it.

    An access hash belongs to the account that fetched it. If a map was ever
    filled from another account's data the invites fail with UserIdInvalidError
    while everything else looks healthy, so this resolves a small sample per
    account and says how many are still good."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import InputUser

    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    specs = load_accounts()
    if not api_id.isdigit() or not api_hash or not specs:
        log("stop: TG_API_ID / TG_API_HASH / account missing in env secrets")
        return 2
    st = load_state()
    hashes = st.get("hashes") or {}
    for acc in specs:
        held = hashes.get(acc["name"]) or {}
        uids = list(held)[:max(1, sample)]
        if not uids:
            log(f"hash audit: {acc['name']} holds 0; nothing to check")
            continue
        client = TelegramClient(StringSession(acc["session"]), int(api_id), api_hash,
                                flood_sleep_threshold=0)
        await client.connect()
        ok = bad = 0
        try:
            if not await client.is_user_authorized():
                log(f"hash audit: {acc['name']} session is not authorized")
                continue
            first_err = ""
            from telethon.tl.functions.users import GetUsersRequest
            for uid in uids:
                try:
                    got = await client(GetUsersRequest([InputUser(int(uid), int(held[uid]))]))
                    ok += 1 if got else 0
                except Exception as e:
                    bad += 1
                    if not first_err:
                        first_err = f"{type(e).__name__}: {str(e)[:120]}"
                await asyncio.sleep(1.0)
            if bad and first_err:
                log(f"hash audit: {acc['name']} first failure was {first_err}")
        finally:
            await client.disconnect()
        share = int(round(100.0 * bad / max(1, len(uids))))
        log(f"hash audit: {acc['name']} holds {len(held)}, sampled {len(uids)}, "
            f"resolved {ok}, invalid {bad} ({share}% of the sample)")
    return 0


def attempt_counts_against_account(error_name, map_ok):
    """Whether a failed invite says anything about the account.

    A candidate the invalid-id guard has already marked dead (the account's own
    hashes still resolve, so the id was the person) is the pool's problem, not
    the account's. Counting it as an attempt made two guards punish the same
    event twice: on 1 Jan that stopped a healthy mohamed3 after 3 adds because
    six draws were deleted accounts.
    """
    if error_name == "UserIdInvalidError" and map_ok:
        return False
    return True


def attempts_over_budget(attempts, adds):
    """The storm signature: many more attempts than people added. Unchanged for
    failures that are the account's own (flood, restriction, privacy, errors)."""
    return attempts >= 6 and attempts > 2 * max(adds, 1)


def harvest_plan(names, total):
    """Order and minutes for a harvest run that reads with every account.

    main is the account that sits in the sources, so it carries half the window;
    the others split the other half. An account that hands its minutes back (it
    can see almost none of the sources) leaves them for main at the end, so the
    window is spent where the reading is possible instead of on accounts that
    can read nothing.
    """
    names = [n for n in names if n]
    if not names:
        return []
    main = "main" if "main" in names else names[0]
    others = [n for n in names if n != main]
    half = max(4, int(round(total / 2.0)))
    plan = [(main, half)]
    if others:
        each = max(4, int((total - half) // len(others)))
        plan += [(n, each) for n in others]
    return plan


def harvest_give_up(not_member, sources):
    """An account that cannot see three quarters of the sources reads almost
    nothing, so it should not keep spending the window."""
    if sources <= 0:
        return False
    return int(not_member) >= max(3, int(0.75 * sources))


async def run_harvest(settings, passes=8, multi=False):
    """Deep harvest only: read every source as far as it goes, pass after pass,
    until a pass adds nobody new or the time budget runs out. No invites, no
    targets, no messages - only the pool in the encrypted state grows."""
    # Every account keeps its own access hashes, so a run asked for "all" (or
    # given no account at all) has to read with each of them, not just the first.
    _want = (os.environ.get("TG_ACCOUNT") or "").strip().lower()
    if _want in ("", "all", "*"):
        _names = [a["name"] for a in load_accounts()]
        if len(_names) > 1:
            _total = int((settings.get("run") or {}).get("max_minutes", 45))
            _plan = harvest_plan(_names, _total)
            _started = time.monotonic()
            for _n, _mins in _plan:
                os.environ["TG_ACCOUNT"] = _n
                settings.setdefault("run", {})["max_minutes"] = _mins
                log(f"harvest: {_n} gets {_mins} of {_total} minutes of this run")
                _rc = await run_harvest(settings, passes, multi=True)
                if _rc == 4:
                    log(f"harvest: {_n} sees too few of the sources; its minutes go to main")
                elif _rc not in (0, None):
                    log(f"harvest: {_n} ended with {_rc}; continuing with the next account")
            _left = int(_total - (time.monotonic() - _started) / 60.0)
            if _left >= 4:
                _who = "main" if "main" in _names else _names[0]
                os.environ["TG_ACCOUNT"] = _who
                settings.setdefault("run", {})["max_minutes"] = _left
                log(f"harvest: {_left} minutes left over; {_who} reads with them")
                await run_harvest(settings, passes, multi=True)
            os.environ.pop("TG_ACCOUNT", None)
            return 0
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    specs = load_accounts()
    if not api_id.isdigit() or not api_hash or not specs:
        log("stop: TG_API_ID / TG_API_HASH / account missing in env secrets")
        return 2
    st = load_state()
    deadline = make_deadline(settings)
    sources = all_sources(settings)
    _skip = [t for t in (os.environ.get("HARVEST_SKIP") or "").split(",") if t.strip()]
    if _skip:
        _kept = [x for x in sources if not harvest_skipped(x, _skip)]
        if len(_kept) != len(sources):
            log(f"harvest: skipping {len(sources) - len(_kept)} source(s) on HARVEST_SKIP "
                f"({', '.join(_skip)})")
        sources = _kept
    acc = specs[0]
    client = TelegramClient(StringSession(acc["session"]), int(api_id), api_hash,
                            flood_sleep_threshold=0)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            log("stop: session is not authorized")
            return 2
        me = await client.get_me()
        cache = await build_entity_cache(client, deadline)
        log(f"harvest: account {acc['name']} ({me.id}), {len(sources)} source(s), "
            f"depth {int((settings.get('scan') or {}).get('max_participants', 300))} per source")
        for p in range(1, passes + 1):
            before_w = usable_women(st, settings)
            before_all = len(st.get("candidates") or {})
            read = 0
            stats = {}
            for i, src in enumerate(sources):
                ref = src.get("id") if isinstance(src, dict) else src
                if ref is None or str(ref).strip() == "":
                    continue
                if deadline_passed(deadline):
                    log("stop: time budget reached")
                    break
                try:
                    read += await harvest_source(client, ref, f"s{i+1}", st, settings,
                                                 getattr(me, "id", None), deadline,
                                                 entity_cache=cache, account=acc["name"],
                                                 stats=stats)
                except RunStopped:
                    raise
                except Exception as e:
                    import traceback
                    log(f"source s{i+1}: harvest error {type(e).__name__}: {e}")
                    log(traceback.format_exc().strip().splitlines()[-3])
                save_state(st)
                await asyncio.sleep(2.5)   # breathe between sources as well
            save_state(st)
            if multi and p == 1 and harvest_give_up(stats.get("not_member", 0), len(sources)):
                readable = len(sources) - int(stats.get("unreadable", 0))
                log(f"harvest: {acc['name']} can read {readable} of {len(sources)} sources; "
                    f"not spending the rest of this run on it")
                return 4
            after_w = usable_women(st, settings)
            after_all = len(st.get("candidates") or {})
            log(f"harvest pass {p}: read {read}, pool {after_all} people "
                f"({after_all - before_all:+d}), {after_w} usable women ({after_w - before_w:+d})")
            log(f"harvest today: {new_women_today(st, settings)} new usable women added today")
            if after_all == before_all:
                log(f"harvest plateau after pass {p}: nothing new in the sources")
                break
            if deadline_passed(deadline):
                break
    except RunStopped as e:
        log(str(e))
        save_state(st)
        return 3
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    save_state(st)
    log(f"harvest done: {len(st.get('candidates') or {})} people, "
        f"{usable_women(st, settings)} usable women")
    return 0


def main():
    ap = argparse.ArgumentParser(description="telegram-add Actions runner (review build)")
    ap.add_argument("--settings", default="settings.json")
    ap.add_argument("--selftest", action="store_true", help="offline crypto/state-logic test, no Telegram")
    ap.add_argument("--check-settings", action="store_true", help="validate settings only, no Telegram")
    ap.add_argument("--harvest", action="store_true", help="scan the sources only: grow the pool, invite nobody")
    ap.add_argument("--passes", type=int, default=8, help="how many harvest passes to try (default 8)")
    ap.add_argument("--test-alert", action="store_true",
                    help="send one sample stop alert to the monitoring group")
    ap.add_argument("--whoami", action="store_true",
                    help="print the id, phone and name behind each configured account")
    ap.add_argument("--hash-audit", action="store_true",
                    help="resolve a small sample of each account's stored hashes to find stale ones")
    ap.add_argument("--sample", type=int, default=20, help="how many hashes to test per account")
    ap.add_argument("--reset-hashes", metavar="ACCOUNT", default="",
                    help="forget every access hash stored for one account, so the next harvest "
                         "replaces them with hashes that account resolved itself")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    try:
        with open(args.settings, encoding="utf-8") as fh:
            settings = json.load(fh)
    except Exception as e:
        print(f"cannot read settings {args.settings}: {type(e).__name__}")
        return 1
    if args.check_settings:
        return check_settings(settings)
    errs = validate_settings(settings)
    if errs:
        for e in errs:
            print(f"SETTINGS ERROR: {e}")
        return 1
    if args.test_alert:
        return asyncio.run(run_test_alert(settings))
    if args.whoami:
        return asyncio.run(run_whoami(settings))
    if args.hash_audit:
        return asyncio.run(run_hash_audit(settings, args.sample))
    if args.reset_hashes:
        name = args.reset_hashes.strip()
        st = load_state()
        had = len((st.get("hashes") or {}).get(name) or {})
        st.setdefault("hashes", {})[name] = {}
        save_state(st)
        log(f"reset hashes for {name}: forgot {had} stored access hash(es); "
            f"the next harvest with this account will store its own")
        return 0
    if args.harvest:
        return asyncio.run(run_harvest(settings, args.passes))
    return asyncio.run(run_live(settings))


if __name__ == "__main__":
    sys.exit(main())
