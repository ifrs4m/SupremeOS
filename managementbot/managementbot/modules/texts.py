"""All static text/data lists migrated verbatim from hotleadbot.py + ub-v2.py."""
import random
import string as _string

# ================= HOTLEAD =================
HEARTS = ["🩷", "❤️", "🧡", "💛", "💚", "🩵", "💙", "💜", "🖤", "🩶", "🤎", "🤍"]

def h():
    return random.choice(HEARTS)

FONT_CHARS = {
    'a': '𝙖', 'b': '𝙗', 'c': '𝙘', 'd': '𝙙', 'e': '𝙚', 'f': '𝙛', 'g': '𝙜',
    'h': '𝙝', 'i': '𝙞', 'j': '𝙟', 'k': '𝙠', 'l': '𝙡', 'm': '𝙢', 'n': '𝙣',
    'o': '𝙤', 'p': '𝙥', 'q': '𝙦', 'r': '𝙧', 's': '𝙨', 't': '𝙩', 'u': '𝙪',
    'v': '𝙫', 'w': '𝙬', 'x': '𝙭', 'y': '𝙮', 'z': '𝙯',
    'A': '𝘼', 'B': '𝘽', 'C': '𝘾', 'D': '𝘿', 'E': '𝙀', 'F': '𝙁', 'G': '𝙂',
    'H': '𝙃', 'I': '𝙄', 'J': '𝙅', 'K': '𝙆', 'L': '𝙇', 'M': '𝙈', 'N': '𝙉',
    'O': '𝙊', 'P': '𝙋', 'Q': '𝙌', 'R': '𝙍', 'S': '𝙎', 'T': '𝙏', 'U': '𝙐',
    'V': '𝙑', 'W': '𝙒', 'X': '𝙓', 'Y': '𝙔', 'Z': '𝙕'
}

def font(text: str) -> str:
    return "".join(FONT_CHARS.get(c, c) for c in text)


# Mathematical bold-italic (𝒂𝒃𝒄 / 𝑨𝑩𝑪) — the second font style
_BOLD_ITALIC_TRANS = str.maketrans(
    _string.ascii_lowercase + _string.ascii_uppercase,
    "".join(chr(c) for c in range(0x1D482, 0x1D49C))
    + "".join(chr(c) for c in range(0x1D468, 0x1D482)),
)


def font2(text: str) -> str:
    """Bold-italic font (𝒂𝒃𝒄 𝑨𝑩𝑪)."""
    return text.translate(_BOLD_ITALIC_TRANS)


# Small caps (ᴀʙᴄᴅ / ꜱᴜᴘʀᴇᴍᴇ) — the house style font
_SMALLCAPS_MAP = {
    'A': 'ᴀ', 'B': 'ʙ', 'C': 'ᴄ', 'D': 'ᴅ', 'E': 'ᴇ', 'F': 'ꜰ', 'G': 'ɢ',
    'H': 'ʜ', 'I': 'ɪ', 'J': 'ᴊ', 'K': 'ᴋ', 'L': 'ʟ', 'M': 'ᴍ', 'N': 'ɴ',
    'O': 'ᴏ', 'P': 'ᴘ', 'Q': 'ǫ', 'R': 'ʀ', 'S': 'ꜱ', 'T': 'ᴛ', 'U': 'ᴜ',
    'V': 'ᴠ', 'W': 'ᴡ', 'X': 'х', 'Y': 'ʏ', 'Z': 'ᴢ',
    'a': 'ᴀ', 'b': 'ʙ', 'c': 'ᴄ', 'd': 'ᴅ', 'e': 'ᴇ', 'f': 'ꜰ', 'g': 'ɢ',
    'h': 'ʜ', 'i': 'ɪ', 'j': 'ᴊ', 'k': 'ᴋ', 'l': 'ʟ', 'm': 'ᴍ', 'n': 'ɴ',
    'o': 'ᴏ', 'p': 'ᴘ', 'q': 'ǫ', 'r': 'ʀ', 's': 'ꜱ', 't': 'ᴛ', 'u': 'ᴜ',
    'v': 'ᴠ', 'w': 'ᴡ', 'x': 'х', 'y': 'ʏ', 'z': 'ᴢ',
}


def font3(text: str) -> str:
    """Small-caps font (ᴀʙᴄᴅ ᴇꜰɢ / ꜱᴜᴘʀᴇᴍᴇ) — the hosted-bot house style."""
    return "".join(_SMALLCAPS_MAP.get(c, c) for c in text)


def _auto_fancy(s: str) -> str:
    """Apply bold-italic only to entries that have NO fancy unicode styling yet."""
    for c in s:
        o = ord(c)
        if 0x1D00 <= o <= 0x1D7F or 0x1D400 <= o <= 0x1D7FF:
            return s
    return s.translate(_BOLD_ITALIC_TRANS)

RAID_TEXTS = ["ƤEԼƊEƓƛ🩷", "ƁƛƛƤ🎀", "ƘƖƝƓ👑", "ƓƠƊ👻", "ƛƁƁƲ ƛƓƳЄ👻🤣🎀", "ƑƛƬӇЄƦ ʆƖ💘", "190 ƘƖƝƓ🫶🏻", "ƝƇ ƘƖԼԼЄƦ🤪❤️", "ƁӇƛƓWƛƝ🤍", "EƝƬEƦƧ ƖƝ ƬӇE ƇӇƛƬ ƁƛƁƳ😈🖤"]

NCEMO_EMOJIS = ["👻","🩷","😂","🤣","♥️","💦","😹","🥶","💦","🥀","🎀","😈","👑","😤","🤷🏻‍♂️", "🥶", "👅", "🤣", "🤙🏻", "🤦🏻‍♂️", "😏", "👏🏻"]

REPLY_SUPREME_TEXTS = ["beta cabi abbu co स्लाइड mt krna 😁😁⛔👋🏼🔥", "etna ताबड़तोड़ coduga ci slide krna bhul jyega 🙄✍️🤍", "भाँगी ke larke tery हिम्मत kese hui rply करने की 💪🏼😂😁😁👍🏼🤸🏼🔥⛔🛺", "𝐂𝐇𝐀𝐋 𝐓𝐄𝐑𝐈 𝐌𝐀 𝐗𝐇𝐎𝐃𝐔 𝐏𝐀𝐓𝐀𝐊 𝐏𝐀𝐓𝐀𝐊 𝐊𝐄🤣👻🩶", "Kaan kholke sunn 👂🏻👂🏻👂🏻👂🏻👂🏻👂🏻 तेरी माँ रंडी है 😂😂😂🔥🔥🔥", "𝐂ʜʟ Hᴀʀᴍᴢᴀᴅ𝐈 Kᴇ लड़के 💛🤍🩵", "hlw hlw mja aarha cudne me?", "bina ruke thukai hogi teri", "kr na fyt", "Teri ma ko senapati se chudwadengge🪖🖲️🪖🖲️🪖🖲️", "Ary😳 ye😍 kese🤔 Kiya 😱re 🤡mc 😂teri😁 ma😘 rndi🤣 hai🤨 100% 🙊", "काले Doraemon रोता reh", "Try mom ke sath bad manners krdugga😈🙏🏽💯😂🙏🏽💔", "Sukhi roti khane waly teri ma k dehant hogaya😂🙏🏽😂🙏🏽😂🙏🏽😂🙏🏽😂🙏🏽😂🙏🏽", "Tery maa ko qabar naseeb na ho rndyke😑🖕🏽😑🖕🏽😑🖕🏽😑🖕🏽", "chup rndyke 🍟⛏️🍟⛏️🍟⛏️🍟🔥😁😁", "Are rundyke bngya fyter kal ana 😂😂💔😂💔", "दूर हट मादरचौद के बच्चे 🙏🔥🙏🔥🙏🔥🙏🔥", "पिल्ले Lᴜɴᴅ pe उछल ?🩷", "केला खा मादरचोद 🍌🍌", "कोई बात नहीं trymom mia khalifa है इसलिए तुझे माफ़ कर रहा हूँ 😍😈🔥🤙🏻", "Teri मोम कa रेpe hogya bc 😩🥺🥳😎💔🔥💔😡🤕💪😘🥺🤣"]

SWIPE_TEXTS = ['Cry more', 'Ratio', 'Sit down']

SNC_EMOJIS = list("🫪😹👑🐦‍🔥🪸🫯🧊🩷❤️🩵🖤🩶🤍🤎🈵🉐🈹㊗️🎚🏚🦅🦆🐔🐧🐦🐤")

OS_TEMPLATES = [{"text": "NAME ⱮƎ ƬƎƦƖ ⱮƛƘƠ ƇӇƠƊƲƝƓƛ", "emoji": "🥱"}, {"text": "NAME ƇӇƲƤ ƦƝƊƳƘƎ", "emoji": "😂"}, {"text": "NAME ƲƬӇ ƦƝƊƖƘƎ ƁƛƇӇƎ", "emoji": "🍌"}, {"text": "NAME ƛƦE NAME JƛƖƧE ƘƲƬƬƠ ƘƠ ⱮƛƛƦ Ƙ HƲⱮ ƤƛƝƖ Ɣ ƝƛӇƖ ƤƲƇӇƬE ⱮƇ", "emoji": "🩷"}, {"text": "NAME Ƙƛ ƁƛƛƤ ƛƛƳƛ", "emoji": "❔"}, {"text": "NAME ƘƖ Ɱƛ Ƙƛ ƁƠƠƦ", "emoji": "🤪"}, {"text": "ƛƦE NAME ƁӇƛƓ Ƙ EƧE ƦӇE ӇƠ ƓƛƦEEƁƠ", "emoji": "👻"}, {"text": "NAME ƲƬӇƛƘ ƁƛƖƬӇƛƘ ʟƛƓƛ ⱮƇ", "emoji": "😹"}, {"text": "NAME ƵƠƦ ʟƛƓƛ ƝƇ ƇƔ ʟE ⱮƇ", "emoji": "🤣"}, {"text": "NAME ƇӇƛʟ JӇƲƘ ƦƝƊƘ", "emoji": "😎"}]

SUPREMENC_TEMPLATES = ["ƘƳƲ ƦЄ NAME ƘƲƬƬЄ [ BƐƛƧƬ ] ƁƛƛƤ ƧЄ ƁƛƊƬƛⱮЄЄƵƖ? ", "NAME ƲƬӇ ƬⱮƘƇ ", "NAME ƝƇ ƝƇ ƘƦЄƓƛ ƦƝƊƖƘ", "NAME ƬƠƦ ⱮƛƖ ƘЄ ƇӇƠƊƠ", "NAME ƝƊ ƲƝƘЄ ӇƠⱮƖЄƧ ƘƖ Ɱƛ ƦƝƊƖ", "NAME ƲƬӇ ƦƝƊƖƘ ƠƲƳƓƝ ԼЄ", "ƇӇƛԼ ƇӇƛԼ NAME ƵƠƦ ԼƛƓƛ ⱮƇ", "NAME ⱮƇ"]

SPMNC_LONG = ["NAME ƲƬӇ ƤƛƖƦ ƤƘƊ ӇƲⱮƛƦE\n\n\n\n\n\n" * 40, "ƝƳ ƝƳ ⱮE ƘƲƇӇ ƝƳ JƛƝƬƛ ƁƧ NAME ƘƖ Ɱƛ ƦƝƊƳ EƳ\n\n\n\n\n\n" * 40, "NAME ƲƬӇ ƘE ƁƛƖƬӇ ƦƝƊƘ\n\n\n\n\n\n" * 40, "NAME ƬEƦƖ Ɱƛ ƘƖ ƇӇƲƬ ⱮE ƛƛƓ ʟƛƓƛ ƊƲƝƓƛ ⱮƇ\n\n\n\n\n\n" * 40, "NAME ƬEƦƖ ⱮƠⱮ ƦƝƊƳ\n\n\n\n\n\n" * 40, "NAME ƬEƦƖ Ɱƛ ƘƠ ƇӇƠƊƲƝ\n\n\n\n\n\n" * 40, "NAME JӇƛƬƲ ƧƛʟE ƁƛƛƤ ʟƠƓ ƧE ʟƛƊӇEƓƛ?\n\n\n\n\n\n" * 40]

SPMNC_SMALL = ["NAME ƲƬӇ ƤƛƖƦ ƤƘƊ ӇƲⱮƛƦE", "ƝƳ ƝƳ ⱮE ƘƲƇӇ ƝƳ JƛƝƬƛ ƁƧ NAME ƘƖ Ɱƛ ƦƝƊƳ EƳ", "NAME ƲƬӇ ƘE ƁƛƖƬӇ ƦƝƊƘ", "NAME ƬEƦƖ Ɱƛ ƘƖ ƇӇƲƬ ⱮE ƛƛƓ ʟƛƓƛ ƊƲƝƓƛ ⱮƇ", "NAME ƬEƦƖ ⱮƠⱮ ƦƝƊƳ", "NAME ƬEƦƖ Ɱƛ ƘƠ ƇӇƠƊƲƝ", "NAME JӇƛƬƲ ƧƛʟE ƁƛƛƤ ʟƠƓ ƧE ʟƛƊӇEƓƛ?"]

# ================= UB-V2 =================
KENG_EMOJIS = ["🔥", "⚡", "💀", "👑", "🐉", "😈", "🙈", "🖤", "🎭", "🦁", "🐺", "🦅", "⭐", "💫", "🌀", "⚜️", "🔱", "🏆", "💎", "🎪"]
COUNTRY_EMOJIS = ["🇮🇳", "🇺🇸", "🇬🇧", "🇨🇦", "🇦🇺", "🇩🇪", "🇫🇷", "🇯🇵", "🇰🇷", "🇨🇳", "🇷🇺", "🇧🇷", "🇮🇹", "🇪🇸", "🇲🇽", "🇨🇿", "🇵🇱", "🇸🇪", "🇦🇪", "🇿🇦"]

reply_list = ["𝐊ʏᴀ 𝐑ᴇ 𝐑ᴀɴᴅɪᴋᴇ 𝐂ᴏᴏʟ 𝐁ᴀɴᴇɢᴀ 𝐓ᴜ 𝐂ʜᴀʟ 𝐀ʙ 𝐂ʜᴜᴅ 𝐀ᴘɴᴇ 𝐁ᴀᴀᴘ keng 𝐒ᴇ - 🦢💘",
    "𝐊ɪ 𝐌ᴀᴀ 𝐌ᴀʀʀ 𝐆ᴀʏɪ 𝐘ᴀᴀʀ - 𝐉ᴀɪ 𝘚𝘛𝘙𝘖𝘔 ! 🌙",
    "acha beta 😂🔥👊🏻 ? coi na me toh HATER codunga 😹💔🔥😆👊🏻💥",
    "chudke bhaga kaise 😂💥🤣🤘🏻",
    "ne toh 𝘚𝘛𝘙𝘖𝘔 ka lun muh me lelia 😂🙏🏻😂🙏🏻",
    "try maa सूर्य☀ nikalte hi pel du 😹🔥💔",
    "mkl lun te vaj 😂✊🏻💦",
    "𝗧ᴍᴋ𝗕 pe 𝘚𝘛𝘙𝘖𝘔 ka hamla 😂⚔🔥💥",
    "𝐂ʜʟ 𝐇ᴀʀᴍᴢᴀᴅ𝐈 𝐊ᴇ लड़के 💛🤍🩵",
    "oi 𝐓ᴇʀɪ 𝐌ᴀᴀ गुलाम ₰🖤",
    "chl rndyce chud ke dikha 😂💥🤣🔥",
    "𝐊ɪ 𝐌ᴀᴀ 𝐌ᴀʀʀ 𝐆ᴀʏɪ naacho 💃🏻💃🏻🕺🏻🎶😂😆💞🔥 !",
    "tera baap bass 𝘚𝘛𝘙𝘖𝘔 hai 😂🎀",
    " try maa hagte hue paad mari -#😹🔥🥀",
    "  𝐓ᴇʀɪ 𝐌ᴜᴍᴍʏ 𝐂ʜᴏᴅ 𝐃ɪ 𝘚𝘛𝘙𝘖𝘔 𝐍ᴇ 𝐁ᴡᴀʜᴀʜᴀʜᴀ ⚜"]

reply_texts = ["⋆｡ﾟ☁︎｡𝐂ʏᴜ 𝐑ᴇ मदरचोद 𝘚𝘛𝘙𝘖𝘔 बाप के सामने 𝐅ʏᴛᴇʀ 𝐁ᴀɴᴇɢᴀ ⋆𓂃 ོ☼𓂃 😂🔥",
"नहीं नहीं तेरी मां को 𝐒ɪʀғ 𝘚𝘛𝘙𝘖𝘔 बाप चोद सकता है ִֶָ𓂃 ࣪ ִֶָ👑་༘࿐ sᴀᴍᴊʜᴀ ʀᴀɴᴅɪᴋᴇ ???",
"तेरी मां का 𝐒ᴛʏʟɪsʜ भोसड़ा 😱",
"𝑻𝒆𝒓𝒚 𝒎𝒂𝒂 𝒓𝒂𝒏𝒅𝒂𝒍 𝒉 𝒃𝒂𝒔 𝒃𝒂𝒂𝒕 𝒌𝒉𝒂𝒕𝒂𝒎 😡🔥",
"सोच तेरी बहन को 𝘚𝘛𝘙𝘖𝘔 बाप का गुलाम चोद रहा 😎🔥",
"Hello hello?? Oxygen aarahi है? रण्डी पुत्र 🧘🏻",
"Shut up रंडीके वरना दुनिया यही बोलेगी तेरी बहन 𝘚𝘛𝘙𝘖𝘔 /~ 👑 बाप से सही chudi 🥵🔥",
"ᴛᴜ ᴏʀ ᴛᴇʀɪ ᴍᴀᴀ ᴅᴏɴᴏ 𝘚𝘛𝘙𝘖𝘔 बाप के ʟɴᴅ sᴇ ᴋᴀʙʜɪ ᴜᴛʜ ɴʜɪ ᴘᴀʏᴇ 😂🔥",
"🇮🇳𝐵𝐻𝐴𝑅𝐴𝑇 𝐻𝐴𝑀𝐴𝑅𝐴 𝐷𝐸𝑆𝐻 𝐻 𝐴𝑈𝑅 𝑈𝑆 𝐷𝐸𝑆𝐻 𝑀𝐸 तेरी मां घर घर जाके MOAN करती है ! 🛐"]

fun_texts = [
"तू छोटा था तब तेरी मां का स्तन पान करता था मैं, उसके दूध में 60% क्रीम होता था, तू रोते हुए आता था और मैं तुझे लात मारके भागता था बोलता था हट साले मेरे लन्ड से निकले हुए मैल",
"This message cannot be seen because you are randy",
"GRIB MA K BACHAY GHAR ME ATTA LE AA HATER कामज़ोर KA BAAP 𝐒𝐓𝐑𝐎𝐌 सरकार",
"घिनौनी रंडी के बच्चे तु बात बात पर अपनी माँ क्यूँ चुदवाता है मादरचोद",
"Chup kali maa ke रण्डी बच्चे",
"Chl Harmzadi Ke लड़के",
"Trymaa ki chut mein labubu",
"khadi ho ब्राह्मण guru दक्षिणा me mera lund pakad",
"Teri माँ के भोसड़े पर इतने बल्ले मारूंगा की IPL जीत जायेगी",
"Dar mat pagli bas piche se karenge",
"काले Doraemon रोता reh",
"NEKAL MADARCHOD",
"Yar apni ma mt nungy kr",
"randycy तेरी माँ ke बुर me न्युक phod dunga",
"end portal bn gya ab try ma iske andar chudegi",
"Teri takli maa ke sar pr per rkhkr bolunga jutte saaf kr rndy",
"jhutt bolke bachega tmkc Rndyke",
"क्या रे Chai Wale Ke Ladke बनाऊ तुझे Fyter",
"Teri mummy or papa kal accident me mar jaye",
"जब मैं तेरी माँ को जम कर चोदूंगा तो तेरी माँ रहम की भीख मांगेगी Samjha",
"oye rndi ke ldke भगा to teri maa चमार जाति ki राँड",
"सुबह शाम Teri माँ नंगी होगी",
"क्या सोचा है तेरे जैसे MajDuR के लिए अपना TiMe wAsTe करुंगा Eww निकाल MaDaRchOd के धुर",
"CHUP RNDIKE",
"100% TERI MAA KA GULABHI BOSHDA HACK KARLIYA",
"तुझ जैसे लोगो की Maa Ki Chut Mein अम्बुजा Cement से majboot ghar bna dena chahiye",
"tri ma रंग बिरंगी रंडी",
"चुप तेरी नानी का भोसड़ा",
"तेरी माँ की चुत में ok"]

# Auto-style: plain entries (no fancy font yet) get bold-italic 𝒂𝒃𝒄
SWIPE_TEXTS = [_auto_fancy(x) for x in SWIPE_TEXTS]
REPLY_SUPREME_TEXTS = [_auto_fancy(x) for x in REPLY_SUPREME_TEXTS]
reply_list = [_auto_fancy(x) for x in reply_list]
reply_texts = [_auto_fancy(x) for x in reply_texts]
fun_texts = [_auto_fancy(x) for x in fun_texts]

flag_texts = [" ོ༘₊⁺🇮🇳 ₊⁺⋆.˚ 𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ 𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ  𝐈ɴᴅɪᴀ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇮🇳 ₊⁺⋆.˚",
" ོ༘₊⁺🇯🇵 ₊⁺⋆.˚ 𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ  𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐉ᴀᴘᴀɴ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇯🇵 ₊⁺⋆. ",
" ₊⁺🇺🇸 ₊⁺⋆.˚ 𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ  𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐔𝐒𝐀 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇺🇸 ₊⁺⋆.˚",
" ོ༘₊⁺🇬🇧 ₊⁺⋆.˚ 𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ  𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐔𝐊 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇬🇧 ₊⁺⋆.˚",
" ོ༘₊⁺🇰🇷 ₊⁺⋆.˚𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ   𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐊ᴏʀᴇᴀ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇰🇷 ₊⁺⋆.˚",
" ོ༘₊⁺🇩🇪 ₊⁺⋆.˚ 𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ  𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐆ᴇʀᴍᴀɴʏ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇩🇪 ₊⁺⋆.˚",
" ོ༘₊⁺🇫🇷 ₊⁺⋆.˚𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ   𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐅ʀᴀɴᴄᴇ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇫🇷 ₊⁺⋆.˚",
" ོ༘₊⁺🇮🇹 ₊⁺⋆.˚ 𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ  𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐈ᴛᴀʟʏ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇮🇹 ₊⁺⋆.˚",
" ོ༘₊⁺🇧🇷 ₊⁺⋆.˚𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ   𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐁ʀᴀᴢɪʟ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇧🇷 ₊⁺⋆.˚",
" ོ༘₊⁺🇨🇦 ₊⁺⋆.˚𝐓ᴇʀɪ 𝐌ᴀᴀ 𝐊ᴇ 𝐒ᴀᴛʜ  𝘚𝘛𝘙𝘖𝘔 𝐁ᴀᴀᴘ 𝐀ᴜʀ 𝐂ᴀɴᴀᴅᴀ 𝐖ᴀʟᴇ 𝐁ʜɪ 𝐂ʜɪʟʟ 𝐊ᴀʀ 𝐑ʜᴇ ོ༘₊⁺🇨🇦 ₊⁺⋆.˚"]

heart_replies = ["𓂃˖˳·˖ ִֶָ ⋆❤️͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚❤️ ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆🧡͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚🧡 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💛͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💛 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💚͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💚 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💙͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💙 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💜͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💜 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆🖤͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚🖤 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆🤍͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚🤍 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆🤎͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚🤎 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💖͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💖 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💗͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💗 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💓͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💓 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💞͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💞 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💕͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💕 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💘͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💘 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💝͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💝 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆💟͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚💟 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆❣️͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚❣️ ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆❤️‍🔥͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚❤️‍🔥 ݁˖⭑.ᐟ",
"𓂃˖˳·˖ ִֶָ ⋆❤️‍🩹͙⋆ ִֶָ˖·˳˖𓂃 ִֶָ⁀➴༯ ᴋᴀᴍᴢᴏʀ ʀᴀɴᴅɪ ᴋᴀ ʙᴀᴄᴄʜᴀ ִֶָ. ..𓂃 ࣪ ִֶָ🌈་༘࿐ 𝗦𝗧𝗥𝗢𝗠 𝗞 𝗟𝗔𝗡𝗗 𝗖𝗛𝗨𝗦 -/- ⋆˚❤️‍🩹 ݁˖⭑.ᐟ"]

CHARACTER_VOICES = {
    'naruto':   {'voice': 'ja-JP-KeitaNeural',  'emoji': '🍥', 'desc': 'Naruto – energetic young ninja', 'gender': 'male'},
    'sasuke':   {'voice': 'ja-JP-DaichiNeural', 'emoji': '🌀', 'desc': 'Sasuke – cool and serious', 'gender': 'male'},
    'gojo':     {'voice': 'ja-JP-KeitaNeural',  'emoji': '👁️', 'desc': 'Gojo – playful and powerful', 'gender': 'male'},
    'luffy':    {'voice': 'ja-JP-KeitaNeural',  'emoji': '🏴‍☠️', 'desc': 'Luffy – cheerful pirate', 'gender': 'male'},
    'zoro':     {'voice': 'ja-JP-DaichiNeural', 'emoji': '⚔️', 'desc': 'Zoro – stoic swordsman', 'gender': 'male'},
    'ichigo':   {'voice': 'ja-JP-KeitaNeural',  'emoji': '⚡', 'desc': 'Ichigo – determined substitute Shinigami', 'gender': 'male'},
    'goku':     {'voice': 'ja-JP-KeitaNeural',  'emoji': '🐉', 'desc': 'Goku – legendary Saiyan', 'gender': 'male'},
    'levi':     {'voice': 'ja-JP-DaichiNeural', 'emoji': '⚔️', 'desc': 'Levi – cold, skilled soldier', 'gender': 'male'},
    'eren':     {'voice': 'ja-JP-KeitaNeural',  'emoji': '🔥', 'desc': 'Eren – passionate and driven', 'gender': 'male'},
    'itachi':   {'voice': 'ja-JP-DaichiNeural', 'emoji': '🕊️', 'desc': 'Itachi – calm and mysterious', 'gender': 'male'},
    'hinata':   {'voice': 'ja-JP-NanamiNeural', 'emoji': '🌸', 'desc': 'Hinata – kind and gentle', 'gender': 'female'},
    'sakura':   {'voice': 'ja-JP-NanamiNeural', 'emoji': '🌺', 'desc': 'Sakura – strong-willed kunoichi', 'gender': 'female'},
    'hancock':  {'voice': 'ja-JP-NanamiNeural', 'emoji': '❤️', 'desc': 'Hancock – beautiful pirate empress', 'gender': 'female'},
    'nami':     {'voice': 'ja-JP-NanamiNeural', 'emoji': '🍊', 'desc': 'Nami – clever navigator', 'gender': 'female'},
    'robin':    {'voice': 'ja-JP-NanamiNeural', 'emoji': '📚', 'desc': 'Robin – intelligent archaeologist', 'gender': 'female'},
    'mikasa':   {'voice': 'ja-JP-NanamiNeural', 'emoji': '🧣', 'desc': 'Mikasa – fierce and loyal', 'gender': 'female'},
    'tsunade':  {'voice': 'ja-JP-NanamiNeural', 'emoji': '💪', 'desc': 'Tsunade – legendary medical ninja', 'gender': 'female'},
    'miku':     {'voice': 'ja-JP-NanamiNeural', 'emoji': '🎤', 'desc': 'Miku – virtual diva', 'gender': 'female'},
    'asuna':    {'voice': 'ja-JP-NanamiNeural', 'emoji': '⚔️', 'desc': 'Asuna – skilled swordswoman', 'gender': 'female'},
    'bulma':    {'voice': 'ja-JP-NanamiNeural', 'emoji': '🔧', 'desc': 'Bulma – brilliant inventor', 'gender': 'female'},
}

# ===== Logo system (ub-v2) =====
FONT_PATHS = ["arial.ttf", "arialbd.ttf", "times.ttf", "timesbd.ttf", "cour.ttf", "courbd.ttf",
    "comic.ttf", "comicbd.ttf", "georgia.ttf", "georgiab.ttf", "impact.ttf", "tahoma.ttf",
    "tahomabd.ttf", "verdana.ttf", "verdanab.ttf", "trebuc.ttf", "trebucbd.ttf", "symbol.ttf",
    "wingding.ttf", "webdings.ttf"]

LINUX_FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSerifBold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf"]

COLOR_PALETTES = [
    ((255, 215, 0), (255, 100, 0), (255, 200, 50)),
    ((0, 255, 255), (0, 100, 255), (100, 255, 255)),
    ((255, 0, 255), (150, 0, 255), (255, 100, 255)),
    ((0, 255, 0), (0, 200, 0), (100, 255, 100)),
    ((255, 100, 100), (200, 0, 0), (255, 150, 150)),
    ((100, 100, 255), (0, 0, 200), (150, 150, 255)),
    ((255, 255, 255), (200, 200, 200), (255, 255, 255)),
    ((255, 150, 0), (200, 100, 0), (255, 200, 100)),
    ((255, 0, 100), (200, 0, 50), (255, 100, 150)),
    ((150, 0, 255), (100, 0, 200), (200, 100, 255)),
    ((0, 255, 200), (0, 200, 150), (100, 255, 220)),
    ((255, 255, 0), (200, 200, 0), (255, 255, 150)),
    ((200, 200, 200), (100, 100, 100), (220, 220, 220)),
    ((255, 215, 0), (139, 69, 19), (255, 220, 100)),
    ((173, 216, 230), (0, 100, 200), (200, 230, 255)),
    ((255, 182, 193), (200, 100, 150), (255, 200, 210)),
    ((144, 238, 144), (0, 200, 0), (200, 255, 200)),
    ((255, 160, 122), (200, 100, 50), (255, 200, 180)),
    ((238, 130, 238), (150, 0, 200), (255, 200, 255)),
    ((255, 105, 180), (200, 0, 100), (255, 150, 200)),
]

BG_STYLES = ['gradient_horizontal', 'gradient_vertical', 'gradient_diagonal', 'gradient_radial',
    'solid_dark', 'solid_light', 'stars', 'confetti', 'rainbow', 'neon_grid', 'vintage', 'modern',
    'aurora', 'sunset', 'ocean', 'forest', 'galaxy', 'fire', 'ice', 'dark_glow']

TEXT_STYLES = ['normal', 'shadow', 'glow', 'outline', '3d', 'neon', 'chrome', 'emboss', 'engrave',
    'glass', 'gradient_text', 'rainbow_text', 'stroke', 'double_shadow', 'fire_text', 'ice_text',
    'blood_text', 'gold_text', 'hologram', 'matrix']

OVER_TEXT_TEMPLATE = "𝙂𝙖𝙢𝙚 𝙤𝙫𝙚𝙧\n{user} ⋆｡ﾟ｡𝐂ʏᴜ 𝐑ᴇ मदरचोद 𝘚𝘛𝘙𝘖𝘔 बाप के सामने 𝐅ʏᴛᴇʀ 𝐁ᴀɴᴇɢᴀ ⋆𓂃 ོ☼𓂃 \nHello hello?? Oxygen aarahi है? रण्डी पुत्र !"
