"""Supreme Network coordination.

The platform recognises the official Team Supreme bots (worker.js AI bot
etc.) so every Supreme OS piece — userbot accounts and hosted bots — works
WITH the network instead of against it:

  * Premium users only: Supreme bots are never targeted by raids, spam,
    moderation, reactions or reply loops (protection).
  * Free Trial & Premium: when a userbot/hosted bot enters a group, the
    main AI bot (@Teamsupreme_bot) is invited so the group always has AI.

AI on hosted bots is Premium-only; trial users are redirected to the main
Supreme AI bot instead of running local AI.
"""
from config import config
from logger import get_logger

logger = get_logger("supreme.coord")

AI_BOT_ID = 8901105925
AI_BOT_USERNAME = "Teamsupreme_bot"
AI_BOT_LINK = f"https://t.me/{AI_BOT_USERNAME}"


def supreme_network_ids() -> set:
    ids = set()
    for raw in config.SUPREME_NETWORK_IDS:
        try:
            ids.add(int(raw))
        except (ValueError, TypeError):
            continue
    ids.add(AI_BOT_ID)          # always keep the main AI bot protected
    return ids


def is_supreme_network(user_id) -> bool:
    """Is this Telegram user one of the official Supreme network bots?"""
    if user_id is None:
        return False
    try:
        return int(user_id) in supreme_network_ids()
    except (ValueError, TypeError):
        return False


def coordination_enabled(db, owner_id: int) -> bool:
    """Coordination (protection of Supreme bots) is a Premium feature."""
    import tiers
    return tiers.is_premium(db, owner_id)


def is_protected(db, owner_id: int, target_id) -> bool:
    """A premium user must never act against a Supreme network bot."""
    if not coordination_enabled(db, owner_id):
        return False
    return is_supreme_network(target_id)


def ai_group_invite_link(chat_id=None) -> str:
    """Deep link that adds the main Supreme AI bot to a group."""
    if chat_id:
        return f"{AI_BOT_LINK}?startgroup={chat_id}"
    return f"{AI_BOT_LINK}?startgroup=ai"


def ai_redirect_text() -> str:
    return (
        "⭐ **AI is a Premium feature.**\n\n"
        f"Chat with our main AI right here — {AI_BOT_LINK}\n\n"
        f"Owner premium ke saath ye bot group me aapka AI handle karega."
    )


def supreme_invite_message(chat_name: str = "") -> str:
    name = f" in `{chat_name}`" if chat_name else ""
    return (
        f"🤖 **Team Supreme AI joined{name}!**\n"
        f"Premium AI aur automation ke liye {AI_BOT_LINK} group me add "
        "kar diya gaya hai. Ab yahan se hi AI chalao!"
    )


# ---------------------------------------------------------------------- #
# Telethon (userbot) side: actually invite the AI bot into a group
# ---------------------------------------------------------------------- #
async def userbot_invite_supreme_ai(client, chat_id, owner_id, db) -> bool:
    """Invite @Teamsupreme_bot into a group via the userbot account.

    Works when the userbot has permission to add members (or owns the
    group). On failure a polite invite-deep-link message is sent instead.
    Returns True when the bot was actually added.
    """
    try:
        from telethon.tl.functions.messages import AddChatUserRequest
        from telethon.tl.functions.channels import InviteToChannelRequest

        supreme_entity = await client.get_entity(AI_BOT_USERNAME)
        if not supreme_entity:
            return False

        from telethon.tl.types import Channel, Chat
        chat = await client.get_entity(chat_id)
        if isinstance(chat, (Channel, Chat)) and getattr(chat, "megagroup", False):
            await client(InviteToChannelRequest(chat_id, [supreme_entity]))
        else:
            await client(AddChatUserRequest(chat_id, supreme_entity, fwd_limit=0))
        logger.info("coord USER:%s invited AI bot to chat %s", owner_id, chat_id)
        return True
    except Exception as e:
        # No permission / restricted group: fall back to the deep link.
        logger.debug("coord USER:%s invite failed chat %s: %s",
                     owner_id, chat_id, type(e).__name__)
        try:
            await client.send_message(
                chat_id,
                f"Join our AI: {ai_group_invite_link(chat_id)}",
            )
        except Exception:
            pass
        return False


async def userbot_try_join_protocol(client, chat_id, owner_id, db):
    """Free Trial & Premium both get the group-add rule.

    Any group where the userbot lands gets the Supreme AI bot added, so
    the group always has AI coverage from the main worker.js bot.
    """
    await userbot_invite_supreme_ai(client, chat_id, owner_id, db)