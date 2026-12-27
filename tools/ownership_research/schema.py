"""Output schema, vocabulary normalization and cross-field consistency rules.

Everything in this module is deterministic. Model output is untrusted: it is
passed through ``normalize_record`` so that the spreadsheet only ever contains
canonical values and internally consistent rows.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

FIELDS = (
    "former_name",
    "parent_name",
    "company_type",
    "exchange",
    "ticker",
    "parent_type",
    "parent_exchange",
    "parent_ticker",
)

# Column headers written when the input file does not already contain them.
DEFAULT_HEADERS = {
    "former_name": "Former Name",
    "parent_name": "Parent Company",
    "company_type": "Public/Private/Government",
    "exchange": "Stock Exchange",
    "ticker": "Ticker Symbol",
    "parent_type": "Parent Public/Private/Government",
    "parent_exchange": "Parent Stock Exchange",
    "parent_ticker": "Parent Ticker Symbol",
}

TYPES = ("Public", "Private", "Government")
_TYPE_ALIASES = {
    "public": "Public", "publicly traded": "Public", "listed": "Public",
    "public company": "Public", "publicly listed": "Public",
    "private": "Private", "privately held": "Private", "private company": "Private",
    "government": "Government", "govt": "Government", "state-owned": "Government",
    "state owned": "Government", "public sector": "Government", "state": "Government",
}

# Canonical exchange names. Keys are lower-case aliases with punctuation removed.
_EXCHANGES = {
    "NYSE": ["nyse", "new york stock exchange", "nyse american", "nyse arca", "nyse mkt"],
    "NASDAQ": ["nasdaq", "nasdaq global select", "nasdaq global market", "nasdaq capital market",
               "nasdaq stock market", "nasdaq gs", "nasdaq gm", "nasdaq cm"],
    "OTC": ["otc", "otc markets", "otcqx", "otcqb", "otc pink", "pink sheets", "otcbb"],
    "TSX": ["tsx", "toronto stock exchange", "tsx toronto"],
    "TSXV": ["tsxv", "tsx venture", "tsx venture exchange", "tsx-v"],
    "CSE": ["cse", "canadian securities exchange"],
    "LSE": ["lse", "london stock exchange", "lon", "aim", "london aim"],
    "Euronext Paris": ["euronext paris", "epa", "paris stock exchange"],
    "Euronext Amsterdam": ["euronext amsterdam", "ams", "amsterdam stock exchange"],
    "Euronext Brussels": ["euronext brussels", "ebr", "bru"],
    "Euronext Lisbon": ["euronext lisbon", "eli"],
    "Euronext Milan": ["euronext milan", "borsa italiana", "bit", "mta", "milan stock exchange"],
    "Euronext Dublin": ["euronext dublin", "irish stock exchange", "ise"],
    "Euronext Oslo": ["euronext oslo", "oslo bors", "oslo børs", "osl"],
    "Euronext": ["euronext"],
    "Deutsche Boerse": ["xetra", "frankfurt stock exchange", "deutsche boerse", "deutsche börse",
                        "fwb", "etr", "frankfurt", "boerse frankfurt"],
    "SIX Swiss Exchange": ["six", "six swiss exchange", "swx", "swiss exchange"],
    "BME": ["bme", "bolsa de madrid", "madrid stock exchange", "bme spanish exchanges", "bmad"],
    "Nasdaq Stockholm": ["nasdaq stockholm", "sto", "stockholm stock exchange"],
    "Nasdaq Copenhagen": ["nasdaq copenhagen", "cph", "copenhagen stock exchange"],
    "Nasdaq Helsinki": ["nasdaq helsinki", "hel", "helsinki stock exchange"],
    "Wiener Boerse": ["wiener boerse", "vienna stock exchange", "vie", "wiener börse"],
    "Warsaw Stock Exchange": ["gpw", "warsaw stock exchange", "wse", "wsa"],
    "Athens Exchange": ["athex", "athens exchange", "athens stock exchange"],
    "Moscow Exchange": ["moex", "moscow exchange", "micex"],
    "Borsa Istanbul": ["bist", "borsa istanbul", "ist"],
    "Tel Aviv Stock Exchange": ["tase", "tel aviv stock exchange", "tlv"],
    "Tadawul": ["tadawul", "saudi exchange", "saudi stock exchange", "tasi"],
    "ADX": ["adx", "abu dhabi securities exchange"],
    "DFM": ["dfm", "dubai financial market"],
    "TSE": ["tse", "tokyo stock exchange", "japan exchange group", "jpx", "tyo", "tokyo"],
    "OSE": ["ose", "osaka securities exchange", "osaka exchange"],
    "HKEX": ["hkex", "hong kong stock exchange", "sehk", "hkg", "hong kong exchanges",
             "stock exchange of hong kong", "hk"],
    "SSE": ["sse", "shanghai stock exchange", "ssec", "shg"],
    "SZSE": ["szse", "shenzhen stock exchange", "shenzhen"],
    "BSE": ["bse", "bombay stock exchange", "bse india", "bom"],
    "NSE": ["nse", "national stock exchange of india", "nse india"],
    "KRX": ["krx", "korea exchange", "korea stock exchange", "kospi", "kosdaq", "kse"],
    "TWSE": ["twse", "taiwan stock exchange", "tpe", "taiwan"],
    "TPEx": ["tpex", "taipei exchange", "gretai"],
    "SGX": ["sgx", "singapore exchange", "sgx-st", "sgx st"],
    "Bursa Malaysia": ["bursa malaysia", "klse", "myx", "kuala lumpur stock exchange"],
    "IDX": ["idx", "indonesia stock exchange", "jakarta stock exchange"],
    "SET": ["set", "stock exchange of thailand", "bkk"],
    "PSE": ["pse", "philippine stock exchange"],
    "HOSE": ["hose", "ho chi minh stock exchange", "hsx"],
    "ASX": ["asx", "australian securities exchange", "australian stock exchange"],
    "NZX": ["nzx", "new zealand exchange", "nzx main board"],
    "JSE": ["jse", "johannesburg stock exchange"],
    "NSE Nigeria": ["nigerian exchange", "nigerian stock exchange", "ngx", "nigerian exchange group"],
    "NSE Kenya": ["nairobi securities exchange", "nairobi stock exchange"],
    "EGX": ["egx", "egyptian exchange", "cairo stock exchange"],
    "B3": ["b3", "bovespa", "b3 sao paulo", "bm&fbovespa", "bmfbovespa", "sao paulo stock exchange"],
    "BMV": ["bmv", "bolsa mexicana de valores", "mexican stock exchange"],
    "Bolsa de Santiago": ["bolsa de santiago", "santiago stock exchange"],
    "BVC": ["bvc", "bolsa de valores de colombia", "colombia stock exchange"],
    "BCBA": ["bcba", "bolsa de comercio de buenos aires", "buenos aires stock exchange"],
    "BVL": ["bvl", "bolsa de valores de lima", "lima stock exchange"],
    "Cyprus Stock Exchange": ["cyprus stock exchange", "cysx", "cse cyprus", "csecy"],
    "Nasdaq Iceland": ["nasdaq iceland", "ice"],
    "Prague Stock Exchange": ["pse prague", "prague stock exchange"],
    "Budapest Stock Exchange": ["bse budapest", "budapest stock exchange", "bet"],
}
_EXCHANGE_LOOKUP: dict[str, str] = {}
for _canon, _aliases in _EXCHANGES.items():
    _EXCHANGE_LOOKUP[re.sub(r"[^a-z0-9& ]", "", _canon.lower()).strip()] = _canon
    for _a in _aliases:
        _EXCHANGE_LOOKUP[re.sub(r"[^a-z0-9& ]", "", _a.lower()).strip()] = _canon

_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-/]{0,11}$")
_LIST_SPLIT = re.compile(r"\s*(?:;|\||,|\band\b|\n)\s*")
_NULLISH = {"", "n/a", "na", "none", "null", "unknown", "not found", "not available", "-", "--", "nil", "not applicable"}


def clean_text(value) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return "" if text.lower() in _NULLISH else text


def split_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        parts = [clean_text(v) for v in value]
    else:
        parts = [clean_text(p) for p in _LIST_SPLIT.split(clean_text(value))]
    seen, out = set(), []
    for part in parts:
        if part and part.lower() not in seen:
            seen.add(part.lower())
            out.append(part)
    return out


def normalize_type(value) -> str:
    text = clean_text(value).lower()
    return _TYPE_ALIASES.get(text, "") if text else ""


def normalize_exchange(value) -> str:
    text = clean_text(value)
    if not text:
        return ""
    key = re.sub(r"[^a-z0-9& ]", "", text.lower()).strip()
    if key in _EXCHANGE_LOOKUP:
        return _EXCHANGE_LOOKUP[key]
    # "NYSE: IBM" style or "Nasdaq (US)" decorations.
    head = re.split(r"[:(\-]", text)[0]
    key = re.sub(r"[^a-z0-9& ]", "", head.lower()).strip()
    return _EXCHANGE_LOOKUP.get(key, text)  # unknown exchanges are kept verbatim


def normalize_ticker(value) -> str:
    text = clean_text(value).upper()
    if ":" in text:  # "NASDAQ:AAPL" -> "AAPL"
        text = text.split(":")[-1].strip()
    text = text.lstrip("$").replace(" ", "")
    return text if _TICKER_RE.match(text) else ""


@dataclass
class Record:
    """One researched company. ``flags`` explain every automatic correction."""
    former_name: str = ""
    parent_name: str = ""
    company_type: str = ""
    exchange: str = ""
    ticker: str = ""
    parent_type: str = ""
    parent_exchange: str = ""
    parent_ticker: str = ""
    confidence: float = 0.0
    sources: list[str] = field(default_factory=list)
    notes: str = ""
    flags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in (*FIELDS, "confidence", "sources", "notes", "flags")}

    @classmethod
    def from_dict(cls, data: dict) -> "Record":
        known = {k: data[k] for k in (*FIELDS, "confidence", "sources", "notes", "flags") if k in data}
        return cls(**known)


def _paired(exchanges: list[str], tickers: list[str], label: str, flags: list[str]) -> tuple[str, str]:
    """Join exchanges/tickers as aligned ``;`` lists and flag any misalignment."""
    ex = [e for e in (normalize_exchange(x) for x in exchanges) if e]
    tk = [t for t in (normalize_ticker(x) for x in tickers) if t]
    if len(tickers) != len(tk):
        flags.append(f"{label}_ticker_invalid_dropped")
    if ex and tk and len(ex) != len(tk):
        flags.append(f"{label}_exchange_ticker_count_mismatch")
    if tk and not ex:
        flags.append(f"{label}_ticker_without_exchange")
    return "; ".join(ex), "; ".join(tk)


def _clean_sources(value) -> list[str]:
    """URLs may legally contain commas, so never split them on commas."""
    if not value:
        return []
    parts = value if isinstance(value, (list, tuple)) else re.split(r"[\s;]+", str(value))
    return list(dict.fromkeys(p.strip() for p in parts if isinstance(p, str) and p.strip().startswith("http")))


def normalize_record(raw: dict, company_name: str = "") -> Record:
    """Coerce arbitrary model/provider output into a consistent Record."""
    flags: list[str] = list(raw.get("flags") or [])
    rec = Record(
        former_name="; ".join(split_list(raw.get("former_name"))) if not isinstance(raw.get("former_name"), str)
        else clean_text(raw.get("former_name")),
        parent_name=clean_text(raw.get("parent_name")),
        company_type=normalize_type(raw.get("company_type")),
        parent_type=normalize_type(raw.get("parent_type")),
        notes=clean_text(raw.get("notes")),
        sources=_clean_sources(raw.get("sources")),
        flags=flags,
    )
    try:
        rec.confidence = max(0.0, min(1.0, float(raw.get("confidence", 0.0))))
    except (TypeError, ValueError):
        rec.confidence = 0.0

    rec.exchange, rec.ticker = _paired(split_list(raw.get("exchange")), split_list(raw.get("ticker")), "company", flags)
    rec.parent_exchange, rec.parent_ticker = _paired(
        split_list(raw.get("parent_exchange")), split_list(raw.get("parent_ticker")), "parent", flags)

    def same(a: str, b: str) -> bool:
        key = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
        return bool(key(a)) and key(a) == key(b)

    if rec.parent_name and same(rec.parent_name, company_name):
        flags.append("parent_equals_company_cleared")
        rec.parent_name = ""
    if rec.former_name and same(rec.former_name, company_name):
        flags.append("former_name_equals_company_cleared")
        rec.former_name = ""

    # Listing data is only meaningful for listed entities.
    if rec.company_type != "Public" and (rec.exchange or rec.ticker):
        if rec.company_type:
            flags.append(f"listing_on_{rec.company_type.lower()}_company_conflict")
            rec.exchange = rec.ticker = ""  # keep the stated type, drop the contradiction
        else:
            rec.company_type = "Public"
            flags.append("type_inferred_public_from_listing")
    if rec.company_type == "Public" and not rec.exchange:
        flags.append("public_without_exchange")
    if rec.company_type == "Public" and rec.exchange and not rec.ticker:
        flags.append("public_without_ticker")

    # Parent columns are only meaningful when a parent exists.
    if not rec.parent_name:
        if rec.parent_type or rec.parent_exchange or rec.parent_ticker:
            flags.append("parent_fields_without_parent_cleared")
        rec.parent_type = rec.parent_exchange = rec.parent_ticker = ""
    else:
        if rec.parent_type != "Public" and (rec.parent_exchange or rec.parent_ticker):
            if rec.parent_type:
                flags.append(f"listing_on_{rec.parent_type.lower()}_parent_conflict")
                rec.parent_exchange = rec.parent_ticker = ""
            else:
                rec.parent_type = "Public"
                flags.append("parent_type_inferred_public_from_listing")
        if not rec.parent_type:
            flags.append("parent_type_missing")
        if rec.parent_type == "Public" and not rec.parent_exchange:
            flags.append("parent_public_without_exchange")

    rec.flags = list(dict.fromkeys(flags))
    return rec
