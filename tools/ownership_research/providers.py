"""Evidence providers (Wikidata, Tavily) and the LLM extractor (Anthropic).

Every provider is a small class with one method, so tests and alternative
back ends (SerpAPI, OpenAI, a local model) can be swapped in without touching
the pipeline. Network failures degrade to "no evidence", never to a crash.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field

import httpx

USER_AGENT = os.environ.get("OWNERSHIP_USER_AGENT", "ownership-research/1.0 (batch company research tool)")

_SUFFIXES = re.compile(
    r"\b(incorporated|inc|corporation|corp|company|co|limited|ltd|llc|l\.l\.c|plc|gmbh|ag|sa|s\.a|nv|n\.v|bv|b\.v|"
    r"holdings?|group|the|sarl|spa|s\.p\.a|pty|pte|oyj|ab|as|asa|kk|bhd|tbk)\b\.?", re.I)


def norm_name(name: str) -> str:
    text = _SUFFIXES.sub(" ", name.lower())
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def name_similarity(a: str, b: str) -> float:
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


@dataclass
class Evidence:
    """What was found for one company, ready to be shown to the extractor."""
    wikidata: dict | None = None
    snippets: list[dict] = field(default_factory=list)   # {title, url, content}

    @property
    def urls(self) -> set[str]:
        urls = {s["url"] for s in self.snippets if s.get("url")}
        if self.wikidata:
            urls.add(self.wikidata["url"])
            for p in self.wikidata.get("parents", []):
                if p.get("url"):
                    urls.add(p["url"])
        return urls

    @property
    def empty(self) -> bool:
        return not self.wikidata and not self.snippets


class _Throttle:
    def __init__(self, min_interval: float):
        self.min_interval, self._next, self._lock = min_interval, 0.0, threading.Lock()

    def wait(self):
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next - now)
            self._next = max(now, self._next) + self.min_interval
        if delay:
            time.sleep(delay)


def _request_json(client: httpx.Client, method: str, url: str, *, retries: int = 4, **kw) -> dict | None:
    """HTTP with exponential backoff that honours Retry-After. None on failure."""
    for attempt in range(retries + 1):
        try:
            resp = client.request(method, url, **kw)
        except httpx.HTTPError:
            resp = None
        if resp is not None and resp.status_code == 200:
            try:
                return resp.json()
            except ValueError:
                return None
        if resp is not None and resp.status_code not in (408, 425, 429, 500, 502, 503, 504, 529):
            return None
        if attempt == retries:
            return None
        delay = min(60.0, 2.0 ** attempt)
        if resp is not None and resp.headers.get("retry-after", "").isdigit():
            delay = min(120.0, float(resp.headers["retry-after"]))
        time.sleep(delay)
    return None


# --------------------------------------------------------------------------- #
# Wikidata: structured, free, no key. Authoritative for listings and parents.  #
# --------------------------------------------------------------------------- #
# Strong organization signals only. Inception (P571), country (P17) and board member (P3320)
# are shared by products, vehicles and places, so they must not qualify an entity on their own.
_ORG_PROPS = ("P856", "P159", "P452", "P414", "P749", "P112", "P1128", "P249")
# Entities of these classes are never the company we are looking for.
_NON_ORG_CLASSES = {"Q5", "Q3231690", "Q42889", "Q1420", "Q2424752", "Q431289", "Q7889", "Q3305213",
                    "Q11424", "Q7725634", "Q482994", "Q134556", "Q571", "Q95074", "Q486972", "Q515"}
_PUBLIC_CLASSES = {"Q891723", "Q4830453", "Q6881511"}          # public company, business, enterprise (weak)
_STATE_CLASSES = {"Q270791", "Q327333", "Q2659904", "Q7210356", "Q1752346", "Q15911314"}


class WikidataProvider:
    API = "https://www.wikidata.org/w/api.php"

    def __init__(self, min_interval: float = 0.5, timeout: float = 20.0, min_similarity: float = 0.88):
        self.client = httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
        self.throttle = _Throttle(min_interval)
        self.min_similarity = min_similarity
        self._cache: dict[str, dict | None] = {}
        self._lock = threading.Lock()

    def _get(self, **params) -> dict | None:
        self.throttle.wait()
        return _request_json(self.client, "GET", self.API, params={**params, "format": "json"})

    def _entities(self, ids: list[str], props: str) -> dict:
        out: dict = {}
        for i in range(0, len(ids), 40):
            data = self._get(action="wbgetentities", ids="|".join(ids[i:i + 40]), props=props, languages="en|mul")
            out.update((data or {}).get("entities", {}))
        return out

    @staticmethod
    def _label(entity: dict) -> str:
        labels = entity.get("labels", {})
        # Wikidata now stores many brand names once under the language-neutral "mul" key.
        return (labels.get("en") or labels.get("mul") or {}).get("value", "")

    @staticmethod
    def _current(claims: list[dict]) -> list[dict]:
        """Claims without an end-time qualifier (P582) and not deprecated."""
        return [c for c in claims if "P582" not in c.get("qualifiers", {}) and c.get("rank") != "deprecated"]

    @staticmethod
    def _qid(claim: dict) -> str | None:
        v = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
        return v.get("id") if isinstance(v, dict) else None

    def _listings(self, entity: dict, labels: dict[str, str]) -> list[dict]:
        out = []
        for c in self._current(entity.get("claims", {}).get("P414", [])):
            qid = self._qid(c)
            if not qid:
                continue
            tickers = [t.get("datavalue", {}).get("value") for t in c.get("qualifiers", {}).get("P249", [])]
            out.append({"exchange": labels.get(qid, qid), "ticker": next((t for t in tickers if t), "")})
        if not out:  # some items carry a bare P249 with no exchange statement
            for c in entity.get("claims", {}).get("P249", []):
                t = c.get("mainsnak", {}).get("datavalue", {}).get("value")
                if t:
                    out.append({"exchange": "", "ticker": t})
        return out

    def _kind(self, entity: dict) -> str:
        classes = {self._qid(c) for c in entity.get("claims", {}).get("P31", [])}
        if classes & _STATE_CLASSES:
            return "Government"
        if self._current(entity.get("claims", {}).get("P414", [])) or classes & {"Q891723"}:
            return "Public"
        return ""

    def lookup(self, name: str) -> dict | None:
        key = norm_name(name)
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        result = self._lookup_uncached(name)
        with self._lock:
            self._cache[key] = result
        return result

    def _lookup_uncached(self, name: str) -> dict | None:
        search = self._get(action="wbsearchentities", search=name, language="en", type="item", limit=5)
        ids = [h["id"] for h in (search or {}).get("search", [])]
        if not ids:
            return None
        cands = self._entities(ids, "labels|claims|descriptions|aliases")
        scored = []
        for qid in ids:
            ent = cands.get(qid)
            if not ent or "missing" in ent:
                continue
            labels = [self._label(ent)] + [a["value"] for a in ent.get("aliases", {}).get("en", [])]
            sim = max((name_similarity(name, l) for l in labels if l), default=0.0)
            org_claims = sum(1 for p in _ORG_PROPS if p in ent.get("claims", {}))
            classes = {self._qid(c) for c in ent.get("claims", {}).get("P31", [])}
            if sim >= self.min_similarity and org_claims and not classes & _NON_ORG_CLASSES:
                scored.append((sim, org_claims, qid, ent))
        if not scored:
            return None
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        _, _, qid, ent = scored[0]
        claims = ent.get("claims", {})

        # P749 (parent organization) is the primary source. P127 (owned by) also lists shareholders such
        # as index funds and founders, so it is only a fallback for an unlisted entity with no P749, and
        # owners are kept later only if they are themselves listed or state-owned organizations.
        parent_ids = [q for c in self._current(claims.get("P749", [])) if (q := self._qid(c))]
        via = "P749"
        if not parent_ids and not self._current(claims.get("P414", [])):
            parent_ids = [q for c in self._current(claims.get("P127", [])) if (q := self._qid(c))]
            via = "P127"
        parent_ids = list(dict.fromkeys(parent_ids))[:6 if via == "P127" else 3]
        exch_ids = [q for c in self._current(claims.get("P414", [])) if (q := self._qid(c))]
        refs = self._entities(list(dict.fromkeys(parent_ids + exch_ids)), "labels|claims|descriptions") if (parent_ids or exch_ids) else {}
        labels = {k: self._label(v) for k, v in refs.items()}

        parents = []
        for pid in parent_ids:
            pe = refs.get(pid, {})
            p_ex_ids = [q for c in self._current(pe.get("claims", {}).get("P414", [])) if (q := self._qid(c))]
            p_labels = dict(labels)
            missing = [q for q in p_ex_ids if q not in p_labels]
            if missing:
                p_labels.update({k: self._label(v) for k, v in self._entities(missing, "labels").items()})
            parents.append({
                "name": labels.get(pid, pid), "qid": pid, "url": f"https://www.wikidata.org/wiki/{pid}",
                "kind": self._kind(pe), "listings": self._listings(pe, p_labels), "via": via,
            })
        if via == "P127":  # drop founders, funds without listings and other non-organization owners
            parents = [p for p in parents if p["listings"] or p["kind"] == "Government"][:2]
        former = [c["mainsnak"]["datavalue"]["value"]["text"]
                  for c in claims.get("P1448", []) if "P582" in c.get("qualifiers", {})
                  and isinstance(c.get("mainsnak", {}).get("datavalue", {}).get("value"), dict)]
        return {
            "qid": qid, "url": f"https://www.wikidata.org/wiki/{qid}", "label": self._label(ent),
            "description": (ent.get("descriptions", {}).get("en") or {}).get("value", ""),
            "kind": self._kind(ent), "listings": self._listings(ent, labels),
            "parents": parents, "former_names": former[:5],
        }


# --------------------------------------------------------------------------- #
# Tavily: live web evidence.                                                   #
# --------------------------------------------------------------------------- #
class TavilySearch:
    URL = "https://api.tavily.com/search"

    def __init__(self, api_key: str, max_results: int = 5, timeout: float = 30.0, min_interval: float = 0.05):
        self.client = httpx.Client(timeout=timeout, headers={
            "Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT})
        self.max_results = max_results
        self.throttle = _Throttle(min_interval)

    def search(self, query: str) -> list[dict]:
        self.throttle.wait()
        data = _request_json(self.client, "POST", self.URL, json={
            "query": query, "max_results": self.max_results, "search_depth": "basic",
            "include_answer": False, "include_raw_content": False})
        return [{"title": r.get("title", ""), "url": r.get("url", ""), "content": (r.get("content") or "")[:700]}
                for r in (data or {}).get("results", []) if r.get("url")]


class NoSearch:
    def search(self, query: str) -> list[dict]:
        return []


# --------------------------------------------------------------------------- #
# LLM extractor.                                                               #
# --------------------------------------------------------------------------- #
TOOL_NAME = "record_ownership"
_STR = {"type": "string"}
TOOL_SCHEMA = {
    "name": TOOL_NAME,
    "description": "Record ownership findings for every company in the batch, one entry per id.",
    "input_schema": {
        "type": "object",
        "required": ["records"],
        "properties": {"records": {"type": "array", "items": {
            "type": "object",
            "required": ["id", "confidence"],
            "properties": {
                "id": {"type": "integer"},
                "former_name": {**_STR, "description": "Previous legal/trading name(s), ';'-separated. Empty if none."},
                "parent_name": {**_STR, "description": "Parent company. Empty if independent or unknown."},
                "company_type": {"type": "string", "enum": ["Public", "Private", "Government", ""]},
                "exchange": {**_STR, "description": "Exchange(s) where THIS company's shares trade, ';'-separated."},
                "ticker": {**_STR, "description": "Ticker(s) aligned with exchange order, ';'-separated."},
                "parent_type": {"type": "string", "enum": ["Public", "Private", "Government", ""]},
                "parent_exchange": _STR,
                "parent_ticker": _STR,
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "sources": {"type": "array", "items": _STR, "description": "URLs from the evidence that support the answer."},
                "notes": {**_STR, "description": "One short sentence on ambiguity or why fields are blank."},
            }}}},
    },
}

SYSTEM_PROMPT = """You are a corporate-ownership research analyst. For each company, determine:
former name, parent company, public/private/government status, stock exchange(s) and ticker(s),
and the same status/exchange/ticker facts for the parent.

Rules:
1. Ground every answer in the EVIDENCE supplied for that company (Wikidata facts and web snippets). Cite the
   supporting URLs, copied exactly from the evidence, in `sources`.
2. Facts that are common knowledge for large, well-known companies may be used without evidence, but then leave
   `sources` empty and keep confidence at or below 0.7.
3. Never guess. If a field cannot be established, leave it empty. An empty field is better than a wrong one.
4. Match the right entity. If the name is ambiguous or the evidence is about a different company, return empty
   fields with low confidence and explain in `notes`.
5. company_type: Public = shares listed on an exchange or OTC market; Government = owned or controlled by a state,
   municipality, or public agency (including state-owned enterprises that are not listed); Private = everything
   else (family, private-equity-owned, cooperative, non-profit, subsidiary of any company).
   A SUBSIDIARY of a listed company is Private unless the subsidiary itself has listed shares.
6. exchange/ticker describe the company's OWN listings only. A subsidiary has no ticker of its own; its parent's
   ticker belongs in parent_ticker. List multiple listings in the same order in both fields, separated by ';'.
   Use the bare ticker (AAPL, not NASDAQ:AAPL). Exchange names as commonly written (NYSE, NASDAQ, LSE, TSX, ...).
7. Parent: {parent_rule}
8. Former name means a previous legal or trading name of THIS company (rebrands, mergers), not a product name.
9. confidence: 0.9+ only when evidence directly states the facts; 0.5-0.8 for partial or inferred; below 0.5 if unsure.
10. Return one entry for EVERY id supplied, in the record_ownership tool call."""

PARENT_RULES = {
    "immediate": "the immediate (direct) parent company that owns the majority of this company. Not a minority investor.",
    "ultimate": "the ultimate parent: follow ownership up the chain to the top-most controlling company.",
}


class AnthropicExtractor:
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, api_key: str, model: str = "claude-sonnet-5-6", parent_level: str = "immediate",
                 timeout: float = 180.0, base_url: str | None = None):
        self.model = model
        self.system = SYSTEM_PROMPT.replace("{parent_rule}", PARENT_RULES[parent_level])
        self.url = (base_url or os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")).rstrip("/") + "/v1/messages"
        self.client = httpx.Client(timeout=timeout, headers={
            "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
            "User-Agent": USER_AGENT})
        self.usage = {"input_tokens": 0, "output_tokens": 0, "calls": 0}
        self._lock = threading.Lock()

    @staticmethod
    def render(items: list[tuple[int, str, dict, Evidence]]) -> str:
        blocks = []
        for cid, name, context, ev in items:
            lines = [f"### id={cid} | company: {name}"]
            if context:
                lines.append("input context: " + "; ".join(f"{k}={v}" for k, v in context.items()))
            if ev.wikidata:
                lines.append("WIKIDATA " + json.dumps(ev.wikidata, ensure_ascii=False))
            for s in ev.snippets:
                lines.append(f"WEB [{s['url']}] {s['title']}: {s['content']}")
            if ev.empty:
                lines.append("(no evidence retrieved)")
            blocks.append("\n".join(lines))
        return "Research these companies.\n\n" + "\n\n".join(blocks)

    def extract(self, items: list[tuple[int, str, dict, Evidence]]) -> dict[int, dict]:
        body = {
            "model": self.model, "max_tokens": 600 * len(items) + 1000, "temperature": 0,
            "system": self.system, "tools": [TOOL_SCHEMA],
            "tool_choice": {"type": "tool", "name": TOOL_NAME},
            "messages": [{"role": "user", "content": self.render(items)}],
        }
        data = _request_json(self.client, "POST", self.url, json=body, retries=5)
        if not data:
            return {}
        with self._lock:
            u = data.get("usage", {})
            self.usage["input_tokens"] += u.get("input_tokens", 0)
            self.usage["output_tokens"] += u.get("output_tokens", 0)
            self.usage["calls"] += 1
        for block in data.get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == TOOL_NAME:
                recs = block.get("input", {}).get("records", [])
                return {int(r["id"]): r for r in recs if isinstance(r, dict) and "id" in r}
        return {}
