"""Command line entry point.

  python -m tools.ownership_research run --input companies.xlsx --output done.xlsx
  python -m tools.ownership_research estimate --input companies.xlsx
  python -m tools.ownership_research export --input companies.xlsx --output done.xlsx   # rebuild from checkpoints
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .pipeline import Config, Pipeline
from .harvester_engine import HarvesterCrawler, HarvesterSearch
from .rules_extractor import RulesExtractor
from .providers import AnthropicExtractor, NoSearch, TavilySearch, WikidataProvider
from .xlsx_io import read_input, write_output


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--input", required=True, help="Excel workbook with the company list")
    p.add_argument("--output", help="Output workbook (default: <input>_researched.xlsx)")
    p.add_argument("--sheet", help="Worksheet name (default: first sheet)")
    p.add_argument("--name-column", help="Header of the company-name column (auto-detected otherwise)")
    p.add_argument("--batch-size", type=int, default=25, help="Companies per model request (default 25)")
    p.add_argument("--parent-level", choices=("immediate", "ultimate"), default="immediate")
    p.add_argument("--work-dir", help="Checkpoint directory (default: <output>.work)")
    p.add_argument("--model", default=os.environ.get("OWNERSHIP_MODEL", "claude-sonnet-5-6"))


def _paths(args) -> tuple[Path, Path, Path]:
    inp = Path(args.input)
    out = Path(args.output) if args.output else inp.with_name(inp.stem + "_researched.xlsx")
    work = Path(args.work_dir) if args.work_dir else out.with_suffix(".work")
    return inp, out, work


def cmd_estimate(args) -> int:
    sheet = read_input(args.input, args.sheet, args.name_column)
    n = len(sheet.companies)
    batches = -(-n // args.batch_size)
    in_tok = n * 900 + batches * 1200     # evidence + prompt, measured on typical snippets
    out_tok = n * 180
    print(f"sheet {sheet.title!r}: {n} companies, name column {sheet.name_col}, header row {sheet.header_row}")
    print(f"existing target columns detected: {sorted(sheet.target_cols) or 'none (new columns will be added)'}")
    print(f"context columns passed to the model: {list(sheet.context_cols) or 'none'}")
    print(f"batches of {args.batch_size}: {batches} model calls, ~{in_tok/1e6:.2f}M input / ~{out_tok/1e6:.2f}M output tokens")
    print(f"web searches (1 per company): {n}")
    return 0


def cmd_run(args) -> int:
    inp, out, work = _paths(args)
    sheet = read_input(inp, args.sheet, args.name_column)
    cfg = Config(batch_size=args.batch_size, workers=args.workers, parent_level=args.parent_level,
                 model=args.model, searches_per_company=args.searches, verify_parents=not args.no_parent_verify)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if args.extractor == "model" and not key:
        raise SystemExit("ANTHROPIC_API_KEY is required for --extractor model. Use --extractor rules to run without a model key.")
    extractor = AnthropicExtractor(key, args.model, args.parent_level) if args.extractor == "model" else RulesExtractor()
    tavily_key = os.environ.get("TAVILY_API_KEY")
    crawler = None
    if args.engine == "harvester" and tavily_key:
        search, crawler = HarvesterSearch(), HarvesterCrawler()   # this repo's Go tools
        cfg.pages_per_company = args.pages
    else:
        search = TavilySearch(tavily_key) if tavily_key else NoSearch()
    if not tavily_key:
        print("warning: TAVILY_API_KEY not set; using Wikidata + model knowledge only (lower coverage)", file=sys.stderr)
    wiki = None if args.no_wikidata else WikidataProvider()
    pipe = Pipeline(cfg, extractor, search, wiki, work,
                    log=lambda m: print(m, flush=True), crawler=crawler)
    pipe.prepare(inp, force=args.force)
    results = pipe.run(sheet.companies, limit=args.limit)
    summary = write_output(sheet, results, out)
    print(f"wrote {out}: {summary['researched']}/{summary['total']} researched, {summary['flagged']} flagged for review")
    print(f"extractor usage: {pipe.extractor.usage}")
    return 0


def cmd_evidence(args) -> int:
    """Gather evidence with the Go tools only (no model key needed) and save it per batch for review."""
    import json
    inp, out, work = _paths(args)
    sheet = read_input(inp, args.sheet, args.name_column)
    if not os.environ.get("TAVILY_API_KEY"):
        raise SystemExit("TAVILY_API_KEY is required (use TAVILY_API_KEY=proxy-injected behind a credential-injecting proxy).")
    cfg = Config(batch_size=args.batch_size, pages_per_company=args.pages)
    pipe = Pipeline(cfg, None, HarvesterSearch(), None if args.no_wikidata else WikidataProvider(), work,
                    log=lambda m: print(m, flush=True), crawler=HarvesterCrawler())
    work.mkdir(parents=True, exist_ok=True)
    companies = sheet.companies[: args.limit] if args.limit else sheet.companies
    for i in range(0, len(companies), args.batch_size):
        batch = companies[i:i + args.batch_size]
        ev = pipe.gather_batch(batch)
        dump = {str(c.row): {"company": c.name, "context": c.context, "wikidata": ev[c.row].wikidata,
                             "snippets": ev[c.row].snippets} for c in batch}
        path = work / f"evidence_{i // args.batch_size + 1:04d}.json"
        path.write_text(json.dumps(dump, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"evidence batch {i // args.batch_size + 1}: {len(batch)} companies -> {path}")
    return 0


def cmd_export(args) -> int:
    inp, out, work = _paths(args)
    sheet = read_input(inp, args.sheet, args.name_column)
    pipe = Pipeline(Config(), None, None, None, work)
    summary = write_output(sheet, pipe.load_results(), out)
    print(f"wrote {out}: {summary['researched']}/{summary['total']} researched, {summary['flagged']} flagged for review")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ownership_research", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="research every company, checkpointing each batch")
    _add_common(run)
    run.add_argument("--workers", type=int, default=4, help="parallel batches (default 4)")
    run.add_argument("--extractor", choices=("model", "rules"), default="model",
                     help="model = Anthropic (default); rules = key-free pattern extractor, high precision, lower recall")
    run.add_argument("--engine", choices=("harvester", "python"), default="harvester",
                     help="harvester = this repo's cmd/harvester + cmd/crawl (default); python = direct Tavily client")
    run.add_argument("--pages", type=int, default=2, help="pages fetched per company with cmd/crawl (0 = none)")
    run.add_argument("--searches", type=int, default=1, choices=(1, 2), help="web searches per company")
    run.add_argument("--limit", type=int, help="only the first N companies (for sampling)")
    run.add_argument("--no-wikidata", action="store_true")
    run.add_argument("--no-parent-verify", action="store_true")
    run.add_argument("--force", action="store_true", help="discard checkpoints created with other settings")
    run.set_defaults(fn=cmd_run)
    est = sub.add_parser("estimate", help="dry run: detect columns and estimate calls/tokens")
    _add_common(est)
    est.set_defaults(fn=cmd_estimate)
    evi = sub.add_parser("evidence", help="gather evidence with cmd/harvester + cmd/crawl, no model key needed")
    _add_common(evi)
    evi.add_argument("--pages", type=int, default=2)
    evi.add_argument("--limit", type=int)
    evi.add_argument("--no-wikidata", action="store_true")
    evi.set_defaults(fn=cmd_evidence)
    exp = sub.add_parser("export", help="rebuild the workbook from existing checkpoints")
    _add_common(exp)
    exp.set_defaults(fn=cmd_export)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
