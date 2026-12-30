"""One short message per slot, posted into the monitoring group.

Ahmed's shape: the group says whether the slot that just came ran, what it did
if it ran, and when the next one is. Two tools only - the add runs and the
harvest runs. Nothing here dispatches or changes anything: it reads the run
list and writes one message.

Modes:
  --create            make the group and print its id (one time)
  --tick              report the slot that just came and the next one
  --say "text"        post one line (a test)
"""
import asyncio
import io
import json
import os
import sys
import urllib.request
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import runner
from telethon import TelegramClient
from telethon.sessions import StringSession

CAIRO = ZoneInfo("Africa/Cairo")
REPO = os.environ.get("GITHUB_REPOSITORY", "Ahmed-AlSayed-AbdElfadel/telegram-add-actions")
GROUP_TITLE = "متابعة الأدوات"

ADD_SLOTS = [((12, 30), "main"), ((13, 30), "ahmed2"), ((14, 30), "mohamed2"),
             ((15, 30), "mohamed3"), ((18, 0), "main"), ((19, 0), "ahmed2"),
             ((20, 0), "mohamed2"), ((21, 0), "mohamed3")]
HARVEST_SLOTS = [((2, 0), "main"), ((4, 0), "main"), ((6, 0), "main"),
                 ((8, 0), "main"), ((10, 0), "main")]
WORKFLOW = {"add": "telegram-add.yml", "harvest": "telegram-harvest.yml"}
# Never main: main runs the adds and every harvest, and two processes on one
# session can invalidate the login. The account that posted is also never one
# whose own add run could still be finishing when the report goes out.
POSTER = {"12:30": "ahmed2", "13:30": "mohamed2", "14:30": "mohamed2",
          "15:30": "mohamed2", "18:00": "ahmed2", "19:00": "mohamed2",
          "20:00": "mohamed3", "21:00": "ahmed2",
          "02:00": "ahmed2", "04:00": "ahmed2", "06:00": "ahmed2",
          "08:00": "ahmed2", "10:00": "ahmed2"}
LABEL = {"add": "إضافة", "harvest": "فحص"}


def slots_for(day):
    out = []
    for (h, m), acct in ADD_SLOTS:
        out.append((datetime(day.year, day.month, day.day, h, m, tzinfo=CAIRO), "add", acct))
    for (h, m), acct in HARVEST_SLOTS:
        out.append((datetime(day.year, day.month, day.day, h, m, tzinfo=CAIRO), "harvest", acct))
    return sorted(out)


def pick(now):
    days = [now.date() - timedelta(days=1), now.date(), now.date() + timedelta(days=1)]
    all_slots = [s for d in days for s in slots_for(d)]
    # report the slot that has had time to finish, not the one that just
    # started: an add run takes about 25 minutes, so anything younger than 30
    # would only ever say "still running"
    past = [s for s in all_slots if s[0] <= now - timedelta(minutes=30)]
    upcoming = [s for s in all_slots if s[0] > now]
    return (past[-1] if past else None), (upcoming[0] if upcoming else None)


def gh(path):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={"Authorization": "Bearer " + os.environ.get("GITHUB_TOKEN", ""),
                 "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def find_run(kind, when):
    """The run of this workflow that belongs to that slot, if there is one."""
    data = gh("/repos/%s/actions/workflows/%s/runs?per_page=30" % (REPO, WORKFLOW[kind]))
    lo = when - timedelta(minutes=20)
    hi = when + timedelta(minutes=75)
    for r in data.get("workflow_runs") or []:
        t = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).astimezone(CAIRO)
        if lo <= t <= hi:
            return r
    return None


def run_summary(run):
    """Best effort: the one line that says what it did."""
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/%s/actions/runs/%s/logs" % (REPO, run["id"]),
            headers={"Authorization": "Bearer " + os.environ.get("GITHUB_TOKEN", "")})
        with urllib.request.urlopen(req, timeout=60) as r:
            blob = r.read()
        z = zipfile.ZipFile(io.BytesIO(blob))
        text = ""
        for n in z.namelist():
            if n.endswith(".txt"):
                text += z.read(n).decode("utf-8", "replace")
        adds = None
        pool = None
        for line in text.splitlines():
            if "done: added this run" in line:
                adds = line.split("done: added this run")[-1].strip().split(",")[0].strip()
            if "harvest done:" in line:
                pool = line.split("harvest done:")[-1].strip()
            if "harvest today:" in line:
                pool = (pool or "") + " | " + line.split("harvest today:")[-1].strip()
        return adds, pool
    except Exception:
        return None, None


async def resolve_chat(client, chat):
    if not chat:
        raise SystemExit("MONITOR_CHAT is not set")
    if chat.lstrip("-").isdigit():
        await client.get_dialogs()
        return int(chat)
    return chat


async def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--tick"
    accounts = runner.load_accounts()
    want = (os.environ.get("MONITOR_ACCOUNT") or "").strip().lower()
    if not want and mode == "--tick":
        now0 = datetime.now(CAIRO)
        prev0, _ = pick(now0)
        want = POSTER.get(prev0[0].strftime("%H:%M") if prev0 else "", "ahmed2")
    want = want or "ahmed2"
    acc = next((a for a in accounts if a["name"].lower() == want), None) or accounts[0]
    client = TelegramClient(StringSession(acc["session"]), int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"], flood_sleep_threshold=120)
    await client.connect()
    chat = os.environ.get("MONITOR_CHAT", "").strip()
    try:
        if mode == "--setup":
            from telethon.tl.functions.messages import ExportChatInviteRequest
            link = (await client(ExportChatInviteRequest(await resolve_chat(client, chat)))).link
            main_acc = next((a for a in accounts if a["name"] == "main"), None)
            if not main_acc:
                print("no main session in this run")
                return
            mclient = TelegramClient(StringSession(main_acc["session"]),
                                     int(os.environ["TG_API_ID"]),
                                     os.environ["TG_API_HASH"], flood_sleep_threshold=120)
            await mclient.connect()
            try:
                from telethon.tl.functions.messages import ImportChatInviteRequest
                from telethon.tl.functions.channels import JoinChannelRequest
                try:
                    res = await mclient(ImportChatInviteRequest(link.rsplit("+", 1)[-1]))
                    print("main joined:", res.chats[0].title if res.chats else "ok")
                except Exception as e:
                    print("main join via link failed:", type(e).__name__, str(e)[:80])
                    ent = await mclient.get_entity(link)
                    await mclient(JoinChannelRequest(ent))
                    print("main joined by entity")
            finally:
                await mclient.disconnect()
            await client.send_message(await resolve_chat(client, chat),
                                      "شاشة المتابعة جاهزة. هقولك الموعد الجاي ونتيجته.")
            print("setup done")
            return
        if mode == "--create":
            from telethon.tl.functions.channels import CreateChannelRequest
            res = await client(CreateChannelRequest(title=GROUP_TITLE,
                                                    about="مواعيد الأدوات ونتيجتها", megagroup=True))
            new_id = res.chats[0].id
            print("MONITOR_CHAT_ID=%s" % new_id)
            print("MONITOR_CHAT_MARKED=-100%s" % new_id)
            return
        if mode == "--say":
            await client.send_message(await resolve_chat(client, chat),
                                      sys.argv[2] if len(sys.argv) > 2 else "test")
            print("posted")
            return
        now = datetime.now(CAIRO)
        prev, nxt = pick(now)
        if not prev:
            print("no slot to report")
            return
        when, kind, acct_name = prev
        run = find_run(kind, when)
        head = "⏰ %s %s (%s)" % (when.strftime("%H:%M"), LABEL[kind], acct_name)
        skipped = False
        resume_at = ""
        for entry in (os.environ.get("SKIP_ACCOUNTS") or "").split():
            parts = entry.split(":")
            if not parts or parts[0] != when.strftime("%Y-%m-%d"):
                continue
            rest = parts[1:]
            resume = None
            if len(rest) >= 3 and rest[-2].isdigit() and rest[-1].isdigit():
                resume, rest = rest[-2] + ":" + rest[-1], rest[:-2]
            if acct_name in ",".join(rest).split(","):
                if resume is None or when.strftime("%H:%M") < resume:
                    skipped = True
                    resume_at = resume or ""
        if skipped and not run:
            body = ("⏸️ موقوف لحد %s بطلب منك" % resume_at) if resume_at else "⏸️ موقوف اليوم بطلب منك"
        elif not run:
            body = "❌ مجاش"
        else:
            dur = ""
            try:
                a = datetime.fromisoformat(run["run_started_at"].replace("Z", "+00:00"))
                b = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
                dur = " في %d دقيقة" % int((b - a).total_seconds() // 60)
            except Exception:
                pass
            adds, pool = run_summary(run)
            if run.get("status") != "completed":
                body = "⏳ لسه شغال" + dur
            elif kind == "add":
                body = "✅ اشتغل" + dur + (" — %s إضافة" % adds if adds else "")
            else:
                body = "✅ اشتغل" + dur + (" — %s" % pool if pool else "")
            if run.get("conclusion") not in (None, "success") and run.get("status") == "completed":
                body = "⚠️ خلص بـ %s" % run.get("conclusion") + dur
        tail = ""
        if nxt:
            tail = "\nالجاي: %s %s (%s)" % (nxt[0].strftime("%H:%M"), LABEL[nxt[1]], nxt[2])
        text = head + "\n" + body + tail
        await client.send_message(await resolve_chat(client, chat), text)
        print("posted: " + text.replace("\n", " | "))
    finally:
        await client.disconnect()


asyncio.run(main())
