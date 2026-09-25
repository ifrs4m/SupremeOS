"""Brand safe-word defence — shared by the userbot layer and the hosted
battle-bots.

Definition of defamation = a protected safe word + an insult token in the
same message. On a hit the bot replies with one of SAFE_ROASTS instead of
echoing the insult through its account.
"""
import random
import re

SAFE_WORDS = ["supreme", "sam", "xeron", "deepak", "team supreme", "sayro", "meri"]
_SAFE_RE = re.compile(
    r"\b(team\s+supreme|supreme|sayro|xeron|deepak|sam|meri)\b", re.IGNORECASE)

_INSULT_RE = re.compile(
    r"(?:मादरचोद|मादरभोसड़ी|मांचोद|माँचोद|बहनचोद|बहिनचोद|बेहनचोद|भोसड़ी|भोसड़ा|"
    r"चूतिया|चूतिये|चूत|गांड|गांडू|रांड|रंडी|कुतिया|कुटिया|कुत्ता|कुत्ते|लौड़ा|लोड़ा|लंड|"
    r"साला|साले|साली|टट्टी|हरामी|हरामखोर|सुअर|कमीना|कमीने|बकचोद)|"
    r"\b(?:madarchod|randal|radnlal|randyke|rndi|makichut|jhaat|Jhaat|jaat|jh2|randi|randyk|land|chusta|chussa|maadarchod|maachod|mc|mkc|bhenchod|"
    r"behenchod|behnchod|bc|bkl|gnd|gndu|papa|bahanchod|bsdk|rndy|bhosdi|bhosda|bhosde|bhosri|"
    r"gaandu|gandu|gndu)"
    r"|\b(?:gaand|gand|chut|sala|sali|saale|saali)\b|"
    r"\b(?:chutiya|chutiye|chutiyapa|chudkad|chod|choda|chudk|chode|chodu|chaka|chhaka|chhke|chhake|cud|cudai|chudai|chudak|"
    r"lauda|laude|lavde|lavda|loda|lun|lode|lund|randi|Randi|randwe|randwa|kuttiya|kutiya|"
    r"kutta|kutte|saala|saale|saali|harami|haraami|haramkhor|kamina|kamine|"
    r"kamini|suar|suwar|tatti|tharki|bakchodi|bakchod|baklol|bkl)\b|"
    r"\b(?:fuck|fck|fuk|asshole|arsehole|bitch|motherfucker|whore|slut|cunt|dickhead|bullshit)\b",
    re.IGNORECASE)

SAFE_ROASTS = [
    "Teri maa randy",
    "Lun lele lode",
    "Acha lode!?",
    "Apni gand marwa bacche",
    "Random nalle ise defame karega? Pehle LEVEL bdha apna.",
    "Bhav du?",
    "Teri maa ki chut kitni soft hai",
    "Napunshak teri maa 100 suar chode",
    "Loda chus le mera--!",
    "tu fameless tatte , take my Dihh!",
]


def is_safe_line(text) -> bool:
    """True if the text mentions a protected safe word."""
    return bool(text and _SAFE_RE.search(text))


def is_defamatory(text) -> bool:
    """Defamation = a protected word + an insult, same message."""
    return bool(text and _SAFE_RE.search(text) and _INSULT_RE.search(text))


def random_roast() -> str:
    return random.choice(SAFE_ROASTS)