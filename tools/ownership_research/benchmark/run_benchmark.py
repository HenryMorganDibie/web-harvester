"""Benchmark the full stack (harvester + crawler + Wikidata + extractor) on companies with known answers.

    TAVILY_API_KEY=... python -m tools.ownership_research.benchmark.run_benchmark [--extractor rules|model] [--no-wikidata]

The expected values are public, well-established facts chosen by hand. They measure the pipeline, not a client list.
"""
from __future__ import annotations

import argparse
import csv
import re
import tempfile
import time
from pathlib import Path

from openpyxl import Workbook

from ..harvester_engine import HarvesterCrawler, HarvesterSearch
from ..pipeline import Config, Pipeline
from ..providers import AnthropicExtractor, WikidataProvider
from ..rules_extractor import RulesExtractor
from ..xlsx_io import read_input

HERE = Path(__file__).parent


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def score(rows, results, sheet):
    tally = {"company_type": [0, 0], "ticker": [0, 0], "parent": [0, 0], "parent_type": [0, 0], "parent_ticker": [0, 0]}
    detail = []
    for row, c in zip(rows, sheet.companies):
        rec = results.get(c.row)
        if rec is None:
            continue
        got_type, got_tk = rec.company_type, norm(rec.ticker)
        checks = []
        if row["company_type"]:
            tally["company_type"][1] += 1
            ok = got_type == row["company_type"]
            tally["company_type"][0] += ok; checks.append(("type", ok, got_type))
        if row["ticker"]:
            tally["ticker"][1] += 1
            ok = norm(row["ticker"]) in got_tk
            tally["ticker"][0] += ok; checks.append(("ticker", ok, rec.ticker))
        if row["parent_contains"]:
            tally["parent"][1] += 1
            ok = norm(row["parent_contains"]) in norm(rec.parent_name)
            tally["parent"][0] += ok; checks.append(("parent", ok, rec.parent_name))
            if row["parent_type"]:
                tally["parent_type"][1] += 1
                ok = rec.parent_type == row["parent_type"]
                tally["parent_type"][0] += ok; checks.append(("ptype", ok, rec.parent_type))
            if row["parent_ticker"]:
                tally["parent_ticker"][1] += 1
                ok = norm(row["parent_ticker"]) in norm(rec.parent_ticker)
                tally["parent_ticker"][0] += ok; checks.append(("pticker", ok, rec.parent_ticker))
        wrong = [x for x in checks if not x[1] and x[2]]   # wrong, as opposed to merely blank
        detail.append((row["company"], checks, bool(wrong)))
    return tally, detail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--extractor", choices=("rules", "model"), default="rules")
    ap.add_argument("--no-wikidata", action="store_true")
    ap.add_argument("--workers", type=int, default=2)
    args = ap.parse_args()
    rows = list(csv.DictReader(open(HERE / "known_companies.csv", encoding="utf-8")))
    tmp = Path(tempfile.mkdtemp())
    wb = Workbook(); ws = wb.active
    ws.append(["Company", "Country"])
    for r in rows:
        ws.append([r["company"], r["country"]])
    src = tmp / "bench.xlsx"; wb.save(src)
    sheet = read_input(src)
    if args.extractor == "model":
        import os
        extractor = AnthropicExtractor(os.environ["ANTHROPIC_API_KEY"])
    else:
        extractor = RulesExtractor()
    pipe = Pipeline(Config(workers=args.workers, pages_per_company=2), extractor, HarvesterSearch(),
                    None if args.no_wikidata else WikidataProvider(), tmp / "work", log=print, crawler=HarvesterCrawler())
    pipe.prepare(src)
    t0 = time.monotonic()
    results = pipe.run(sheet.companies)
    elapsed = time.monotonic() - t0
    tally, detail = score(rows, results, sheet)
    print(f"\n{len(rows)} companies in {elapsed:.0f}s ({elapsed / len(rows):.1f}s each; extractor={args.extractor})")
    for k, (ok, n) in tally.items():
        if n:
            print(f"  {k:14s} correct {ok}/{n} ({100 * ok / n:.0f}%)")
    wrong = sum(1 for _, _, w in detail if w)
    print(f"  rows with at least one WRONG (non-blank) answer: {wrong}/{len(detail)}")
    shipped = [(r, results[c.row]) for r, c in zip(rows, sheet.companies)]
    clean = [(r, x) for r, x in shipped if x.confidence >= 0.6 and not any("conflict" in f or "mismatch" in f for f in x.flags)]
    _, det_clean = score([r for r, _ in clean], {i + 2: x for i, (_, x) in enumerate(clean)},
                         type("S", (), {"companies": [type("C", (), {"row": i + 2}) for i in range(len(clean))]})())
    bad = sum(1 for _, _, w in det_clean if w)
    print(f"  rows shipped WITHOUT review (confidence >= 0.6): {len(clean)}/{len(rows)}, of which wrong: {bad}")
    for name, checks, w in detail:
        print(("  ! " if w else "    ") + name.ljust(26), "  ".join(f"{k}:{'ok' if ok else (repr(g) if g else '-')}" for k, ok, g in checks))


if __name__ == "__main__":
    main()
