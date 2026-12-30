"""
receipt_vocab.py  -  every word list the receipt pipeline uses, in one place.

Data only (plus one matcher).  receipt_geometry.py (merchant / total / payment) and receipt_classifier.py
(category rules) both read from here, so a new chain or a new noise word is ONE line of data, never a new
function.  Words are written the way _normalize() sees them: lowercase, no accents, no apostrophes.

Never add merchants taken from the evaluation receipts (eval_labels.json): that leaks the test set.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

# ---------------------------------------------------------------------------- merchants
# Known chains: display name -> (expense category, spellings found on receipts).
# A spelling matches whole words; its last word may run on ("mcdonald" matches "mcdonalds").
BRANDS = {
    "McDonald's": ("Meal", ["mcdonald", "mc donald"]),
    "Burger King": ("Meal", ["burger king"]),
    "KFC": ("Meal", ["kfc"]),
    "Starbucks": ("Meal", ["starbucks"]),
    "Pizza Hut": ("Meal", ["pizza hut"]),
    "Domino's": ("Meal", ["dominos"]),
    "Subway": ("Meal", ["subway"]),
    "O'Tacos": ("Meal", ["otacos", "o tacos"]),
    "Amoud": ("Meal", ["amoud"]),
    "Afriquia": ("Fuel", ["afriquia"]),
    "TotalEnergies": ("Fuel", ["totalenergies", "total energies", "station total"]),
    "Shell": ("Fuel", ["shell"]),
    "Winxo": ("Fuel", ["winxo"]),
    "Petrom": ("Fuel", ["petrom"]),
    "Ziz": ("Fuel", ["ziz"]),
    "Ola Energy": ("Fuel", ["ola energy", "oilibya"]),
    "ibis": ("Hotel", ["ibis"]),
    "Sofitel": ("Hotel", ["sofitel"]),
    "Novotel": ("Hotel", ["novotel"]),
    "Kenzi": ("Hotel", ["kenzi"]),
    "Pullman": ("Hotel", ["pullman"]),
    "Mövenpick": ("Hotel", ["movenpick"]),
    "Onomo": ("Hotel", ["onomo"]),
    "Barceló": ("Hotel", ["barcelo"]),
    "Radisson": ("Hotel", ["radisson"]),
    "Marriott": ("Hotel", ["marriott"]),
    "Hyatt": ("Hotel", ["hyatt"]),
    "Fairmont": ("Hotel", ["fairmont"]),
    "Indigo": ("Parking", ["indigo"]),
    "Marjane": ("Miscellaneous", ["marjane"]),
    "Carrefour": ("Miscellaneous", ["carrefour"]),
    "Acima": ("Miscellaneous", ["acima"]),
    "Label'Vie": ("Miscellaneous", ["label vie", "labelvie"]),
    "BIM": ("Miscellaneous", ["bim"]),
    "Aswak Assalam": ("Miscellaneous", ["aswak assalam"]),
    "Atacadão": ("Miscellaneous", ["atacadao"]),
    "Maroc Telecom": ("Miscellaneous", ["maroc telecom"]),
    "inwi": ("Miscellaneous", ["inwi"]),
    "Lydec": ("Miscellaneous", ["lydec"]),
    "Redal": ("Miscellaneous", ["redal"]),
    "Amendis": ("Miscellaneous", ["amendis"]),
    "ONCF": ("Miscellaneous", ["oncf"]),
    "CTM": ("Miscellaneous", ["ctm"]),
    "Royal Air Maroc": ("Miscellaneous", ["royal air maroc"]),
    "Autoroutes du Maroc": ("Miscellaneous", ["autoroutes du maroc"]),
    "Decathlon": ("Miscellaneous", ["decathlon"]),
    "IKEA": ("Miscellaneous", ["ikea"]),
}

# Generic shop words in a merchant name -> category (weaker than a brand).
SHOP_WORDS = {
    "Meal": ["restaurant", "resto", "brasserie", "pizzeria", "trattoria", "snack", "salon de the", "glacier",
             "grill", "cafe", "coffee", "patisserie", "boulangerie", "viennoiserie"],
    "Hotel": ["hotel", "riad", "maison d hotes", "auberge"],
    "Parking": ["parking", "gardien de voiture", "stationnement"],
    "Fuel": ["station service"],
    "Miscellaneous": ["pharmacie", "parapharmacie"],
}

# Header lines that are never the merchant name: contact / staff / table / order / registration words.
HEADER_NOISE = ["tel", "telephone", "fax", "gsm", "table", "couvert", "couverts", "vendeur", "serveur",
                "caissier", "caisse", "locator", "order", "commande",
                # address lines ("Centre Commercial Sela Gallery", "Angle Bd Zerktouni et Rue...") are never the name
                "commercial", "gallery", "mall", "avenue", "rue", "boulevard", "bd", "angle", "residence",
                "immeuble", "lotissement", "quartier"]
# Registration ids: one of these words followed by a number (ICE:0016..., IF 4014..., PATENTE : 39...).
ID_WORDS = ["ice", "if", "rc", "pat", "patente", "cnss", "siret", "siren", "tva", "tp"]
ID_DIGITS = 6                                   # a run of this many digits is an id, not a name
# A merchant line made only of these words is a document title: report no merchant.
DOCUMENT_TITLE_WORDS = {"receipt", "invoice", "document", "provisoire", "ticket", "facture", "note", "addition",
                        "recu", "reçu", "de", "caisse", "bon", "commande", "duplicata", "copie", "client", "n", "no"}

# Labels in front of the receipt's own number (its transaction id), most specific first.
# "Ticket : 422", "FACTURA SIMPLIFICADA Num: 0020...", "1-NOTE 010090/1", "Facture N° 45468", "Order: 20"
RECEIPT_NO_LABELS = ("ticket", "facture", "factura", "invoice", "receipt", "recu", "note", "bon", "transaction",
                     "trx", "num", "numero", "no", "commande", "order", "pedido")

# ---------------------------------------------------------------------------- payment lines (parser)
PAYMENT_EXACT = ("cash", "cashless", "carte", "card", "cb", "cheque", "chèque", "payment", "paiement")
PAYMENT_FUZZY = ("comptant", "especes", "espece", "espèces", "espèce")   # long enough that OCR typos still match
CHANGE_EXACT = ("rendu", "change", "cambio")    # cambio: Spanish receipts ("Cambio 1.00" = change given back)
CHANGE_FUZZY = ("monnaie",)
# Tax lines (a whole word, so "livraison" never matches "iva"): their amount is not an item.
TAX_WORDS = ("tva", "tua", "vat", "iva", "tax")
# A line starting with one of these is receipt information, never an item: "Tel. : 05.24.42.41.00", "Table : 136"
INFO_LINE_WORDS = ("tel", "telephone", "fax", "gsm", "table", "couvert", "couverts", "vendeur", "serveur",
                   "caissier", "caisse", "ice", "rc", "patente", "cnss", "if")

# ---------------------------------------------------------------------------- category signals (classifier)
# One strong word, or two of the weaker ones, anywhere on the receipt -> it is a restaurant ticket.
RESTAURANT_STRONG = {"serveur", "serveuse", "couvert", "couverts", "convive", "convives", "pourboire", "addition"}
RESTAURANT_WEAK = {"emporter", "plat", "plats", "menu", "entree", "dessert"}
RESTAURANT_PHRASES = ["eat in", "take away", "takeaway", "dine in", "sur place", "a emporter"]
FUEL_WORDS = ["gasoil", "gazoil", "gas oil", "diesel", "sans plomb", "carburant", "essence", "gpl"]
# an item is a drink when its first word is one of these (or starts with a stem)
DRINK_WORDS = {"cafe", "cafes", "coffee", "the", "tea", "eau", "water", "jus", "juice", "latte", "soda", "coca",
               "pepsi", "fanta", "sprite", "schweppes", "bahia", "oulmes", "sidi", "limonade", "citronnade",
               "mojito", "smoothie", "milkshake", "frappe", "infusion", "tisane", "verveine", "biere", "beer",
               "vin", "wine", "casablanca", "heineken", "flag", "americano", "macchiato", "chocolat"}
DRINK_STEMS = ("capp", "capu", "espres", "expres", "nespres")


# ---------------------------------------------------------------------------- the one matcher
def normalize(text: Optional[str]) -> str:
    """lowercase, accents and apostrophes removed, everything else that is not a letter or digit -> space."""
    text = unicodedata.normalize("NFKD", (text or "").replace("'", "").replace("’", ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _spelling_at(toks: list[str], parts: list[str]) -> int:
    """index where the spelling starts in toks (whole words, last word may run on), else -1."""
    for i in range(len(toks) - len(parts) + 1):
        if toks[i:i + len(parts) - 1] == parts[:-1] and toks[i + len(parts) - 1].startswith(parts[-1]):
            return i
    return -1


def find_brand(text: Optional[str]) -> Optional[tuple]:
    """-> (display name, category, word index where it starts) for the first known brand in text, else None."""
    toks = normalize(text).split()
    for name, (category, spellings) in BRANDS.items():
        for sp in spellings:
            at = _spelling_at(toks, sp.split())
            if at >= 0:
                return name, category, at
    return None


def find_shop_word(text: Optional[str]) -> Optional[tuple]:
    """-> (category, word) for the longest generic shop word in text, else None."""
    norm = f" {normalize(text)} "
    hits = [(cat, w) for cat, words in SHOP_WORDS.items() for w in words if f" {w} " in norm]
    return max(hits, key=lambda h: len(h[1])) if hits else None
