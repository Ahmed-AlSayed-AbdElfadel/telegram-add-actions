"""Read (and fix) the real state of every scan source on every account.

For each account and each source in the settings it records: is the account a
member, is the source archived there, and can that account mint an invite link
(the only way a missing account can be brought in without an admin add). It
archives anything that is a member but not archived, spaced out. It joins
nobody: a join is a separate, paced decision.

Prints one JSON object to the log; writes nothing into the repository because
group ids and titles must not be committed.
"""
import asyncio
import json
import os

import runner
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import ExportChatInviteRequest
from telethon.tl.types import InputFolderPeer


async def one(acc, sources, api_id, api_hash):
    client = TelegramClient(StringSession(acc["session"]), api_id, api_hash,
                            flood_sleep_threshold=120)
    await client.connect()
    me = await client.get_me()
    dialogs = {}
    async for d in client.iter_dialogs():
        dialogs[d.id] = (d.title or "", bool(d.archived))
    row = {"id": me.id, "phone": me.phone, "name": me.first_name, "sources": {}}
    for sid in sources:
        try:
            sid_i = int(sid)
        except Exception:
            row["sources"][sid] = {"in": False, "note": "not a numeric id"}
            continue
        title, archived = dialogs.get(sid_i, ("", False))
        inside = sid_i in dialogs
        if inside and not archived:
            try:
                peer = await client.get_input_entity(sid_i)
                await client(EditPeerFoldersRequest([InputFolderPeer(peer=peer, folder_id=1)]))
                archived = True
                print(f"archived {sid} on {acc['name']}", flush=True)
            except Exception as e:
                print(f"archive failed {sid} on {acc['name']}: {type(e).__name__}", flush=True)
            await asyncio.sleep(3)
        can_invite = False
        if inside:
            try:
                await client(ExportChatInviteRequest(await client.get_input_entity(sid_i)))
                can_invite = True
            except Exception as e:
                can_invite = f"no: {type(e).__name__}"
            await asyncio.sleep(2)
        row["sources"][sid] = {"in": inside, "archived": archived,
                               "title": title, "can_invite": can_invite}
    await client.disconnect()
    return row


async def main():
    settings = json.load(open(os.environ.get("SETTINGS_PATH", "settings.json"), encoding="utf-8"))
    sources = [str(s.get("id") if isinstance(s, dict) else s) for s in settings.get("sources") or []]
    accounts = runner.load_accounts()
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    report = {}
    for acc in accounts:
        try:
            report[acc["name"]] = await one(acc, sources, api_id, api_hash)
        except Exception as e:
            report[acc["name"]] = {"error": f"{type(e).__name__}: {e}"}
        print(f"done {acc['name']}", flush=True)
    print("TIDY_JSON " + json.dumps(report, ensure_ascii=False), flush=True)


asyncio.run(main())
