"""Low-cost, explainable metadata hints shared by analytics and offline inventory."""

import re

ENGLISH = frozenset(
    "the and for your you are has have this to from of on we with our is was in will can please thank thanks order payment account update shipping receipt invoice confirm meeting".split()  # noqa: SIM905 - compact word list
)
FRENCH = frozenset(
    "le la les un une des votre vos vous nous merci du aux au et à pour avec sur par dans est cette bonjour cordialement commande paiement facture compte livraison rendez confirmation".split()  # noqa: SIM905 - compact word list
)
ARABIC = re.compile(r"[\u0620-\u064a\u066e-\u06d3\u0750-\u077f]")
WORDS = re.compile(r"[^\W\d_]+")


def language(text):
    # A label is an estimate, not a claim to identify every language or script.
    text = text[:2048].casefold()
    words = WORDS.findall(text)
    if len(ARABIC.findall(text)) >= max(4, sum(map(len, words)) // 3):
        return "Arabic script"
    en = sum(word in ENGLISH for word in words)
    fr = sum(word in FRENCH for word in words)
    if fr >= 2 and fr > en:
        return "Likely French"
    if en >= 2 and en > fr:
        return "Likely English"
    return "Other / uncertain"


def inventory_path(index):
    return index.parent / "analytics" / "inventory.sqlite"
