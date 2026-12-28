# Ownership research: proposal template

A reusable proposal for bulk company-ownership research jobs (former name, parent company, status, exchange and
ticker for the company and its parent). Replace the bracketed items before sending. Do not paste any client data
into this file: it lives in a public repository.

Tooling reference: `tools/ownership_research/README.md`.

---

**Subject: Ownership data for [N] companies, with your sample attached**

Hello [Client name],

I have completed your sample and attached it. Each record is filled in the columns you specified, with a source URL
for every claim. Where I found nothing reliable, the cell is blank, as you asked.

## How the work is done

I use a purpose-built research pipeline rather than ad hoc prompting.

1. **Evidence gathering.** A web crawler and search harness I maintain (web-harvester, open source on GitHub) pulls
   registry entries, company pages and financial listings for each company. It respects robots.txt, rate-limits per
   site, and backs off when blocked rather than bypassing it.
2. **Structured cross-check.** Listings, tickers and former names are checked against Wikidata, and each parent's
   listing is verified in a second lookup.
3. **Extraction.** Companies are processed [25] at a time. The extractor may only use the gathered evidence, never
   memory.
4. **Review sheet.** The workbook gets a "Research Notes" tab with sources, a confidence score and a flag for every
   uncertain row. A person reviews flagged rows before delivery.
5. **Resumable.** Progress is saved after each batch, so nothing is lost or redone.

## Sample results

- [N] records researched and reviewed by me, with sources recorded for each.
- [N] rows flagged for your attention, mostly small private firms with no public ownership data.
- The definition of "parent" changes some answers. For example, Instagram's immediate parent is Meta Platforms,
  Inc., which is listed (NASDAQ: META), while a subsidiary of a subsidiary has a different immediate and ultimate
  parent.

## One question that changes the results

When you say "parent company," do you want the **immediate** parent or the **ultimate** parent? I can deliver either,
or both in separate columns (`--parent-level immediate|ultimate`), applied consistently across every row.

## Deliverable

Your Excel file with the missing columns filled, plus the Research Notes tab. Your existing columns and rows stay
unchanged.

## Price and timeframe

- Sample: included, as attached.
- Price: [$XXX per list of 1,500, or $XXX for all lists]. Third-party search and AI costs are included.
- Timeframe: [3 to 4 working days per list], delivered list by list so you can check quality on the first before
  the rest begin.
- Quality check: a spot-check on a random sample of each list, with the match rate reported alongside it.

I would be glad to start on the first list right away. Which parent definition do you prefer?

[Your name]

---

## Notes for the sender

- Quote accuracy only from a run you have measured. The key-free fallback (`--extractor rules`) scored 31/40 on
  company status in the bundled 40-company benchmark; the model path has not been benchmarked yet. Run
  `python -m tools.ownership_research.benchmark.run_benchmark --extractor model` with your `ANTHROPIC_API_KEY`
  and quote that.
- Be transparent about which sample judgments were made by a person, as the proposal states.
- Price the human review of flagged rows at your hourly rate; API and search costs are small by comparison.

## Example output

`docs/examples/sample_output_anonymized.xlsx` shows the shape of a delivery (filled columns, Research Notes, Summary)
from a real 24-record run. Company names, parents, tickers, exchanges, URLs, addresses and notes are replaced with
placeholders; statuses, countries, confidence scores and review flags are real. The client's actual workbook is never
committed.
