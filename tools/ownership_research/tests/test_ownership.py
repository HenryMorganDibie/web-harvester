"""Offline tests: fake providers, real workbook I/O, real checkpoint/resume."""
import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from tools.ownership_research.pipeline import Config, Pipeline, reconcile, verify_parent
from tools.ownership_research.providers import Evidence, name_similarity, norm_name
from tools.ownership_research.schema import normalize_exchange, normalize_record, normalize_ticker, normalize_type
from tools.ownership_research.xlsx_io import read_input, write_output

WD_META = {"qid": "Q380", "url": "https://www.wikidata.org/wiki/Q380", "label": "Meta Platforms", "description": "",
           "kind": "Public", "listings": [{"exchange": "Nasdaq", "ticker": "META"}], "parents": [], "former_names": ["Facebook, Inc."]}


def make_workbook(path: Path, names, extra_headers=("Former Name", "Parent Company")):
    wb = Workbook()
    ws = wb.active
    ws.append(["Company Name", "Country", *extra_headers])
    for n in names:
        ws.append([n, "United States"])
    wb.save(path)


class FakeWiki:
    def __init__(self, table=None):
        self.table, self.calls = table or {}, []

    def lookup(self, name):
        self.calls.append(name)
        return self.table.get(norm_name(name))


class FakeSearch:
    def search(self, q):
        return [{"title": "t", "url": "https://example.com/a", "content": "c"}]


class FakeLLM:
    """Answers from a dict keyed by company name; counts calls."""
    def __init__(self, answers, drop=()):
        self.answers, self.drop, self.calls, self.usage = answers, set(drop), [], {}

    def extract(self, items):
        self.calls.append([i[1] for i in items])
        out = {}
        for cid, name, _ctx, ev in items:
            if name in self.drop or name not in self.answers:
                continue
            out[cid] = {"id": cid, "confidence": 0.9, "sources": ["https://example.com/a"], **self.answers[name]}
        return out


class SchemaTests(unittest.TestCase):
    def test_vocab(self):
        self.assertEqual(normalize_type("Publicly traded"), "Public")
        self.assertEqual(normalize_type("state-owned"), "Government")
        self.assertEqual(normalize_exchange("New York Stock Exchange"), "NYSE")
        self.assertEqual(normalize_exchange("NASDAQ Global Select"), "NASDAQ")
        self.assertEqual(normalize_exchange("Weird Bourse"), "Weird Bourse")
        self.assertEqual(normalize_exchange("Cyprus Stock Exchange"), "Cyprus Stock Exchange")
        self.assertEqual(normalize_ticker("NASDAQ: aapl"), "AAPL")
        self.assertEqual(normalize_ticker("not a ticker!!"), "")

    def test_multi_listing_alignment(self):
        r = normalize_record({"company_type": "Public", "exchange": "NYSE; LSE", "ticker": "BP; BP."}, "BP")
        self.assertEqual((r.exchange, r.ticker), ("NYSE; LSE", "BP; BP."))
        r = normalize_record({"company_type": "Public", "exchange": "NYSE; LSE", "ticker": "BP"}, "BP")
        self.assertIn("company_exchange_ticker_count_mismatch", r.flags)

    def test_private_with_ticker_is_contradiction(self):
        r = normalize_record({"company_type": "Private", "exchange": "NYSE", "ticker": "XYZ"}, "X")
        self.assertEqual((r.exchange, r.ticker), ("", ""))
        self.assertTrue(any("conflict" in f for f in r.flags))

    def test_listing_implies_public(self):
        r = normalize_record({"exchange": "NYSE", "ticker": "IBM"}, "IBM")
        self.assertEqual(r.company_type, "Public")

    def test_parent_fields_cleared_without_parent(self):
        r = normalize_record({"parent_type": "Public", "parent_ticker": "MSFT"}, "Solo Inc")
        self.assertEqual((r.parent_type, r.parent_ticker), ("", ""))

    def test_parent_equal_to_company_cleared(self):
        r = normalize_record({"parent_name": "Acme, Inc.", "parent_type": "Private"}, "Acme Inc")
        self.assertEqual(r.parent_name, "")

    def test_url_commas_survive(self):
        r = normalize_record({"sources": ["https://a.com/x,y"]}, "A")
        self.assertEqual(r.sources, ["https://a.com/x,y"])

    def test_names(self):
        self.assertGreater(name_similarity("Meta Platforms, Inc.", "Meta Platforms"), 0.95)
        self.assertLess(name_similarity("Apple", "Applebee's"), 0.88)


class ReconcileTests(unittest.TestCase):
    def test_unsourced_and_foreign_sources_are_downgraded(self):
        rec = normalize_record({"company_type": "Private", "confidence": 0.95, "sources": ["https://evil.example/x"]}, "A")
        out = reconcile(rec, "A", Evidence(snippets=[{"title": "", "url": "https://example.com/a", "content": ""}]))
        self.assertEqual(out.sources, [])
        self.assertIn("unsourced", out.flags)
        self.assertLessEqual(out.confidence, 0.7)

    def test_wikidata_fills_blank_listing_and_former_name(self):
        ev = Evidence(wikidata=WD_META)
        out = reconcile(normalize_record({"confidence": 0.8}, "Meta"), "Meta", ev)
        self.assertEqual(out.company_type, "Public")
        self.assertEqual(out.ticker, "META")
        self.assertEqual(out.former_name, "Facebook, Inc.")

    def test_wikidata_conflict_caps_confidence(self):
        ev = Evidence(wikidata=WD_META)
        rec = normalize_record({"company_type": "Public", "exchange": "NYSE", "ticker": "ZZZ", "confidence": 0.95,
                                "sources": ["https://example.com/a"]}, "Meta")
        out = reconcile(rec, "Meta", ev)
        self.assertIn("wikidata_listing_conflict", out.flags)
        self.assertLessEqual(out.confidence, 0.5)

    def test_parent_second_hop_fills_listing(self):
        wiki = FakeWiki({norm_name("Meta Platforms"): WD_META})
        rec = normalize_record({"parent_name": "Meta Platforms", "parent_type": "Public"}, "Instagram")
        out = verify_parent(rec, wiki)
        self.assertEqual((out.parent_ticker, out.parent_exchange), ("META", "Nasdaq"))

    def test_parent_private_vs_wikidata_public_flags(self):
        wiki = FakeWiki({norm_name("Meta Platforms"): WD_META})
        rec = normalize_record({"parent_name": "Meta Platforms", "parent_type": "Private", "confidence": 0.9}, "Instagram")
        out = verify_parent(rec, wiki)
        self.assertIn("parent_type_conflict_with_wikidata", out.flags)


class ExtractorHttpTests(unittest.TestCase):
    def test_forced_tool_call_parsed_and_429_retried(self):
        import httpx
        from tools.ownership_research.providers import AnthropicExtractor, TOOL_NAME
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            if len(seen) == 1:
                return httpx.Response(429, headers={"retry-after": "0"})
            return httpx.Response(200, json={"usage": {"input_tokens": 10, "output_tokens": 5}, "content": [
                {"type": "tool_use", "name": TOOL_NAME, "input": {"records": [{"id": 7, "confidence": 0.8, "company_type": "Private"}]}}]})

        ex = AnthropicExtractor("k", base_url="https://api.test")
        ex.client = httpx.Client(transport=httpx.MockTransport(handler), headers={"x-api-key": "k"})
        out = ex.extract([(7, "Acme", {"Country": "Italy"}, Evidence())])
        self.assertEqual(out[7]["company_type"], "Private")
        self.assertEqual(seen[0]["tool_choice"], {"type": "tool", "name": TOOL_NAME})
        self.assertIn("Country=Italy", seen[0]["messages"][0]["content"])
        self.assertEqual(ex.usage["calls"], 1)


class WikidataFilterTests(unittest.TestCase):
    @staticmethod
    def _ent(label, props, classes=()):
        claims = {p: [{"mainsnak": {"datavalue": {"value": "x"}}}] for p in props}
        if classes:
            claims["P31"] = [{"mainsnak": {"datavalue": {"value": {"id": c}}}} for c in classes]
        return {"labels": {"en": {"value": label}}, "claims": claims, "aliases": {}, "descriptions": {}}

    def lookup_with(self, entities, name="Mini Cooper"):
        from tools.ownership_research.providers import WikidataProvider
        w = WikidataProvider(min_interval=0)
        w._get = lambda **kw: {"search": [{"id": q} for q in entities]} if kw["action"] == "wbsearchentities" else None
        w._entities = lambda ids, props: {q: entities[q] for q in ids if q in entities}
        return w.lookup(name)

    def test_car_model_with_inception_and_country_is_rejected(self):
        ents = {"Q1": self._ent("Mini Cooper", ["P571", "P17"], ["Q3231690"])}
        self.assertIsNone(self.lookup_with(ents))

    def test_non_org_class_rejected_even_with_org_property(self):
        ents = {"Q1": self._ent("Mini Cooper", ["P856"], ["Q3231690"])}
        self.assertIsNone(self.lookup_with(ents))

    def test_mul_label_is_used_when_english_label_is_absent(self):
        ent = self._ent("x", ["P856", "P112"])
        ent["labels"] = {"mul": {"value": "Instagram"}}
        self.assertEqual(self.lookup_with({"Q9": ent}, "Instagram")["label"], "Instagram")

    def test_real_company_still_accepted(self):
        ents = {"Q2": self._ent("Mini Cooper", ["P159", "P856"], ["Q4830453"])}
        self.assertEqual(self.lookup_with(ents)["qid"], "Q2")


class GoToolsGatherTests(unittest.TestCase):
    def test_gather_batch_uses_search_many_and_crawler_excerpts(self):
        from tools.ownership_research.xlsx_io import Company
        calls = {}

        class Search:
            def search_many(self, queries):
                calls["queries"] = queries
                return {q: [{"title": "reg", "url": "https://reg.example/x", "content": "short"}] for q in queries}

        class Crawler:
            def fetch_many(self, urls):
                calls["urls"] = urls
                return {"https://reg.example/x": {"title": "reg", "content": "Moderselskabet er THE WHOLE COMPANY A/S"},
                        "https://own.example": {"title": "own", "content": "About us"}}

        batch = [Company(2, "Jemo-Pharm A/S", {"Country": "Denmark", "Website": "own.example"})]
        p = Pipeline(Config(pages_per_company=2), None, Search(), None, Path(tempfile.mkdtemp()), log=lambda *_: None, crawler=Crawler())
        ev = p.gather_batch(batch)[2]
        self.assertIn("Denmark", calls["queries"][0])
        self.assertEqual(calls["urls"], ["https://own.example", "https://reg.example/x"])
        by_url = {s["url"]: s["content"] for s in ev.snippets}
        self.assertIn("Moderselskabet", by_url["https://reg.example/x"])   # crawled text replaced the snippet
        self.assertIn("https://own.example", by_url)

    def test_missing_key_fails_loudly_instead_of_returning_empty_evidence(self):
        import os
        from unittest import mock
        from tools.ownership_research.harvester_engine import HarvesterSearch
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                HarvesterSearch()

    def test_excerpt_prefers_ownership_passages(self):
        from tools.ownership_research.harvester_engine import excerpt
        text = "Cookie banner " * 200 + " JEMO er en del af koncern. Moderselskabet er THE WHOLE COMPANY A/S. " + "Footer " * 200
        self.assertIn("Moderselskabet er THE WHOLE COMPANY", excerpt(text, 500))


class ClientLayoutTests(unittest.TestCase):
    """Header layout of the client's FM_Companies_to_Research sample file."""

    def test_real_header_layout_maps_all_eight_columns(self):
        tmp = Path(tempfile.mkdtemp()) / "fm.xlsx"
        wb = Workbook()
        wb.active.append(["ID", "KP_ID", "Company", "Address", "Country", "Website", "FormerName", "Parent",
                          "Company Ticker", "Company Exchange", "Company Status", "Parent Ticker",
                          "Parent Exchange", "Parent Status"])
        wb.active.append([1, "x", "Fako Ilaclari A.S.", "Istanbul", "Turkey", None])
        wb.save(tmp)
        sheet = read_input(tmp)
        by_header = {h: c for h, c in zip(
            ["ID", "KP_ID", "Company", "Address", "Country", "Website", "FormerName", "Parent", "Company Ticker",
             "Company Exchange", "Company Status", "Parent Ticker", "Parent Exchange", "Parent Status"], range(1, 15))}
        self.assertEqual(sheet.name_col, by_header["Company"])
        expect = {"former_name": "FormerName", "parent_name": "Parent", "ticker": "Company Ticker",
                  "exchange": "Company Exchange", "company_type": "Company Status", "parent_ticker": "Parent Ticker",
                  "parent_exchange": "Parent Exchange", "parent_type": "Parent Status"}
        self.assertEqual(sheet.target_cols, {k: by_header[v] for k, v in expect.items()})
        self.assertEqual(set(sheet.context_cols), {"Address", "Country", "Website"})


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.names = [f"Company {i}" for i in range(1, 61)]  # 60 -> 3 batches of 25 (25, 25, 10)
        self.src = self.tmp / "in.xlsx"
        make_workbook(self.src, self.names)
        self.answers = {n: {"company_type": "Private", "parent_name": "Mega Corp", "parent_type": "Public",
                            "parent_exchange": "NYSE", "parent_ticker": "MEGA"} for n in self.names}

    def pipe(self, llm, work=None):
        return Pipeline(Config(workers=3), llm, FakeSearch(), FakeWiki(), work or self.tmp / "w", log=lambda *_: None)

    def test_header_detection_and_batching(self):
        sheet = read_input(self.src)
        self.assertEqual(sheet.name_col, 1)
        self.assertEqual(set(sheet.target_cols), {"former_name", "parent_name"})
        self.assertEqual(list(sheet.context_cols), ["Country"])
        llm = FakeLLM(self.answers)
        p = self.pipe(llm)
        p.prepare(self.src)
        results = p.run(sheet.companies)
        self.assertEqual(sorted(len(c) for c in llm.calls), [10, 25, 25])
        self.assertEqual(len(results), 60)

    def test_output_fills_existing_and_adds_missing_columns_without_overwriting(self):
        wb = load_workbook(self.src)
        wb.active["D2"] = "Keep Me Ltd"            # pre-existing parent value must survive
        wb.save(self.src)
        sheet = read_input(self.src)
        p = self.pipe(FakeLLM(self.answers))
        p.prepare(self.src)
        out = self.tmp / "out.xlsx"
        summary = write_output(sheet, p.run(sheet.companies), out)
        ws = load_workbook(out)["Sheet"]
        headers = [c.value for c in ws[1]]
        self.assertEqual(headers[:4], ["Company Name", "Country", "Former Name", "Parent Company"])
        self.assertIn("Parent Ticker Symbol", headers)
        self.assertEqual(ws["D2"].value, "Keep Me Ltd")
        self.assertEqual(ws["D3"].value, "Mega Corp")
        self.assertEqual(ws.cell(3, headers.index("Parent Ticker Symbol") + 1).value, "MEGA")
        self.assertEqual(summary["researched"], 60)
        self.assertIn("Research Notes", load_workbook(out).sheetnames)

    def test_resume_skips_finished_batches_and_retries_failed_ones(self):
        sheet = read_input(self.src)
        first = FakeLLM(self.answers)
        p = self.pipe(first)
        p.prepare(self.src)
        p.run(sheet.companies[:25])                       # only batch 1 completes
        self.assertEqual(len(first.calls), 1)
        second = FakeLLM(self.answers)
        p2 = self.pipe(second)
        p2.prepare(self.src)
        results = p2.run(sheet.companies)
        self.assertEqual(len(second.calls), 2)            # batches 2 and 3 only
        self.assertEqual(len(results), 60)

    def test_missing_model_answers_are_flagged_not_dropped(self):
        sheet = read_input(self.src)
        p = self.pipe(FakeLLM(self.answers, drop={"Company 7"}))
        p.prepare(self.src)
        results = p.run(sheet.companies[:25])
        self.assertIn("llm_failed", results[sheet.companies[6].row].flags)
        out = self.tmp / "o.xlsx"
        self.assertEqual(write_output(sheet, results, out)["flagged"] >= 1, True)

    def test_settings_change_refuses_stale_checkpoints(self):
        p = self.pipe(FakeLLM(self.answers))
        p.prepare(self.src)
        p2 = Pipeline(Config(batch_size=10), FakeLLM({}), FakeSearch(), FakeWiki(), self.tmp / "w", log=lambda *_: None)
        with self.assertRaises(SystemExit):
            p2.prepare(self.src)

    def test_parent_lookup_is_cached_across_companies(self):
        sheet = read_input(self.src)
        wiki = FakeWiki({norm_name("Mega Corp"): {**WD_META, "label": "Mega Corp"}})
        p = Pipeline(Config(workers=1), FakeLLM(self.answers), FakeSearch(), wiki, self.tmp / "w", log=lambda *_: None)
        p.prepare(self.src)
        results = p.run(sheet.companies[:25])
        self.assertEqual(results[sheet.companies[0].row].parent_ticker, "MEGA")  # model's value agrees with Wikidata -> kept


if __name__ == "__main__":
    unittest.main()


class RulesExtractorTests(unittest.TestCase):
    def ev(self, text, url="https://reg.example/x", wd=None):
        return Evidence(wikidata=wd, snippets=[{"title": "", "url": url, "content": text}])

    def test_danish_registry_parent_statement(self):
        from tools.ownership_research.rules_extractor import extract_one
        r = extract_one("Jemo-Pharm A/S", self.ev("JEMO-PHARM A/S er en del af et koncern. Moderselskabet er THE WHOLE COMPANY A/S. Kilde: CVR"))
        self.assertEqual(r["parent_name"], "THE WHOLE COMPANY A/S")

    def test_text_about_other_companies_is_ignored(self):
        from tools.ownership_research.rules_extractor import extract_one
        r = extract_one("Acme Pharma", self.ev("Globex is a wholly owned subsidiary of Initech Corp. Acme Pharma sells widgets."))
        self.assertNotIn("parent_name", r)

    def test_unlisted_marker_and_legal_form(self):
        from tools.ownership_research.rules_extractor import extract_one
        self.assertEqual(extract_one("Vinci Farma SA", self.ev("VINCI FARMA SA Cotiza en Bolsa NO"))["company_type"], "Private")
        self.assertEqual(extract_one("Plantasia GmbH", Evidence())["company_type"], "Private")
        self.assertNotIn("company_type", extract_one("Fako Ilaclari A.S.", Evidence()))

    def test_wikidata_listing_and_parent_are_used(self):
        from tools.ownership_research.rules_extractor import extract_one
        wd = {**WD_META, "parents": [{"name": "Parent Co", "url": "https://www.wikidata.org/wiki/Q1", "kind": "", "listings": []}]}
        r = extract_one("Meta Platforms", self.ev("x", wd=wd))
        self.assertEqual((r["company_type"], r["parent_name"]), ("Public", "Parent Co"))

    def test_self_reference_is_not_a_parent(self):
        from tools.ownership_research.rules_extractor import extract_one
        r = extract_one("Acme Pharma", self.ev("Acme Pharma is a subsidiary of Acme Pharma Holdings."))
        self.assertNotIn("parent_name", r)


class ListingPatternTests(unittest.TestCase):
    def test_listing_statements_across_formats(self):
        from tools.ownership_research.rules_extractor import listing_from_text
        cases = [
            ("Apple Inc", "Apple Inc. common stock trades on the NASDAQ exchange under the ticker symbol AAPL.", ("NASDAQ", "AAPL")),
            ("Meta Platforms", "Meta Platforms, Inc. (Nasdaq: META) today announced results", ("NASDAQ", "META")),
            ("Samsung Electronics", "Samsung Electronics Co. is listed on the Korea Exchange (KRX: 005930).", ("KRX", "005930")),
        ]
        for name, text, want in cases:
            ex, tk, _ = listing_from_text(name, [{"title": "", "url": "https://u/" + name, "content": text}])
            self.assertEqual((ex[0], tk[0]), want, name)

    def test_ticker_about_another_company_is_ignored(self):
        from tools.ownership_research.rules_extractor import listing_from_text
        text = "Acme Widgets is a small shop. " + "x " * 200 + "Globex Corp (NYSE: GBX) announced."
        self.assertEqual(listing_from_text("Acme Widgets", [{"title": "", "url": "u", "content": text}])[1], [])

    def test_government_ownership_and_no_false_private(self):
        from tools.ownership_research.rules_extractor import extract_one
        ev = Evidence(snippets=[{"title": "", "url": "u", "content": "Amtrak is owned by the federal government, which holds all stock."}])
        self.assertEqual(extract_one("Amtrak", ev)["company_type"], "Government")
        ev = Evidence(snippets=[{"title": "", "url": "u", "content": "Samsung Electronics makes phones. Some brands are a private company elsewhere."}])
        self.assertNotIn("company_type", extract_one("Samsung Electronics", ev))


class PrecisionGuardTests(unittest.TestCase):
    def test_longer_company_name_is_not_the_same_entity(self):
        from tools.ownership_research.rules_extractor import listing_from_text
        ev = [{"title": "", "url": "u", "content": "Mars Acquisition Corp. (NASDAQ: MARX) is a blank-check company."}]
        self.assertEqual(listing_from_text("Mars Incorporated", ev)[1], [])
        self.assertEqual(listing_from_text("Mars Acquisition Corp", ev)[1], ["MARX"])

    def test_parent_ticker_is_not_the_subsidiary_ticker(self):
        from tools.ownership_research.rules_extractor import extract_one
        ev = Evidence(snippets=[{"title": "", "url": "u", "content":
                                 "LinkedIn is a wholly-owned subsidiary of Microsoft. LinkedIn stock: NASDAQ: MSFT"}])
        r = extract_one("LinkedIn", ev)
        self.assertEqual(r["parent_name"], "Microsoft")
        self.assertNotIn("ticker", r)                    # the parent's ticker is not claimed for the subsidiary
        self.assertEqual(r["company_type"], "Private")
        self.assertLessEqual(r["confidence"], 0.55)      # inferred, so routed to review

    def test_pipeline_clears_ticker_that_belongs_to_the_parent(self):
        from tools.ownership_research.pipeline import Pipeline, Config
        rec = normalize_record({"company_type": "Public", "exchange": "NASDAQ", "ticker": "MSFT", "parent_name": "Microsoft",
                                "confidence": 0.5}, "LinkedIn")

        class S:
            def search_many(self, qs):
                return {q: [{"title": "", "url": "https://u/m", "content": "Microsoft Corporation (NASDAQ: MSFT) reported"}] for q in qs}
        p = Pipeline(Config(), None, S(), None, Path(tempfile.mkdtemp()), log=lambda *_: None)
        p.probe_parents({1: rec})
        self.assertEqual((rec.company_type, rec.ticker, rec.parent_ticker, rec.parent_type), ("Private", "", "MSFT", "Public"))
