"""Batch orchestration: evidence -> extraction -> reconciliation -> checkpoint."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from .providers import Evidence, norm_name
from .schema import Record, normalize_record
from .xlsx_io import Company

MANIFEST = "manifest.json"


@dataclass
class Config:
    batch_size: int = 25
    workers: int = 4
    parent_level: str = "immediate"
    model: str = "claude-sonnet-5-6"
    searches_per_company: int = 1
    verify_parents: bool = True
    pages_per_company: int = 2          # pages fetched with cmd/crawl per company (0 disables)
    probe_parents: bool = True          # second hop: search each parent's own listing with cmd/harvester


def _atomic_write(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def file_digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def _listing_keys(listings: list[dict]) -> set[str]:
    return {re.sub(r"[^A-Z0-9]", "", (l.get("ticker") or "").upper()) for l in listings if l.get("ticker")}


def _record_tickers(ticker_field: str) -> set[str]:
    return {re.sub(r"[^A-Z0-9]", "", t.upper()) for t in ticker_field.split(";") if t.strip()}


def _same_entity(a: str, b: str) -> bool:
    na, nb = norm_name(a), norm_name(b)
    return bool(na and nb and (na == nb or na in nb or nb in na))


def reconcile(rec: Record, name: str, ev: Evidence) -> Record:
    """Cross-check the model's answer against Wikidata and the cited sources."""
    flags, wd = rec.flags, ev.wikidata
    allowed = ev.urls

    kept = [u for u in rec.sources if u in allowed]
    if len(kept) != len(rec.sources):
        flags.append("source_not_in_evidence_dropped")
    rec.sources = kept
    has_data = any((rec.former_name, rec.parent_name, rec.company_type, rec.exchange, rec.ticker))
    if has_data and not rec.sources:
        flags.append("unsourced")
        rec.confidence = min(rec.confidence, 0.7)
    if ev.empty:
        flags.append("no_evidence")
        rec.confidence = min(rec.confidence, 0.4)

    if wd:
        rec.sources = list(dict.fromkeys([*rec.sources, wd["url"]]))
        w_tickers = _listing_keys(wd["listings"])
        if wd["listings"]:
            if not rec.exchange and not rec.ticker:
                rec.company_type = "Public"
                rec.exchange = "; ".join(dict.fromkeys(l["exchange"] for l in wd["listings"] if l["exchange"]))
                rec.ticker = "; ".join(l["ticker"] for l in wd["listings"] if l["ticker"])
                flags.append("filled_from_wikidata_listing")
            elif w_tickers and _record_tickers(rec.ticker) and not (w_tickers & _record_tickers(rec.ticker)):
                flags.append("wikidata_listing_conflict")
                rec.confidence = min(rec.confidence, 0.5)
            else:
                rec.confidence = min(1.0, rec.confidence + 0.1)
        elif wd["kind"] == "Government" and not rec.company_type:
            rec.company_type = "Government"
            flags.append("filled_from_wikidata_type")
        if not rec.former_name and wd["former_names"]:
            rec.former_name = "; ".join(wd["former_names"])
            flags.append("filled_from_wikidata_former_name")
        wd_parent = wd["parents"][0] if wd["parents"] else None
        if wd_parent:
            if not rec.parent_name:
                rec.parent_name = wd_parent["name"]
                flags.append("filled_from_wikidata_parent" if wd_parent.get("via") != "P127"
                             else "filled_from_wikidata_owned_by")
                if wd_parent.get("via") == "P127":
                    rec.confidence = min(rec.confidence, 0.75)
            elif not _same_entity(rec.parent_name, wd_parent["name"]):
                flags.append("wikidata_parent_conflict")
                rec.confidence = min(rec.confidence, 0.5)
    return rec


def verify_parent(rec: Record, wiki) -> Record:
    """Second hop: confirm the parent's own listing against Wikidata."""
    if not rec.parent_name or wiki is None:
        return rec
    hit = wiki.lookup(rec.parent_name)
    if not hit:
        return rec
    rec.sources = list(dict.fromkeys([*rec.sources, hit["url"]]))
    if hit["listings"]:
        w_tickers = _listing_keys(hit["listings"])
        if rec.parent_type in ("", "Public") and not rec.parent_ticker:
            rec.parent_type = "Public"
            rec.parent_exchange = "; ".join(dict.fromkeys(l["exchange"] for l in hit["listings"] if l["exchange"]))
            rec.parent_ticker = "; ".join(l["ticker"] for l in hit["listings"] if l["ticker"])
            rec.flags.append("parent_listing_filled_from_wikidata")
        elif rec.parent_type == "Public" and w_tickers and not (w_tickers & _record_tickers(rec.parent_ticker)):
            rec.flags.append("parent_listing_conflict_with_wikidata")
            rec.confidence = min(rec.confidence, 0.5)
        elif rec.parent_type in ("Private", "Government"):
            rec.flags.append("parent_type_conflict_with_wikidata")
            rec.confidence = min(rec.confidence, 0.5)
    elif hit["kind"] == "Government" and not rec.parent_type:
        rec.parent_type = "Government"
        rec.flags.append("parent_type_filled_from_wikidata")
    rec.flags = list(dict.fromkeys(rec.flags))
    return rec


class Pipeline:
    def __init__(self, cfg: Config, extractor, search, wiki, work_dir: Path, log=print, crawler=None):
        self.cfg, self.extractor, self.search, self.wiki, self.crawler = cfg, extractor, search, wiki, crawler
        self.work = Path(work_dir)
        self.log = log
        self._lock = threading.Lock()
        self.stats = {"batches_done": 0, "batches_resumed": 0, "companies": 0}

    # -- evidence ---------------------------------------------------------- #
    def gather(self, company: Company) -> Evidence:
        ev = Evidence()
        if self.wiki is not None:
            try:
                ev.wikidata = self.wiki.lookup(company.name)
            except Exception as exc:  # a provider bug must not kill the batch
                self.log(f"  wikidata error for {company.name!r}: {exc}")
        hint = " ".join(v for k, v in company.context.items() if re.search(r"country|city|website|domain|url", k, re.I))
        queries = [f'"{company.name}" {hint} parent company owner stock exchange ticker symbol'.replace("  ", " ")]
        if self.cfg.searches_per_company > 1:
            queries.append(f'"{company.name}" formerly known as acquired by subsidiary of')
        seen = set()
        for q in queries[: self.cfg.searches_per_company]:
            try:
                for r in self.search.search(q):
                    if r["url"] not in seen:
                        seen.add(r["url"])
                        ev.snippets.append(r)
            except Exception as exc:
                self.log(f"  search error for {company.name!r}: {exc}")
        return ev

    @staticmethod
    def _queries(company: Company) -> str:
        hint = " ".join(v for k, v in company.context.items() if re.search(r"country|city", k, re.I))
        return f'"{company.name}" {hint} parent company owner subsidiary stock exchange ticker'.replace("  ", " ").strip()

    def gather_batch(self, batch: list[Company]) -> dict[int, Evidence]:
        """Batch-level evidence through the Go tools: one harvester run, one crawl run."""
        evidence = {c.row: Evidence() for c in batch}
        if self.wiki is not None:
            for c in batch:
                try:
                    evidence[c.row].wikidata = self.wiki.lookup(c.name)
                except Exception as exc:
                    self.log(f"  wikidata error for {c.name!r}: {exc}")
        queries = {c.row: self._queries(c) for c in batch}
        found = self.search.search_many(list(queries.values()))
        for c in batch:
            evidence[c.row].snippets = list(found.get(queries[c.row], []))
        if self.crawler is not None and self.cfg.pages_per_company > 0:
            wanted: dict[int, list[str]] = {}
            for c in batch:
                site = next((v for k, v in c.context.items() if re.search(r"website|url|domain", k, re.I)), "")
                urls = [u if u.startswith("http") else "https://" + u for u in [site] if u]
                urls += [s["url"] for s in evidence[c.row].snippets]
                wanted[c.row] = list(dict.fromkeys(urls))[: self.cfg.pages_per_company]
            pages = self.crawler.fetch_many([u for urls in wanted.values() for u in urls])
            for row, urls in wanted.items():
                known = {s["url"] for s in evidence[row].snippets}
                for u in urls:
                    if u in pages and u not in known:
                        evidence[row].snippets.append({"title": pages[u]["title"], "url": u, "content": pages[u]["content"]})
                    elif u in pages:  # replace the short search snippet with the fuller crawled excerpt
                        for s in evidence[row].snippets:
                            if s["url"] == u:
                                s["content"] = pages[u]["content"]
        return evidence

    def probe_parents(self, records: dict[int, Record]) -> None:
        """Second hop through the harvester: one search per distinct parent, shared by all rows in the batch."""
        from .rules_extractor import listing_from_text
        parents = {r.parent_name for r in records.values() if r.parent_name and not r.parent_ticker}
        if not parents:
            return
        queries = {p: f'"{p}" stock exchange ticker symbol listed shares' for p in parents}
        found = self.search.search_many(list(queries.values()))
        probe = {p: listing_from_text(p, found.get(q, []), strict_entity=False) for p, q in queries.items()}
        for rec in records.values():
            exch, tick, urls = probe.get(rec.parent_name, ([], [], []))
            if not tick:
                continue
            if rec.ticker and {t.upper() for t in tick} & {t.strip().upper() for t in rec.ticker.split(";")}:
                # the "company" ticker is really the parent's: this is an unlisted subsidiary
                rec.company_type, rec.exchange, rec.ticker = "Private", "", ""
                rec.flags.append("company_ticker_was_parents_cleared")
            if rec.parent_type in ("", "Public"):
                rec.parent_type = "Public"
                rec.parent_exchange, rec.parent_ticker = "; ".join(dict.fromkeys(exch)), "; ".join(tick)
                rec.sources = list(dict.fromkeys([*rec.sources, *urls]))
                rec.flags.append("parent_listing_from_harvester_probe")
            else:
                rec.flags.append("parent_type_conflict_with_probe")
                rec.confidence = min(rec.confidence, 0.5)

    # -- one batch --------------------------------------------------------- #
    def process_batch(self, index: int, batch: list[Company]) -> dict:
        if hasattr(self.search, "search_many"):
            evidence = self.gather_batch(batch)
        else:
            evidence = {c.row: self.gather(c) for c in batch}
        items = [(c.row, c.name, c.context, evidence[c.row]) for c in batch]
        raw = self.extractor.extract(items)
        missing = [it for it in items if it[0] not in raw]
        if missing:  # one retry for whatever the batch response omitted
            raw.update(self.extractor.extract(missing))
        records, objs = {}, {}
        for c in batch:
            data = raw.get(c.row)
            if data is None:
                rec = Record(flags=["llm_failed"], notes="no model response for this company")
            else:
                rec = reconcile(normalize_record(data, c.name), c.name, evidence[c.row])
                if self.cfg.verify_parents:
                    rec = verify_parent(rec, self.wiki)
                rec = normalize_record(rec.as_dict(), c.name)  # re-apply consistency rules after enrichment
            objs[c.row] = rec
        if self.cfg.probe_parents and hasattr(self.search, "search_many"):
            self.probe_parents(objs)
            objs = {row: normalize_record(r.as_dict(), next(c.name for c in batch if c.row == row)) for row, r in objs.items()}
        records = {str(row): r.as_dict() for row, r in objs.items()}
        return {"index": index, "rows": [c.row for c in batch], "records": records}

    # -- whole run --------------------------------------------------------- #
    def prepare(self, input_path: Path, force: bool = False) -> None:
        self.work.mkdir(parents=True, exist_ok=True)
        manifest = {"input": file_digest(input_path), "batch_size": self.cfg.batch_size,
                    "parent_level": self.cfg.parent_level, "model": self.cfg.model}
        path = self.work / MANIFEST
        if path.exists():
            old = json.loads(path.read_text())
            if old != manifest and not force:
                raise SystemExit(f"work dir {self.work} was created with different settings/input:\n  {old}\n  {manifest}\n"
                                 "Use --force to discard it, or --work-dir for a fresh one.")
            if old != manifest:
                for f in self.work.glob("batch_*.json"):
                    f.unlink()
        _atomic_write(path, manifest)

    def run(self, companies: list[Company], limit: int | None = None) -> dict[int, Record]:
        companies = companies[:limit] if limit else companies
        batches = [companies[i:i + self.cfg.batch_size] for i in range(0, len(companies), self.cfg.batch_size)]
        todo = []
        for i, b in enumerate(batches, 1):
            f = self.work / f"batch_{i:04d}.json"
            if f.exists():
                self.stats["batches_resumed"] += 1
            else:
                todo.append((i, b))
        self.log(f"{len(companies)} companies, {len(batches)} batches of <= {self.cfg.batch_size}; "
                 f"{self.stats['batches_resumed']} already done, {len(todo)} to run")
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=self.cfg.workers) as pool:
            futures = {pool.submit(self.process_batch, i, b): i for i, b in todo}
            for fut in as_completed(futures):
                i = futures[fut]
                try:
                    payload = fut.result()
                except Exception as exc:  # leave no checkpoint so a re-run retries this batch
                    self.log(f"batch {i} FAILED: {exc!r} (will be retried on next run)")
                    continue
                _atomic_write(self.work / f"batch_{i:04d}.json", payload)
                with self._lock:
                    self.stats["batches_done"] += 1
                    done = self.stats["batches_done"]
                self.log(f"batch {i}/{len(batches)} saved ({done}/{len(todo)} this run, "
                         f"{time.monotonic() - started:0.0f}s elapsed)")
        return self.load_results(len(batches))

    def load_results(self, n_batches: int | None = None) -> dict[int, Record]:
        results: dict[int, Record] = {}
        for f in sorted(self.work.glob("batch_*.json")):
            payload = json.loads(f.read_text(encoding="utf-8"))
            for row, data in payload["records"].items():
                results[int(row)] = Record.from_dict(data)
        return results
