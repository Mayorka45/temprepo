"""
receipt_classifier.py  -  expense category for a scanned receipt, learned from examples.

Learned from labelled receipts, with a small rules layer in front of the model:

    * a small built-in seed set (SEED below, plain data, edit freely),
    * every correction you make with learn()  (weighted x3, saved to memory_path).

How it decides
    0. Your own corrections win (user_memory).  Then rules run before the model: known chains / shop words
       in the merchant name, fuel lines, restaurant lines (waiter, covers, tip, "eat in"...).  Every word list
       lives in receipt_vocab.py, shared with the parser.  A drinks-only receipt is treated as food, with review.
    1. Each receipt becomes one sparse vector made of three blocks:
         merchant  - character 2-5-grams of the merchant name   ("MARJAME" still looks like "MARJANE")
         items     - character n-grams of the item lines, price-weighted, digits dropped
         context   - character n-grams of the other receipt lines (Serveur, Couvert, Pompe...)
    2. Two models vote on that vector: a similarity-weighted nearest-neighbour vote (also gives the
       "evidence": which known receipts yours resembles) and a logistic regression.
    3. Optional (use_ml_fallback=True): the same two models on a multilingual sentence embedding, so
       dishes / merchants never seen in training are still understood semantically.  A zero-shot prior
       (similarity of the receipt to a plain-language description of each class) is blended in too.
    4. A receipt that is far from everything seen so far gets a lower confidence -> needs_review, and
       if its nearest known example is below REVIEW_MAX_SIM it is always sent to review.
    5. A merchant you corrected before is recognised by nearest-neighbour on the merchant name alone
       (typo tolerant) and wins immediately: method "user_memory".

    from receipt_classifier import ReceiptClassifier, classify_fields

    clf = ReceiptClassifier(memory_path="receipt_memory.json")
    clf.classify(merchant, line_items, raw_lines=ocr_texts)
    clf.learn("CAFE DES ARTS", "Lunch", line_items, raw_lines)          # user correction
    clf.evaluate()                                                       # 5-fold accuracy + errors

Categories: Breakfast, Lunch, Dinner, Hotel, Parking, Fuel, Miscellaneous, each mapped to the company expense
sheet column in COMPANY_COLUMN (P. déj, Déj., Dîner, Hôtel, Park., Divers; Fuel -> Divers + review).
classify_fields() also returns mois / annee from the receipt date.  (Kms = distance travelled is a number
the user enters per trip; a receipt cannot tell it, so it is never predicted.)
Meals: the model only decides "this is food"; the time on the receipt (or passed as time=) picks Breakfast /
Lunch / Dinner.  No time -> the user chooses among the three, and learn(..., "Lunch") teaches the model.
The clock also sends to review: 00:00-04:59 (late dinner or early breakfast), within 30 min of a boundary,
and drink-only receipts (a coffee break is not clearly a meal).

Result keys: category, confidence, method, needs_review, alternatives, evidence (+ time, choices when relevant).
method is one of: "user_memory" | "merchant_dictionary" | "fuel_keywords" | "restaurant_signals" |
"drinks_only" | "ml_char_ngram" |
"ml_embedding_ensemble" | "default".  ML results also carry max_sim (similarity to the nearest known receipt).

Needs: numpy, scipy, scikit-learn.  Optional: sentence-transformers (for use_ml_fallback=True).
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import sys
import unicodedata
from pathlib import Path
from typing import Optional, Sequence

import numpy as np
from scipy import sparse
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import normalize

CATEGORIES = ["Breakfast", "Lunch", "Dinner", "Hotel", "Parking", "Fuel", "Miscellaneous"]
MEALS = ["Breakfast", "Lunch", "Dinner"]
KMS = "Kms"                          # distance travelled: a number the user enters, never predicted
MODEL_CLASSES = ["Meal", "Hotel", "Parking", "Fuel", "Miscellaneous"]   # what the trained model actually separates
DEFAULT_CATEGORY = "Miscellaneous"

# The company expense sheet (per-receipt lines: Date | ... | Km | Idm. Km | Divers | Park. | Déj. | Dîner | Hôtel | P. déj).
# Km / Idm. Km are typed in, never read from a receipt.  The "Frais fixes" (Véhicule, Local, Parking + Lavage +
# Ménage, GSM) are monthly fixed amounts, not receipts, so the classifier never fills them.
COMPANY_COLUMN = {"Breakfast": "P. déj", "Lunch": "Déj.", "Dinner": "Dîner", "Hotel": "Hôtel",
                  "Parking": "Park.", "Miscellaneous": "Divers", "Fuel": "Divers", "Meal": None}


def _label(category):
    """Breakfast / Lunch / Dinner are one class for the model ("it is food"); the clock decides which."""
    return "Meal" if category in MEALS else category

# ----------------------------------------------------------------------------
# Tunables
# ----------------------------------------------------------------------------
BLOCK_WEIGHTS = (1.0, 1.0, 0.5)   # merchant, items, context
USER_WEIGHT = 3.0                 # a correction counts as 3 seed examples
PART_WEIGHT = 0.5                 # each receipt also trains as "merchant alone" and "one item alone"
K_NEIGHBOURS = 7
KNN_BALANCE = 0.5                 # 0 = raw kNN vote, 1 = fully balanced. Seed CV: 0.5 lifts Meal recall
                                  # 0.79 -> 0.84 at the same review rate; 1.0 sends more to review
MEMORY_SIM = 0.90                 # merchant-name similarity that triggers user_memory
NOVELTY_SIM = 0.45                # nearest-example similarity at which the model is fully "at home"
MIN_CONFIDENCE = 0.30             # below this the answer is "Other"
REVIEW_BELOW = 0.60               # was 0.70; placeholder until tuned on real receipts
REVIEW_MAX_SIM = 0.25             # nearest known example less similar than this -> needs_review (seed CV: 63% right below, 84% above)
BREAKFAST_FROM, LUNCH_FROM, DINNER_FROM = 5, 11, 17   # hours: 05:00-10:59 breakfast, 11:00-16:59 lunch, 17:00-23:59 dinner
NIGHT_UNTIL = 5                                        # 00:00-04:59: late dinner or very early breakfast -> ask the user
NEAR_EDGE = 30                                         # minutes: this close to a boundary -> ask the user
EMBED_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"   # ~470 MB, handles French / Arabic / English

# Zero-shot prior (embedding mode only): how close the receipt is to a plain-language description of each class.
# It needs no training examples, so it helps with light food (glace, gaufre, msemen...) never seen in the seed.
ZERO_SHOT_WEIGHT = 0.25
CLASS_DESCRIPTIONS = {
    "Meal": "restaurant cafe snack patisserie glacier fast food repas boisson plat cafe jus glace sandwich",
    "Hotel": "hotel riad maison d hotes chambre nuitee taxe de sejour hebergement",
    "Parking": "parking stationnement gardien de voiture ticket de parking",
    "Fuel": "station service carburant gasoil diesel sans plomb essence pompe litres",
    "Miscellaneous": "supermarche transport vetements pharmacie facture divertissement frais administratifs",
}

# ----------------------------------------------------------------------------
# Rules that run BEFORE the model (after your own corrections, which always win).
# The words themselves live in receipt_vocab.py (shared with the parser); only the confidences are here.
# ----------------------------------------------------------------------------
from receipt_vocab import (DRINK_STEMS, DRINK_WORDS, FUEL_WORDS, RESTAURANT_PHRASES,  # noqa: E402
                           RESTAURANT_STRONG, RESTAURANT_WEAK, SHOP_WORDS, find_brand, find_shop_word)

RULE_CONF_BRAND, RULE_CONF_GENERIC = 0.93, 0.85   # a known chain / a generic shop word in the merchant name
RULE_CONF_FUEL = 0.90                             # a fuel line on the receipt
RULE_CONF_RESTAURANT = 0.80                       # waiter / covers / tip / "eat in" lines
RESTAURANT_WORDS = RESTAURANT_STRONG | RESTAURANT_WEAK
RESTAURANT_MIN = RESTAURANT_STRONG                # strong alone; the weak ones only count in pairs
GENERIC_WORDS = {w for words in SHOP_WORDS.values() for w in words}


def _phrase_in(phrase: str, text: str) -> bool:
    """whole-word phrase match on normalised text ("total energies" does not match "total")."""
    return f" {phrase} " in f" {text} "


def merchant_rule(merchant_norm: str):
    """-> (model class, what matched, confidence): a known chain first, else a generic shop word."""
    brand = find_brand(merchant_norm)
    if brand:
        return brand[1], brand[0], RULE_CONF_BRAND
    shop = find_shop_word(merchant_norm)
    if shop:
        return shop[0], shop[1], RULE_CONF_GENERIC
    return None


def fuel_rule(doc):
    """-> the fuel word found in the items / other lines, else None."""
    _, items, ctx = doc
    text = " ".join(t for t, _ in items) + " " + ctx
    for w in FUEL_WORDS:
        if _phrase_in(w, text):
            return w
    if _phrase_in("pompe", ctx) and (_phrase_in("litres", ctx) or _phrase_in("litre", ctx)):
        return "pompe + litres"
    return None


def restaurant_rule(doc):
    """-> the restaurant words found on the receipt (one strong word, or two weaker ones), else None."""
    _, items, ctx = doc
    words = set(ctx.split()) | {w for t, _ in items for w in t.split()}
    found = sorted(words & RESTAURANT_WORDS)
    text = ctx + " " + " ".join(t for t, _ in items)
    phrases = [ph for ph in RESTAURANT_PHRASES if _phrase_in(ph, text)]
    if words & RESTAURANT_MIN or len(found) >= 2 or phrases:
        return found + phrases
    return None


def drinks_only(doc) -> bool:
    """True when the receipt has items and every one of them is a drink."""
    items = [t.split() for t, _ in doc[1] if t.split()]
    if not items:
        return False
    return all(w[0] in DRINK_WORDS or w[0].startswith(DRINK_STEMS) for w in items)


# ----------------------------------------------------------------------------
# Seed data:  CATEGORY | MERCHANT | ITEM; ITEM; ... | CONTEXT LINE; CONTEXT LINE
# (F Fuel, G Groceries, D Dining, T Transport, S Shopping, U Utilities, E Entertainment, O Other, H Health)
# This is training data, not rules: add rows, or better, feed real corrections through learn().
# ----------------------------------------------------------------------------
_CODES = {"D": "Meal", "L": "Hotel", "P": "Parking", "F": "Fuel", "G": "Miscellaneous", "T": "Miscellaneous",
          "S": "Miscellaneous", "U": "Miscellaneous", "E": "Miscellaneous", "O": "Miscellaneous",
          "H": "Miscellaneous"}

SEED = """
G|MARJANE HYPERMARCHE|LAIT 1L 8.50; YAOURT DANONE 12.00; OEUFS X12 18.00; POULET 45.00|CARTE FIDELITE
G|ACIMA|PAIN 1.20; HUILE TABLE 5L 85.00; SUCRE 1KG 8.50|
G|CARREFOUR MARKET|TOMATE 1KG 6.00; OIGNON 4.50; POMME DE TERRE 5.00; BANANE 12.00|POIDS NET; TARE
G|ASWAK ASSALAM|FARINE 10KG 55.00; RIZ 1KG 14.00; LENTILLES 12.00|
G|LABEL VIE|FROMAGE LA VACHE QUI RIT 15.00; BEURRE 22.00; LESSIVE 49.00|CARTE FIDELITE
G|EPICERIE HANOUT AHMED|THE 12.00; SUCRE 9.00; HUILE 1L 18.00|
G|BOUCHERIE ATLAS|VIANDE HACHEE 1KG 90.00; AGNEAU 120.00|POIDS NET
G|PRIMEUR MARCHE CENTRAL|FRUITS 40.00; LEGUMES 30.00; CITRON 6.00|
G|ATACADAO|PATES 5.50; CONSERVE THON 14.00; SAVON 6.00; PAPIER TOILETTE 28.00|
G|SUPERETTE NOUR|EAU MINERALE 1.5L 5.00; BISCUIT 6.50; JUS 8.00; COUCHES 60.00|
G|BIM|SEMOULE 9.00; SARDINE 7.00; CONFITURE 14.00; EAU 5.00|
G|UNIPRIX|SHAMPOING 29.00; DETERGENT 38.00; MOUCHOIRS 10.00|
G|MARJANE MARKET|AVOCAT 1KG 25.00; POMMES 15.00; ORANGES 8.00; EAU MINERAL 6.00|
G|BOULANGERIE LA BAGUETTE|PAIN 10.00; BAGUETTE 3.00|
G|SUPERMARCHE AL AMANE|COCA COLA 12.00; CHIPS 6.00; EAU MINERALE 5.00; LAIT 8.50; FARINE 11.00|
D|RESTAURANT DAR ZELLIJ|HARIRA 30.00; TAJINE AGNEAU 120.00; PASTILLA 90.00; EAU MINERALE 20.00|SERVEUR : KARIM; TABLE 12; COUVERT 2
D|PIZZERIA ROMA|PIZZA MARGHERITA 60.00; COCA 15.00; TIRAMISU 35.00|SUR PLACE
D|MCDONALDS|BIG MAC MENU 55.00; MCFLURRY 20.00|A EMPORTER
D|KFC|BUCKET POULET 99.00; FRITES 15.00|SUR PLACE
D|STARBUCKS|LATTE 38.00; MUFFIN 25.00|
D|BURGER KING|WHOPPER 49.00; MENU 69.00|SUR PLACE
D|PATISSERIE BENNIS|MSEMEN 10.00; BAGHRIR 8.00; GATEAU 30.00; THE 12.00|
D|O TACOS|TACOS POULET 40.00; BOISSON 10.00|
D|RESTAURANT LA TABLE DU RIAD|COUSCOUS 110.00; SALADE MAROCAINE 40.00; BROCHETTES 95.00; THE VERT 20.00|COUVERT 4; SERVEUR : YOUSSEF
D|GLACIER IGLOO|GLACE 2 BOULES 20.00; GAUFRE 30.00|
D|CHEZ ALI|SANDWICH KEFTA 20.00; COCA COLA 8.00|
D|SALON DE THE LE JARDIN|THE VERT 25.00; PATISSERIES 40.00; JUS D ORANGE 18.00|
D|COFFEE SHOP MAARIF|ESPRESSO 15.00; CAPUCCINO 25.00; CHEESECAKE 35.00|
D|LA BRASSERIE|ENTRECOTE 140.00; FRITES 20.00; DESSERT 45.00; EAU MINERALE 25.00|ADDITION; TABLE 4
D|RESTO EL FNA|2 HARIRA 40.00; MECHOUI 180.00; CITRONNADE 20.00|POURBOIRE
D|CAFE DE FRANCE|NOUS NOUS 12.00; OMELETTE FROMAGE 35.00; PAIN BEURRE CONFITURE 20.00|SERVEUR : KARIM; TABLE 3
D|SNACK AL BARAKA|PANINI THON 25.00; FRITES 12.00; SODA 10.00|SUR PLACE
D|BRASSERIE DE LA GARE|STEAK FRITES 95.00; SALADE NICOISE 60.00; EAU PLATE 15.00|COUVERT 2; ADDITION
D|RESTAURANT AL FASSIA|RFISSA 110.00; ZAALOUK 35.00; BASTILLA AU LAIT 45.00|COUVERT 3
D|JUS ET SMOOTHIE BAR|JUS ORANGE PRESSE 20.00; MILKSHAKE FRAISE 30.00; PANACHE FRUITS 35.00|
D|PATISSERIE AMANDINE|CROISSANT 6.00; PAIN AU CHOCOLAT 7.00; CAFE NOIR 10.00|SUR PLACE
D|TRAITEUR AL WALIMA|BUFFET 20 PERSONNES 4000.00; PATISSERIES MAROCAINES 600.00|EVENEMENT; TRAITEUR
D|FAST FOOD EL HAMRI|HAMBURGER 30.00; FRITES 10.00; SODA 8.00|A EMPORTER
D|CREPERIE LA BRETONNE|CREPE NUTELLA BANANE 35.00; GALETTE COMPLETE 45.00; JUS 18.00|
D|SUSHI BAR TOKYO|PLATEAU SUSHI 160.00; SOUPE MISO 30.00|COUVERT 2
D|CAFE RESTAURANT ATLAS VIEW|PETIT DEJEUNER COMPLET 45.00; THE A LA MENTHE 15.00|TABLE 8; SERVEUR : AMINE
D|GRILL CHEZ OMAR|BROCHETTES KEFTA 50.00; SALADE 15.00; PAIN 3.00|SUR PLACE
D|PIZZA ROYALE|PIZZA 4 FROMAGES 70.00; LASAGNES 65.00|LIVRAISON
D|SALON DE THE DAR ESSALAM|THE A LA MENTHE 20.00; CORNES DE GAZELLE 30.00; JUS D ORANGE 18.00|
F|AFRIQUIA STATION|GAZOIL 300.00|POMPE 4; LITRES 30.5
F|TOTAL ENERGIES|SANS PLOMB 250.00|POMPE 2; LITRES 24
F|WINXO|GASOIL 200.00; LAVAGE 30.00|POMPE 1
F|SHELL|DIESEL 280.00; EAU 8.00|POMPE 3; LITRES 27
F|PETROM|SUPER SANS PLOMB 300.00|POMPE 5; LITRES 22.4
F|ZIZ|GASOIL 350.00|POMPE 2; LITRES 32.1
T|ONCF|BILLET TRAIN CASABLANCA MARRAKECH 130.00|
T|AUTOROUTES DU MAROC|PEAGE 40.00|
P|PARKING GUELIZ|STATIONNEMENT 10.00|
T|PETIT TAXI|COURSE TAXI 25.00|
T|CTM|BILLET AUTOCAR 180.00|
T|CAREEM|COURSE 45.00|
T|GARAGE EL AMAL|VIDANGE 250.00; FILTRE A HUILE 60.00; PNEU 400.00|
T|ROYAL AIR MAROC|BILLET AVION 1450.00|
T|SUPRATOURS|BILLET BUS 120.00|
S|ZARA|ROBE 299.00; PANTALON 249.00|ECHANGE 30 JOURS
S|DECATHLON|CHAUSSURES RUNNING 399.00; TEE SHIRT 79.00|
S|IKEA|MEUBLE 899.00; RIDEAU 149.00|
S|ELECTROPLANET|CHARGEUR 120.00; ECOUTEURS 199.00; TELEPHONE 2490.00|GARANTIE 2 ANS
S|LIBRAIRIE AL WARAKA|CAHIER 12.00; STYLO 5.00; LIVRE 90.00|
S|SEPHORA|PARFUM 650.00; MAQUILLAGE 220.00|
S|KIABI|CHEMISE 99.00; JEAN 149.00; VESTE 249.00|
S|BAZAR LAHLOU|VAISSELLE 80.00; USTENSILES 45.00|
S|MR BRICOLAGE|PEINTURE 220.00; OUTIL 90.00; VIS 12.00|
S|OPTIQUE SOLEIL|LUNETTES DE SOLEIL 250.00|
S|JUMIA|CLAVIER 150.00; CABLE USB 40.00|
S|LC WAIKIKI|VETEMENT ENFANT 99.00; CHAUSSURES 149.00|POINTURE
U|LYDEC|FACTURE EAU ELECTRICITE 450.00|CONSOMMATION KWH; RELEVE; COMPTEUR
U|INWI|RECHARGE 50.00|
U|MAROC TELECOM|ABONNEMENT FIBRE 299.00|NUMERO DE CONTRAT
U|ORANGE|FORFAIT INTERNET 100.00|
U|IAM|RECHARGE 20.00|
U|PRESSING NOUR|COSTUME 40.00; CHEMISE 15.00|
U|SALON DE COIFFURE|COUPE 40.00; BARBE 20.00|
U|REDAL|FACTURE ELECTRICITE 380.00|CONSOMMATION; PERIODE
U|AMENDIS|FACTURE EAU 210.00|COMPTEUR; RELEVE
U|HAMMAM LALLA|ENTREE 15.00; GOMMAGE 50.00; MASSAGE 100.00|
U|ASSURANCE WAFA|PRIME ASSURANCE 1200.00|
U|DEPOT BUTANE|BOUTEILLE BUTANE 40.00|
U|CYBER PHOTOCOPIE|PHOTOCOPIE 20.00; IMPRESSION 15.00|
E|MEGARAMA|PLACE CINEMA 2 x 60.00; POP CORN 30.00|SEANCE 20H; SALLE 3
E|CINE ATLAS|PLACE 50.00|SEANCE 18H; SIEGE F12
E|BOWLING CITY|PARTIE BOWLING 80.00; LOCATION CHAUSSURES 10.00|
E|NETFLIX|ABONNEMENT MENSUEL 90.00|
E|SPOTIFY|PREMIUM 40.00|
E|MUSEE YVES SAINT LAURENT|ENTREE 70.00|
E|OASIRIA AQUAPARK|ENTREE ADULTE 200.00; ENTREE ENFANT 150.00|
E|PLAYSTATION STORE|JEU 400.00|
E|THEATRE ROYAL|BILLET SPECTACLE 250.00|
E|KARTING MARRAKECH|SESSION KARTING 200.00|
E|SHAHID VIP|ABONNEMENT 60.00|
O|ASSOCIATION AL AMAL|DON 100.00|
O|COMMUNE URBAINE|TIMBRE FISCAL 20.00; TAXE 50.00|
O|ATTIJARIWAFA BANK|FRAIS TENUE DE COMPTE 30.00|
O|ETUDE NOTAIRE|HONORAIRES 1500.00|
O|DIVERS|ARTICLE 10.00|
H|PHARMACIE CENTRALE|DOLIPRANE 1G 22.00; SIROP 45.00; PANSEMENT 12.00|ORDONNANCE
H|PHARMACIE ATLAS|VITAMINE C 35.00; CREME 60.00|
H|PARAPHARMACIE BEAUTE|SOIN VISAGE 120.00; THERMOMETRE 40.00|
H|CLINIQUE AL MANAR|CONSULTATION 300.00|MEDECIN; MUTUELLE
H|LABORATOIRE ANALYSES|ANALYSE SANG 150.00|
H|CABINET DENTAIRE|CONSULTATION DENTISTE 250.00; DETARTRAGE 300.00|
L|HOTEL ATLAS MARRAKECH|CHAMBRE DOUBLE 2 NUITS 1800.00; TAXE DE SEJOUR 40.00|RECEPTION; CHECK OUT
L|RIAD DAR SOUKAINA|NUITEE 900.00; PETIT DEJEUNER 80.00|
L|HOTEL IBIS CASABLANCA|CHAMBRE SINGLE 650.00; TAXE DE SEJOUR 20.00|NUMERO DE CHAMBRE; NUITS 1
L|SOFITEL AGADIR|HEBERGEMENT 2400.00; SPA 300.00|CHECK OUT
L|MAISON D HOTES AL BAHJA|NUITEE 600.00|
L|KENZI HOTEL|CHAMBRE 1100.00; MINIBAR 60.00; TAXE DE SEJOUR 20.00|RECEPTION
L|AUBERGE DU DESERT|NUIT 450.00; DEMI PENSION 150.00|
L|PULLMAN MAZAGAN|SEJOUR 2 NUITS 3200.00|FOLIO; CHAMBRE 412
P|PARKING MARCHE CENTRAL|STATIONNEMENT 5.00|
P|PARKING AEROPORT MENARA|PARKING 24H 60.00|TICKET; ENTREE; SORTIE
P|GARDIEN DE VOITURE|PARKING 3.00|
P|INDIGO PARKING|STATIONNEMENT 2H 30.00|TICKET SORTIE
P|PARKING MOROCCO MALL|PARKING 10.00|
P|PARKING GARE CASA VOYAGEURS|STATIONNEMENT JOURNEE 40.00|
"""


# ----------------------------------------------------------------------------
# Text -> model input   (plain string methods only)
# ----------------------------------------------------------------------------
def _norm(text: Optional[str]) -> str:
    """lowercase, accents removed, every non-alphanumeric character becomes a space."""
    text = (text or "").replace("œ", "oe").replace("Œ", "oe").replace("&", " and ")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c.lower() if c.isalnum() else " " for c in text if not unicodedata.combining(c))
    return " ".join(text.split())


def _words(text: Optional[str]) -> str:
    """_norm without tokens that have no letter in them (quantities, prices, ticket numbers)."""
    return " ".join(t for t in _norm(text).split() if any(c.isalpha() for c in t))


def _amount(value) -> float:
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _prepare(merchant, line_items, raw_lines):
    """-> (merchant text, [(item text, price weight)], context text)"""
    items = []
    for it in line_items or []:
        text = _words(it.get("line"))
        if sum(c.isalpha() for c in text) < 2:
            continue
        items.append((text, 1.0 + min(math.log10(1.0 + _amount(it.get("amount"))), 2.0)))
    return _norm(merchant), items, _words(" ".join(raw_lines or []))


def _doc_text(doc) -> str:
    m, items, ctx = doc
    return f"{m}. {' '.join(t for t, _ in items)[:300]}. {ctx[:150]}"


def _parse_item(text: str) -> dict:
    tail = text.split()[-1] if text.split() else ""
    try:
        return {"line": text, "amount": float(tail)}
    except ValueError:
        return {"line": text}


def _parse_clock(tok: str, nxt: str = ""):
    """'13:45', '13:45:10', '13h45', '1:45 PM' -> minutes since midnight, else None (plain string methods)."""
    tok = tok.strip(".,;()[]").lower()
    if tok[:1].isdigit() and "t" in tok and ":" in tok:       # ISO 2026-10-30T13:45:00
        tok = tok.split("t")[-1]
    for sep in (":", "h"):
        parts = tok.split(sep)
        if len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) <= 2 and parts[1][:2].isdigit() \
                and len(parts[1]) >= 2:
            h, m = int(parts[0]), int(parts[1][:2])
            suffix = parts[1][2:] or nxt.lower().strip(".")
            if suffix in ("pm", "p") and h < 12:
                h += 12
            if suffix in ("am", "a") and h == 12:
                h = 0
            if h < 24 and m < 60:
                return h * 60 + m
    return None

def _strings(obj):
    """Every string inside a parsed JSON structure (dict / list / str), depth first."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def find_minutes(time=None, raw_lines: Optional[Sequence[str]] = None):
    """Time of day from an explicit value (datetime / time / string) or, failing that, the OCR lines."""
    if isinstance(time, _dt.datetime):
        return time.hour * 60 + time.minute
    if isinstance(time, _dt.time):
        return time.hour * 60 + time.minute
    texts = ([time] if isinstance(time, str) else []) + [str(x) for x in (raw_lines or [])]
    for text in texts:
        toks = text.split()
        for i, tok in enumerate(toks):
            found = _parse_clock(tok, toks[i + 1] if i + 1 < len(toks) else "")
            if found is not None:
                return found
    return None


def meal_for(minutes: int):
    """-> (Breakfast | Lunch | Dinner, True when the clock alone can't decide)

    Unsure when within NEAR_EDGE minutes of a boundary, or anywhere in the night window
    00:00-04:59 (a late dinner and a very early breakfast look the same): shown as Dinner, user decides."""
    hour = minutes / 60
    if hour < NIGHT_UNTIL:
        return "Dinner", True
    meal = "Breakfast" if BREAKFAST_FROM <= hour < LUNCH_FROM else "Lunch" if LUNCH_FROM <= hour < DINNER_FROM else "Dinner"
    edges = (BREAKFAST_FROM * 60, LUNCH_FROM * 60, DINNER_FROM * 60)
    near = any(min(abs(minutes - e), 1440 - abs(minutes - e)) <= NEAR_EDGE for e in edges)
    return meal, near


# ----------------------------------------------------------------------------
# Features
# ----------------------------------------------------------------------------
def _char_tfidf(lo: int, hi: int) -> TfidfVectorizer:
    return TfidfVectorizer(analyzer="char_wb", ngram_range=(lo, hi), sublinear_tf=True)


class _Featurizer:
    """merchant | items | context  ->  one L2-normalised sparse row per receipt."""

    def fit(self, docs):
        self.vm, self.vi, self.vc = _char_tfidf(2, 5), _char_tfidf(2, 5), _char_tfidf(3, 5)
        self.vm.fit([d[0] for d in docs if d[0]] or ["x"])
        self.vi.fit([t for d in docs for t, _ in d[1]] or ["x"])
        self.vc.fit([d[2] for d in docs if d[2]] or ["x"])
        return self

    def merchant(self, merchants):
        return self.vm.transform(merchants)

    def transform(self, docs):
        n = len(docs)
        M = self.vm.transform([d[0] for d in docs])
        C = self.vc.transform([d[2] for d in docs])
        flat = [(i, t, w) for i, d in enumerate(docs) for t, w in d[1]]
        if flat:
            X = self.vi.transform([t for _, t, _ in flat])
            A = sparse.csr_matrix(([w for _, _, w in flat], ([i for i, _, _ in flat], range(len(flat)))),
                                  shape=(n, len(flat)))
            I = normalize(A @ X)               # price-weighted mean of the item vectors
        else:
            I = sparse.csr_matrix((n, len(self.vi.vocabulary_)))
        bm, bi, bc = BLOCK_WEIGHTS
        return normalize(sparse.hstack([bm * M, bi * I, bc * C]).tocsr())


def _sims(X, q) -> np.ndarray:
    s = X @ q.T
    return (s.toarray() if sparse.issparse(s) else np.asarray(s)).ravel()


class _View:
    """One feature space (sparse chars or dense embeddings) with a kNN vote and a logistic regression."""

    def __init__(self, X, y, w, n_classes):
        self.X, self.y, self.w, self.n = X, y, w, n_classes
        # kNN votes are scaled by 1 / class size (like class_weight="balanced"), so the big Miscellaneous
        # class does not win every close call just by having more examples
        mass = np.bincount(y, weights=w, minlength=n_classes)
        self.balance = np.where(mass > 0, mass.sum() / (n_classes * np.maximum(mass, 1e-9)), 0.0) ** KNN_BALANCE
        self.lr = None
        if len(set(y.tolist())) >= 2:
            self.lr = LogisticRegression(C=20.0, max_iter=3000, class_weight="balanced")
            self.lr.fit(X, y, sample_weight=w)

    def knn(self, q):
        s = _sims(self.X, q)
        order = np.argsort(-s)[:K_NEIGHBOURS]
        p = np.zeros(self.n)
        for i in order:
            p[self.y[i]] += self.w[i] * self.balance[self.y[i]] * max(s[i], 0.0) ** 3
        tot = p.sum()
        return (p / tot if tot > 0 else np.full(self.n, 1.0 / self.n)), float(s[order[0]]), order, s

    def logreg(self, q):
        if self.lr is None:
            return np.full(self.n, 1.0 / self.n)
        p = np.zeros(self.n)
        p[self.lr.classes_] = self.lr.predict_proba(q)[0]
        return p


# ----------------------------------------------------------------------------
# Classifier
# ----------------------------------------------------------------------------
class ReceiptClassifier:
    def __init__(self, use_ml_fallback: bool = True, memory_path: Optional[str] = None,
                 ml_model: str = EMBED_MODEL, use_seed: bool = True):
        """use_ml_fallback=True (default) adds the multilingual embedding models; if sentence-transformers is
        not installed it silently falls back to the letter n-gram models."""
        self.use_embeddings = use_ml_fallback
        self.categories = list(CATEGORIES)
        self._classes = list(MODEL_CLASSES)
        self._cidx = {c: i for i, c in enumerate(self._classes)}
        self.embed_model = ml_model
        self.memory_path = Path(memory_path) if memory_path else None
        self._embedder = None
        self._emb_failed = False
        self._emb_cache: dict[str, np.ndarray] = {}
        self._examples: list[dict] = []
        self._model = None
        if use_seed:
            for line in SEED.strip().splitlines():
                code, merchant, items, ctx = (line.split("|") + ["", ""])[:4]
                self._add(merchant, [_parse_item(s.strip()) for s in items.split(";") if s.strip()],
                          [s.strip() for s in ctx.split(";") if s.strip()], _CODES[code.strip()], user=False)
        self._load()

    # ---- examples & user memory --------------------------------------------
    def _add(self, merchant, line_items, raw_lines, category, user: bool):
        doc = _prepare(merchant, line_items, raw_lines)
        shown = " ".join(t for t, _ in doc[1][:2])
        self._examples.append({
            "doc": doc, "category": _label(category), "user": user,
            "label": f"{(merchant or '?').strip()} [{shown[:30]}]" if shown else (merchant or "?").strip(),
            "raw": {"merchant": merchant, "line_items": list(line_items or []),
                    "raw_lines": list(raw_lines or []), "category": category},
        })
        self._model = None

    def learn(self, merchant: str, category: str, line_items: Optional[Sequence[dict]] = None,
              raw_lines: Optional[Sequence[str]] = None) -> None:
        """Remember a correction.  Pass line_items / raw_lines too and the model learns from the items as well."""
        if _label(category) not in self._cidx:
            raise ValueError(f"Unknown category {category!r}. Choose one of {self.categories}.")
        key = _norm(merchant)
        if not key:
            return
        self._examples = [e for e in self._examples if not (e["user"] and e["doc"][0] == key)]
        self._add(merchant, line_items, raw_lines, category, user=True)
        self._save()

    def learn_fields(self, fields: dict, category: str, raw_lines: Optional[Sequence[str]] = None) -> None:
        items = (fields.get("reconciliation") or {}).get("line_items") or []
        self.learn(fields.get("merchant") or "", category, items, raw_lines)

    def learn_many(self, rows: Sequence[dict]) -> None:
        """rows: {"merchant", "line_items", "raw_lines", "category"} - e.g. your labelled parsed receipts."""
        for r in rows:
            if _label(r.get("category")) in self._cidx and _norm(r.get("merchant")):
                self._examples = [e for e in self._examples
                                  if not (e["user"] and e["doc"][0] == _norm(r["merchant"]))]
                self._add(r["merchant"], r.get("line_items"), r.get("raw_lines"), r["category"], user=True)
        self._save()

    def forget(self, merchant: str) -> None:
        key = _norm(merchant)
        before = len(self._examples)
        self._examples = [e for e in self._examples if not (e["user"] and e["doc"][0] == key)]
        if len(self._examples) != before:
            self._model = None
            self._save()

    def _save(self) -> None:
        if self.memory_path:
            rows = [e["raw"] for e in self._examples if e["user"]]
            self.memory_path.write_text(json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")

    def _load(self) -> None:
        if not (self.memory_path and self.memory_path.exists()):
            return
        try:
            data = json.loads(self.memory_path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):                      # old format: {merchant: category}
            data = [{"merchant": k, "category": v} for k, v in data.items()]
        for r in data:
            if _label(r.get("category")) in self._cidx and _norm(r.get("merchant")):
                self._add(r["merchant"], r.get("line_items"), r.get("raw_lines"), r["category"], user=True)

    # ---- embeddings (optional) ---------------------------------------------
    def _embed(self, texts: Sequence[str]) -> Optional[np.ndarray]:
        if not self.use_embeddings or self._emb_failed:
            return None
        need = [t for t in dict.fromkeys(texts) if t not in self._emb_cache]
        if need:
            try:
                if self._embedder is None:
                    from sentence_transformers import SentenceTransformer
                    self._embedder = SentenceTransformer(self.embed_model)
                vecs = self._embedder.encode(need, normalize_embeddings=True, show_progress_bar=False)
            except Exception:
                self._emb_failed = True
                return None
            self._emb_cache.update(zip(need, vecs))
        return np.vstack([self._emb_cache[t] for t in texts])

    def _zero_shot(self, qe):
        """Class probabilities from the similarity between the receipt embedding and each class description."""
        descs = self._embed([_norm(CLASS_DESCRIPTIONS[c]) for c in self._classes])
        if descs is None:
            return None
        s = descs @ qe[0]
        p = np.exp((s - s.max()) / 0.05)
        return p / p.sum()

    # ---- training ------------------------------------------------------------
    def _fit(self):
        exs = [e for e in self._examples if e["category"] in self._cidx]
        if not exs:
            raise RuntimeError("No training examples: enable use_seed or call learn().")
        docs = [e["doc"] for e in exs]
        y = [self._cidx[e["category"]] for e in exs]
        owner = list(range(len(exs)))            # row -> example it came from (for the evidence text)
        w = [USER_WEIGHT if e["user"] else 1.0 for e in exs]
        # data augmentation: the merchant alone and every item alone are labelled training rows too,
        # so a new merchant with a familiar dish (or the reverse) still finds neighbours
        for n, (e, base) in enumerate(zip(exs, list(w))):
            m, items, _ = e["doc"]
            parts = ([(m, [], "")] if m else []) + [("", [(t, wt)], "") for t, wt in items]
            for d in parts:
                docs.append(d)
                owner.append(n)
                y.append(self._cidx[e["category"]])
                w.append(base * PART_WEIGHT)
        y, w = np.array(y), np.array(w)
        feat = _Featurizer().fit(docs)
        views = {"char": _View(feat.transform(docs), y, w, len(self._classes))}
        E = self._embed([_doc_text(d) for d in docs])
        if E is not None:
            views["emb"] = _View(E, y, w, len(self._classes))
        user_idx = [i for i, e in enumerate(exs) if e["user"] and len(e["doc"][0]) >= 3]   # first len(exs) rows
        Mu = feat.merchant([exs[i]["doc"][0] for i in user_idx]) if user_idx else None
        self._model = {"feat": feat, "views": views, "exs": exs, "owner": owner, "user_idx": user_idx, "Mu": Mu}
        return self._model

    # ---- prediction -----------------------------------------------------------
    def _predict(self, doc) -> dict:
        mdl = self._model or self._fit()
        feat, views, exs, owner = mdl["feat"], mdl["views"], mdl["exs"], mdl["owner"]
        m = doc[0]

        # a merchant the user corrected before (typo tolerant, nearest neighbour on the name alone)
        if mdl["Mu"] is not None and len(m) >= 3:
            s = _sims(mdl["Mu"], feat.merchant([m]))
            j = int(np.argmax(s))
            if s[j] >= MEMORY_SIM:
                ex = exs[mdl["user_idx"][j]]
                cat = ex["category"]
                meal = (ex.get("raw") or {}).get("category")          # the exact meal the user picked last time
                return {"category": cat, "confidence": 0.99, "method": "user_memory", "needs_review": False,
                        "alternatives": [], "evidence": [f"you set this merchant to {cat}"],
                        **({"learned_meal": meal} if meal in MEALS else {})}

        # rules ahead of the model: merchant dictionary, then fuel lines on the receipt
        rule = merchant_rule(m)
        if rule:
            cat, phrase, conf = rule
            return {"category": cat, "confidence": conf, "method": "merchant_dictionary", "needs_review": False,
                    "alternatives": [], "evidence": [f"merchant name contains '{phrase}' -> {cat}"]}
        fuel = fuel_rule(doc)
        if fuel and "Fuel" in self._cidx:
            return {"category": "Fuel", "confidence": RULE_CONF_FUEL, "method": "fuel_keywords",
                    "needs_review": False, "alternatives": [], "evidence": [f"fuel line on the receipt: '{fuel}'"]}
        resto = restaurant_rule(doc)
        if resto:
            return {"category": "Meal", "confidence": RULE_CONF_RESTAURANT, "method": "restaurant_signals",
                    "needs_review": False, "alternatives": [],
                    "evidence": [f"restaurant lines on the receipt: {', '.join(resto)}"]}

        q = feat.transform([doc])
        p_knn, sim_char, order, sims = views["char"].knn(q)
        p_lr = views["char"].logreg(q)
        novelty = min(1.0, sim_char / NOVELTY_SIM)
        if "emb" in views:
            qe = self._embed([_doc_text(doc)])
            e_knn, e_sim, _, _ = views["emb"].knn(qe)
            parts = [(0.30, p_knn), (0.30, p_lr), (0.20, e_knn), (0.20, views["emb"].logreg(qe))]
            zs = self._zero_shot(qe)
            if zs is not None:
                parts = [(w * (1 - ZERO_SHOT_WEIGHT), v) for w, v in parts] + [(ZERO_SHOT_WEIGHT, zs)]
            novelty = max(novelty, min(1.0, max(0.0, (e_sim - 0.5) / 0.35)))
            method = "ml_embedding_ensemble"
        else:
            parts = [(0.5, p_knn), (0.5, p_lr)]
            method = "ml_char_ngram"
        p = sum(w * v for w, v in parts)
        p = p / p.sum()

        rank = np.argsort(-p)
        top = float(p[rank[0]])
        conf = round(min(0.97, top * (0.6 + 0.4 * novelty)), 2)
        cat = self._classes[int(rank[0])]
        evidence, shown = [], set()
        for i in order:
            ex = exs[owner[i]]
            if sims[i] >= 0.15 and owner[i] not in shown and len(shown) < 3:
                shown.add(owner[i])
                evidence.append(f"similar: {ex['label']} -> {ex['category']} ({sims[i]:.2f})")
        alts = [{"category": self._classes[int(i)], "share": round(float(p[i]), 2)}
                for i in rank[1:3] if p[i] >= 0.05]
        if conf < MIN_CONFIDENCE:
            alts = [{"category": cat, "share": round(top, 2)}] + alts[:1]
            cat, conf, method = DEFAULT_CATEGORY, 0.40, "default"
        # nothing seen so far is close to this receipt: whatever the vote says, a human checks it
        max_sim = round(float(sim_char), 2)
        unfamiliar = max_sim < REVIEW_MAX_SIM and novelty < 1.0
        if unfamiliar:
            evidence = [f"unlike any known receipt (closest {max_sim:.2f} < {REVIEW_MAX_SIM})"] + evidence
        return {"category": cat, "confidence": conf, "method": method, "max_sim": max_sim,
                "needs_review": conf < REVIEW_BELOW or unfamiliar, "alternatives": alts, "evidence": evidence}

    def classify(self, merchant: Optional[str], line_items: Sequence[dict],
                 raw_lines: Optional[Sequence[str]] = None, time=None) -> dict:
        """Category + the expense-sheet column it goes in ("column": P. déj | Déj. | Dîner | Hôtel | Park. | Divers).
        Fuel has no column of its own (it is normally paid through the Km allowance, Idm. Km): filed as
        Divers and sent to review.  A meal with no usable clock gets column None and column_choices."""
        res = self._classify(merchant, line_items, raw_lines, time)
        res["column"] = COMPANY_COLUMN.get(res["category"])
        if res.get("choices"):
            res["column_choices"] = [COMPANY_COLUMN[c] for c in res["choices"]]
        if res["category"] == "Fuel":
            res["needs_review"] = True
            res["evidence"] = ["fuel: no receipt column for it (usually covered by Idm. Km) -> filed as Divers"] \
                + res["evidence"]
        return res

    def _classify(self, merchant: Optional[str], line_items: Sequence[dict],
                  raw_lines: Optional[Sequence[str]] = None, time=None) -> dict:
        """time: datetime / datetime.time / "13:45" / ISO string.  If omitted, looked for in raw_lines.

        Not a meal  -> category is Hotel | Parking | Miscellaneous.
        A meal      -> clock decides Breakfast | Lunch | Dinner.  No clock (or within 30 min of a boundary)
                       -> needs_review True and "choices" lists what the user should pick from; with no
                       clock at all category is "Meal" until the user picks (then call learn(...)).
        """
        doc = _prepare(merchant, line_items, raw_lines)
        res = self._predict(doc)
        if drinks_only(doc) and res["category"] != "Meal" and res["method"] not in ("user_memory", "merchant_dictionary", "fuel_keywords"):
            # only drinks on it: a cafe / juice bar visit far more often than anything else -> Meal, but checked
            res["alternatives"] = [{"category": res["category"], "share": res["confidence"]}] + res["alternatives"][:1]
            res.update(category="Meal", method="drinks_only", confidence=0.60, needs_review=True)
            res["evidence"] = ["only drinks on the receipt -> food & drink, please confirm"] + res["evidence"]
        if res["category"] != "Meal":
            return res
        minutes = find_minutes(time, raw_lines)
        learned = res.pop("learned_meal", None)
        # A meal the user already picked for this merchant beats a clock that can't decide (none, night window,
        # near a boundary) - e.g. PAUL at a misread "04:37" stays breakfast.  A clear clock still wins:
        # lunch at McDonald's doesn't make a 20:00 visit lunch.
        if learned and (minutes is None or meal_for(minutes)[1]):
            clock = f"{minutes // 60:02d}:{minutes % 60:02d}" if minutes is not None else None
            res.update(category=learned, needs_review=False, **({"time": clock} if clock else {}))
            why = f"time {clock} can't decide" if clock else "no time on the receipt"
            res["evidence"] = [f"{why}; you filed this merchant under {learned} before"] + res["evidence"]
            return res
        if minutes is None:
            res.update(needs_review=True, choices=list(MEALS))
            res["evidence"] = ["food receipt, no time on it: pick breakfast, lunch or dinner"] + res["evidence"]
            return res
        meal, unsure = meal_for(minutes)
        clock = f"{minutes // 60:02d}:{minutes % 60:02d}"
        res.update(category=meal, time=clock)
        notes = [f"time {clock} -> {meal}"]
        if minutes < NIGHT_UNTIL * 60:
            notes.append(f"{clock} is in the night window (00:00-0{NIGHT_UNTIL - 1}:59): late dinner or early breakfast?")
        elif unsure:
            notes.append(f"{clock} is within {NEAR_EDGE} min of a meal boundary")
        if drinks_only(doc):
            unsure = True
            notes.append("drinks only: a coffee break is not clearly breakfast, lunch or dinner")
        res["evidence"] = notes + res["evidence"]
        if unsure:
            res.update(needs_review=True, choices=list(MEALS))
        return res

    # ---- measuring ------------------------------------------------------------
    def evaluate(self, k: int = 5, seed: int = 0) -> dict:
        """k-fold cross-validation over every example (seed + your corrections)."""
        exs = [e for e in self._examples if e["category"] in self._cidx]
        order = np.random.RandomState(seed).permutation(len(exs))
        right, errors = 0, []
        for f in range(k):
            test = {int(i) for i in order[f::k]}
            sub = ReceiptClassifier(self.use_embeddings, ml_model=self.embed_model, use_seed=False)
            sub._embedder, sub._emb_cache, sub._emb_failed = self._embedder, self._emb_cache, self._emb_failed
            sub._examples = [e for i, e in enumerate(exs) if i not in test]
            for i in test:
                pred = sub._predict(exs[i]["doc"])
                if pred["category"] == exs[i]["category"]:
                    right += 1
                else:
                    errors.append((exs[i]["label"], exs[i]["category"], pred["category"], pred["confidence"]))
        return {"accuracy": round(right / len(exs), 3), "n": len(exs), "errors": errors}


def classify_fields(fields: dict, raw_lines: Optional[Sequence[str]] = None,
                    classifier: Optional[ReceiptClassifier] = None, time=None) -> dict:
    """Classify straight from the output of receipt_geometry.parse_receipt()."""
    clf = classifier or _default()
    if time is None:
        for key in ("time", "datetime", "date_time", "timestamp", "date"):
            if fields.get(key) and find_minutes(fields[key]) is not None:
                time = fields[key]
                break
    if time is None and find_minutes(None, raw_lines) is None:
        # the parser may keep the timestamp anywhere (any key, nested, or inside an OCR line): scan every string
        for text in _strings(fields):
            found = find_minutes(text)
            if found is not None:
                time = _dt.time(found // 60, found % 60)
                break
    items = (fields.get("reconciliation") or {}).get("line_items") or []
    res = clf.classify(fields.get("merchant"), items, raw_lines=raw_lines, time=time)
    # mois / Année for the expense sheet, from the parsed date, else any date-looking OCR line
    my = month_year(fields.get("date"))
    for text in ([] if my else list(raw_lines or [])):
        my = month_year(text)
        if my:
            break
    res["mois"], res["annee"] = my if my else (None, None)
    return res


_MONTHS = {"jan": 1, "janv": 1, "fev": 2, "feb": 2, "fevr": 2, "mar": 3, "mars": 3, "avr": 4, "apr": 4,
           "mai": 5, "may": 5, "juin": 6, "jun": 6, "juil": 7, "jul": 7, "aou": 8, "aout": 8, "aug": 8,
           "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12}


def month_year(text) -> Optional[tuple]:
    """'28-12-2019', '22/10/2018', '19/10/05', '2026-11-13', '18 JUIL 2025', '08 SEP 2017' -> (month, year).
    Impossible values (month 41, an OCR'd phone number...) give None rather than a wrong month."""
    if not text:
        return None
    # numeric: ONE token with / - or . between three numbers (so "1 1.00" prices can't be stitched into a date)
    for raw in str(text).split():
        parts = raw.strip(".,;:()").replace("/", "-").replace(".", "-").split("-")
        if len(parts) != 3 or not all(p.isdigit() and 1 <= len(p) <= 4 for p in parts):
            continue
        a, b, c = parts
        if len(a) == 4:
            y, m = int(a), int(b)
        elif len(c) in (2, 4):
            m, y = int(b), int(c) + (2000 if len(c) == 2 else 0)
        else:
            continue
        if 1 <= m <= 12 and 2000 <= y <= 2099:
            return m, y
    toks = _norm(str(text)).split()
    for i, tok in enumerate(toks):                      # text month: "18 juil 2025"
        if tok in _MONTHS and i + 1 < len(toks) and toks[i + 1].isdigit():
            y = int(toks[i + 1])
            y = y + 2000 if len(toks[i + 1]) == 2 else y
            if 2000 <= y <= 2099:
                return _MONTHS[tok], y
    return None


_DEFAULT: Optional[ReceiptClassifier] = None


def _default() -> ReceiptClassifier:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = ReceiptClassifier()
    return _DEFAULT


# --- Quick test / example ---------------------------------------------------
if __name__ == "__main__":
    clf = ReceiptClassifier(use_ml_fallback="--chars-only" not in sys.argv)
    if "eval" in sys.argv:
        r = clf.evaluate()
        print(f"{r['n']} examples, 5-fold accuracy {r['accuracy']}")
        for e in r["errors"]:
            print("  miss:", e)
        raise SystemExit

    parsed_dir = Path(__file__).resolve().parent / "images" / "parsed"
    files = [p for p in (parsed_dir / f"image{i}.json" for i in range(1, 15)) if p.exists()]
    for path in files:
        try:
            sample = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        raw = sample.get("raw_lines") or sample.get("ocr_lines") or sample.get("lines") or []
        print(f"{path.name}: {classify_fields(sample, raw, clf)}")
    if not files:
        print(clf.classify("SNACK EL WAHDA", [{"line": "1 PANINI POULET"}, {"line": "1 CAFE NOIR"}], time="13:10"))
        print(clf.classify("STATION AL AMAL", [{"line": "GASOIL 300.00", "amount": 300}], raw_lines=["POMPE 3"]))