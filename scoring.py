"""Infringement-risk scoring. Indicators only — not a legal determination."""
import re

WEIGHTS = {"visual": 0.35, "price": 0.20, "trademark": 0.10, "phrasing": 0.15, "community": 0.20}


# Phrasing commonly used by counterfeit sellers. (pattern, weight)
PHRASES = [
    (r"\b1\s*[:：]\s*1\b", 1.0), (r"\breplicas?\b", 1.0), (r"\breps?\b", 0.8), (r"\bAAA+\b", 0.8),
    (r"\bmirror(?:\s+quality)?\b", 0.8), (r"\bbatch\b", 0.6), (r"\bUA\b", 0.5), (r"\bcopy\b", 0.7),
    (r"\boriginal\s+quality\b", 0.7), (r"\btop\s+quality\b", 0.4), (r"\bsame\s+as\s+(?:the\s+)?original\b", 0.8),
    (r"\b(?:inspired|dupe|dupes)\b", 0.5), (r"\bhigh[\s-]?end\b", 0.2), (r"\bunbranded\b", 0.3),
    (r"\bfactory\s+(?:direct|outlet)\b", 0.3), (r"\bOEM\b", 0.3), (r"\bwholesale\b", 0.2),
]
_PHR = [(re.compile(p, re.I), w, p) for p, w in PHRASES]


VIS_LO, VIS_HI = 0.72, 0.95
ACCESSORY_NOUNS = re.compile(r"\b(replacement|accessor(?:y|ies)|case|cover|sleeve|boot|strap|lids?|straws?|brush|holder|"
                             r"organizer|charms?|parts?|plug|molds?|moulds?|tray|teether|pouch|bag|topper|caps?|stickers?|decals?|"
                             r"skins?|insoles?|laces?|dust\s*bag|box\s+only|keychain)\b", re.I)


def visual_score(cos):
    """CLIP image-image cosine -> 0..1. Product photos on white backgrounds already share ~0.7 similarity,
    so 0.72 maps to 0 and >=0.95 (near-identical design/photo) maps to 1."""
    if cos is None:
        return None
    return max(0.0, min(1.0, (cos - VIS_LO) / (VIS_HI - VIS_LO)))


def accessory_wording(title, brand):
    """Heuristic for third-party accessories that name the brand descriptively ('lid for Brand X', 'Brand cup sleeve'):
    a 'for/fits/compatible with <brand>' phrase, or an accessory noun that is not part of a 'with ...' feature list."""
    t = title or ""
    b = re.escape((brand or "").split()[-1]) if brand else ""
    if b and re.search(rf"\b(for|fits?|fit\s+for|compatible\s+with|works\s+with)\s+(?:the\s+|your\s+)?(?:\w+\s+){{0,2}}{b}", t, re.I):
        return True
    w = re.search(r"\bwith\b", t, re.I)
    cut = w.start() if w else len(t)
    return any(m.start() < cut for m in ACCESSORY_NOUNS.finditer(t))


def price_score(price, retail):
    """1 when priced at <=15% of retail, 0 at >=80% of retail, linear between."""
    if not price or not retail or retail <= 0:
        return None
    ratio = price / retail
    return max(0.0, min(1.0, (0.80 - ratio) / 0.65))


def _terms(s):
    return [t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if len(t) >= 3]


def trademark_score(title, brand, name, keywords=""):
    t = (title or "").lower()
    hits = []
    brand_l = (brand or "").lower().strip()
    if brand_l and (brand_l in t or all(w in t for w in _terms(brand_l))):
        hits.append(brand or "")
    elif any(w in t for w in _terms(brand_l)):
        hits.append(brand or "")  # partial brand mention (e.g. "Margiela")
    extra = [k.strip() for k in (keywords or "").split(",") if k.strip()]
    model_terms = [w for w in _terms(name) if w not in _terms(brand_l)]
    for k in extra + model_terms:
        if k.lower() in t and k.lower() not in {h.lower() for h in hits}:
            hits.append(k)
    s = 0.0
    if hits and hits[0] == (brand or ""):
        s += 0.7
    s += 0.15 * (len(hits) - (1 if hits and hits[0] == (brand or "") else 0))
    return min(1.0, s), hits


def phrasing_score(title):
    hits, s = [], 0.0
    for rx, w, p in _PHR:
        m = rx.search(title or "")
        if m:
            hits.append(m.group(0))
            s += w
    return min(1.0, s), hits


def community_score(n):
    """Listed/linked in a rep-community catalog, channel or W2C thread. 0.6 for one mention, +0.2 per extra mention.
    None (unknown) when the listing wasn't found in community sources: absence is not evidence."""
    return None if not n else min(1.0, 0.6 + 0.2 * (n - 1))


def risk(cos, price, retail, title, brand, name, keywords="", mentions=0):
    parts = {
        "visual": visual_score(cos),
        "price": price_score(price, retail),
        "community": community_score(mentions),
    }
    parts["trademark"], tm_hits = trademark_score(title, brand, name, keywords)
    parts["phrasing"], ph_hits = phrasing_score(title)
    acc = accessory_wording(title, brand)
    if acc:  # descriptive use of the mark on a third-party accessory: damp trademark and price signals
        parts["trademark"] *= 0.3
        if parts["price"] is not None:
            parts["price"] *= 0.3
    avail = {k: v for k, v in parts.items() if v is not None}
    wsum = sum(WEIGHTS[k] for k in avail)
    score = 100.0 * sum(WEIGHTS[k] * v for k, v in avail.items()) / wsum if wsum else 0.0
    # Relevance gate: a listing that neither looks like the product nor names the brand is probably noise.
    if (parts["visual"] or 0) < 0.15 and parts["trademark"] == 0 and not mentions:
        score *= 0.4
    flags = {"trademark_terms": tm_hits, "seller_phrasing": ph_hits}
    if acc:
        flags["accessory_wording"] = True
    return round(score, 1), parts, flags
