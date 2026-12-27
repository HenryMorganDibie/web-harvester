"""Evidence engine backed by this repo's own Go tools.

* search: ``cmd/harvester -mode tavily`` (shared worker pool, retry/backoff, adaptive rate limiting)
* pages : ``cmd/crawl`` (robots.txt obeyed, per-host rate limiting, honest user agent)

Each call handles a whole batch of queries/URLs in one subprocess, so the Go
scheduler does the concurrency and politeness work.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_SIGNAL = re.compile(
    r"parent|subsidiar|owned by|wholly|acquir|holding|group|formerly|renamed|ticker|stock exchange|listed|nasdaq|nyse|"
    r"moderselskab|koncern|muttergesellschaft|gesellschafter|konzern|filiale|soci[eé]t[eé] m[eè]re|capogruppo|"
    r"matriz|empresa matriz|holdingmaatschappij|aandeelhouder|母公司|控股|株式会社|모회사|ana şirket|hissedar", re.I)


def excerpt(text: str, limit: int = 900, window: int = 260) -> str:
    """Keep the passages most likely to describe ownership instead of page chrome."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    spans: list[tuple[int, int]] = []
    for m in _SIGNAL.finditer(text):
        a, b = max(0, m.start() - window // 2), min(len(text), m.end() + window // 2)
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], b)
        else:
            spans.append((a, b))
        if sum(y - x for x, y in spans) >= limit:
            break
    if not spans:
        return text[:limit]
    return " ... ".join(text[a:b] for a, b in spans)[:limit]


def ensure_binary(name: str) -> Path:
    exe = REPO_ROOT / "bin" / name
    if not exe.exists():
        exe.parent.mkdir(exist_ok=True)
        subprocess.run(["go", "build", "-o", str(exe), f"./cmd/{name}"], cwd=REPO_ROOT, check=True)
    return exe


def _write_config(directory: str, name: str, payload: dict) -> str:
    path = os.path.join(directory, name)
    Path(path).write_text(json.dumps(payload), encoding="utf-8")  # JSON is valid YAML
    return path


def _dropped(stderr: str) -> int:
    counts = re.findall(r"dropped=(\d+)", stderr or "")
    return int(counts[-1]) if counts else 0


class HarvesterSearch:
    def __init__(self, max_results: int = 5, concurrency: int = 4, timeout: int = 900, log=print):
        if not os.environ.get("TAVILY_API_KEY"):
            raise RuntimeError("TAVILY_API_KEY is not set (use TAVILY_API_KEY=proxy-injected behind a credential-injecting proxy)")
        self.exe, self.max_results, self.concurrency, self.timeout = ensure_binary("harvester"), max_results, concurrency, timeout
        self.log, self.dropped_total = log, 0

    def search_many(self, queries: list[str]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {q: [] for q in queries}
        if not queries:
            return out
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_config(tmp, "harvest.yaml", {
                "mode": "tavily", "queries": queries, "queue_backend": "memory", "concurrency": self.concurrency,
                "max_retries": 2, "proxies": [], "tavily_api_key_env": "TAVILY_API_KEY", "request_timeout": "30s",
                "output_path": "-", "report_interval": "1h", "rate_per_proxy_rps": 5, "rate_burst": 5})
            proc = subprocess.run([str(self.exe), "-config", cfg], capture_output=True, text=True,
                                  timeout=self.timeout, cwd=REPO_ROOT, env=os.environ.copy())
        dropped = _dropped(proc.stderr)
        if proc.returncode != 0 or dropped:
            self.dropped_total += dropped
            reason = next((l for l in proc.stderr.splitlines() if "dropped after" in l), "")[:300]
            self.log(f"  WARNING harvester: exit={proc.returncode}, {dropped}/{len(queries)} queries dropped. {reason}")
        for line in proc.stdout.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("query") in out:
                out[rec["query"]] = [{"title": o.get("title", ""), "url": o.get("url", ""),
                                      "content": excerpt(o.get("snippet", ""), 900)}
                                     for o in (rec.get("organic") or [])[: self.max_results] if o.get("url")]
        return out

    def search(self, query: str) -> list[dict]:
        return self.search_many([query])[query]


class HarvesterCrawler:
    """Fetch single pages (depth 0) with cmd/crawl and return ownership-relevant excerpts."""

    def __init__(self, concurrency: int = 8, timeout: int = 150, render: str = "http", log=print):
        self.log = log
        self.exe, self.concurrency, self.timeout, self.render = ensure_binary("crawl"), concurrency, timeout, render

    def fetch_many(self, urls: list[str]) -> dict[str, dict]:
        urls = list(dict.fromkeys(u for u in urls if u.startswith("http")))
        if not urls:
            return {}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_config(tmp, "crawl.yaml", {
                "user_agent": "Mozilla/5.0 (compatible; web-harvester/0.1; +https://github.com/HenryMorganDibie/web-harvester)",
                "robots_agent": "web-harvester", "concurrency": self.concurrency, "max_retries": 1,
                "request_timeout": "15s", "rate_per_host_rps": 1, "rate_burst": 1, "adaptive_rate": True,
                "proxy_ban_cooldown": "3s", "proxy_ban_cooldown_max": "15s", "max_proxy_wait": "20s", "proxies": [], "sink_backend": "jsonl", "output_path": "-", "report_interval": "1h", "targets": []})
            cmd = [str(self.exe), "-config", cfg, "-url", ",".join(urls), "-depth", "0",
                   "-max-pages", str(len(urls)), "-render", self.render, "-i-have-reviewed-tos"]
            try:
                stdout = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout, cwd=REPO_ROOT).stdout
            except subprocess.TimeoutExpired as exc:   # a slow or blocking host must not stall the batch: keep finished pages
                raw = exc.stdout or b""
                stdout = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                self.log(f"  WARNING crawler: stopped after {self.timeout}s, keeping {stdout.count(chr(10))} fetched pages of {len(urls)}")
        pages: dict[str, dict] = {}
        for line in stdout.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("status_code") == 200 and rec.get("text"):
                body = " ".join(filter(None, [rec.get("title", ""), rec.get("description", ""), rec["text"]]))
                for key in (rec.get("url"), rec.get("final_url")):
                    if key:
                        pages[key] = {"title": rec.get("title", ""), "content": excerpt(body, 1200)}
        return pages
