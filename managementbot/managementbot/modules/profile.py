"""Profile ops: !copy !normal/!restore !changename !changebio !groupname !groupbio."""
import asyncio
import logging
from pathlib import Path

from telethon import events, functions
from telethon.tl.functions.account import UpdateProfileRequest
from telethon.tl.functions.messages import EditChatAboutRequest
from telethon.tl.functions.photos import DeletePhotosRequest, UploadProfilePhotoRequest

from modules.helpers import edit_title, get_target_from_event, is_owner_event, pat, pat_args, run_owner_cmd

logger = logging.getLogger("supreme.profile")


async def _get_reply_user(inst, event):
    if not event.is_reply:
        return None
    reply = await event.get_reply_message()
    return await reply.get_sender()


async def _me_bio(inst):
    """Fetch the account's own bio/about if available."""
    try:
        full = await inst.client(functions.users.GetFullUserRequest(id="me"))
        return getattr(getattr(full, "full_user", None), "about", None)
    except Exception:
        return None


async def _target_bio(client, uid):
    try:
        full = await client(functions.users.GetFullUserRequest(id=uid))
        return getattr(getattr(full, "full_user", None), "about", None)
    except Exception:
        return None


async def _snapshot_original(inst):
    """Save the account's true profile (first/last name, bio, photo) ONCE —
    before any copy — so !normal/!restore can bring it all back."""
    if inst.state.original_name is not None:
        return
    me = await inst.client.get_me()
    inst.state.original_name = me.first_name
    inst.state.original_last_name = me.last_name
    inst.state.original_bio = await _me_bio(inst)
    inst.state.original_had_photo = False
    inst.state.original_photo_path = None
    try:
        photos = await inst.client.get_profile_photos("me", limit=1)
        if photos:
            inst.state.original_had_photo = True
            p = photos[0]
            path = inst.temp_dir / "original_photo.jpg"
            await inst.client.download_media(p, file=str(path))
            if path.exists():
                inst.state.original_photo_path = str(path)
    except Exception as exc:
        logger.warning("original profile photo snapshot failed: %s", exc)
    inst.state.save()


async def _remove_all_photos(client):
    photos = await client.get_profile_photos("me")
    if photos:
        await client(DeletePhotosRequest(id=photos))


async def _apply_photo(client, source_uid, tmp_dir):
    """Copy the target's first photo; if the target has NO photo, remove ours."""
    photos = await client.get_profile_photos(source_uid, limit=1)
    if not photos:
        await _remove_all_photos(client)
        return False
    try:
        photo_path = tmp_dir / f"copy_{source_uid}.jpg"
        await client.download_media(photos[0], file=str(photo_path))
        uploaded = await client.upload_file(str(photo_path))
        try:
            photo_path.unlink()
        except OSError:
            pass
        await client(UploadProfilePhotoRequest(file=uploaded))
        return True
    finally:
        pass


async def _retry_steps(steps, tries=3):
    """Run each (name, coroutine-factory) step up to `tries` times. Returns
    the list of step NAMES that still failed after all attempts."""
    pending = list(steps)
    for attempt in range(tries):
        if not pending:
            break
        if attempt:
            await asyncio.sleep(0.5)
        still = []
        for name, factory in pending:
            try:
                await factory()
            except Exception as e:
                logger.debug("profile step %s attempt %d failed: %s", name, attempt + 1, e)
                still.append((name, factory))
        pending = still
    return [n for n, _ in pending]


async def cmd_copy(inst, event):
    """!copy — copy a user's profile (first/last name, bio, photo). If the
    target has no photo, our profile photo is removed. Retries leftover work
    up to 3 times. Use !normal / !restore to put everything back."""
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ User not found. Reply to a message.")
        return
    try:
        await _snapshot_original(inst)
        full = await inst.client.get_entity(user.id)
        target_name = full.first_name or "User"
        target_last = full.last_name or ""
        target_bio = await _target_bio(inst.client, user.id)
        try:
            target_has_photo = bool(await inst.client.get_profile_photos(user.id, limit=1))
        except Exception:
            target_has_photo = False

        steps = [
            ("name", _mk_step_name(inst.client, target_name, target_last)),
            ("bio", _mk_step_bio(inst.client, target_bio)),
            ("photo", _mk_step_photo(inst.client, user.id, inst.temp_dir)),
        ]
        failed = await _retry_steps(steps, tries=3)

        inst.state.copied_mode[event.chat_id] = {
            "name": target_name, "has_photo": target_has_photo}
        inst.state.save()

        if failed:
            await event.respond(
                f"⚠️ Copied profile (3 tries) — leftovers: {', '.join(failed)}")
        else:
            pfp_note = "" if target_has_photo else "\n🚫 Target had no photo — so our pfp was removed."
            await event.respond(
                f"✅ Copied profile!\n📝 Name: {target_name}{pfp_note}\n\n"
                "`!normal` / `!restore` will bring your profile back.")
    except Exception as e:
        await event.respond(f"❌ Error: {str(e)}")


def _mk_step_name(client, first, last):
    async def _do():
        await client(UpdateProfileRequest(first_name=first, last_name=last))
    return _do


def _mk_step_bio(client, bio):
    async def _do():
        await client(UpdateProfileRequest(about=bio or ""))
    return _do


def _mk_step_photo(client, source_uid, tmp_dir):
    async def _do():
        await _apply_photo(client, source_uid, tmp_dir)
    return _do


async def cmd_normal(inst, event):
    """!normal / !restore — bring back the real profile saved before !copy:
    name, bio, and the actual photo (or remove the photo if there wasn't one).
    Retries leftover work up to 3 times."""
    try:
        if inst.state.original_name is None:
            await event.respond("❌ No original profile saved (`!copy` first).")
            return

        first = getattr(inst.state, "original_name", None) or ""
        last = getattr(inst.state, "original_last_name", None) or ""
        bio = getattr(inst.state, "original_bio", None) or ""
        had_photo = bool(getattr(inst.state, "original_had_photo", False))
        photo_path = getattr(inst.state, "original_photo_path", None)

        steps = [
            ("name", _mk_step_name(inst.client, first, last)),
            ("bio", _mk_step_bio(inst.client, bio)),
            ("photo", _mk_restore_photo(inst.client, had_photo,
                                        photo_path if had_photo else None)),
        ]
        failed = await _retry_steps(steps, tries=3)

        inst.state.copied_mode.pop(event.chat_id, None)
        inst.state.save()

        if failed:
            await event.respond(
                f"⚠️ Profile restore — ye cheeze 3 tries me reh gyi: {', '.join(failed)}")
        else:
            await event.respond(
                f"✅ Profile restored!\n"
                f"📝 Name: {first or '(none)'}\n"
                f"🖼️ Photo: {'restored' if had_photo and photo_path else 'cleared'}\n"
                "📖 Bio: restored")
    except Exception as e:
        await event.respond(f"❌ Error: {str(e)}")


def _mk_restore_photo(client, had_photo, photo_path):
    async def _do():
        if not had_photo or not photo_path:
            await _remove_all_photos(client)
            return
        if not Path(photo_path).is_file():
            raise FileNotFoundError("original profile photo snapshot is missing")
        await _remove_all_photos(client)
        uploaded = await client.upload_file(photo_path)
        await client(UploadProfilePhotoRequest(file=uploaded))
    return _do


async def cmd_changename(inst, event):
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond("Usage: `!changename <name>`")
        return
    try:
        await inst.client(UpdateProfileRequest(first_name=parts[1]))
        await event.respond("✅ Name changed.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_changebio(inst, event):
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond("Usage: `!changebio <bio>`")
        return
    try:
        await inst.client(UpdateProfileRequest(about=parts[1]))
        await event.respond("✅ Bio updated.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_groupname(inst, event):
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond("Usage: `!groupname <name>`")
        return
    try:
        await edit_title(inst.client, event.chat_id, parts[1])
        await event.respond("✅ Group name changed.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_groupbio(inst, event):
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond("Usage: `!groupbio <bio>`")
        return
    try:
        await inst.client(EditChatAboutRequest(chat_id=event.chat_id, about=parts[1]))
        await event.respond("✅ Group bio updated.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


# ---------------------------------------------------------------------- #
# group name: set / loop / stop + lock
# ---------------------------------------------------------------------- #
async def _set_group_photo(client, chat_id, file_path):
    from telethon.tl.functions.channels import EditPhotoRequest
    from telethon.tl.functions.messages import EditChatPhotoRequest
    from telethon.tl.types import InputChatUploadedPhoto
    try:
        chat = await client.get_entity(chat_id)
    except Exception:
        chat = None
    uploaded = await client.upload_file(file_path)
    pic = InputChatUploadedPhoto(file=uploaded)
    if chat is not None and (getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False)):
        await client(EditPhotoRequest(channel=chat_id, photo=pic))
    else:
        await client(EditChatPhotoRequest(chat_id=chat_id, photo=pic))


async def _gcname_task(inst, chat_id, names):
    delay = inst.state.delays.get("gcname", 1.0)
    my_token = object()
    inst.state.gcname_tokens[chat_id] = my_token
    i = 0
    try:
        while inst.state.gcname_tokens.get(chat_id) is my_token:
            name = names[i % len(names)]
            try:
                chat = await inst.client.get_entity(chat_id)
                current = getattr(chat, "title", None)
                if current != name:
                    await edit_title(inst.client, chat_id, name)
                i += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(delay)
    finally:
        if inst.state.gcname_tokens.get(chat_id) is my_token:
            inst.state.gcname_tokens.pop(chat_id, None)


async def cmd_setgcname(inst, event):
    """!setgcname <name> — one-shot group rename."""
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond("Usage: `!setgcname <name>`")
        return
    try:
        await edit_title(inst.client, event.chat_id, parts[1])
        await event.respond("✅ Group name changed.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_loopgcname(inst, event):
    """!loopgcname <name1, name2> — rotate group names."""
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond("Usage: `!loopgcname <n1>, <n2>, ...`")
        return
    names = [n.strip() for n in parts[1].split(",") if n.strip()]
    if not names:
        await event.respond("❌ Give at least one name.")
        return
    inst.state.gc_names[event.chat_id] = names
    inst.state.save()
    inst.tasks.start(_gcname_task(inst, event.chat_id, names),
                     event.chat_id, "gcname")
    await event.respond(f"🔁 GCNAME LOOP ON ({len(names)} names) — `!stopgcname` to stop.")


async def cmd_stopgcname(inst, event):
    inst.state.gcname_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "gcname")
    inst.state.gc_names.pop(event.chat_id, None)
    inst.state.save()
    await event.respond("✅ GCNAME STOPPED")


# ---------------------------------------------------------------------- #
# group profile photo: set / loop / stop + lock
# ---------------------------------------------------------------------- #
async def _gcpfp_task(inst, chat_id):
    delay = inst.state.delays.get("gcpfp", 1.0)
    my_token = object()
    inst.state.gcpfp_tokens[chat_id] = my_token
    i = 0
    try:
        while inst.state.gcpfp_tokens.get(chat_id) is my_token:
            paths = inst.state.gcpfp_history.get(chat_id, [])
            if not paths:
                break
            path = paths[i % len(paths)]
            try:
                await _set_group_photo(inst.client, chat_id, path)
                i += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(delay)
    finally:
        if inst.state.gcpfp_tokens.get(chat_id) is my_token:
            inst.state.gcpfp_tokens.pop(chat_id, None)


async def cmd_setgcpfp(inst, event):
    """!setgcpfp — reply to a photo to set it as the group profile photo."""
    if not event.is_reply:
        await event.respond("❌ Reply to a photo to set it.")
        return
    reply = await event.get_reply_message()
    if not getattr(reply, "media", None):
        await event.respond("❌ Reply to a photo (sticker/gif/video won't work here).")
        return
    ext = ".jpg"
    if getattr(reply, "video", None):
        ext = ".mp4"
    elif getattr(reply, "sticker", None):
        ext = ".webp"
    try:
        pool_dir = inst.temp_dir / "gcpfp"
        pool_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pool_dir = inst.temp_dir
    path = pool_dir / f"gcpfp_{event.chat_id}{ext}"
    try:
        await inst.client.download_media(reply, file=str(path))
    except Exception as e:
        await event.respond(f"❌ Download failed: {e}")
        return
    try:
        await _set_group_photo(inst.client, event.chat_id, str(path))
    except Exception as e:
        await event.respond(f"❌ Set failed: {str(e)[:100]}")
        return
    inst.state.gcpfp_history.setdefault(event.chat_id, []).append(str(path))
    while len(inst.state.gcpfp_history[event.chat_id]) > 10:
        inst.state.gcpfp_history[event.chat_id].pop(0)
    inst.state.save()
    await event.respond("✅ Group profile photo updated!")


async def cmd_loopgcpfp(inst, event):
    """!loopgcpfp — rotate stored group profile photos from history."""
    hist = inst.state.gcpfp_history.get(event.chat_id, [])
    if not hist:
        await event.respond("❌ No photo history in this chat — `!setgcpfp` first.")
        return
    inst.tasks.start(_gcpfp_task(inst, event.chat_id),
                     event.chat_id, "gcpfp")
    await event.respond(f"🔁 GCPFP LOOP ON ({len(hist)} photos) — `!stopgcpfp` to stop.")


async def cmd_stopgcpfp(inst, event):
    inst.state.gcpfp_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "gcpfp")
    await event.respond("✅ GCPFP STOPPED")


# ---------------------------------------------------------------------- #
# lock group name / pfp — auto-revert external changes
# ---------------------------------------------------------------------- #
async def _lockname_task(inst, chat_id):
    locked = inst.state.lock_gc_name.get(chat_id)
    if not locked:
        return
    my_token = object()
    inst.state.lockname_tokens[chat_id] = my_token
    try:
        while inst.state.lockname_tokens.get(chat_id) is my_token:
            try:
                chat = await inst.client.get_entity(chat_id)
                current = getattr(chat, "title", None)
                if locked and current != locked:
                    await edit_title(inst.client, chat_id, locked)
                await asyncio.sleep(12.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(12.0)
    finally:
        if inst.state.lockname_tokens.get(chat_id) is my_token:
            inst.state.lockname_tokens.pop(chat_id, None)


async def _lockpfp_task(inst, chat_id):
    """Best-effort: if the group pfp is changed by someone else, revert it
    using the locally stored file from the time lock was activated."""
    path = inst.state.lock_gc_pfp.get(chat_id)
    if not path:
        return
    my_token = object()
    inst.state.lockpfp_tokens[chat_id] = my_token
    if not hasattr(inst, "_pfn_expected"):
        inst._pfn_expected = {}
    try:
        photos = await inst.client.get_profile_photos(chat_id, limit=1)
        inst._pfn_expected[chat_id] = photos[0].id if photos else None
    except Exception:
        inst._pfn_expected[chat_id] = None
    try:
        while inst.state.lockpfp_tokens.get(chat_id) is my_token:
            try:
                photos = await inst.client.get_profile_photos(chat_id, limit=1)
                current = photos[0].id if photos else None
                expected = inst._pfn_expected.get(chat_id)
                if expected is not None and current != expected:
                    try:
                        await _set_group_photo(inst.client, chat_id, path)
                        new_p = await inst.client.get_profile_photos(chat_id, limit=1)
                        inst._pfn_expected[chat_id] = new_p[0].id if new_p else expected
                    except Exception:
                        pass
                elif expected is None and current is not None:
                    inst._pfn_expected[chat_id] = current
                await asyncio.sleep(20.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(20.0)
    finally:
        if inst.state.lockpfp_tokens.get(chat_id) is my_token:
            inst.state.lockpfp_tokens.pop(chat_id, None)


async def cmd_lockname(inst, event):
    """!lockname — lock the current group title (auto-revert external changes)."""
    if not (event.is_group or event.is_channel):
        await event.respond("❌ Group only.")
        return
    try:
        chat = await inst.client.get_entity(event.chat_id)
        title = getattr(chat, "title", None)
    except Exception:
        title = None
    if not title:
        await event.respond("❌ Could not read the current title.")
        return
    inst.state.lock_gc_name[event.chat_id] = title
    inst.state.save()
    inst.tasks.start(_lockname_task(inst, event.chat_id),
                     event.chat_id, "lockname")
    await event.respond(f"🔒 NAME LOCK ON: `{title}` — `!unlockname` to stop.")


async def cmd_unlockname(inst, event):
    inst.state.lock_gc_name.pop(event.chat_id, None)
    inst.state.lockname_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "lockname")
    inst.state.save()
    await event.respond("🔓 NAME LOCK OFF")


async def cmd_lockpfp(inst, event):
    """!lockpfp — lock the current group profile photo (auto-revert)."""
    if not (event.is_group or event.is_channel):
        await event.respond("❌ Group only.")
        return
    try:
        photos = await inst.client.get_profile_photos(event.chat_id, limit=1)
    except Exception:
        photos = []
    if not photos:
        await event.respond("❌ This chat has no profile photo to lock.")
        return
    try:
        pool_dir = inst.temp_dir / "gcpfp_lock"
        pool_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pool_dir = inst.temp_dir
    path = pool_dir / f"lock_{event.chat_id}.jpg"
    try:
        await inst.client.download_media(photos[0], file=str(path))
    except Exception as e:
        await event.respond(f"❌ Download failed: {e}")
        return
    inst.state.lock_gc_pfp[event.chat_id] = str(path)
    inst.state.save()
    inst.tasks.start(_lockpfp_task(inst, event.chat_id),
                     event.chat_id, "lockpfp")
    await event.respond("🔒 PFP LOCK ON — `!unlockpfp` to stop.")


async def cmd_unlockpfp(inst, event):
    inst.state.lock_gc_pfp.pop(event.chat_id, None)
    inst.state.lockpfp_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "lockpfp")
    if hasattr(inst, "_pfn_expected"):
        inst._pfn_expected.pop(event.chat_id, None)
    inst.state.save()
    await event.respond("🔓 PFP LOCK OFF")


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    for name, func in [
        ("copy", cmd_copy),
        ("normal", cmd_normal), ("restore", cmd_normal),
        ("changename", cmd_changename), ("changebio", cmd_changebio),
        ("groupname", cmd_groupname), ("groupbio", cmd_groupbio),
        ("setgcname", cmd_setgcname), ("loopgcname", cmd_loopgcname),
        ("stopgcname", cmd_stopgcname),
        ("setgcpfp", cmd_setgcpfp), ("loopgcpfp", cmd_loopgcpfp),
        ("stopgcpfp", cmd_stopgcpfp),
        ("lockname", cmd_lockname), ("unlockname", cmd_unlockname),
        ("lockpfp", cmd_lockpfp), ("unlockpfp", cmd_unlockpfp),
    ]:
        await _h(pat(name), func)
