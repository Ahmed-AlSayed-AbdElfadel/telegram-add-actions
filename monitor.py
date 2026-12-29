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
    past = [s for s in all_slots if s[0] <= now - timedelta(minutes=2)]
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


async def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--tick"
    accounts = runner.load_accounts()
    want = (os.environ.get("MONITOR_ACCOUNT") or "ahmed2").strip().lower()
    acc = next((a for a in accounts if a["name"].lower() == want), None) or accounts[0]
    client = TelegramClient(StringSession(acc["session"]), int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"], flood_sleep_threshold=120)
    await client.connect()
    chat = os.environ.get("MONITOR_CHAT", "").strip()
    try:
        if mode == "--create":
            from telethon.tl.functions.channels import CreateChannelRequest
            res = await client(CreateChannelRequest(title=GROUP_TITLE,
                                                    about="مواعيد الأدوات ونتيجتها", megagroup=True))
            new_id = res.chats[0].id
            print("MONITOR_CHAT_ID=%s" % new_id)
            print("MONITOR_CHAT_MARKED=-100%s" % new_id)
            return
        if mode == "--say":
            await client.send_message(chat, sys.argv[2] if len(sys.argv) > 2 else "test")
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
        if not run:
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
        await client.send_message(chat, text)
        print("posted: " + text.replace("\n", " | "))
    finally:
        await client.disconnect()


asyncio.run(main())
