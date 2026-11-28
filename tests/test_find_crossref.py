import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests

import build_corpus
import check_contracts
import crossref_config
import find_crossref
import lint_registry
import registry
import robots_policy
import store

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
TODAY = "2026-11-28"
CC_BY = "https://creativecommons.org/licenses/by/4.0/"
RIGHTS = {"robots": "https://papers.example.org/robots.txt (2026-11-28): no Disallow for /paper/",
          "terms_url": "https://papers.example.org/terms",
          "terms_excerpt": "Papers are free to download.",
          "samples": ["https://papers.example.org/files/a.pdf: 200 %PDF",
                      "https://papers.example.org/files/b.pdf: 200 %PDF"],
          "reviewed_at": "2026-11-28", "decision": "go"}
# a venue whose PDF URL needs one landing-page read
CFG = {
    "name": "Example Construction Conference", "source": "crossref_example",
    "filter": {"prefix": "10.5555"}, "types": ["proceedings-article"],
    "hosts": ["papers.example.org"],
    "pdf": {"mode": "landing", "match": r"(?i)^https?://papers\.example\.org/(paper/\d+)$",
            "url": r"https://papers.example.org/\1",
            "landing_pattern": r"^https://papers\.example\.org/paper/\d+$"},
    "pdf_pattern": r"^https://papers\.example\.org/files/[\w.-]+\.pdf$",
    "crawl_delay": 3, "topic": "construction", "relevance": "all", "language": "en",
    "enabled": True, "rights": RIGHTS,
}
# a venue whose PDF URL is a rewrite of the DOI (no venue request in discovery)
TEMPLATE = dict(
    copy.deepcopy(CFG), source="crossref_template", hosts=["files.example.net"],
    pdf={"mode": "template", "from": "doi", "match": r"^10\.5555/conf\.(\d+)$",
         "url": r"https://files.example.net/pdf/\1.pdf"},
    pdf_pattern=r"^https://files\.example\.net/pdf/\d+\.pdf$")


def stamp(n, day="2020-01-01", second=None):
    """Deposit timestamp (ms, UTC): `second` seconds into `day` (default: n seconds)."""
    start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    return int(start.timestamp() * 1000) + (n if second is None else second) * 1000


def work(n, title=None, *, day="2020-01-01", second=None, kind="proceedings-article", **extra):
    """A Crossref work as the API lists it; the deposit time grows with n within a day."""
    at = stamp(n, day, second)
    return {"DOI": f"10.5555/conf.{n:04d}", "type": kind,
            "title": [title if title is not None else f"Robotic bricklaying study number {n}"],
            "container-title": ["Example Construction Conference"],
            "issued": {"date-parts": [[2020, 5, 17]]},
            "deposited": {"date-time": datetime.fromtimestamp(at / 1000, timezone.utc)
                          .strftime("%Y-%m-%dT%H:%M:%SZ"), "timestamp": at},
            "resource": {"primary": {"URL": f"http://papers.example.org/paper/{n}"}}, **extra}


def api_page(works, total=None, cursor="next"):
    message = {"items": works, "total-results": len(works) if total is None else total}
    if cursor is not None:
        message["next-cursor"] = cursor
    return json.dumps({"status": "ok", "message-type": "work-list", "message": message}).encode()


def landing(n, *, doi=True, title=None, pdf="/files/p{n}.pdf", extra=""):
    metas = []
    if doi:
        metas.append(f'<meta name="citation_doi" content="10.5555/CONF.{n:04d}">')
    if title:
        metas.append(f'<meta name="citation_title" content="{title}">')
    if pdf:
        metas.append(f'<meta name="citation_pdf_url" content="{pdf.format(n=n)}">')
    return f"<html><head>{''.join(metas)}{extra}</head><body>paper</body></html>".encode()


class Resp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}
        self.raw = None

    def iter_content(self, _chunk):
        if self.body:
            yield self.body

    def close(self):
        pass


def one(w, cfg=CFG, *, page=None, known=lambda *a: "", landings=5):
    """candidate() for one work; `page` is the landing page body it would read."""
    def get(url, params, hosts, delay, max_bytes):
        if page is None:
            raise AssertionError(f"unexpected venue request {url}")
        return (200, page, url, {}) if isinstance(page, bytes) else page

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(find_crossref, "polite_get", get)
        patch.setattr(find_crossref.robots_policy, "decision", lambda url: (True, None))
        patch.setattr(find_crossref.robots_policy, "ai_training_refused", lambda url: None)
        patch.setattr(find_crossref, "POLICY", {})
        return find_crossref.candidate(w, "example", cfg, known, {"landings": landings}, TODAY,
                                       NOW)


# --------------------------------------------------------------------------------------------
# configuration
def test_live_config_is_valid_and_every_enabled_venue_is_vetted():
    data = json.loads((REPO / "registry" / "crossref_venues.json").read_text())
    assert find_crossref.validate(data) == []
    venues = data["venues"]
    enabled = {k: c for k, c in venues.items() if c["enabled"]}
    assert len(enabled) >= 3
    for key, cfg in enabled.items():
        assert cfg["rights"]["decision"] == "go" and len(cfg["rights"]["samples"]) >= 2
        assert cfg["crawl_delay"] >= crossref_config.MIN_DELAY
        assert "robots.txt" in cfg["rights"]["robots"]
        assert __import__("coverage").genre_of(cfg["source"]) == "research_papers", key
    assert all(row["status"] in ("later", "rejected") and row["reason"]
               for row in data["backlog"])
    # hosts that refused the honest client are recorded, never configured
    hosts = {host for cfg in venues.values() for host in cfg["hosts"]}
    assert not hosts & {"www.e3s-conferences.org", "www.matec-conferences.org", "www.mdpi.com",
                        "link.springer.com", "journals.sagepub.com"}


@pytest.mark.parametrize("mutate,needle", [
    (lambda c: c.update(filter={}), "filter"),
    (lambda c: c.update(filter={"prefix": "10.5555", "query": "x"}), "prefix and issn"),
    (lambda c: c.update(filter={"prefix": "5555"}), "DOI prefix"),
    (lambda c: c.update(filter={"issn": ["12345678"]}), "ISSN"),
    (lambda c: c.update(types=["dataset"]), "types"),
    (lambda c: c.update(hosts=[]), "hosts"),
    (lambda c: c.update(pdf_pattern=r"^https://evil\.example/.*$"), "pdf_pattern"),
    (lambda c: c.update(pdf_pattern="("), "pdf_pattern"),
    (lambda c: c["pdf"].update(mode="guess"), "pdf.mode"),
    (lambda c: c["pdf"].update(match="("), "pdf.match"),
    (lambda c: c["pdf"].update(url="https://elsewhere.example/x"), "listed host"),
    (lambda c: c["pdf"].update(url="http://papers.example.org/x"), "https URL template"),
    (lambda c: c["pdf"].update(landing_pattern=r"^https://evil\.example/.*$"),
     "landing_pattern"),
    (lambda c: c["pdf"].update(extra=1), "knows only"),
    (lambda c: c.update(pdf={"mode": "template", "from": "title", "match": "x",
                             "url": "https://papers.example.org/x"}), "pdf.from"),
    (lambda c: c.update(crawl_delay=0.5), "crawl_delay"),
    (lambda c: c.update(topic="robots"), "topic"),
    (lambda c: c.update(relevance="some"), "relevance"),
    (lambda c: c.update(language="english"), "language"),
    (lambda c: c.update(source="example"), "source"),
    (lambda c: c.update(container="("), "container"),
    (lambda c: c.update(licence_statement={"tag": "cc-by", "url": CC_BY, "evidence": "x",
                                           "source_url": "https://x"}), "not supported"),
    (lambda c: c["rights"].update(decision="later"), "decision 'go'"),
    (lambda c: c["rights"].update(samples=["one"]), "2 sample"),
    (lambda c: c["rights"].pop("terms_excerpt"), "terms_excerpt"),
    (lambda c: c["rights"].update(reviewed_at="yesterday"), "reviewed_at"),
    (lambda c: c.pop("enabled"), "enabled"),
])
def test_validate_rejects_bad_venue_configs(mutate, needle):
    cfg = copy.deepcopy(CFG)
    mutate(cfg)
    errors = find_crossref.validate({"venues": {"example": cfg}})
    assert errors and any(needle in e for e in errors), errors


def test_validate_top_level_keys_sources_and_backlog():
    assert find_crossref.validate([]) and find_crossref.validate({"venues": []})
    assert find_crossref.validate({"venues": {"Bad Key": copy.deepcopy(CFG)}})
    twice = {"venues": {"a": copy.deepcopy(CFG), "b": copy.deepcopy(CFG)}}
    assert any("also used" in e for e in find_crossref.validate(twice))
    assert find_crossref.validate({"venues": {}, "backlog": [{"name": "x", "status": "maybe",
                                                             "reason": "y"}]})
    assert find_crossref.validate({"venues": {"example": copy.deepcopy(CFG),
                                              "template": TEMPLATE},
                                   "backlog": [{"name": "x", "status": "rejected",
                                                "reason": "HTTP 403"}]}) == []


def test_no_live_venue_classifies_by_a_venue_wide_statement():
    """Codex review round 1: ITcon's website states both CC BY and 'does not allow commercial
    and for-profit re-use'; the conflict is recorded and a work is classified from its own
    Crossref record only."""
    venues = json.loads((REPO / "registry" / "crossref_venues.json").read_text())["venues"]
    assert all("licence_statement" not in cfg for cfg in venues.values())
    excerpt = venues["itcon"]["rights"]["terms_excerpt"]
    assert "does not allow commercial and for-profit re-use" in excerpt
    assert "CC-BY for all its full text articles" in excerpt and "CONFLICTING" in excerpt


def test_contracts_validate_the_pinned_config_and_the_store_pins_it():
    assert "crossref_venues.json" in store.CONFIG_FILES
    good = SimpleNamespace(documents={"crossref_venues.json": {"venues": {"example": CFG}}})
    backends = {"_readme": "x", "find_crossref": {"script": "find_crossref.py", "args": []}}
    assert check_contracts.crossref_contract_errors(good, backends) == []
    bad = copy.deepcopy(CFG)
    bad["crawl_delay"] = 0
    broken = SimpleNamespace(documents={"crossref_venues.json": {"venues": {"example": bad}}})
    assert check_contracts.crossref_contract_errors(broken, backends)
    missing = SimpleNamespace(documents={})
    assert check_contracts.crossref_contract_errors(missing, backends)
    # a checkout that does not configure the vein needs no venue config
    assert check_contracts.crossref_contract_errors(missing, {"_readme": "x"}) == []
    assert check_contracts.crossref_contract_errors(broken, {"_readme": "x"})


# --------------------------------------------------------------------------------------------
# loader
def test_loader_hosts_are_polite_serial_paced_and_capped(monkeypatch):
    disabled = dict(copy.deepcopy(CFG), enabled=False, hosts=["off.example.org"], crawl_delay=9)
    hosts = crossref_config.loader_hosts({"example": CFG, "off": disabled})
    # a disabled venue keeps its protections: its registered rows are still fetched
    assert hosts == {"papers.example.org": {"delay": 3.0, "cap": 90},
                     "off.example.org": {"delay": 9.0, "cap": 30}}
    monkeypatch.setattr(build_corpus, "CROSSREF_HOSTS", set())
    for table in ("HOST_CONCURRENCY", "HOST_DELAY", "HOST_UA", "HOST_RUN_CAP"):
        monkeypatch.setattr(build_corpus, table, dict(getattr(build_corpus, table)))
    monkeypatch.setattr(build_corpus, "POLITE_HOSTS", build_corpus.POLITE_HOSTS)
    build_corpus.HOST_DELAY["papers.example.org"] = 9.0     # a stricter existing value wins
    build_corpus.apply_crossref_hosts(hosts)
    assert build_corpus.HOST_CONCURRENCY["papers.example.org"] == 1
    assert build_corpus.HOST_DELAY["papers.example.org"] == 9.0
    assert build_corpus.HOST_UA["papers.example.org"] == build_corpus.HONEST_UA
    assert build_corpus.HOST_RUN_CAP["papers.example.org"] == 90
    assert {"papers.example.org", "off.example.org"} <= build_corpus.POLITE_HOSTS
    assert build_corpus.CROSSREF_HOSTS == {"papers.example.org", "off.example.org"}


def test_crf_rows_are_robots_checked_and_deferred_without_a_usable_configuration(monkeypatch):
    assert build_corpus.is_robots_checked_row("crf-isarc-some-paper")
    url = "https://papers.example.org/files/a.pdf"
    monkeypatch.setattr(build_corpus, "CROSSREF_HOSTS", {"papers.example.org", "b.example.org"})
    monkeypatch.setattr(build_corpus, "CROSSREF_SOURCE_HOSTS",
                        {"crossref_example": frozenset({"papers.example.org"}),
                         "crossref_b": frozenset({"b.example.org"})})
    monkeypatch.setattr(build_corpus, "CROSSREF_CONFIG_ERROR", "")
    assert build_corpus.crossref_deferral("crf-example-x", url, "crossref_example") is None
    assert build_corpus.crossref_deferral("ost-x", "https://elsewhere.example/x.pdf") is None
    assert "not a host" in build_corpus.crossref_deferral(
        "crf-example-x", "https://elsewhere.example/x.pdf")
    # the start URL on another venue's host: deferred, never requested
    assert "venue of source crossref_b" in build_corpus.crossref_deferral(
        "crf-b-x", url, "crossref_b")
    assert "venue of source crossref_gone" in build_corpus.crossref_deferral(
        "crf-gone-x", url, "crossref_gone")
    seen = []

    def stop(hop, *args, **kwargs):
        seen.append(build_corpus._current_hops().hosts)
        raise build_corpus.RouteRefused(hop, "test stop")

    monkeypatch.setattr(build_corpus, "_get_hops", stop)
    row = {"id": "crf-example-x", "url": url, "source": "crossref_example",
           "license": "unverified", "topic": "construction", "format": "pdf", "title": "x"}
    rec = build_corpus.download_one(row)
    assert seen == [frozenset({"papers.example.org"})] and "test stop" in rec["error"]
    rec = build_corpus.download_one({**row, "id": "crf-b-x", "source": "crossref_b"})
    assert "_deferred" in rec and len(seen) == 1
    monkeypatch.setattr(build_corpus, "CROSSREF_CONFIG_ERROR", "ValueError: invalid")
    rec = build_corpus.download_one(row)
    assert "unavailable" in rec["_deferred"] and len(seen) == 1 and not rec.get("error")


def test_a_crf_row_never_leaves_its_venues_reviewed_hosts(monkeypatch):
    monkeypatch.setattr(build_corpus, "HOST_POLICY", {})
    asked = []
    monkeypatch.setattr(robots_policy, "decision", lambda url: (asked.append(url), (True, None))[1])
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    start = "https://papers.example.org/paper/1/pdf"
    hops = build_corpus.Hops(start, False, robots_checked=True, sid="crf-example-x")
    hops.hosts = frozenset({"papers.example.org", "store.example.net"})
    build_corpus.check_hop(start, hops)
    build_corpus.check_hop("https://store.example.net/blob/1.pdf", hops)   # a reviewed CDN hop
    with pytest.raises(build_corpus.RouteRefused, match="not a reviewed host"):
        build_corpus.check_hop("https://cdn.elsewhere.org/1.pdf", hops)
    assert len(asked) == 2
    monkeypatch.setattr(build_corpus._hops, "value", hops, raising=False)
    assert build_corpus._robots_hop_allowed("https://store.example.net/robots.txt")
    assert not build_corpus._robots_hop_allowed("https://cdn.elsewhere.org/robots.txt")


def test_every_configured_live_host_is_a_protected_loader_host():
    venues = crossref_config.load_config()
    assert not build_corpus.CROSSREF_CONFIG_ERROR
    assert build_corpus.CROSSREF_SOURCE_HOSTS == {
        cfg["source"]: frozenset(cfg["hosts"]) for cfg in venues.values()}
    for host, limits in crossref_config.loader_hosts(venues).items():
        assert host in build_corpus.CROSSREF_HOSTS and host in build_corpus.POLITE_HOSTS
        assert build_corpus.HOST_CONCURRENCY[host] == 1
        assert build_corpus.HOST_DELAY[host] >= limits["delay"] >= crossref_config.MIN_DELAY
        assert build_corpus.HOST_UA[host] == build_corpus.HONEST_UA
        assert build_corpus.HOST_RUN_CAP[host] * limits["delay"] <= crossref_config.RUN_SECONDS


# --------------------------------------------------------------------------------------------
# Crossref answers
def test_parse_page_outcomes(monkeypatch):
    monkeypatch.setattr(find_crossref, "ROWS", 2)
    works = [work(1), work(2)]
    assert find_crossref.parse_page(api_page(works, total=9)) == (works, "next", 9)
    assert find_crossref.parse_page(api_page([work(1)], cursor=None)) == ([work(1)], "", 1)
    assert find_crossref.parse_page(api_page([], total=0)) == ([], "next", 0)
    bad = {
        "not JSON": b"<html>maintenance</html>",
        "ok work-list": json.dumps({"status": "failed", "message-type": "validation-failure",
                                    "message": [{"type": "cursor-invalid"}]}).encode(),
        "work-list": json.dumps({"status": "ok", "message-type": "work",
                                 "message": {}}).encode(),
        "message object": json.dumps({"status": "ok", "message-type": "work-list",
                                      "message": []}).encode(),
        "items list": json.dumps({"status": "ok", "message-type": "work-list",
                                  "message": {"items": None, "total-results": 3}}).encode(),
        "total-results": json.dumps({"status": "ok", "message-type": "work-list",
                                     "message": {"items": []}}).encode(),
        "DOI or a deposit": api_page([{"DOI": "10.5555/x", "title": ["no deposit time"]}]),
        "without a DOI": api_page([dict(work(1), DOI="not a doi")]),
        "deposit time": api_page([dict(work(1), deposited={"date-time": "2020-01-01T00:00:01Z"})]),
        "a deposit": api_page([dict(work(1), deposited={"timestamp": "1577836801000"})]),
        "or a deposit": api_page([dict(work(1), deposited={"timestamp": 12})]),
        "without a next-cursor": api_page(works, total=9, cursor=None),
        "more than": api_page([work(1), work(2), work(3)]),
        "not a string": api_page([work(1)], cursor=7),
    }
    for needle, body in bad.items():
        with pytest.raises(find_crossref.Unexpected, match=needle):
            find_crossref.parse_page(body)


def _listing(monkeypatch, pages, since="", rows=2):
    monkeypatch.setattr(find_crossref, "ROWS", rows)
    queue, asked = iter(pages), []

    def fetch(cfg, since_, cursor):
        asked.append((since_, cursor))
        return next(queue)

    monkeypatch.setattr(find_crossref, "fetch_page", fetch)
    return find_crossref.Listing(CFG, since), asked


def test_a_listing_ends_only_on_a_short_page_that_accounts_for_the_total(monkeypatch):
    listing, asked = _listing(monkeypatch, [api_page([work(1), work(2)], 3, "c1"),
                                            api_page([work(3)], 3, "c2")])
    assert len(listing.fetch_next()) == 2 and not listing.done
    assert len(listing.fetch_next()) == 1 and listing.done and listing.total == 3
    assert asked == [("", "*"), ("", "c1")] and listing.fetch_next() == []
    # a redeposit during the walk shows a work twice: more works than the total is still the end
    listing, _ = _listing(monkeypatch, [api_page([work(1), work(2)], 2, "c1"),
                                        api_page([work(3)], 2, "c2")])
    listing.fetch_next(), listing.fetch_next()
    assert listing.done and len(listing.works) == 3


@pytest.mark.parametrize("pages,needle", [
    ([api_page([work(1), work(2)], 5, "c1"), api_page([work(3)], 5, "c2")], "ended after 3 of 5"),
    ([api_page([work(1), work(2)], 5, "c1"), api_page([], 5, "c2")], "ended after 2 of 5"),
    ([api_page([work(1)], 4, "c1")], "ended after 1 of 4"),
    ([api_page([work(1), work(2)], 5, "*")], "did not change"),
    ([api_page([work(2), work(1)], 2, "c1")], "not sorted"),
    ([api_page([work(3), work(4)], 4, "c1"), api_page([work(1), work(2)], 4, "c2")],
     "not sorted"),
    ([b"upstream timeout"], "not JSON"),
])
def test_a_partial_or_disordered_listing_is_unexpected(monkeypatch, pages, needle):
    listing, _ = _listing(monkeypatch, pages)
    with pytest.raises(find_crossref.Unexpected, match=needle):
        while not listing.done:
            listing.fetch_next()


def test_a_window_never_accepts_a_work_deposited_before_it(monkeypatch):
    listing, _ = _listing(monkeypatch, [api_page([work(1, day="2020-01-01")], 1)],
                          since="2020-01-02")
    with pytest.raises(find_crossref.Unexpected, match="before 2020-01-02"):
        listing.fetch_next()


def test_the_crossref_filter_names_the_venue_types_and_window():
    assert find_crossref.crossref_filter(CFG, "") == "prefix:10.5555,type:proceedings-article"
    journal = dict(CFG, filter={"issn": ["2297-3362", "2624-9634"]},
                   types=["journal-article", "proceedings-article"])
    assert find_crossref.crossref_filter(journal, "2026-11-01") == (
        "issn:2297-3362,issn:2624-9634,type:journal-article,type:proceedings-article,"
        "from-deposit-date:2026-11-01")


def test_a_listing_that_ignores_the_venue_filter_is_unexpected(monkeypatch):
    stray = dict(work(2), DOI="10.9999/other.2")
    listing, _ = _listing(monkeypatch, [api_page([work(1), stray], 2, "c1")])
    with pytest.raises(find_crossref.Unexpected, match="outside the venue filter"):
        listing.fetch_next()
    journal = dict(CFG, filter={"issn": ["2297-3362"]})
    assert not find_crossref.outside(dict(work(1), ISSN=["2297-3362", "1111-1111"]), journal)
    assert find_crossref.outside(dict(work(1), ISSN=["1111-1111"]), journal)
    assert find_crossref.outside(work(1), journal)                # no ISSN stated
    both = dict(CFG, filter={"prefix": "10.5555", "issn": ["2297-3362"]})
    assert find_crossref.outside(dict(work(1), DOI="10.9999/x", ISSN=["2297-3362"]), both)
    assert not find_crossref.outside(dict(work(1), ISSN=["2297-3362"]), both)


# --------------------------------------------------------------------------------------------
# one work
def test_candidate_fields_shard_and_lint():
    w = work(7, "Robotic <i>bricklaying</i> &amp; rebar tying: a field study",
             license=[{"URL": CC_BY, "content-version": "vor", "delay-in-days": 0,
                       "start": {"date-parts": [[2020, 5, 17]]}}])
    entry, why = one(w, page=landing(7))
    assert why == "new"
    assert entry["title"] == "Robotic bricklaying & rebar tying: a field study"
    assert entry["url"] == "https://papers.example.org/files/p7.pdf"
    assert entry["id"] == "crf-example-robotic-bricklaying-rebar-tying-a-fiel"
    assert len(entry["id"]) <= 50
    assert entry["source"] == "crossref_example" and entry["format"] == "pdf"
    assert entry["license"] == "cc-by" and entry["license_url"] == CC_BY
    assert "crossref.license[vor]" in entry["license_evidence"]
    assert "10.5555/conf.0007" in entry["license_evidence"]
    assert entry["rights_verified_at"] == TODAY and entry["published_at"] == "2020-05-17"
    assert entry["persistent_id"] == "doi:10.5555/conf.0007"
    assert entry["document_type"] == "conference-paper" and entry["language"] == "en"
    assert entry["topic"] in lint_registry.TOPICS and entry["license"] in lint_registry.LICENSES
    assert registry.shard_filename(entry["id"]) == "crossref.yaml"
    assert registry.manifest_shard(entry["id"]) == "crossref"
    assert not lint_registry.entry_errors(entry, "crossref.yaml")


@pytest.mark.parametrize("title", [
    "Front Matter", "Front matter and table of contents", "FRONT MATTER", "Preface", "Foreword",
    "Table of Contents", "Editorial", "Organizing Committee", "Author Index", "Keynote Lectures",
    "Proceedings", "The Full Proceedings", "Committees", "", "Robotics", "Erratum",
    "RETRACTED: Vision-based tracking of nighttime construction workers",
    "Corrigendum to a study of rebar tying", "Withdrawn: lean planning of sites",
])
def test_front_matter_retractions_and_one_word_titles_are_skipped(title):
    assert one(work(1, title)) == (None, "front-matter")


@pytest.mark.parametrize("title", [
    "Introduction of robots to the construction site", "Keynote: the future of site automation",
    "Index of constructability for bridge decks", "Contents of BIM execution plans in practice",
    "Editorial practices of construction journals", "Welcome to the modular factory",
])
def test_paper_titles_that_only_start_like_front_matter_are_kept(title):
    entry, why = one(work(1, title), page=landing(1))
    assert why == "new" and entry["title"] == title


def test_types_containers_extra_title_patterns_and_the_gate():
    assert one(work(1, kind="proceedings")) == (None, "type")
    assert one(work(1, kind="journal-article")) == (None, "type")
    journal = dict(CFG, types=["journal-article"])
    entry, _ = one(work(1, kind="journal-article"), journal, page=landing(1))
    assert entry["document_type"] == "journal-article"
    only = dict(CFG, container="construction conference")
    assert one(work(1), only, page=landing(1))[1] == "new"
    assert one(dict(work(1), **{"container-title": ["Modelica Conference"]}), only) == (
        None, "container")
    skip = dict(CFG, skip_container="modelica")
    assert one(dict(work(1), **{"container-title": ["15th Modelica Conference"]}), skip) == (
        None, "container")
    assert one(work(1, "Poster session: site robots"), dict(CFG, skip_titles="^poster session")
               ) == (None, "front-matter")
    gate = dict(CFG, relevance="gate", topic="by-title")
    assert one(work(1, "Perovskite solar cells with improved stability"), gate) == (
        None, "off-topic")
    entry, _ = one(work(2, "Heat pump control in residential buildings"), gate, page=landing(2))
    assert entry["topic"] == "controls_bas"
    # a dedicated venue takes a title that the gate would not recognise
    assert one(work(3, "Takt planning with location-based scheduling"), page=landing(3))[0]


def test_titles_are_cleaned_and_a_subtitle_is_joined_once():
    assert find_crossref.title_of({"title": ["  Fire <sub>2</sub>  spread in\nfa&#231;ades "]}) \
        == "Fire 2 spread in façades"
    assert find_crossref.title_of({"title": ["Effect of a Facing Wall on FaÃ§ade Flames"]}) \
        == "Effect of a Facing Wall on Façade Flames"
    assert find_crossref.title_of({"title": ["Lean sites"], "subtitle": ["a case study"]}) \
        == "Lean sites: a case study"
    assert find_crossref.title_of({"title": ["Lean sites: a case study"],
                                   "subtitle": ["A Case Study"]}) == "Lean sites: a case study"
    assert find_crossref.title_of({"title": []}) == "" == find_crossref.title_of({})
    assert find_crossref.issued(work(1)) == "2020-05-17"
    assert find_crossref.issued({"issued": {"date-parts": [[2021]]}}) == "2021"
    assert find_crossref.issued({"issued": {"date-parts": [[2021, 13, 40]]}}) == "2021"
    assert find_crossref.issued({"issued": {"date-parts": [[None]]}}) == ""
    assert find_crossref.issued({}) == ""


def test_pdf_from_a_crossref_link_only_on_a_reviewed_host_and_for_the_published_version():
    cfg = dict(TEMPLATE, pdf={"mode": "link"})

    def link(url, kind="application/pdf", version="vor"):
        return dict(work(1), link=[{"URL": url, "content-type": kind,
                                    "content-version": version}])

    entry, why = one(link("http://files.example.net/pdf/12.pdf"), cfg)
    assert why == "new" and entry["url"] == "https://files.example.net/pdf/12.pdf"
    assert one(link("https://files.example.net/pdf/12.pdf", version="unspecified"), cfg)[0]
    assert one(link("https://cdn.elsewhere.org/pdf/12.pdf"), cfg) == (None, "no-pdf")
    assert one(link("https://files.example.net/html/12"), cfg) == (None, "no-pdf")
    assert one(link("https://files.example.net/pdf/12.pdf", kind="text/html"), cfg) == (
        None, "no-pdf")
    assert one(link("https://files.example.net/pdf/12.pdf", version="am"), cfg) == (
        None, "no-pdf")
    assert one(work(1), cfg) == (None, "no-pdf")


def test_pdf_from_a_template_needs_a_full_match():
    entry, why = one(work(12), TEMPLATE)
    assert why == "new" and entry["url"] == "https://files.example.net/pdf/0012.pdf"
    assert one(dict(work(12), DOI="10.5555/conf.12.suppl"), TEMPLATE) == (None, "no-pdf")
    assert one(dict(work(12), DOI="10.5555/other.12"), TEMPLATE) == (None, "no-pdf")
    by_landing = dict(TEMPLATE, pdf={
        "mode": "template", "from": "landing",
        "match": r"(?i)^https?://papers\.example\.org/paper/(\d+)/?$",
        "url": r"https://files.example.net/pdf/\1.pdf"})
    assert one(work(12), by_landing)[0]["url"] == "https://files.example.net/pdf/12.pdf"
    elsewhere = dict(work(12), resource={"primary": {"URL": "http://itc.example.com/Show?id=1"}})
    assert one(elsewhere, by_landing) == (None, "no-pdf")
    assert one({k: v for k, v in work(12).items() if k != "resource"}, by_landing) == (
        None, "no-pdf")


def test_a_landing_page_must_be_about_the_work_and_name_a_pdf_on_the_venue():
    assert one(work(1), page=landing(1))[0]["url"] == "https://papers.example.org/files/p1.pdf"
    # an http or absolute PDF URL on the reviewed host is asked over https
    absolute = landing(1, pdf="http://papers.example.org/files/p1.pdf")
    assert one(work(1), page=absolute)[0]["url"] == "https://papers.example.org/files/p1.pdf"
    assert one(work(1), page=landing(2)) == (None, "landing-mismatch")       # another DOI
    by_title = landing(1, doi=False, title="Robotic bricklaying study number 1")
    assert one(work(1), page=by_title)[1] == "new"
    assert one(work(1), page=landing(1, doi=False, title="Another paper on site robots")) == (
        None, "landing-mismatch")
    assert one(work(1), page=landing(1, doi=False)) == (None, "landing-mismatch")
    assert one(work(1), page=landing(1, pdf=None)) == (None, "no-pdf")
    assert one(work(1), page=landing(1, pdf="https://cdn.elsewhere.org/p1.pdf")) == (
        None, "no-pdf")
    assert one(work(1), page=landing(1, pdf="/files/../admin/p1.pdf")) == (None, "no-pdf")
    assert one(work(1), page=landing(1, pdf="http:///files/p1.pdf")) == (None, "no-pdf")
    # a Dublin Core DOI in the "doi:" form identifies the work too
    dc = landing(1, doi=False, extra='<meta name="DC.identifier" content="doi:10.5555/conf.0001">')
    assert one(work(1), page=dc)[1] == "new"
    # the Crossref landing URL is not on the venue: no request at all
    foreign = dict(work(1), resource={"primary": {"URL": "https://doi.example.com/x"}})
    assert one(foreign) == (None, "no-landing")
    # a redirect that leaves the landing pattern is not read as this work's page
    moved = (200, landing(1), "https://papers.example.org/login", {})
    assert one(work(1), page=moved) == (None, "no-landing")


def test_landing_answers_gone_refused_challenged_and_budget():
    assert one(work(1), page=(404, b"", "https://papers.example.org/paper/1", {})) == (
        None, "landing-gone")
    assert one(work(1), page=(410, b"", "https://papers.example.org/paper/1", {})) == (
        None, "landing-gone")
    for status in (202, 403, 429, 500, 503):
        with pytest.raises(find_crossref.Deferred, match=f"HTTP {status}"):
            one(work(1), page=(status, b"", "https://papers.example.org/paper/1", {}))
    with pytest.raises(find_crossref.Deferred, match="challenge"):
        one(work(1), page=b"<html><title>Just a moment...</title></html>")
    with pytest.raises(find_crossref.BudgetSpent):
        one(work(1), page=landing(1), landings=0)
    # a known DOI or title is decided BEFORE the budget or any request is touched
    assert one(work(1), known=lambda pid, title, url: "known" if pid else "", landings=0) == (
        None, "known")
    assert one(work(1), known=lambda pid, title, url: "known-title" if title else "",
               landings=0) == (None, "known-title")
    assert one(work(1), page=landing(1), known=lambda pid, title, url: "known" if url else ""
               ) == (None, "known")


def _licence(url=CC_BY, version="vor", start=(2020, 5, 17), **extra):
    lic = {"URL": url, "content-version": version, "delay-in-days": 0, **extra}
    if start:
        lic["start"] = {"date-parts": [list(start)]}
    return lic


NC = "https://creativecommons.org/licenses/by-nc/4.0/"


@pytest.mark.parametrize("licences,tag", [
    ([_licence()], "cc-by"),                            # the published version's grant
    ([_licence("https://creativecommons.org/licenses/by/4.0")], "cc-by"),
    ([_licence(NC)], "cc-by-nc"),                       # restricted, but exactly known
    ([_licence(), _licence(version="unspecified")], "cc-by"),     # corroborated
    ([_licence(start=(2031, 1, 1))], "unverified"),     # an embargo is not a grant yet
    ([_licence(start=None)], "unverified"),             # no effective date
    ([_licence(start=(2020,))], "unverified"),          # a partial date
    ([_licence(version="unspecified")], "unverified"),  # version not stated: no grant
    ([_licence(version="am")], "unverified"),           # another copy's licence
    ([_licence(version="tdm")], "unverified"),
    ([_licence("https://papers.example.org/terms")], "unverified"),
    ([], "unverified"),
    ([_licence(), _licence(NC)], "unverified"),         # two grants disagree
    ([_licence(), _licence(NC, version="unspecified")], "unverified"),
    ([_licence(), _licence("https://papers.example.org/terms")], "unverified"),
    ([_licence(), _licence(NC, version="am")], "cc-by"),  # the manuscript's licence is not ours
])
def test_licence_comes_from_the_works_own_published_version_evidence(licences, tag):
    entry, _ = one(work(3, license=licences), TEMPLATE)
    assert entry["license"] == tag
    assert ("license_url" in entry) == (tag != "unverified")
    assert entry["license_evidence"].startswith("Example Construction Conference, Crossref record")
    assert not lint_registry.entry_errors(entry, "crossref.yaml")


def test_unspecified_and_missing_licences_are_explained_in_the_evidence():
    entry, _ = one(work(3, license=[_licence(version="unspecified")]), TEMPLATE)
    assert entry["license"] == "unverified" and "version not stated" in entry["license_evidence"]
    assert CC_BY in entry["license_evidence"]          # the statement itself is preserved
    assert "no licence statement" in one(work(3), TEMPLATE)[0]["license_evidence"]


# --------------------------------------------------------------------------------------------
# runs
class Calls(list):
    robots: list
    venue: list


def _setup(monkeypatch, tmp_path, api, pages=None, venues=None, known=None, robots=None,
           policy=None, ai_opt_out=None, rows=3):
    """`api`: the Crossref answers in order (bytes, Resp or an exception); `pages`: landing URL
    -> body / Resp / exception (a missing URL answers 404)."""
    known = known or (set(), set(), set())
    calls, queue = Calls(), iter(api)
    calls.venue = []
    monkeypatch.setattr(find_crossref, "ROWS", rows)

    def get(url, **kwargs):
        assert "nekaise-corpus" in kwargs["headers"]["User-Agent"]
        assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
        base, _, query = url.partition("?")
        if urlsplit(url).netloc == "api.crossref.org":
            calls.append(dict(parse_qsl(query)))
            item = next(queue)
        else:
            calls.venue.append(url)
            item = (pages or {}).get(url, Resp(404))
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, Resp) else Resp(200, item)

    monkeypatch.setattr(find_crossref.requests, "get", get)
    sleeps = []
    monkeypatch.setattr(find_crossref.time, "sleep", sleeps.append)
    find_crossref._last.clear()
    monkeypatch.setattr(find_crossref, "load_policy", lambda: policy or {})
    robots_calls = []

    def decision(url):
        robots_calls.append(url)
        answer = robots(url) if robots else (True, None)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(find_crossref.robots_policy, "decision", decision)
    monkeypatch.setattr(find_crossref.robots_policy, "ai_training_refused",
                        lambda url: ai_opt_out(url) if ai_opt_out else None)
    calls.robots = robots_calls
    monkeypatch.setattr(find_crossref, "load_config", lambda: venues or {"example": CFG})
    monkeypatch.setattr(find_crossref.dedup, "open_keys",
                        lambda: find_crossref.dedup.from_sets(*known))
    appended = []
    monkeypatch.setattr(find_crossref.registry, "append_entries", appended.extend)
    files = {name: tmp_path / name for name in ("next", "exhausted", "hold")}
    for name in files.values():
        name.unlink(missing_ok=True)
    monkeypatch.setenv("NEKAISE_ROTATION_NEXT_FILE", str(files["next"]))
    monkeypatch.setenv("NEKAISE_BACKEND_EXHAUSTED_FILE", str(files["exhausted"]))
    monkeypatch.setenv("NEKAISE_ROTATION_HOLD_FILE", str(files["hold"]))
    return calls, sleeps, appended, files


def _run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["find_crossref.py", *argv])
    find_crossref.main()


def _next(files):
    return json.loads(files["next"].read_text())


def _cursor(**states):
    return json.dumps({"r": 0, "s": states})


def _pages(*numbers):
    return {f"https://papers.example.org/paper/{n}": landing(n) for n in numbers}


def _today():
    return datetime.now(timezone.utc).date()


def test_history_walk_resumes_at_its_position_and_ends_in_a_watch_state(monkeypatch, tmp_path):
    today = _today().isoformat()
    first = [work(1), work(2), work(3)]
    second = [work(4, day="2020-01-02"), work(5, day="2020-01-02")]
    calls, sleeps, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(first, 5, "c1")], _pages(1, 2, 3))
    _run(monkeypatch, "--cursor", "START", "--pages", "1", "--append")
    assert calls == [{"filter": "prefix:10.5555,type:proceedings-article", "sort": "deposited",
                      "order": "asc", "rows": "3", "cursor": "*",
                      "select": find_crossref.SELECT, "mailto": find_crossref.MAILTO}]
    assert find_crossref.MAILTO == "corpus@opennekaise.org"       # the repository's contact
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (1, 2, 3)]
    assert [e["persistent_id"] for e in appended] == [f"doi:10.5555/conf.000{n}" for n in (1, 2, 3)]
    # the venue's crawl delay between the starts of its three requests (the clock is faked)
    assert [round(s) for s in sleeps] == [3, 6] and 2.9 < sleeps[0] <= 3.0
    state = _next(files)["s"]["example"]
    assert state == {"d": "2020-01-01", "t": stamp(3), "s": today,
                     "g": [find_crossref.doi_hash(work(3))]}

    # the next run reads the window again from its start and skips what is handled
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(first, 5, "c1"), api_page(second, 5, "c2")],
        _pages(4, 5))
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert [c["cursor"] for c in calls] == ["*", "c1"]
    assert all("from-deposit-date:2020-01-01" in c["filter"] for c in calls)
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (4, 5)]
    assert [e["persistent_id"][-1] for e in appended] == ["4", "5"]
    done = _next(files)["s"]["example"]
    assert done == {"d": "2020-01-02", "t": stamp(5, "2020-01-02"), "w": today,
                    "g": [find_crossref.doi_hash(work(5))]}
    assert not files["exhausted"].exists() and not files["hold"].exists()


def test_a_finished_venue_waits_then_reads_an_overlapping_window(monkeypatch, tmp_path):
    today = _today()
    anchor = find_crossref.doi_hash(work(5))

    def state(ended):
        return {"d": "2020-01-10", "t": stamp(5, "2020-01-10"), "g": [anchor],
                "w": ended.isoformat()}

    waiting = state(today - timedelta(days=find_crossref.WATCH_DAYS - 1))
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [])
    _run(monkeypatch, "--cursor", _cursor(example=waiting), "--append")
    assert calls == [] and calls.venue == [] and appended == []
    assert _next(files)["s"]["example"] == waiting

    due = state(today - timedelta(days=find_crossref.WATCH_DAYS))
    new = [work(4, day="2020-01-09"), work(5, day="2020-01-10"), work(6, day="2020-02-01")]
    known = (set(), set(), set(), {"doi:10.5555/conf.0004", "doi:10.5555/conf.0005"})
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(new, 3, "c1"),
                                                               api_page([], 3, "c2")],
                                       _pages(6), known=known)
    _run(monkeypatch, "--cursor", _cursor(example=due), "--append")
    # the window starts OVERLAP_DAYS before the stored one; works held already cost no request
    assert "from-deposit-date:2020-01-03" in calls[0]["filter"]
    assert calls.venue == ["https://papers.example.org/paper/6"]
    assert [e["persistent_id"] for e in appended] == ["doi:10.5555/conf.0006"]
    assert _next(files)["s"]["example"] == {
        "d": "2020-02-01", "t": stamp(6, "2020-02-01"), "w": today.isoformat(),
        "g": [find_crossref.doi_hash(work(6))]}


def test_the_position_is_a_deposit_time_not_a_count(monkeypatch, tmp_path):
    today = _today().isoformat()
    state = {"d": "2020-01-01", "t": stamp(3), "g": [find_crossref.doi_hash(work(3))],
             "s": today}
    # work 2 was redeposited: it left the head of the window and came back at the end
    moved = [work(1), work(3), work(4)]
    tail = [work(5), work(2, day="2020-03-01")]
    held = (set(), set(), set(), {"doi:10.5555/conf.0002"})
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(moved, 5, "c1"), api_page(tail, 5, "c2")],
        _pages(4, 5), known=held)
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (4, 5)]
    assert [e["persistent_id"][-1] for e in appended] == ["4", "5"]

    # the last handled work itself is gone: everything deposited before its time stays handled
    gone = [work(1), work(2), work(4)]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(gone, 4, "c1"),
                                                               api_page([work(5)], 4, "c2")],
                                       _pages(4, 5))
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (4, 5)]
    assert _next(files)["s"]["example"]["g"] == [find_crossref.doi_hash(work(5))]


def _tie(*numbers):
    """Works that share ONE deposit second (2020-01-01T00:00:07Z), in the given order."""
    return [work(n, second=7) for n in numbers]


def test_a_reordered_tie_never_loses_a_work_even_weeks_before_the_next_window(monkeypatch,
                                                                              tmp_path):
    """Codex review round 1, finding 1: A and B handled at timestamp T, then the listing is
    C, A, B and goes on to a deposit a month later. C must be handled in THAT run: the next
    watch window (7 days before the last handled work) would never show it again."""
    today = _today().isoformat()
    venues = {"example": TEMPLATE}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(_tie(1, 2, 3), 4, "c1")],
                                       venues=venues)
    _run(monkeypatch, "--cursor", "START", "--max", "2", "--append")
    state = _next(files)["s"]["example"]
    assert state == {"d": "2020-01-01", "t": stamp(0, second=7), "s": today,
                     "g": [find_crossref.doi_hash(work(1)), find_crossref.doi_hash(work(2))]}

    later = work(4, day="2020-02-01")
    reordered = [api_page(_tie(3, 1, 2), 4, "c1"), api_page([later], 4, "c2")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, reordered, venues=venues)
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert [e["persistent_id"][-1] for e in appended] == ["3", "4"]       # 3 is not lost
    done = _next(files)["s"]["example"]
    assert done == {"d": "2020-02-01", "t": stamp(4, "2020-02-01"), "w": today,
                    "g": [find_crossref.doi_hash(work(4))]}
    # the next watch window starts on 2020-01-25: January 1 is never listed again
    done["w"] = (_today() - timedelta(days=find_crossref.WATCH_DAYS)).isoformat()
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page([later], 1, "c1")],
                                       venues=venues,
                                       known=(set(), set(), set(), {"doi:10.5555/conf.0004"}))
    _run(monkeypatch, "--cursor", _cursor(example=done), "--append")
    assert "from-deposit-date:2020-01-25" in calls[0]["filter"] and appended == []


def test_a_tie_group_resumes_by_doi_and_keeps_skipped_decisions(monkeypatch, tmp_path, capsys):
    """Inside one deposit second the landing budget runs out, a page is gone (a durable skip)
    and the order changes: every work is asked exactly once over the runs."""
    today = _today().isoformat()
    pages = _pages(1, 3, 4)                      # the landing page of work 2 answers 404
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(_tie(1, 2, 3), 4, "c1")],
                                       pages)
    _run(monkeypatch, "--cursor", "START", "--landings", "2", "--append")
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (1, 2)]
    assert [e["persistent_id"][-1] for e in appended] == ["1"]
    state = _next(files)["s"]["example"]
    assert state["t"] == stamp(0, second=7) and state["g"] == [
        find_crossref.doi_hash(work(1)), find_crossref.doi_hash(work(2))]   # the skip is kept
    assert "landing-gone 1" in capsys.readouterr().out

    api = [api_page(_tie(2, 3, 1), 4, "c1"), api_page([work(4, second=60)], 4, "c2")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, api, pages)
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    # neither the accepted work 1 nor the gone page of work 2 is asked again
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (3, 4)]
    assert [e["persistent_id"][-1] for e in appended] == ["3", "4"]
    assert "2 skipped as handled" in capsys.readouterr().out
    assert _next(files)["s"]["example"] == {
        "d": "2020-01-01", "t": stamp(0, second=60), "w": today,
        "g": [find_crossref.doi_hash(work(4, second=60))]}


def test_a_late_work_at_the_boundary_timestamp_is_still_examined(monkeypatch, tmp_path):
    state = {"d": "2020-01-01", "t": stamp(0, second=7), "s": _today().isoformat(),
             "g": [find_crossref.doi_hash(work(n)) for n in (1, 2)]}
    api = [api_page(_tie(1, 2, 9), 3, "c1"), api_page([], 3, "c2")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, api, venues={"example": TEMPLATE})
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert [e["persistent_id"][-1] for e in appended] == ["9"]
    assert len(_next(files)["s"]["example"]["g"]) == 3


def test_too_many_works_in_one_deposit_second_hold_the_venue(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(find_crossref, "MAX_GROUP", 2)
    state = {"d": "2019-12-31", "s": "2026-11-20"}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(_tie(1, 2, 3), 3, "c1")],
                                       venues={"example": TEMPLATE})
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert appended == [] and _next(files)["s"]["example"] == state
    assert "share the deposit timestamp" in capsys.readouterr().err


def test_pages_read_only_to_reach_the_position_do_not_use_the_page_budget(monkeypatch,
                                                                          tmp_path):
    works = [work(n) for n in range(1, 10)]
    state = {"d": "2020-01-01", "t": stamp(7), "g": [find_crossref.doi_hash(work(7))],
             "s": _today().isoformat()}
    api = [api_page(works[0:3], 9, "c1"), api_page(works[3:6], 9, "c2"),
           api_page(works[6:9], 9, "c3"), api_page([], 9, "c4")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, api, venues={"example": TEMPLATE})
    _run(monkeypatch, "--cursor", _cursor(example=state), "--pages", "1", "--append")
    assert len(calls) == 3 and [e["persistent_id"][-1] for e in appended] == ["8", "9"]
    assert _next(files)["s"]["example"]["t"] == stamp(9)
    # a position further than MAX_SKIP_PAGES pages into its window holds the venue
    monkeypatch.setattr(find_crossref, "MAX_SKIP_PAGES", 2)
    calls, _, appended, files = _setup(monkeypatch, tmp_path, api, venues={"example": TEMPLATE})
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert appended == [] and _next(files)["s"]["example"] == state


def test_the_window_moves_to_the_last_handled_deposit_day(monkeypatch, tmp_path):
    works = [work(1), work(2, day="2020-01-05"), work(3, day="2020-01-05"),
             work(4, day="2020-01-05"), work(5, day="2020-01-09")]
    venues = {"example": TEMPLATE}
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(works[:3], 5, "c1"), api_page(works[3:], 5, "c2")],
        venues=venues)
    _run(monkeypatch, "--cursor", "START", "--max", "3", "--append")
    state = _next(files)["s"]["example"]
    # stopped after work 3: the next window starts on its day, at its deposit time
    assert (state["d"], state["t"], state["g"]) == (
        "2020-01-05", stamp(3, "2020-01-05"), [find_crossref.doi_hash(work(3))])
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(works[1:4], 4, "c1"), api_page(works[4:], 4, "c2")],
        venues=venues)
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert "from-deposit-date:2020-01-05" in calls[0]["filter"] and calls.venue == []
    assert [e["persistent_id"][-1] for e in appended] == ["4", "5"]
    assert _next(files)["s"]["example"]["w"] == _today().isoformat()


@pytest.mark.parametrize("api,needle", [
    ([b"<html>Bad gateway</html>"], "not JSON"),
    ([Resp(500), Resp(500)], "HTTP 500"),
    ([Resp(429, headers={"Retry-After": "7"}), Resp(429)], "HTTP 429"),
    ([Resp(429, headers={"Retry-After": "86400"})], "not retried now"),
    ([Resp(403)], "HTTP 403"),
    ([api_page([work(1), work(2), work(3)], 9, "c1"), api_page([work(4)], 9, "c2")],
     "ended after 4 of 9"),
    ([api_page([work(1), work(2), work(3)], 9, None)], "without a next-cursor"),
    ([api_page([work(1), work(2), work(3)], 9, "c1"), requests.ConnectionError("reset")],
     "request failed"),
])
def test_an_unexpected_crossref_answer_keeps_that_venues_state(monkeypatch, tmp_path, capsys,
                                                               api, needle):
    state = {"d": "2019-12-30", "s": "2026-11-20"}
    calls, sleeps, appended, files = _setup(monkeypatch, tmp_path, api, _pages(1, 2, 3, 4))
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert appended == [] and _next(files)["s"]["example"] == state
    assert needle in capsys.readouterr().err and not files["hold"].exists()


def test_a_crossref_overload_answer_is_retried_once_after_exactly_the_stated_wait(
        monkeypatch, tmp_path, capsys):
    api = [Resp(429, headers={"Retry-After": "12"}), api_page([work(1)], 1, "c1")]
    calls, sleeps, appended, files = _setup(monkeypatch, tmp_path, api, _pages(1))
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(calls) == 2 and 12.0 in sleeps and len(appended) == 1
    # no Retry-After: one retry after the default wait; a second failure holds the venue
    api = [Resp(503), Resp(503), api_page([work(1)], 1, "c1")]
    calls, sleeps, appended, files = _setup(monkeypatch, tmp_path, api, _pages(1))
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(calls) == 2 and find_crossref.RETRY_DEFAULT in sleeps and appended == []
    assert "HTTP 503" in capsys.readouterr().err


@pytest.mark.parametrize("header", [
    "3600",                                   # longer than a run may wait
    "Wed, 21 Oct 2099 07:28:00 GMT",          # an HTTP date far in the future
    "soon", "", "-5", "1e3", "12.5",          # not delay-seconds and not an HTTP date
])
def test_a_long_or_unreadable_retry_after_is_never_shortened(monkeypatch, tmp_path, capsys,
                                                             header):
    state = {"d": "2019-12-30", "s": "2026-11-20"}
    api = [Resp(429, headers={"Retry-After": header}), api_page([work(1)], 1, "c1")]
    calls, sleeps, appended, files = _setup(monkeypatch, tmp_path, api, _pages(1))
    _run(monkeypatch, "--cursor", _cursor(example=state), "--append")
    assert len(calls) == 1 and appended == []          # no second request in this run
    assert not any(s >= find_crossref.RETRY_DEFAULT for s in sleeps)
    assert _next(files)["s"]["example"] == state
    assert "not retried now" in capsys.readouterr().err


def test_retry_after_forms():
    now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    wait = find_crossref.retry_after
    assert wait({}, now) == find_crossref.RETRY_DEFAULT
    assert wait({"Retry-After": "0"}, now) == 0.0 and wait({"retry-after": " 30 "}, now) == 30.0
    assert wait({"Retry-After": "60"}, now) == 60.0 == find_crossref.RETRY_MAX
    assert wait({"Retry-After": "61"}, now) is None
    assert wait({"Retry-After": "Sat, 28 Nov 2026 12:00:45 GMT"}, now) == 45.0
    assert wait({"Retry-After": "Sat, 28 Nov 2026 11:00:00 GMT"}, now) == 0.0   # already past
    assert wait({"Retry-After": "Sat, 28 Nov 2026 12:02:00 GMT"}, now) is None
    for bad in ("soon", "", "-5", "1e3", "12.5", "28/11/2026"):
        assert wait({"Retry-After": bad}, now) is None


def test_one_failing_venue_neither_blocks_nor_reserves_for_the_other(monkeypatch, tmp_path):
    venues = {"aaa": dict(TEMPLATE, source="crossref_aaa"),
              "bbb": dict(TEMPLATE, source="crossref_bbb")}
    # aaa: a good page, then a broken one — its two entries must not hide bbb's same works
    api = [api_page([work(1), work(2), work(3)], 6, "c1"), b"broken",
           api_page([work(1), work(2)], 2, "c1")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, api, venues=venues)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert [e["source"] for e in appended] == ["crossref_bbb", "crossref_bbb"]
    cursor = _next(files)
    assert "aaa" not in cursor["s"] and cursor["s"]["bbb"]["w"] and cursor["r"] == 0


def test_round_robin_reads_the_next_venues_and_drops_removed_ones(monkeypatch, tmp_path):
    venues = {key: dict(TEMPLATE, source=f"crossref_{key}") for key in ("aaa", "bbb", "ccc")}
    api = [api_page([], 0, "c")] * 2
    calls, _, _, files = _setup(monkeypatch, tmp_path, api, venues=venues)
    stale = {"gone": {"d": "2020-01-01", "w": "2020-01-02"}}
    _run(monkeypatch, "--cursor", json.dumps({"r": 2, "s": stale}), "--venues", "2")
    cursor = _next(files)
    assert sorted(cursor["s"]) == ["aaa", "ccc"] and cursor["r"] == 1
    assert all(s == {"w": _today().isoformat()} for s in cursor["s"].values())


def test_landing_budget_and_refusals_stop_the_walk_before_that_work(monkeypatch, tmp_path,
                                                                    capsys):
    today = _today().isoformat()
    works = [work(1), work(2), work(3)]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 3, "c1")],
                                       _pages(1, 2, 3))
    _run(monkeypatch, "--cursor", "START", "--landings", "2", "--append")
    assert len(calls.venue) == 2 and len(appended) == 2
    state = _next(files)["s"]["example"]
    assert state == {"d": "2020-01-01", "t": stamp(2), "s": today,
                     "g": [find_crossref.doi_hash(work(2))]}
    assert "stopped: landing budget" in capsys.readouterr().out

    pages = _pages(1, 3)
    pages["https://papers.example.org/paper/2"] = Resp(403)
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 3, "c1")], pages)
    _run(monkeypatch, "--cursor", "START", "--append")
    # the refused page is the last request to that host in this run; work 1 is kept
    assert calls.venue == [f"https://papers.example.org/paper/{n}" for n in (1, 2)]
    assert [e["persistent_id"][-1] for e in appended] == ["1"]
    assert _next(files)["s"]["example"]["t"] == stamp(1)
    assert "deferred: landing page answered HTTP 403" in capsys.readouterr().out

    pages = _pages(1, 3)       # page 2 is gone (404): skipped, the walk goes on to the end
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 3, "c1"),
                                                               api_page([], 3, "c2")], pages)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert [e["persistent_id"][-1] for e in appended] == ["1", "3"]
    assert _next(files)["s"]["example"]["w"] == today
    assert "landing-gone 1" in capsys.readouterr().out

    pages = _pages(1, 3)
    pages["https://papers.example.org/paper/2"] = requests.ConnectTimeout("slow")
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 3, "c1")], pages)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(appended) == 1 and _next(files)["s"]["example"]["t"] == stamp(1)


def test_known_dois_titles_and_urls_cost_no_venue_request(monkeypatch, tmp_path, capsys):
    works = [work(1), work(2, "Lean planning of construction sites"), work(3), work(3)]
    known = ({"https://papers.example.org/files/p3.pdf"},
             {registry.norm("Lean planning of construction sites")}, set(),
             {"doi:10.5555/conf.0001"})
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(works, 4, "c1"), api_page([], 4, "c2")],
        _pages(1, 2, 3), known=known, rows=4)
    _run(monkeypatch, "--cursor", "START", "--append")
    # only work 3 needs its landing page (its PDF URL turns out to be known); the listing's
    # repeat of the same work (same DOI, same deposit time) is not examined a second time
    assert calls.venue == ["https://papers.example.org/paper/3"] and appended == []
    out = capsys.readouterr().out
    assert "known 2, known-title 1" in out and "1 skipped as handled" in out

    # the same DOI twice in one listing (a redeposit during the walk) is proposed once
    twice = [work(1), work(2), work(1, day="2020-03-01")]
    calls, _, appended, _ = _setup(monkeypatch, tmp_path, [api_page(twice, 3, "c1"),
                                                           api_page([], 3, "c2")], _pages(1, 2))
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(calls.venue) == 2 and len(appended) == 2
    assert len({e["id"] for e in appended}) == 2


@pytest.mark.parametrize("robots,needle", [
    (lambda url: (False, None), "robots.txt disallows"),
    (lambda url: robots_policy.RobotsUnavailable("HTTP 503"), "robots.txt unavailable"),
    (lambda url: (True, 45.0), "Crawl-delay 45"),
])
def test_robots_is_checked_before_the_request(monkeypatch, tmp_path, capsys, robots, needle):
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [], robots=robots)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls == [] and calls.venue == [] and appended == []
    assert calls.robots and calls.robots[0].startswith("https://api.crossref.org/works?")
    assert needle in capsys.readouterr().err and _next(files) == {"r": 0, "s": {}}


def test_a_venue_host_robots_refusal_or_ai_opt_out_defers_the_landing_page(monkeypatch,
                                                                           tmp_path, capsys):
    works = [work(1), work(2)]

    def robots(url):
        return (False, None) if "papers.example.org" in url else (True, None)

    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 2, "c1")],
                                       _pages(1, 2), robots=robots)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(calls) == 1 and calls.venue == [] and appended == []
    assert "robots.txt disallows" in capsys.readouterr().out
    assert _next(files)["s"]["example"] == {"s": _today().isoformat()}

    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [api_page(works, 2, "c1")], _pages(1, 2),
        ai_opt_out=lambda url: "Disallow for AI crawler gptbot" if "papers." in url else None)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls.venue == [] and appended == []
    assert "opts out of AI training" in capsys.readouterr().out


def test_the_pdf_host_rules_are_checked_before_a_work_is_proposed(monkeypatch, tmp_path,
                                                                 capsys):
    works = [work(1), work(2)]
    venues = {"example": TEMPLATE}
    for kwargs, needle in [
        ({"robots": lambda url: (False, None) if "files.example.net" in url else (True, None)},
         "robots.txt disallows the PDF path"),
        ({"robots": lambda url: (robots_policy.RobotsUnavailable("HTTP 503")
                                 if "files.example.net" in url else (True, None))},
         "robots.txt unavailable for the PDF host"),
        ({"ai_opt_out": lambda url: "Content-Signal: ai-train=no" if "files." in url else None},
         "opts out of AI training"),
        ({"policy": {"files.example.net": {"status": "suspended", "reason": "test",
                                           "decided_at": "2026-11-28"}}}, "fetch-suspended"),
    ]:
        calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 2, "c1")],
                                           venues=venues, **kwargs)
        _run(monkeypatch, "--cursor", "START", "--append")
        assert appended == [] and calls.venue == [], needle
        assert needle in capsys.readouterr().out
        assert _next(files)["s"]["example"] == {"s": _today().isoformat()}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 2, "c1")],
                                       venues=venues)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(appended) == 2 and calls.venue == []           # a template venue asks no page
    assert any("files.example.net/pdf/0001.pdf" in url for url in calls.robots)


def test_a_robots_crawl_delay_above_the_configured_one_paces_the_requests(monkeypatch,
                                                                         tmp_path):
    calls, sleeps, _, _ = _setup(
        monkeypatch, tmp_path, [api_page([work(1), work(2)], 2, "c1")], _pages(1, 2),
        robots=lambda url: (True, 11.0 if "papers." in url else None))
    _run(monkeypatch, "--cursor", "START", "--append")
    assert len(calls.venue) == 2 and any(10.9 < s <= 11.0 for s in sleeps)


def test_redirects_are_followed_by_hand_and_checked_per_hop(monkeypatch, tmp_path, capsys):
    works = [work(1), work(2)]
    pages = _pages(2)
    pages["https://papers.example.org/paper/1"] = Resp(
        301, headers={"location": "/paper/0001"})
    pages["https://papers.example.org/paper/0001"] = landing(1)
    pages["https://papers.example.org/paper/2"] = Resp(
        302, headers={"location": "https://sso.elsewhere.org/login"})
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page(works, 2, "c1")], pages)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls.venue == ["https://papers.example.org/paper/1",
                           "https://papers.example.org/paper/0001",
                           "https://papers.example.org/paper/2"]      # never the SSO host
    assert [e["persistent_id"][-1] for e in appended] == ["1"]
    assert "unreviewed destination" in capsys.readouterr().out
    assert all("elsewhere" not in url for url in calls.robots)
    # plain http is never requested: the Crossref landing URL is rewritten to https first
    assert all(url.startswith("https://") for url in calls.venue)


def test_a_suspended_host_or_an_unavailable_policy_makes_no_request(monkeypatch, tmp_path,
                                                                    capsys):
    policy = {"api.crossref.org": {"status": "suspended", "reason": "test",
                                   "decided_at": "2026-11-28"}}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [], policy=policy)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls == [] and appended == [] and "fetch-suspended" in capsys.readouterr().err

    calls, _, appended, files = _setup(monkeypatch, tmp_path, [])
    monkeypatch.setattr(find_crossref, "load_policy",
                        lambda: (_ for _ in ()).throw(RuntimeError("no pinned policy")))
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls == [] and "no pinned policy" in files["hold"].read_text()
    assert not files["next"].exists()


def test_a_too_large_or_slow_answer_is_unexpected(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(find_crossref, "MAX_API_BYTES", 64)
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [api_page([work(1)], 1, "c1")])
    _run(monkeypatch, "--cursor", "START", "--append")
    assert appended == [] and "byte cap" in capsys.readouterr().err
    assert _next(files) == {"r": 0, "s": {}}


def test_cursor_forms():
    assert find_crossref.parse_cursor("START") == (0, {}) == find_crossref.parse_cursor(" ")
    at = stamp(5)
    state = {"d": "2020-01-01", "t": at, "g": ["0123456789", "abcdef0123"], "s": "2026-11-28"}
    text = find_crossref.dump_cursor(1, {"b": state, "a": {"w": "2026-11-28", "t": 0, "g": []}})
    assert text == ('{"r":1,"s":{"a":{"w":"2026-11-28"},"b":{"d":"2020-01-01",'
                    '"g":["0123456789","abcdef0123"],"s":"2026-11-28","t":%d}}}' % at)
    assert find_crossref.parse_cursor(text) == (1, {"a": {"w": "2026-11-28"}, "b": state})
    for bad in ("{", "[]", '{"r":-1,"s":{}}', '{"r":0,"s":[]}', '{"r":true,"s":{}}',
                '{"r":0,"s":{"a":{"d":"2020-1-1"}}}', '{"r":0,"s":{"a":{"t":-1}}}',
                '{"r":0,"s":{"a":{"t":"%d"}}}' % at, '{"r":0,"s":{"a":{"t":12}}}',
                '{"r":0,"s":{"a":{"t":%d,"d":"2020-01-01"}}}' % at,       # t without a group
                '{"r":0,"s":{"a":{"g":["0123456789"]}}}',                 # a group without t
                '{"r":0,"s":{"a":{"t":%d,"g":["0123456789"]}}}' % at,     # no window date
                '{"r":0,"s":{"a":{"t":%d,"g":["0123456789"],"d":"2020-01-02"}}}' % at,
                '{"r":0,"s":{"a":{"t":%d,"g":["xyz"],"d":"2020-01-01"}}}' % at,
                '{"r":0,"s":{"a":{"t":%d,"g":"0123456789","d":"2020-01-01"}}}' % at,
                '{"r":0,"s":{"a":{"t":%d,"g":["0123456789","0123456789"],"d":"2020-01-01"}}}'
                % at,
                '{"r":0,"s":{"a":{"h":"0123456789"}}}', '{"r":0,"s":{"a":"x"}}'):
        with pytest.raises(ValueError, match="find_crossref JSON cursor"):
            find_crossref.parse_cursor(bad)
    today = _today()
    assert find_crossref.due({}, today) and find_crossref.due({"s": "2026-01-01"}, today)
    assert not find_crossref.due({"w": today.isoformat()}, today)
    assert find_crossref.due({"w": today.isoformat(), "s": today.isoformat()}, today)
    assert find_crossref.day_of(stamp(0, "2020-01-01", second=86399)) == "2020-01-01"
    assert find_crossref.day_of(stamp(0, "2020-01-01", second=86400)) == "2020-01-02"


def test_only_must_name_an_enabled_venue_and_no_venue_means_no_request(monkeypatch, tmp_path,
                                                                       capsys):
    disabled = {"example": dict(CFG, enabled=False)}
    calls, _, _, files = _setup(monkeypatch, tmp_path, [], venues=disabled)
    _run(monkeypatch, "--cursor", "START")
    assert calls == [] and _next(files) == {"r": 0, "s": {}}
    with pytest.raises(SystemExit):
        _run(monkeypatch, "--cursor", "START", "--only", "example")
    with pytest.raises(SystemExit):
        _run(monkeypatch, "--cursor", "{bad")
    assert "find_crossref JSON cursor" in capsys.readouterr().err


def test_ids_stay_unique_when_titles_share_a_long_prefix(monkeypatch, tmp_path):
    long = "A framework for the automated scheduling of tower cranes on congested sites"
    works = [work(1, f"{long}: part one"), work(2, f"{long}: part two")]
    calls, _, appended, _ = _setup(monkeypatch, tmp_path, [api_page(works, 2, "c1")],
                                   venues={"example": TEMPLATE})
    _run(monkeypatch, "--cursor", "START", "--append")
    ids = [e["id"] for e in appended]
    assert len(set(ids)) == 2 and ids[1].endswith("-2")
    assert all(i.startswith("crf-example-") for i in ids)
