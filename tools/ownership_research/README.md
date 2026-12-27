# ownership_research

Batch company-ownership research from an Excel list: former name, parent company,
public/private/government status, exchange(s) and ticker(s), for the company and its parent.
Built for lists of thousands of rows processed 25 at a time, with every batch checkpointed.

## How it works

1. **Read** the workbook. The company-name column and any of the 8 target columns that already
   exist (`FormerName`, `Parent`, `Company Ticker`, `Company Exchange`, `Company Status`,
   `Parent Ticker`, `Parent Exchange`, `Parent Status`, or similar) are detected by header.
   Missing target columns are appended. Address, Country and Website are passed along to
   disambiguate common names. Existing cell values are never overwritten.
2. **Gather evidence** per company: Wikidata (structured listings, parent organization,
   former names; free) and a Tavily web search (live snippets).
3. **Extract** in batches of 25 with a forced-schema tool call. The model must cite URLs from the
   evidence, leave unknown fields blank, and never guess tickers.
4. **Reconcile** deterministically: cited URLs must exist in the evidence; Wikidata fills blanks and
   flags conflicts; exchanges and tickers are normalized; contradictory rows are fixed or flagged
   (a private company with a ticker, parent columns with no parent, a parent that is the company).
5. **Verify the parent** (second hop): the parent's own listing is looked up in Wikidata, so
   `Parent Ticker` is not just the model's recollection. Parent lookups are cached across rows.
6. **Write** the workbook plus a `Research Notes` sheet (confidence, flags, sources, yellow rows
   needing review) and a `Summary` sheet. Blank is preferred to wrong.

Wikidata `P127` (owned by) is intentionally ignored: it lists shareholders such as index funds,
not parents. Only `P749` (parent organization) is used.

## Run

    pip install -r tools/ownership_research/requirements.txt
    export ANTHROPIC_API_KEY=...   TAVILY_API_KEY=...   # in the managed sandbox the proxy injects the real Tavily key: TAVILY_API_KEY=proxy-injected
    python -m tools.ownership_research estimate --input companies.xlsx
    python -m tools.ownership_research run --input companies.xlsx --output done.xlsx --limit 24
    python -m tools.ownership_research run --input companies.xlsx --output done.xlsx
    python -m tools.ownership_research export --input companies.xlsx --output done.xlsx   # rebuild from checkpoints

Options: `--batch-size 25`, `--workers 4`, `--parent-level immediate|ultimate`, `--searches 1|2`,
`--model`, `--no-wikidata`, `--force`. Interrupted runs resume from `<output>.work/`; the work
directory records the input hash and settings and refuses to mix them. Set
`OWNERSHIP_USER_AGENT` to include a contact address; Wikimedia throttles anonymous clients hard.

## Scale

1,500 companies = 60 model calls and ~1,500 searches. Wikidata costs 2 to 4 requests per company
at about 2 requests a second, so expect 20 to 40 minutes of wall-clock per 1,500 rows, mostly
Wikidata pacing. Everything else is parallel across `--workers`.

## Tests

    python -m pytest tools/ownership_research/tests

## Key-free mode and benchmark

`--extractor rules` runs the whole evidence pipeline (cmd/harvester search, cmd/crawl page fetches, Wikidata) with a
deterministic extractor instead of the model. It is a fallback and a regression baseline, not a replacement: it only
claims what a document states next to the company's own name, caps confidence at 0.7, and routes everything else to
the `Research Notes` review sheet.

```
TAVILY_API_KEY=... python -m tools.ownership_research.benchmark.run_benchmark --extractor rules --no-wikidata
```

Measured on 40 well-known companies with hand-checked answers (`benchmark/known_companies.csv`; 24 brands with a
parent, 16 standalone), live Tavily through `cmd/harvester`, no Wikidata, no model, about 1.2 s per company:

| field | correct |
|---|---|
| parent name | 24/24 |
| company status | 31/40 |
| company ticker | 7/9 |
| parent status | 18/24 |
| parent ticker | 16/23 |

Rows shipped without review (confidence >= 0.6): 2 of 40, none wrong. The other rows are flagged for review, and
10 of 40 contain at least one wrong, non-blank cell. Known weak spots: brand pages that mention a parent's ticker
near the brand name (Pixar, Marvel, Fitbit), and companies with several share classes (Toyota, Alibaba). Use the model
extractor (`--extractor model`) for production runs; the benchmark can be repeated with `--extractor model` to compare.

On the 24-row client sample the rules mode agrees with the manually reviewed workbook on 13 of 23 statuses and 4 of 9
parents; it is conservative, so most of the gap is blanks rather than wrong answers.
