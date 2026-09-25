"""Group/bot management: !add !removebots !givebheek !deployall (saved + hosted bots)."""
import asyncio
import logging
import os

from telethon import events
from telethon.errors import FloodWaitError, UserAlreadyParticipantError
from telethon.tl.functions.channels import (EditAdminRequest,
                                            InviteToChannelRequest,
                                            JoinChannelRequest)
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import ChatAdminRights

from modules.helpers import is_owner_event, pat, pat_args, run_owner_cmd, sleep_handle_flood
from modules.texts import font3
from config import config

logger = logging.getLogger("supreme.groups")


async def _run_limited(coros, limit=4, pace=0.35):
    """Run coroutines concurrently with at most `limit` in flight at once.

    Small `pace` between starts dodges Telegram's flood-waits on invite /
    promote APIs while still finishing far faster than sequential + sleep.
    """
    sem = asyncio.Semaphore(limit)

    async def _one(coro):
        async with sem:
            if pace:
                await asyncio.sleep(pace)
            return await coro

    return await asyncio.gather(*(_one(c) for c in coros))


def _bots_for(inst) -> list:
    return inst.state.saved_bots or config.SAVED_BOTS


def _tup_for(bots, handle):
    """Return the (id, username, ptb) tuple matching a @handle (or id)."""
    want = str(handle).lstrip("@")
    for tup in bots:
        bid, uname, _ptb = tup
        if (uname and str(uname).lstrip("@").lower() == want.lower()) \
                or (bid and str(bid) == want):
            return tup
    return (None, want.lstrip("@"), None)


async def _promote(inst, chat_id, bot, bot_username, results):
    """Promote a bot to admin. Returns True on success.

    Never blocks on FloodWait — caller is responsible for retry.
    """
    try:
        chat = await inst.client.get_entity(chat_id)
        is_channel = hasattr(chat, "broadcast") and chat.broadcast
        if is_channel:
            rights = ChatAdminRights(
                post_messages=True, edit_messages=True, delete_messages=True,
                change_info=True, invite_users=True, pin_messages=True,
                add_admins=True, manage_call=True)
        else:
            rights = ChatAdminRights(
                change_info=True, delete_messages=True, ban_users=True,
                invite_users=True, pin_messages=True, add_admins=True,
                manage_call=True, manage_topics=True)
        await inst.client(EditAdminRequest(
            channel=chat_id, user_id=bot, admin_rights=rights, rank="kenggod"))
        results["promoted"].append(f"🎉 @{bot_username}")
        return True
    except FloodWaitError:
        return False
    except Exception as e:
        results["errors"].append(f"❌ @{bot_username}: {str(e)[:50]}")
        return False


async def cmd_add(inst, event):
    if not (event.is_group or event.is_channel):
        await event.respond("⚠️ Only works in groups!")
        return
    try:
        # Resolve the actual logged-in account instead of the literal
        # ``"me"`` peer.  After deployment Telethon can return incomplete
        # permissions for that alias, which falsely reports an admin as a
        # normal member.
        get_me = getattr(inst.client, "get_me", None)
        me = await get_me() if get_me is not None else "me"
        my_permissions = await inst.client.get_permissions(event.chat_id, me)
        is_admin = bool(getattr(my_permissions, "is_admin", False)
                        or getattr(my_permissions, "is_creator", False)
                        or getattr(my_permissions, "status", None)
                        in ("administrator", "creator"))
        if not is_admin:
            await event.respond("⚠️ You must be admin!")
            return
    except Exception:
        await event.respond("⚠️ Could not verify admin rights. Am I an admin here?")
        return

    bots = _bots_for(inst)
    status = await event.respond(f"🔍 Adding {len(bots)} bots...")
    results = {"added": [], "promoted": [], "already_admin": [], "errors": []}
    can_promote = bool(getattr(my_permissions, "add_admins", False)
                       or getattr(my_permissions, "is_creator", False))

    for idx, username in enumerate(bots, 1):
        try:
            try:
                await status.edit(f"🔍 {idx}/{len(bots)}: @{username}")
            except Exception:
                pass
            try:
                bot = await inst.client.get_entity(username)
            except Exception:
                results["errors"].append(f"❌ @{username}: Not found")
                continue
            try:
                participant = await inst.client.get_permissions(event.chat_id, bot)
                if participant.is_admin:
                    results["already_admin"].append(f"✅ @{username}")
                    continue
            except Exception:
                pass
            try:
                await inst.client(InviteToChannelRequest(channel=event.chat_id, users=[bot]))
                results["added"].append(f"➜ @{username}")
                await asyncio.sleep(2)
                if can_promote:
                    await _promote(inst, event.chat_id, bot, username, results)
            except FloodWaitError as e:
                secs = getattr(e, "seconds", 5)
                results["errors"].append(f"⏳ @{username}: flood ({secs}s) —"
                                         f" skipped, try again in a moment")
            except Exception as e:
                results["errors"].append(f"❌ @{username}: {str(e)[:30]}")
            await asyncio.sleep(1)
        except Exception:
            pass

    result_text = "📊 RESULTS:\n\n"
    if results["added"]:
        result_text += f"Added ({len(results['added'])}):\n" + "\n".join(results["added"][:5]) + "\n\n"
    if results["promoted"]:
        result_text += f"Promoted with rank 'kenggod' ({len(results['promoted'])}):\n" + "\n".join(results["promoted"][:5]) + "\n\n"
    if results["already_admin"]:
        result_text += f"Already Admin ({len(results['already_admin'])}):\n" + "\n".join(results["already_admin"][:5]) + "\n\n"
    if results["errors"]:
        result_text += f"Errors ({len(results['errors'])}):\n" + "\n".join(results["errors"][:3]) + "\n\n"
    result_text += "✅ Done!"
    try:
        await status.edit(result_text)
    except Exception:
        await event.respond(result_text)
        try:
            await status.delete()
        except Exception:
            pass


async def cmd_removebots(inst, event):
    status = await event.respond("🔍 Removing bots...")
    removed = 0
    for username in _bots_for(inst):
        try:
            bot = await inst.client.get_entity(username)
            await inst.client.kick_participant(event.chat_id, bot)
            removed += 1
            await asyncio.sleep(1)
        except Exception:
            pass
    try:
        await status.edit(f"✅ Removed {removed} bots")
    except Exception:
        await event.respond(f"✅ Removed {removed} bots")


async def cmd_removeall(inst, event):
    """!removeall — opposite of !deployall: EVERY hosted bot leaves the group.

    Each hosted bot leaves BY ITSELF via leaveChat — no userbot admin rights
    needed (saare bots pehle admin bane hue the, isliye userbot kick nahi kar
    sakta tha). Saved-only usernames fall back to userbot demote + kick.
    """
    if not (event.is_group or event.is_channel):
        await event.respond(font3("❌ Only works in groups!"))
        return
    chat_id = event.chat_id
    targets = []
    seen = set()
    for bid, uname, ptb in await _tenant_bot_objs(inst):
        key = bid or uname
        if key is None or key in seen:
            continue
        seen.add(key)
        targets.append((bid, uname, ptb))
    if not targets:
        for u in _bots_for(inst):
            u = str(u).lstrip("@")
            if u and u not in seen:
                seen.add(u)
                targets.append((None, u, None))

    if not targets:
        await event.respond(font3("❌ No hosted bots for this owner — "
                                  "host the bots first."))
        return

    status = await event.respond(font3(
        f"🚪 REMOVE ALL — {len(targets)} bots will leave the group..."))
    removed = 0
    gone = 0
    errors = []

    async def leave_one(idx, tup):
        bid, uname, ptb = tup
        handle = f"@{uname}" if uname else str(bid)
        try:
            if ptb is not None:
                # bot khud apne aap chala jata hai — koi admin right nahi,
                # aur har bot ka apna token hai (parallel safe, no floods)
                await ptb.leave_chat(chat_id)
                return handle, "removed"
            # fallback: userbot se (is ke liye userbot admin hona chahiye)
            ent = await inst.client.get_entity(handle)
            try:
                p = await inst.client.get_permissions(chat_id, ent)
            except Exception:
                p = None
            if p is None:
                return handle, "gone"
            if p and p.is_admin:
                await inst.client(EditAdminRequest(
                    channel=chat_id, user_id=ent,
                    admin_rights=ChatAdminRights(), rank=""))
                await asyncio.sleep(0.8)
            await inst.client.kick_participant(chat_id, ent)
            return handle, "removed"
        except FloodWaitError as e:
            secs = getattr(e, "seconds", 5)
            return handle, f"flood|{secs}"
        except Exception as e:
            low = str(e).lower()
            if "not a participant" in low or "chat not found" in low \
                    or "user is not a participant" in low:
                return handle, "gone"
            return handle, f"err|{str(e)[:60]}"

    for handle, kind in await asyncio.gather(
            *(leave_one(i, t) for i, t in enumerate(targets, 1))):
        if kind == "removed":
            removed += 1
        elif kind == "gone":
            gone += 1
        elif kind.startswith("flood"):
            errors.append(f"⏳ {handle}: flood — try again later")
        else:
            errors.append(f"❌ {handle}: {kind.split('|', 1)[1]}")

    parts = [f"✅ **Removed: {removed}**"]
    if gone:
        parts.append(f"⚪ Already out: {gone}")
    if errors:
        parts.append("\n".join(errors[:5]))
    try:
        await status.edit(font3("\n".join(parts)))
    except Exception:
        await event.respond(font3("\n".join(parts)))


async def cmd_givebheek(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to user's message with `!givebheek` to give bot access")
        return
    reply = await event.get_reply_message()
    user = await reply.get_sender()
    inst.state.give_access(user.id)
    await event.respond(
        f"✅ Access granted to {user.first_name}!\nNow they can use all bot commands in any group.")


async def cmd_setbots(inst, event):
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond(f"Usage: `!setbots @bot1,@bot2`\nCurrent: {', '.join(_bots_for(inst)) or 'none'}")
        return
    inst.state.saved_bots = [b.strip() for b in parts[1].replace(",", " ").split() if b.strip()]
    inst.state.save()
    await event.respond(f"✅ Saved bots updated: {', '.join(inst.state.saved_bots)}")


async def _tenant_bot_objs(inst):
    """Live hosted-bot objects for this owner: [(bot_id, username, ptb_bot)]."""
    return await _tenant_bot_objs_for_owner(inst.owner_id)


async def _tenant_bot_objs_for_owner(owner_id):
    """Live hosted-bot objects for any owner: [(bot_id, username, ptb_bot)].

    owner_id == 0 is special: EVERY hosted bot on the platform (all
    owners/tenants), used by "!deployall <ALL_code>".
    """
    out = []
    try:
        from hosted_bots import core as hb_core
        bots = hb_core.all_owned_bots() if owner_id == 0 \
            else (hb_core.tenant_bots(owner_id) or [])
        for b in bots:
            bid = hb_core.safe_bot_id(b)
            uname = hb_core.safe_bot_username(b)
            if bid:
                out.append((bid, uname, b))
    except Exception:
        pass
    return out


async def _bot_promote_bot(ptb_bot, chat_id, target_id):
    """One hosted bot promotes a sibling via Bot API (works when the
    userbot itself has no promote rights but a hosted bot is admin)."""
    from telegram.error import TelegramError
    try:
        await ptb_bot.promote_chat_member(
            chat_id=chat_id, user_id=target_id,
            can_delete_messages=True, can_restrict_members=True,
            can_invite_users=True, can_pin_messages=True,
            can_promote_members=True)
        return True
    except TelegramError:
        return False
    except Exception:
        return False


async def cmd_deployall(inst, event):
    """!deployall [code] — add EVERY hosted bot to this group and make
    them all admin (bots promote each other in background if the userbot
    can't), then verify each with the worker.

    With a GC Deploy ``code`` (generated by the platform owner), this
    deploys the bots of the user the code was issued for — not the
    sender's own bots. The target user is never notified.
    """
    if not (event.is_group or event.is_channel):
        await event.respond(font3("❌ Only works in groups!"))
        return
    chat_id = event.chat_id
    parts = event.text.strip().split()
    code = parts[1].upper() if len(parts) > 1 else None

    bots = None
    code_used = False
    if code:
        from modules.deploycodes import lookup_deploy_code, consume_deploy_code
        entry = lookup_deploy_code(code)
        if entry is None:
            await event.respond(font3("❌ GC Deploy code invalid or expired — "
                                      "ask the operator for a fresh one."))
            return
        target_owner = entry["owner_id"]
        bots = await _tenant_bot_objs_for_owner(target_owner)
        code_used = True
        if not bots:
            await event.respond(font3(
                "❌ No hosted bots are available for that deploy code "
                "right now. The code stays valid — jab bot host hoga, "
                "tab deploy karo."))
            return
    if bots is None:
        bots = await _tenant_bot_objs(inst)
    if not bots and not code_used:
        # fallback: saved usernames (no live PTB objects)
        saved = [u for u in _bots_for(inst) if u]
        if not saved:
            await event.respond(font3("❌ No hosted bots found. Host a bot first."))
            return
        bots = [(None, u.lstrip("@"), None) for u in saved]
    if not bots:
        await event.respond(font3("❌ No hosted bots found. Host a bot first."))
        return

    status = await event.respond(font3(f"🚀 DEPLOY ALL — {len(bots)} bots..."))
    results = {"added": [], "promoted": [], "already": [], "errors": []}

    # --- phase 1: add (concurrent, paced to dodge floods) ---
    can_add = False
    try:
        get_me = getattr(inst.client, "get_me", None)
        me = await get_me() if get_me is not None else "me"
        me_perms = await inst.client.get_permissions(chat_id, me)
        is_admin = bool(getattr(me_perms, "is_admin", False)
                        or getattr(me_perms, "is_creator", False)
                        or getattr(me_perms, "status", None)
                        in ("administrator", "creator"))
        can_add = bool(is_admin and (
            getattr(me_perms, "invite_users", False)
            or getattr(me_perms, "can_invite_users", False)))
        can_promote = bool(is_admin and (
            getattr(me_perms, "add_admins", False)
            or getattr(me_perms, "can_promote_members", False)
            or getattr(me_perms, "is_creator", False)))
    except Exception:
        can_promote = False
    if not can_add:
        await status.edit(font3("⚠️ I need the **add members** admin right in this group."))
        return
    if code_used:
        # everything above checked out — only now burn a use
        from modules.deploycodes import consume_deploy_code
        consume_deploy_code(code)

    async def add_one(idx, tup):
        bid, uname, _ptb = tup
        handle = f"@{uname}" if uname else str(bid)
        try:
            ent = await inst.client.get_entity(handle)
            try:
                p = await inst.client.get_permissions(chat_id, ent)
                if p and p.is_admin:
                    return handle, ent, "already"
            except Exception:
                pass
            await inst.client(InviteToChannelRequest(channel=chat_id, users=[ent]))
            return handle, ent, "added"
        except FloodWaitError as e:
            # don't block — record and move on; retry later
            secs = getattr(e, "seconds", 5)
            return handle, None, f"flood|{secs}"
        except Exception as e:
            return handle, None, f"err|{str(e)[:40]}"

    done = await _run_limited((add_one(i, t) for i, t in enumerate(bots, 1)),
                              limit=4, pace=0.5)
    added_ids = []
    flood_retry = []
    for handle, ent, kind in done:
        if kind == "added":
            added_ids.append(ent)
            results["added"].append(handle)
        elif kind == "already":
            added_ids.append(ent)
            results["already"].append(handle)
        elif kind.startswith("flood"):
            flood_retry.append((handle, _tup_for(bots, handle)))
        else:
            results["errors"].append(f"❌ {handle}: "
                                     f"{kind.split('|', 1)[1]}")

    # --- flood retry: thoda udaar, dobara (sirf jo flood hue) ---
    if flood_retry:
        await status.edit(font3(
            f"⏳ {len(flood_retry)} bot(s) hit a flood wait — waiting and retrying..."))
        await asyncio.sleep(3)
        still_flood = []
        for handle, tup in flood_retry:
            _bid, _uname, _ptb = tup
            try:
                ent = await inst.client.get_entity(handle)
                await inst.client(InviteToChannelRequest(
                    channel=chat_id, users=[ent]))
                added_ids.append(ent)
                results["added"].append(handle)
            except FloodWaitError:
                still_flood.append(handle)
            except Exception:
                still_flood.append(handle)
            await asyncio.sleep(1.5)
        for handle in still_flood:
            results["errors"].append(f"❌ {handle}: flood")

    # --- phase 2: promote (concurrent too) ---
    try:
        await status.edit(font3(
            f"🛡️ Granting admin ({len(added_ids)} bots)..."))
    except Exception:
        pass
    if can_promote:
        async def promote_one(ent):
            handle = (f"@{getattr(ent, 'username', None)}"
                      if getattr(ent, "username", None) else str(ent.id))
            return handle, await _promote(inst, chat_id, ent, handle, results)

        for handle, ok in await _run_limited(
                (promote_one(e) for e in added_ids), limit=4, pace=0.4):
            if not ok:
                results["errors"].append(f"❌ {handle}: promote failed")
    else:
        # koi hosted bot jo already admin hai wo baaki ko promote kar dega
        admin_bot = None
        for bid, _u, ptb in bots:
            if ptb is None:
                continue
            try:
                p = await inst.client.get_permissions(chat_id, bid)
                if p and p.is_admin:
                    admin_bot = ptb
                    break
            except Exception:
                continue
        if admin_bot is None:
            results["errors"].append("❌ No admin bot available — promote skipped (a bot cannot grant itself admin)")
        else:
            async def botpromote(ent):
                handle = (f"@{getattr(ent, 'username', None)}"
                          if getattr(ent, "username", None) else str(ent.id))
                try:
                    p = await inst.client.get_permissions(chat_id, ent)
                    if p and p.is_admin:
                        results["already"].append(handle)
                        return
                except Exception:
                    pass
                if await _bot_promote_bot(admin_bot, chat_id, ent.id):
                    results["promoted"].append(f"🎉 {handle}")
                else:
                    results["errors"].append(f"❌ {handle}: bot-promote failed")

            await asyncio.gather(*(botpromote(e) for e in added_ids))

    # --- phase 3: worker verify (reconnectbot style) ---
    verified = 0
    try:
        import httpx
        worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
        worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
        if worker_url and worker_token:
            async with httpx.AsyncClient(timeout=8, follow_redirects=True) as c:
                async def verify_one(bid):
                    try:
                        r = await c.post(worker_url, json={
                            'group_id': str(chat_id),
                            'chat_title': str(getattr(event.chat, 'title', '') or chat_id),
                            'user_id': str(bid)},
                            headers={'X-Supreme-Token': worker_token})
                        return r.status_code == 200
                    except Exception:
                        return False

                oks = await asyncio.gather(*(verify_one(bid) for bid, _u, _p in bots))
                verified = sum(1 for ok in oks if ok)
    except Exception:
        pass

    t = font3("🚀 DEPLOY COMPLETE") + "\n\n"
    if results["added"]:
        t += font3(f"Added ({len(results['added'])}): ") + ", ".join(results["added"][:8]) + "\n"
    if results["promoted"]:
        t += font3(f"Promoted ({len(results['promoted'])}): ") + ", ".join(results["promoted"][:8]) + "\n"
    if results["already"]:
        t += font3(f"Already admin ({len(results['already'])}): ") + ", ".join(results["already"][:8]) + "\n"
    if verified:
        t += font3(f"✅ Worker verified: {verified}/{len(bots)}") + "\n"
    if results["errors"]:
        t += font3(f"Errors ({len(results['errors'])}): ") + "\n".join(results["errors"][:3]) + "\n"
    try:
        await status.edit(t)
    except Exception:
        await event.respond(t)


async def cmd_connectos(inst, event):
    if not (event.is_group or event.is_channel):
        await event.respond("❌ Only works in groups!")
        return
    import os
    import httpx
    worker_username = getattr(config, 'SUPREME_AI_BOT_USERNAME', 'Teamsupreme_bot').lstrip('@')
    # Lenient check — try numeric ID first, don't hard-fail if lookup fails
    try:
        worker_id = None
        ids = getattr(config, 'SUPREME_NETWORK_IDS', []) or []
        if ids:
            worker_id = int(str(ids[0]).strip())
        if worker_id is None:
            ent = await inst.client.get_entity(f"@{worker_username}")
            worker_id = ent.id
        if worker_id:
            await inst.client.get_permissions(event.chat_id, worker_id)
    except Exception:
        pass  # don't block — let API decide connected status
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    if not worker_url or not worker_token:
        await event.respond(f"⚠️ @{worker_username} ɪꜱ ᴘʀᴇꜱᴇɴᴛ\nʙᴜᴛ ᴡᴏʀᴋᴇʀ ᴀᴘɪ ɴᴏᴛ ᴄᴏɴꜰɪɢᴜʀᴇᴅ!")
        return
    try:
        url = worker_url.replace('verify-join', 'connectos').rstrip('/')
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.get(url, params={'group_id': str(event.chat_id)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                d = r.json()
                if d.get('connected'):
                    ts = d.get('connected_at', 0)
                    from datetime import datetime
                    dt = datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S') if ts else 'Unknown'
                    await event.respond(
                        f"✅ ᴄᴏɴɴᴇᴄᴛᴇᴅ\n worker: @{worker_username}\n since: {dt}\n\n"
                        f"Re-verify: `!reconnectos` (userbot) / `!reconnectbot` (bots)"
                    )
                    return
                await event.respond(f"⏳ ᴡᴏʀᴋᴇʀ ᴘʀᴇꜱᴇɴᴛ, ɴᴏᴛ ᴄᴏɴɴᴇᴄᴛᴇᴅ\n @{worker_username} ɪꜱ ɪɴ ɢʀᴏᴜᴘ ʙᴜᴛ ɴᴏᴛ ᴠᴇʀɪꜰɪᴇᴅ!\nRun `!reconnectos` to verify.")
                return
            await event.respond(f"❌ ᴀᴘɪ ᴇʀʀᴏʀ {r.status_code}")
    except Exception as e:
        await event.respond(f"❌ ʀᴇǫᴜᴇꜱᴛ ꜰᴀɪʟᴇᴅ: {e}")


async def cb_reconnectos(inst, event, data):
    await event.answer("Re-verifying userbot...")
    gid = data.split(":", 1)[1]
    import os
    import httpx
    from config import config
    chat_title = getattr(event.chat, 'title', None) or gid
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    user_id = inst.me_id
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(user_id)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                await event.edit(f"✅ Userbot re-verified!\nGroup: {chat_title}\nUser: {user_id}")
            else:
                await event.edit(f"❌ Worker: {r.status_code} {r.text[:200]}")
    except Exception as e:
        await event.edit(f"❌ {e.__class__.__name__}: {e}")


async def cmd_reconnectos(inst, event):
    if not (event.is_group or event.is_channel):
        await event.respond("❌ Only works in groups!")
        return
    import os
    import httpx
    from config import config
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    if not worker_url or not worker_token:
        await event.respond("⚠️ Worker API not configured!")
        return
    gid = str(event.chat_id)
    chat_title = getattr(event.chat, 'title', None) or gid
    user_id = inst.me_id
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(user_id)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                await event.respond(f"✅ Userbot re-verified!\nGroup: {chat_title}\nUser: {user_id}")
            else:
                await event.respond(f"❌ Worker: {r.status_code} {r.text[:200]}")
    except Exception as e:
        await event.respond(f"❌ {e.__class__.__name__}: {e}")


async def cmd_reconnectbot(inst, event):
    if not (event.is_group or event.is_channel):
        await event.respond("❌ Only works in groups!")
        return
    import os
    import httpx
    from config import config
    from hosted_bots import core as hb_core
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    if not worker_url or not worker_token:
        await event.respond("⚠️ Worker API not configured!")
        return
    gid = str(event.chat_id)
    chat_title = getattr(event.chat, 'title', None) or gid
    owner_id = inst.owner_id
    # Get hosted bots for this owner
    bots = hb_core.tenant_bots(owner_id) if hasattr(hb_core, 'tenant_bots') else []
    if not bots:
        # Fallback: try to get from BOT_OWNERS reverse lookup
        try:
            from hosted_bots.core import BOT_OWNERS
            bots = [bid for bid, oid in BOT_OWNERS.items() if oid == owner_id]
            # Convert to bot-like objects with .id
            if bots and isinstance(bots[0], int):
                # Already have IDs
                pass
            else:
                await event.respond("❌ No hosted bots found for this owner!")
                return
        except Exception:
            await event.respond("❌ No hosted bots found!")
            return
        # Direct IDs case
        success = 0
        for bot_id in bots:
            try:
                async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
                    r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(bot_id)}, headers={'X-Supreme-Token': worker_token})
                    if r.status_code == 200:
                        success += 1
            except Exception:
                pass
        if success:
            await event.respond(f"✅ Bot(s) re-verified!\nGroup: {chat_title}\nBots: {success}")
        else:
            await event.respond(f"❌ Failed to verify bots")
        return
    # Normal case: bots are Bot objects
    success = 0
    for bot in bots:
        try:
            bot_id = getattr(bot, 'id', None) or getattr(getattr(bot, 'bot', None), 'id', None)
            if not bot_id:
                continue
            async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
                r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(bot_id)}, headers={'X-Supreme-Token': worker_token})
                if r.status_code == 200:
                    success += 1
        except Exception:
            pass
    if success:
        await event.respond(f"✅ Bot(s) re-verified!\nGroup: {chat_title}\nBots: {success}")
    else:
        await event.respond(f"❌ Failed to verify bots")


async def cb_reconnectos_bot(inst, event, data):
    await event.answer("Re-verifying bot(s)...")
    gid = data.split(":", 1)[1]
    import os
    import httpx
    from config import config
    from hosted_bots import core as hb_core
    chat_title = getattr(event.chat, 'title', None) or gid
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    owner_id = inst.owner_id
    bots = hb_core.tenant_bots(owner_id) if hasattr(hb_core, 'tenant_bots') else []
    if not bots:
        try:
            from hosted_bots.core import BOT_OWNERS
            bots = [bid for bid, oid in BOT_OWNERS.items() if oid == owner_id]
            # Direct IDs
            success = 0
            for bot_id in bots:
                try:
                    async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
                        r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(bot_id)}, headers={'X-Supreme-Token': worker_token})
                        if r.status_code == 200:
                            success += 1
                except Exception:
                    pass
            if success:
                await event.edit(f"✅ Bot(s) re-verified!\nGroup: {chat_title}\nBots: {success}")
            else:
                await event.edit(f"❌ No hosted bots found")
            return
        except Exception as e:
            await event.edit(f"❌ {e.__class__.__name__}: {e}")
            return
    success = 0
    for bot in bots:
        try:
            bot_id = getattr(bot, 'id', None) or getattr(getattr(bot, 'bot', None), 'id', None)
            if not bot_id:
                continue
            async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
                r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(bot_id)}, headers={'X-Supreme-Token': worker_token})
                if r.status_code == 200:
                    success += 1
        except Exception:
            pass
    if success:
        await event.edit(f"✅ Bot(s) re-verified!\nGroup: {chat_title}\nBots: {success}")
    else:
        await event.edit(f"❌ Failed")


# ------------------------------------------------------------------ #
# !assemble — sab userbots ek group me join karo.
#   Public group:  !assemble  (ya chat me khade ho ke)
#   Private group: pehle !assemble → bot invite link mangega, phir
#                  !assemble <invite_link>
# ------------------------------------------------------------------ #
_ASSEMBLE_WAIT: dict = {}  # owner_id -> chat_id awaiting an invite link


async def _all_userbot_instances():
    try:
        from userbot_manager import INSTANCES
    except Exception:
        return []
    out = []
    for oid, oinst in list(INSTANCES.items()):
        if getattr(oinst, "client", None) is not None \
                and getattr(oinst, "_running", False):
            out.append((oid, oinst))
    return out


def _invite_hash(arg):
    """Extract the join-hash from a t.me invite link. Returns "" when the
    input does not look like an invite link at all."""
    link = (arg or "").strip()
    for pre in ("https://t.me/joinchat/", "http://t.me/joinchat/",
                "t.me/joinchat/", "https://t.me/+", "http://t.me/+", "t.me/+"):
        if link.lower().startswith(pre):
            link = link[len(pre):]
            break
    else:
        return ""
    link = link.split("?", 1)[0].strip()
    return link


async def _join_public(client, ident):
    """Join a public group/channel by username (or id). Each account
    resolves the entity ITSELF, so its own access_hash is used — sharing the
    caller's Channel entity breaks on other accounts (ACCES_HASH_INVALID)."""
    ent = await client.get_entity(ident)
    return await client(JoinChannelRequest(ent))


async def _join_link(client, hash_str):
    """Join a private group via its invite hash."""
    return await client(ImportChatInviteRequest(hash=hash_str))


async def _assemble_run(inst, event, joiner):
    """Try `joiner(client)` on every online userbot; return a summary with
    per-account error details so failures are actually debuggable."""
    pairs = await _all_userbot_instances()
    if not pairs:
        return "❌ Koi userbot online nahi — assemble nahi ho paya."

    async def _go(oid, oinst):
        me_name = getattr(oinst, "me_name", None) or f"user{oid}"
        try:
            await joiner(oinst.client)
            return ("ok", me_name)
        except asyncio.CancelledError:
            raise
        except UserAlreadyParticipantError:
            return ("ok", f"{me_name} (pehle se)")
        except FloodWaitError as e:
            await sleep_handle_flood(e, logger, f"ASMB:{oid}")
            try:
                await joiner(oinst.client)
                return ("ok", me_name)
            except UserAlreadyParticipantError:
                return ("ok", f"{me_name} (pehle se)")
            except Exception as e2:
                return ("fail", f"{me_name} ❌ {str(e2)[:60]}")
        except Exception as e:
            return ("fail", f"{me_name} ❌ {str(e)[:60]}")

    res = await _run_limited([_go(oid, oinst) for oid, oinst in pairs])
    ok_names = [name for st, name in res if st == "ok"]
    fails = [name for st, name in res if st != "ok"]
    lines = [f"✅ Assemble ho gaya — **{len(ok_names)}/{len(res)}** userbots."]
    if ok_names:
        lines.append("👥 " + ", ".join(ok_names[:12])
                     + (" …" if len(ok_names) > 12 else ""))
    if fails:
        lines.append("❌ " + "; ".join(ok for ok in fails[:3])
                     + (f" … aur {len(fails)-3}" if len(fails) > 3 else ""))
    return "\n".join(lines)


async def cmd_assemble(inst, event):
    """!assemble [invite_link] — sab userbots is group me le aao."""
    parts = (((event.text or "").strip()).split(None, 1))
    arg = parts[1].strip() if len(parts) > 1 else ""
    if arg:
        h = _invite_hash(arg)
        if not h:
            return await event.respond("❌ Ye invite link nahi hai — "
                                       "`https://t.me/+xxxx` ya "
                                       "`t.me/joinchat/xxxx` do.")
        _ASSEMBLE_WAIT.pop(inst.owner_id, None)
        await event.respond("🔗 Invite se join kiya jaa raha hai — thodi der...")
        try:
            summary = await _assemble_run(
                inst, event, lambda client: client(ImportChatInviteRequest(hash=h)))
        except Exception as e:
            return await event.respond(f"❌ Assemble fail: {str(e)[:120]}")
        return await event.respond(summary)
    try:
        chat = await inst.client.get_entity(event.chat_id)
    except Exception as e:
        return await event.respond(f"❌ Chat resolve nahi hua: {str(e)[:80]}")
    uname = getattr(chat, "username", None) or ""
    is_channel = (getattr(chat, "megagroup", False)
                  or getattr(chat, "broadcast", False))
    if uname and is_channel:
        title = getattr(chat, "title", None) or uname
        await event.respond(f"🌐 Public group `{title}` — sab join kar rahe hain...")
        try:
            summary = await _assemble_run(
                inst, event,
                lambda client, un=uname: _join_public(client, un))
        except Exception as e:
            return await event.respond(f"❌ Assemble fail: {str(e)[:120]}")
        return await event.respond(summary)
    _ASSEMBLE_WAIT[inst.owner_id] = event.chat_id
    return await event.respond(
        "🔒 Ye group **private** hai — invite link bhejo:\n"
        "`!assemble https://t.me/+xxxx`")


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    # Callback query handler for inline buttons (user sessions don't receive
    # bot callback updates, but guard anyway so it never crashes if they do)
    @client.on(events.CallbackQuery)
    async def _cb_handler(event):
        try:
            data = event.data.decode() if isinstance(event.data, bytes) else str(event.data)
        except Exception:
            return
        if not (data.startswith("reconnectos:") or data.startswith("reconnectos_bot:")):
            return
        sender = await event.get_sender()
        if not sender or getattr(sender, "id", None) != inst.owner_id:
            try:
                await event.answer("❌ Unauthorized", alert=True)
            except Exception:
                pass
            return
        try:
            if data.startswith("reconnectos:"):
                await cb_reconnectos(inst, event, data)
            elif data.startswith("reconnectos_bot:"):
                await cb_reconnectos_bot(inst, event, data)
        except Exception as e:
            logger.debug("connectos callback failed: %s", e)

    for name, func in [("add", cmd_add), ("removebots", cmd_removebots),
                       ("removeall", cmd_removeall),
                       ("givebheek", cmd_givebheek), ("setbots", cmd_setbots),
                       ("deployall", cmd_deployall), ("deploy", cmd_deployall),
                       ("connectos", cmd_connectos), ("reconnectos", cmd_reconnectos),
                       ("reconnectbot", cmd_reconnectbot), ("reconnectos_bot", cmd_reconnectbot),
                       ("assemble", cmd_assemble), ("asmb", cmd_assemble)]:
        await _h(pat(name), func)
