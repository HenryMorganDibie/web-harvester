"""Key-free extractor: high-precision patterns over harvester/crawler evidence and Wikidata.

It never guesses. A field is filled only when a pattern matches text that also
mentions the company, or when Wikidata states it. Everything else stays blank
and the row is flagged, so a model (or a person) can pick up the leftovers.
Confidence is capped well below a model-backed answer for the same reason.
"""
from __future__ import annotations

import re

from .providers import Evidence, norm_name
from .schema import normalize_exchange

# Legal forms that cannot be listed on an exchange (private by construction).
PRIVATE_FORMS = re.compile(
    r"\b(gmbh|b\.?v\.?|s\.?r\.?l\.?|aps|d\.?o\.?o\.?|e?ood|ood|sp\.? ?j|spolka jawna|sp[oó]łka jawna|l\.?p\.?|llc|l\.l\.c|"
    r"sarl|s\.à r\.l|kft|s\.?l\.?|e\.?e\.?|oy|pty ltd|limited liability|s\.u\.)\s*\.?$", re.I)
_NAME = r"([A-ZÀ-Ý0-9][\w&'’.\-/]*(?:\s+(?:[A-ZÀ-Ý0-9&][\w&'’.\-/]*|of|de|du|der|von|and|&)){0,5})"
PARENT_PATTERNS = [
    re.compile(r"[Mm]oderselskabet er\s+" + _NAME),
    re.compile(r"soci[eé]t[eé] m[eè]re\s+(?:est\s+|:\s*)?" + _NAME),
    re.compile(r"(?:filiale|branche|propri[eé]t[eé]|rachet[eé]e?|rejoint le groupe)\s+(?:du groupe|de la soci[eé]t[eé]|du|de|d['’]|le groupe)\s*" + _NAME),
    re.compile(r"(?:wholly[- ]owned |majority[- ]owned |independent )?(?:subsidiary|division|unit|brand) of\s+(?:the\s+)?" + _NAME),
    re.compile(r"\b(?:is|was) (?:a )?(?:wholly[- ]owned )?(?:subsidiary|part|unit|division) of\s+(?:the\s+)?" + _NAME),
    re.compile(r"\bparent (?:company|organization)\s*(?:is|:)\s*" + _NAME),
    re.compile(r"\b(?:owned|acquired) by\s+(?:the\s+)?" + _NAME),
    re.compile(r"Tochter(?:gesellschaft|unternehmen)? (?:der|von)\s+" + _NAME),
    re.compile(r"Muttergesellschaft (?:ist|:)\s*" + _NAME),
    re.compile(r"(?:controllata|filiale) (?:di|del gruppo)\s+" + _NAME),
    re.compile(r"(?:filial|subsidiaria) de\s+" + _NAME),
    re.compile(r"(?:dochterbedrijf|onderdeel) van\s+" + _NAME),
]
REGISTRY_PATTERNS = {0, 1, 8}   # indexes into PARENT_PATTERNS that may refer back one sentence
_TICKER = [
    re.compile(r"\b(NYSE|NASDAQ|LSE|ASX|TSX|TSE|HKEX|SSE|SZSE|NSE|BSE|SGX|JSE|XETRA|Euronext|SIX|CSE|OTC)\s*[:\-]\s*\$?([A-Z0-9]{1,6}(?:[.\-][A-Z0-9]{1,3})?)\b"),
    re.compile(r"Traded as\s*\|\s*([A-Za-z ]+?)\s*:\s*([A-Z0-9.]{1,8})"),
    re.compile(r"Stock ticker symbol\s*\|\s*`?([A-Z0-9.]{1,8})`?"),
]
NOT_LISTED = re.compile(r"cotiza en bolsa\W*no|非上市|company type\W{0,3}privately held", re.I)   # registry-style markers only
GOVERNMENT = re.compile(
    r"(?:owned|controlled) by the (?:federal |state |national |local |municipal )?government|government[- ]owned|state[- ]owned|"
    r"(?:federal|state|national) government owns|wholly owned by the (?:german|french|us|u\.s\.|federal|state)", re.I)
_EXCH = (r"(NYSE American|NYSE|NASDAQ|Nasdaq|London Stock Exchange|LSE|Tokyo Stock Exchange|Korea Stock Exchange|Korea Exchange|KRX|"
         r"Hong Kong Stock Exchange|HKEX|Shanghai Stock Exchange|Shenzhen Stock Exchange|Euronext(?: [A-Z][a-z]+)?|XETRA|Xetra|"
         r"SIX Swiss Exchange|Toronto Stock Exchange|TSX|Australian Securities Exchange|ASX|Bombay Stock Exchange|BSE|"
         r"National Stock Exchange(?: of India)?|NSE|Frankfurt Stock Exchange|Borsa Italiana|Nasdaq Stockholm|Cyprus Stock Exchange)")
_TK = r"['\"`]?\$?([A-Z0-9]{1,6}(?:[.\-][A-Z0-9]{1,3})?)['\"`]?"
LISTING = [
    # "(Nasdaq: FB)", "NYSE: IBM", "KRX: 005930"
    (re.compile(_EXCH + r"(?:\s*:\s*|\s+-\s+)" + _TK), 1, 2),
    # "trades on the NASDAQ exchange under the ticker symbol AAPL"
    (re.compile(r"(?:trad\w+|listed|quoted)\s+(?:on|in)\s+the\s+" + _EXCH + r"(?:\s+(?:exchange|stock exchange|global select market|market))?\s+(?:under|with|as)\s+(?:the\s+)?(?:ticker\s+)?(?:symbol\s+)?" + _TK), 1, 2),
    # "under the new ticker symbol 'META'" after an exchange mention
    (re.compile(_EXCH + r"[^.]{0,60}?ticker symbol\s+" + _TK), 1, 2),
    # "AAPL is the ticker symbol of Apple Inc., which is listed on NASDAQ"
    (re.compile(_TK + r"\s+is the (?:stock )?ticker symbol of [^.]{0,60}?(?:listed|traded) on\s+(?:the\s+)?" + _EXCH), 2, 1),
]
_PLACEHOLDER_TICKERS = {"THE", "AND", "FOR", "INC", "LTD", "NEW", "ONE", "ALL", "A"}
_NOISE_PARENT = re.compile(r"^(the|a|an|our|this|its|their|group|company|management|shareholders?|investors?)$", re.I)


_ABBREV = {"inc", "corp", "co", "ltd", "llc", "plc", "gmbh", "sa", "nv", "bv", "ag", "lp", "cie", "s.a", "n.v", "b.v", "a.g", "pty"}


def _end_sentence(text: str) -> str:
    """Cut at a sentence boundary ('A/S. Kilde') but keep company-form abbreviations ('Acme Corp. Ltd')."""
    for m in re.finditer(r"\.\s+(?=[A-ZÀ-Ý])", text):
        word = re.split(r"\s", text[: m.start()])[-1].lower().strip(".")
        if word not in _ABBREV:
            return text[: m.start()]
    return text


def _sentence(flat: str, start: int, end: int, previous: bool = False) -> str:
    """The sentence containing flat[start:end] (plus the one before it when ``previous``)."""
    cut = list(re.finditer(r"(?<=[a-z0-9)])[.!?]\s+(?=[A-ZÀ-Ý])|\s\|\s|\n", flat))
    lo = max((m.end() for m in cut if m.end() <= start), default=0)
    if previous:
        before = [m.end() for m in cut if m.end() < lo]
        lo = before[-1] if before else 0
    hi = min((m.start() for m in cut if m.start() >= end), default=len(flat))
    return flat[lo:hi]


def _clean_parent(text: str) -> str:
    text = _end_sentence(text)
    text = re.sub(r"\s+(?:since|in|on|for|which|that|and|with|from|at|has|is|was|as|to)\b.*$", "", text.strip(" .,;:()"), flags=re.I)
    text = re.sub(r"[.,;:]+$", "", text).strip()
    return "" if len(text) < 3 or _NOISE_PARENT.match(text) else text


def _mentions(text: str, name: str) -> bool:
    key = norm_name(name)
    return bool(key) and key in norm_name(text)


_SUFFIX_WORDS = {"inc", "corp", "corporation", "co", "ltd", "llc", "plc", "gmbh", "sa", "nv", "bv", "ag", "lp", "group", "holdings",
                 "holding", "limited", "company", "incorporated", "se", "spa", "ab", "as", "oyj", "kk", "the", "is", "was", "has", "and", "of", "a", "an"}


def _same_entity_mention(window: str, name: str) -> bool:
    """True if the window names exactly this company, not a longer name that merely starts with it
    ('Mars Acquisition Corp' is not 'Mars Incorporated')."""
    core = norm_name(name).split()
    if not core:
        return False
    pat = re.compile(r"\b" + r"[\s\-]+".join(re.escape(t) for t in core) + r"\b(?:['’]s)?(?P<after>[\s\S]{0,30})", re.I)
    for m in pat.finditer(window):
        nxt = re.match(r"[\s,.:;()\-|]*([A-Za-z]+)", m.group("after"))
        if not nxt or nxt.group(1).lower() in _SUFFIX_WORDS or nxt.group(1)[0].islower():
            return True
    return False


def _related(a: str, b: str) -> bool:
    na, nb = norm_name(a), norm_name(b)
    return bool(na and nb and (na in nb or nb in na))


def _near(flat: str, start: int, end: int, name: str, radius: int = 220) -> bool:
    return _mentions(flat[max(0, start - radius): end + radius], name)


_US = {"NYSE", "NASDAQ", "NYSE American"}


def listing_from_text(name: str, snippets: list[dict], exclude: str = "", strict_entity: bool = True) -> tuple[list[str], list[str], list[str]]:
    """Exchange(s) and ticker(s) stated next to the company's name, by majority across documents.

    ``exclude`` is a related company (e.g. the parent): a listing whose surrounding text also names it is
    treated as that company's listing, not the subject's.
    """
    votes: dict[tuple[str, str], set[str]] = {}
    for s in snippets:
        flat = re.sub(r"\s+", " ", f'{s.get("title", "")} . {s.get("content", "")}')
        if not _mentions(flat, name):
            continue
        for pat, ei, ti in LISTING:
            for m in pat.finditer(flat):
                raw = m.group(ti).strip(".-")
                ticker, exch = raw.upper(), normalize_exchange(m.group(ei))
                if (raw != ticker or ticker in _PLACEHOLDER_TICKERS or not _near(flat, m.start(), m.end(), name, 140)
                        or (strict_entity and not _same_entity_mention(flat[max(0, m.start() - 140): m.end() + 40], name))):
                    continue   # only genuinely upper-case symbols that sit next to the company's own name
                if (exch in _US and ticker.isdigit()) or (len(ticker) == 1 and exch != "NYSE"):
                    continue
                if exclude and not _related(name, exclude) and _mentions(flat[max(0, m.start() - 140): m.end() + 40], exclude):
                    continue
                votes.setdefault((exch, ticker), set()).add(s["url"])
    if not votes:
        return [], [], []
    ranked = sorted(votes.items(), key=lambda kv: len(kv[1]), reverse=True)
    top = len(ranked[0][1])
    chosen = [kv for kv in ranked if len(kv[1]) == top][:3]
    urls = list(dict.fromkeys(u for kv in chosen for u in kv[1]))
    return [kv[0][0] for kv in chosen], [kv[0][1] for kv in chosen], urls


def extract_one(name: str, ev: Evidence) -> dict:
    flags = ["rules_extractor"]
    rec: dict = {"confidence": 0.0, "sources": [], "notes": ""}
    wd = ev.wikidata

    # 1. Wikidata is authoritative for listings and parents.
    if wd:
        rec["sources"].append(wd["url"])
        if wd["listings"]:
            rec["company_type"] = "Public"
            rec["exchange"] = [l["exchange"] for l in wd["listings"] if l["exchange"]]
            rec["ticker"] = [l["ticker"] for l in wd["listings"] if l["ticker"]]
            rec["confidence"] = 0.8
        elif wd["kind"] == "Government":
            rec["company_type"], rec["confidence"] = "Government", 0.7
        if wd["former_names"]:
            rec["former_name"] = "; ".join(wd["former_names"])
        if wd["parents"]:
            p = wd["parents"][0]
            rec["parent_name"] = p["name"]
            rec["sources"].append(p["url"])
            rec["confidence"] = max(rec["confidence"], 0.65)

    # 2. Snippet patterns, only in documents that talk about this company.
    hits: dict[str, list[str]] = {}
    for s in ev.snippets:
        text = f'{s.get("title", "")} . {s.get("content", "")}'
        if not _mentions(text, name):
            continue
        flat = re.sub(r"\s+", " ", text)
        for pi, pat in enumerate(PARENT_PATTERNS):
            for m in pat.finditer(flat):
                # Same sentence as the company name; registry-style statements ("Moderselskabet er ...",
                # "société mère ...", "Muttergesellschaft ist ...") may refer back one sentence.
                window = _sentence(flat, m.start(), m.end(), previous=pi in REGISTRY_PATTERNS)
                if not _mentions(window, name):
                    continue
                parent = _clean_parent(m.group(1))
                if parent and norm_name(parent) != norm_name(name) and not _mentions(parent, name):
                    hits.setdefault(parent, []).append(s["url"])
        if "company_type" not in rec:
            for m in GOVERNMENT.finditer(flat):
                if _near(flat, m.start(), m.end(), name, 150):
                    rec["company_type"], rec["confidence"] = "Government", max(rec["confidence"], 0.55)
                    rec["sources"].append(s["url"])
                    flags.append("government_from_text_pattern")
                    break
        if "company_type" not in rec:
            for m in NOT_LISTED.finditer(flat):
                if _near(flat, m.start(), m.end(), name, 150):
                    rec["company_type"], rec["confidence"] = "Private", max(rec["confidence"], 0.55)
                    rec["sources"].append(s["url"])
                    break
    if "parent_name" not in rec and hits:
        ranked = sorted(hits.items(), key=lambda kv: (len(set(kv[1])), len(kv[0])), reverse=True)
        best, urls = ranked[0]
        rec["parent_name"] = best
        rec["sources"].extend(dict.fromkeys(urls))
        support = len(set(urls))
        rec["confidence"] = max(rec["confidence"], 0.5 if support == 1 else 0.65)
        flags.append("parent_from_text_pattern")
        if len(ranked) > 1 and len(set(ranked[1][1])) == support:
            flags.append("parent_candidates_disagree")
            rec["confidence"] = min(rec["confidence"], 0.4)

    # 2b. The company's own listing, stated next to its name in at least one document.
    if rec.get("company_type") != "Public":
        exch, tick, urls = listing_from_text(name, ev.snippets, exclude=rec.get("parent_name", ""))
        if tick:
            rec.update(company_type="Public", exchange=exch, ticker=tick)
            rec["sources"].extend(urls)
            rec["confidence"] = max(rec["confidence"], 0.7 if len(urls) > 1 else 0.45)
            flags.append("listing_from_text_pattern")
            if rec.get("parent_name") and not _related(name, rec["parent_name"]):
                rec["confidence"] = min(rec["confidence"], 0.5)   # a parent exists: this ticker may be the parent's
                flags.append("listed_subsidiary_check")
            if len(tick) > 1:
                flags.append("multiple_tickers_check")

    # 2c. A company with an identified parent and no listing of its own is a subsidiary.
    if "company_type" not in rec and rec.get("parent_name") and not _related(name, rec["parent_name"]):
        rec["company_type"] = "Private"
        rec["confidence"] = min(max(rec["confidence"], 0.45), 0.55)
        flags.append("type_inferred_subsidiary_no_listing_found")

    # 3. Company type from legal form when nothing else decided it.
    if "company_type" not in rec and PRIVATE_FORMS.search(name.strip()):
        rec["company_type"], rec["confidence"] = "Private", max(rec["confidence"], 0.5)
        flags.append("type_inferred_from_legal_form")
    rec["notes"] = "Rules-based extraction; unmatched fields left blank."
    rec["flags"] = flags
    rec["sources"] = list(dict.fromkeys(rec["sources"]))
    return rec


class RulesExtractor:
    usage = {"calls": 0}

    def extract(self, items) -> dict[int, dict]:
        self.usage["calls"] += 1
        return {cid: {"id": cid, **extract_one(name, ev)} for cid, name, _ctx, ev in items}
