"""Per-command usage strings for the h! / h/ / h. help prefix.

Both the userbot and the hosted bots look up a command's usage here:
    h!spam -> "!spam <text> — infinite spam ..."
    h/spam -> same
    h.spam -> same

Unknown commands get a short fallback that points to !help.
"""
import re as _re

_USAGE = {}


def _u(name, text):
    _USAGE[name] = text


# ---------------- core / status ----------------
_u("ping", "RTT + message round-trip + server load check.")
_u("stats", "Account stats: uptime, loops, bots, metrics.")
_u("help", "Full command list.")
_u("start", "Command list / welcome.")

# ---------------- fonts ----------------
_u("fontsetup", "List all fonts with live samples.")
_u("fontall", "!fontall <1-10> - set one font for ALL your hosted bots.")
_u("ft", "!ft <1-10> <text> - convert text to a font and reply.")
_u("fontrestore", "Back to default (no font).")
_u("fonton", "!fonton <1-10> - every non-command msg you type gets edited "
             "instantly into that font. !fontoff to stop.")
_u("fontoff", "Turn the auto-font converter off.")

# ---------------- NC loops ----------------
for _n in ("hindinc", "urdunc", "bengalnc", "biharinc", "chinesenc", "engnc",
           "emonc", "knc", "anc", "fnc", "ncheart", "ncflag", "dotzkeng",
           "nccurly", "timenc", "flowernc", "namenc", "wizard", "whitenc",
           "blacknc", "flagemo", "firenc", "hotnc", "waternc", "lavanc",
           "hellnc", "symbolnc", "flagncnc", "gamenc", "toolnc", "loopnc",
           "carnc", "handnc", "humannc", "moonnc", "kissnc", "foodnc",
           "animalnc"):
    _u(_n, f"!{_n} <text> - run a {_n} style NC loop. "
            "Stop with !stopnc.")
for _n in ("nc1", "nc2", "nc3", "nc4", "nc5"):
    _u(_n, f"!{_n} <text> - NC mode 1 loop. Stop with !stopnc.")
_u("goodncraid", "!goodncraid <name> <text> - random-good NC raid loop.")
_u("mync", "!mync <text> - NC on replied/mentioned message.")
_u("stopnc", "Stop ALL running NC loops.")
_u("delaync", "!delaync <secs> - per-NC delay override.")

# ---------------- spam ----------------
for _n in ("spam1", "spam2", "spam3", "spam4"):
    _u(_n, f"!{_n} <text> - send the text {_n[-1]} times in a loop.")
_u("raidspam", "!raidspam <text> - raid spam at chat members.")
_u("stopraidspam", "Stop raid spam.")
_u("myspam", "!myspam - show spam status/count.")
_u("picspam", "!picspam - spam the replied photo.")
_u("stoppicspam", "Stop photo spam.")
_u("spam", "!spam <text> / !stopspam - infinite spam at chat speed.")
_u("stopspam", "Stop the current spam loop.")
_u("spm", "!spm <text> - quick 10-message spam. Stop with !stopall.")
_u("stopspm", "Stop spm spam.")
_u("rspm", "!rspm <name> - raid-type spm on a user. Stop with !stopall.")
_u("stoprspm", "Stop raid spm.")
_u("supremespam", "!supremespam <text> - supreme-branded spam loop.")
_u("stopsupremespam", "Stop supreme spam.")
_u("slidespam", "!slidespam <text> - slide-spam loop.")
_u("stopslidespam", "Stop slide spam.")
_u("mediaspam", "!mediaspam - media spam loop for the replied media.")
_u("stopmediaspam", "Stop media spam.")
_u("stopcspam", "Stop character spam.")
_u("emoloop", "!emoloop <emoji> - run an emoji loop.")
_u("stopemoloop", "Stop emoji loop.")
_u("addmix", "!addmix - add a line to a saved mix from the replied message.")
_u("mixlist", "List saved mixes.")
_u("clearmix", "Clear saved mixes.")
_u("mixloop", "!mixloop <name> - run a saved mix loop.")
_u("stopmix", "Stop the active mix loop.")
_u("delayspm", "!delayspm <secs> - set SPM delay.")
_u("delayrspm", "!delayrspm <secs> - set RSPM delay.")
_u("stopall", "STOP every running loop (nc, spam, replies, gc...).")

# ---------------- replies ----------------
_u("reply", "!reply - auto-reply to a user's messages. !sreply stops.")
_u("sreply", "Stop auto-reply on a user.")
_u("rr", "!rr - reply raid + reaction on a user. !srr stops.")
_u("srr", "Stop reply raid.")
_u("flag", "!flag - flag-style reply on a user. !sflag stops.")
_u("sflag", "Stop flag reply.")
_u("hrr", "!hrr - heart reply on a user. !shrr stops.")
_u("shrr", "Stop heart reply.")
_u("replygod", "!replygod - god reply on a user. !sgod stops.")
_u("sgod", "Stop god reply.")
_u("replykeng", "!replykeng <text> <n> - keng reply flood. !skeng stops "
                "(per user), !stopreplykeng stops all.")
_u("skeng", "Stop keng reply for that user.")
_u("stopreplykeng", "Stop ALL keng replies.")
_u("swipe", "!swipe <text> - auto-swipe the chat. !stopswipe stops.")
_u("stopswipe", "Stop auto-swipe.")
_u("replysupreme", "!replysupreme - supreme reply on a user. "
                   "!stopreplysupreme stops.")
_u("stopreplysupreme", "Stop supreme reply.")
_u("watchon", "!watchon - enable watch-mode replies. !watchoff / "
              "!stopwatch stops.")
_u("watchoff", "Stop watch mode.")
_u("stopwatch", "Stop watch mode.")
_u("mimic", "!mimic - echo that user's messages/stickers "
            "back. Toggle off with !stopmimic.")
_u("stopmimic", "Turn mimic OFF in this chat (DM or group).")

# ---------------- locks ----------------
_u("lock", "!lock <feature> - lock a feature in THIS chat. "
           "(links/stickers/gifs/photos/files/audio/videos/forwards/"
           "edittext/editmedia/allmedia/all)")
_u("unlock", "!unlock <feature> - unlock in this chat.")
_u("glock", "!glock <feature> - lock in EVERY chat.")
_u("gunlock", "!gunlock <feature> - unlock everywhere.")

# ---------------- reactions ----------------
_u("react", "!react <emoji> - auto-react emoji. !reacton/!reactoff toggle for "
            "a chat, !stopreact stops.")
_u("stopreact", "Stop reactions in this chat.")
_u("reactall", "!reactall <emoji> - react to everything. !stopreactall stops.")
_u("stopreactall", "Stop react-everything.")
_u("reactuser", "!reactuser - react to one user. "
                "!stopreactuser stops.")
_u("stopreactuser", "Stop reacting to that user.")
_u("reactdebug", "Show what react sees in the current chat.")
_u("listreact", "List active reactions.")

# ---------------- moderation ----------------
_u("kick", "Kick a member (reply/@user/id).")
_u("kickall", "Kick every member of the chat.")
_u("ban", "Ban a member.")
_u("unban", "Unban a member.")
_u("mute", "Mute a member.")
_u("unmute", "Unmute a member.")
_u("warn", "!warn - warn a member.")
_u("warnings", "Show a member's warnings.")
_u("clearwarns", "Clear a member's warnings.")
_u("clearwarn", "Alias of clearwarns.")
_u("setwarnlimit", "!setwarnlimit <n> - warns before kick/ban.")
_u("del", "!del - delete the replied message.")
_u("delme", "!delme [count] - delete your own messages in this chat.")
_u("purge", "!purge (reply above) - delete all messages up to the reply.")
_u("purgeoff", "Turn purge off.")
_u("deleteallhistory", "!deleteallhistory - wipe chat history. "
                       "!stopdeleteallhistory stops.")
_u("stopdeleteallhistory", "Stop history wipe.")
_u("deluser", "!deluser - auto-delete replies from a user. "
              "!stopdeluser stops.")
_u("stopdeluser", "Stop deleting a user's replies.")
_u("delall", "!delall - delete everything a user posts. !stopdelall stops.")
_u("stopdelall", "Stop delall.")
_u("blocknc", "!blocknc - block + NC a user. "
              "!stopblocknc stops.")
_u("stopblocknc", "Stop blocknc.")
_u("chud", "!chud <n> - delete n latest newcomer messages.")
_u("tagall", "!tagall - tag every member.")
_u("stoptagall", "Stop tagall.")
_u("assemble", "!assemble — sab userbots ko is group me join karo. "
               "Public group me turant join; private group pehle invite link "
               "mangega: `!assemble <invite_link>`.")
_u("asmb", "Alias of assemble.")
_u("rules", "Show this group's rules.")
_u("leave", "Make the userbot leave the chat.")
_u("dmlock", "Lock DM types for a user.")
_u("dmunlock", "Unlock DM types.")
_u("promote", "Promote a member to admin.")
_u("demote", "Demote a member from admin.")
_u("admin", "Show/manage admins.")
_u("checkadmin", "Check admin status of the chat.")

# ---------------- profile / gc ----------------
_u("copy", "Copy the replied profile into a new account.")
_u("normal", "!normal - back to a normal profile.")
_u("changename", "!changename <name> - change your name.")
_u("changebio", "!changebio <bio> - change your bio.")
_u("groupname", "!groupname <name> - rename this group.")
_u("groupbio", "!groupbio <bio> - set group description.")
_u("setgcname", "!setgcname <name> - loop the GC name. "
                "!stopgcname/!loopgcname to stop/continue.")
_u("loopgcname", "Re-start the GC name loop.")
_u("stopgcname", "Stop the GC name loop.")
_u("setgcpfp", "!setgcpfp (reply photo) - loop the GC profile pic. "
               "!stopgcpfp stops.")
_u("loopgcpfp", "Re-start the GC pfp loop.")
_u("stopgcpfp", "Stop the GC pfp loop.")
_u("lockname", "!lockname <name> - lock the GC name.")
_u("unlockname", "Unlock the GC name.")
_u("lockpfp", "!lockpfp (reply photo) - lock the GC pfp.")
_u("unlockpfp", "Unlock the GC pfp.")

# ---------------- photo / gc / misc hosted ----------------
_u("savephoto", "!savephoto (reply photo) - save a photo template. "
                "!startphoto uses it, !clearphotos wipes.")
_u("savepic", "Alias of savephoto.")
_u("savegc", "Alias of savephoto.")
_u("savegcpic", "Alias of savephoto.")
_u("startphoto", "Start posting saved photos.")
_u("stopphoto", "Stop posting saved photos.")
_u("clearphotos", "Clear saved photo templates.")
_u("listphotos", "List saved photos.")
_u("gc", "!gc <id> - run GC control on a given chat. !stopgc stops.")
_u("stopgc", "Stop GC control.")
_u("rep", "!rep - report the target to a support/Spam bot.")
_u("gcnclock", "Lock the GC name & pfp everywhere.")
_u("gcncunlock", "Unlock the GC name & pfp.")

# ---------------- AI / utils ----------------
_u("ai", "!ai <text> - ask the AI personality.")
_u("clearai", "Clear AI memory.")
_u("aisetup", "AI status + quick setup.")
_u("aikey", "!aikey <provider> <key> - add an AI API key.")
_u("aiprovider", "!aiprovider <groq/openrouter> - switch AI provider.")
_u("aimodel", "!aimodel <model> - override the AI model.")
_u("aiprompt", "!aiprompt <text> - set the AI personality.")
_u("aion", "Turn AI replies ON for DMs.")
_u("aioff", "Turn AI replies OFF for DMs.")
_u("aichat", "!aichat on/off - AI chats with everyone (or one user via "
             "reply).")
_u("aiclear", "Alias of clearai.")
_u("tr", "!tr <lang> - translate the replied message.")
_u("st", "!st - convert the replied text/photo into a sticker.")
_u("trauto", "!trauto on <lang> / !trauto off - live translate.")
_u("delay", "!delay <secs> - set the global loop delay.")
_u("hi", "say hi.")

# ---------------- admin / control ----------------
_u("connectos", "Connect the platform's hosted bots to a SupremeOS account.")
_u("leaveall", "Make every userbot leave all chats.")
_u("autoreply", "!autoreply <text> - auto-reply text. !stopautoreply stops.")
_u("stopautoreply", "Stop auto-reply.")
_u("godmode", "!godmode - all reactions spam mode. !stopgodmode stops.")
_u("stopgodmode", "Stop godmode.")
_u("pfpswipe", "!pfpswipe - cycle saved profile pictures.")
_u("uptime", "How long the bot pool has been up.")
_u("botstatus", "Which hosted bots are online.")
_u("bye", "Leave the chat politely.")
_u("instalink", "!instalink on/off - auto-convert Instagram links to videos.")
_u("find", "!find <song> - best-match mp3 search.")
_u("play", "!play <song> - play/download a song.")
_u("show", "!show% (or 'show%') - live download percentage.")
_u("add", "!add - add hosted bots to the group.")
_u("removebots", "Remove hosted bots from the group.")
_u("removeall", "Remove ALL hosted bots from the group.")
_u("givebheek", "!givebheek - make hosted bots follow-ish (auto-reply).")
_u("setbots", "!setbots - set which bots should act in a group.")
_u("deployall", "!deployall - add + admin all hosted bots in one command. "
                "!deployall <code> = GC Deploy a user's bots.")
_u("selectchannel", "Select a channel/chat for broadcast.")
_u("bcast", "!bcast - open the broadcast flow (pick channel -> time -> msg). "
            "!bcast <secs> changes the default auto-delete.")
_u("bcast_cancel", "Cancel the pending broadcast.")
_u("chup", "!chup - auto-delete the next messages in this chat.")
_u("bol", "!bol - stop auto-delete in this chat.")
_u("sabchup", "!sabchup <count> - auto-delete this chat's next messages.")
_u("bhok", "Alias of bol (stop auto-delete).")
_u("safe", "!safe - safe-mode (no auto-delete) in this chat.")
_u("gchup", "!gchup - auto-delete in EVERY chat.")
_u("gbol", "!gbol - stop global auto-delete.")
_u("gsabchup", "!gsabchup <count> - global auto-delete for next messages.")
_u("gbhok", "Stop global auto-delete.")
_u("supremenc", "!supremenc <text> - supreme-branded NC loop.")
_u("osnc", "!osnc <name> <text> - 'oh yeah' style NC via a user.")
_u("spmnc", "!spmnc <name> <text> - intense slanted NC via a user.")
_u("snc", "!snc <text> - short NC loop. !snc1..6 variants.")
_u("kengnc", "!kengnc <name> <text> - keng NC via a user.")
_u("addmreply", "!addmreply - add a reply to the media pool for "
                "mimic-reply.")
_u("mreply", "!mreply - auto media-reply to a user. "
             "!smreply stops.")
_u("smreply", "Stop media-reply for a user.")
_u("copytext", "!copytext - buffer the replied text for loops.")
_u("cspam", "!cspam <text> - character spam loop.")
_u("emoloop", "!emoloop <emoji> - emoji loop.")
_u("mix", "!mix <name> - run a saved mix loop.")
_u("copymix", "!copymix <name> <line> - add a line to a mix.")
_u("randi", "!randi - roast loop on a user.")

# ---------------------------------------------------------------- #
# SECRET / OWNER-ONLY commands — hidden from every public command
# listing (!help, /help, commands menu). They still work, and the
# owner alone can look them up via h!<cmd> (owner-gated).
# ---------------------------------------------------------------- #
SECRET_COMMANDS = frozenset({
    # management-bot owner section
    "joined", "users", "user", "actcode", "actcodes", "owneradd", "owners",
    "ownerdel", "addtoken", "hoststatus", "hoststart", "hoststop",
    "tickets", "ticket", "audit", "auditlog", "bcast", "bcast_cancel",
    "selectchannel",
    # group / account control commands
    "assemble", "asmb", "deployall", "deploy", "connectos", "reconnectos",
    "reconnectbot", "reconnectos_bot", "givebheek", "setbots",
})


def is_secret(name: str) -> bool:
    """True when `name` is an owner-only command that public listings
    must never show."""
    return (name or "").lower().strip() in SECRET_COMMANDS


def public_command_names():
    """Return every documented ``!`` userbot command.

    ``s!`` and ``b!`` commands are registered by separate bot surfaces and
    are not part of this registry.  Owner-gated userbot commands remain
    visible here so the help list reflects the complete ``!`` command set.
    """
    names = set(_USAGE)
    # Runtime aliases and numbered variants are registered by modules rather
    # than repeated in every usage entry, but must still appear in !help.
    names.update({
        "opnc", "ncemo", "snc", "snc1", "snc2", "snc3", "snc4", "snc5", "snc6",
        "stopopnc", "stopncemo", "stoposnc", "stopsupremenc", "stopspmnc",
        "stopsnc", "stopkengnc", "stopreply", "stopreplygod", "stopgod",
        "reacton", "reactoff", "fontrestore", "fonton", "fontoff",
        "clearai", "savepic1", "savepic2", "savepic3", "savepic4", "savepic5",
        "savepic6", "savepic7", "savepic8", "savepic9", "savepic10",
        "savegc1", "savegc2", "savegc3", "savegc4", "savegc5", "savegc6",
        "savegc7", "savegc8", "savegc9", "savegc10",
    })
    return tuple(sorted(names))


_PUBLIC_HELP_CATEGORIES = (
    ("Core & Status", {"ping", "stats", "help", "start", "uptime", "botstatus", "hi"}),
    ("Fonts", {"fontsetup", "fontall", "ft", "fontrestore", "fonton", "fontoff"}),
    ("Name Change / NC", {
        "hindinc", "urdunc", "bengalnc", "biharinc", "chinesenc", "engnc",
        "emonc", "knc", "anc", "fnc", "ncheart", "ncflag", "dotzkeng",
        "nccurly", "timenc", "flowernc", "namenc", "wizard", "whitenc",
        "blacknc", "flagemo", "firenc", "hotnc", "waternc", "lavanc",
        "hellnc", "symbolnc", "flagncnc", "gamenc", "toolnc", "loopnc",
        "carnc", "handnc", "humannc", "moonnc", "kissnc", "foodnc",
        "animalnc", "nc1", "nc2", "nc3", "nc4", "nc5", "nc6", "goodncraid",
        "mync", "stopnc", "delaync", "opnc", "ncemo", "snc", "snc1", "snc2",
        "snc3", "snc4", "snc5", "snc6", "stopopnc", "stopncemo", "stoposnc",
        "stopsupremenc", "stopspmnc", "stopsnc", "stopkengnc", "supremenc",
        "osnc", "spmnc", "kengnc",
    }),
    ("Spam", {
        "spam", "spam1", "spam2", "spam3", "spam4", "raidspam", "stopraidspam",
        "myspam", "picspam", "stoppicspam", "spm", "stopspm", "rspm", "stoprspm",
        "supremespam", "stopsupremespam", "slidespam", "stopslidespam",
        "mediaspam", "stopmediaspam", "stopspam", "stopall", "cspam", "stopcspam",
        "emoloop", "stopemoloop", "delayspm", "delayrspm",
        "addmix", "mixlist", "clearmix", "mixloop", "stopmix",
    }),
    ("Replies & Automation", {
        "reply", "sreply", "rr", "srr", "flag", "sflag", "hrr", "shrr",
        "replygod", "sgod", "replykeng", "skeng", "stopreplykeng", "swipe",
        "stopswipe", "replysupreme", "stopreplysupreme", "watchon", "watchoff",
        "stopwatch", "mimic", "stopmimic", "autoreply", "stopautoreply",
        "addmreply", "mreply", "smreply", "randi", "stopreply", "stopreplygod",
        "stopgod", "mix", "copymix",
    }),
    ("Reactions", {
        "react", "stopreact", "reactall", "stopreactall", "reactuser",
        "stopreactuser", "reactdebug", "listreact", "reacton", "reactoff",
        "godmode", "stopgodmode",
    }),
    ("Moderation", {
        "kick", "kickall", "ban", "unban", "mute", "unmute", "warn", "warnings",
        "clearwarns", "clearwarn", "setwarnlimit", "del", "delme", "purge",
        "purgeoff", "deleteallhistory", "stopdeleteallhistory", "deluser",
        "stopdeluser", "delall", "stopdelall", "blocknc", "stopblocknc", "chud",
        "tagall", "stoptagall", "rules", "leave", "dmlock", "dmunlock",
        "promote", "demote", "admin", "checkadmin",
    }),
    ("Profile, Groups & Locks", {
        "copy", "normal", "changename", "changebio", "groupname", "groupbio",
        "setgcname", "loopgcname", "stopgcname", "setgcpfp", "loopgcpfp",
        "stopgcpfp", "lockname", "unlockname", "lockpfp", "unlockpfp", "lock",
        "unlock", "glock", "gunlock", "gc", "stopgc", "gcnclock", "gcncunlock",
    }),
    ("AI, Translation & Stickers", {
        "ai", "clearai", "aisetup", "aikey", "aiprovider", "aimodel", "aiprompt",
        "aion", "aioff", "aichat", "aiclear", "tr", "st", "trauto",
    }),
    ("Photos, Media & Utilities", {
        "savephoto", "savepic", "savegc", "savegcpic", "savepic1", "savepic2",
        "savepic3", "savepic4", "savepic5", "savepic6", "savepic7", "savepic8",
        "savepic9", "savepic10", "savegc1", "savegc2", "savegc3", "savegc4",
        "savegc5", "savegc6", "savegc7", "savegc8", "savegc9", "savegc10",
        "startphoto", "stopphoto", "clearphotos", "listphotos", "rep", "delay",
        "find", "play", "show", "instalink", "copytext", "pfpswipe", "bye",
    }),
    ("Bot & Admin Controls", {
        "connectos", "assemble", "asmb",
        "deploy", "deployall", "reconnectos", "reconnectbot",
        "reconnectos_bot", "givebheek", "setbots", "leaveall", "add",
        "removebots", "removeall", "chup", "bol", "sabchup",
        "bhok", "safe", "gchup", "gbol", "gsabchup", "gbhok", "selectchannel",
        "bcast", "bcast_cancel",
    }),
)


def public_command_categories():
    """Return the complete public help list grouped in a stable UI order."""
    names = set(public_command_names())
    result = []
    assigned = set()
    for title, category_names in _PUBLIC_HELP_CATEGORIES:
        items = sorted(names.intersection(category_names))
        if items:
            result.append((title, items))
            assigned.update(items)
    remaining = sorted(names - assigned)
    if remaining:
        result.append(("Other Commands", remaining))
    return tuple(result)


def public_usage(name: str) -> str:
    """h!<cmd> is tenant/owner-gated, so usage stays available — but the
    reply marks secretly-gated commands so they are never promoted."""
    return usage_for(name)

# ---------------------------------------------------------------- #
# numbered / suffixed command resolution
# ---------------------------------------------------------------- #
_DIGIT_RE = _re.compile(r"\d+$")
_NUM_SUFFIX = {
    "stopnc": "nc", "spam": "4", "snc": "6", "savepic": "10", "savegc": "10",
}


def usage_for(name: str) -> str:
    name = (name or "").lower().strip()
    if not name:
        return "Koi command name to batao — `h!<cmd>` (ya h./h/)."
    got = _USAGE.get(name)
    if got:
        return f"`{name}` : {got}"
    stripped = _DIGIT_RE.sub("", name)
    if stripped != name and stripped in _USAGE:
        return (f"`{name}` : {_USAGE[stripped]} "
                "(numbered variant of the same command)")
    return f"`{name}` : no usage defined yet — try `!help` for the full list."