#!/usr/bin/env python3
"""find_crossref.py — open proceedings and journals of the built environment, enumerated through
the Crossref REST API and downloaded from each venue's own reviewed hosts (one finder, one
reviewed config file).

Many built-environment societies publish their proceedings or their journal openly on a small
site of their own and register a DOI for every paper (ISARC, ITcon, IGLC, IAFSS ...). Crossref
is the complete, machine-readable list of those papers. Each venue in
`registry/crossref_venues.json` was vetted by hand (robots.txt of the landing and PDF paths,
AI-crawler groups, the venue's copyright / licence statement, sample downloads) and carries that
evidence in its `rights` record, like the repositories of registry/repositories.json. The review
is not trusted forever: before every request and every redirect hop (redirects are followed by
hand) the finder checks the pinned host policy and the host's CURRENT robots.txt
(scripts/robots_policy.py: Disallow and AI-training opt-out), stays on the reviewed hosts, and
waits max(configured crawl delay, robots Crawl-delay) on a per-host clock, with an honest
User-Agent. The loader fetches the proposed PDFs as polite hosts (serial, paced, honest UA,
per-run cap; `crossref_config.loader_hosts`), keeps every hop of a `crf-` row on that venue's
reviewed hosts and robots-checks each hop (build_corpus.ROBOTS_CHECKED_PREFIXES).

Crossref listing (api.crossref.org/works, polite pool: the repository's contact
`oa_resolution.MAILTO`, at most one request per second). A venue is one filter: its DOI prefix
and / or ISSNs and its work types. The listing is sorted by `deposited` ascending and read with
`cursor=*` deep paging — never offset paging. A Crossref cursor lives only a few minutes, so it
is never stored. The stored position of a venue is a point in deposit time:
  d  the listing is asked `from-deposit-date:<d>` (absent: from the beginning);
  t  the deposit timestamp (ms) of the last handled work (absent: none in this window yet);
  g  short hashes of the DOIs of EVERY handled work deposited at exactly `t` — accepted or
     skipped, the decision is durable either way.
A run reads the window from its start. Works deposited before `t` are handled: the listing is
sorted by deposit time (checked on every page) and was walked in that order, and `t` moves on
only when a work with a later deposit time is handled. A work deposited at exactly `t` is
handled when its hash is in `g`, whatever its place among the works of that timestamp; every
other work is examined. So the position never depends on how Crossref orders works with equal
deposit times, and a run that stops inside such a group (a budget, a refused page) goes on
with the rest of the group next time, without repeating a request. More than MAX_GROUP works
with one deposit timestamp hold the venue (the largest group seen at review time has 9). When a
run stops, the window moves to the deposit day of the last handled work, so the skipped head
stays within one day. The deposit time changes when a publisher corrects a record (a new PDF
link, a licence, a landing URL), so the same listing shows new works and changed works: after
the full history a pass starts every WATCH_DAYS and first moves the window back by
OVERLAP_DAYS (records that Crossref indexed late are read again; a known DOI is skipped without
a venue request). The backend never reports EXHAUSTED.

An answer that is not the expected work list — not JSON, an error message, items without a DOI
or deposit time, a full page without a next cursor, a listing that ends before
`total-results`, is not sorted or holds a work outside the venue's filter — raises Unexpected:
that venue keeps the state it had before the run and proposes nothing; the other venues go on.
An overloaded Crossref (HTTP 429 / 5xx) gets ONE retry, after exactly the wait its
Retry-After header states (seconds or an HTTP date) when that is at most RETRY_MAX seconds, or
after RETRY_DEFAULT seconds when it states none; a longer or unreadable Retry-After is not
retried in this run.

A work is kept only when
  * its type is one of the venue's `types` and its title is not front matter (preface,
    contents, committee lists, errata, retractions; titles of one word);
  * the venue is dedicated to the built environment (`relevance: all`), or its title passes the
    title gate (`relevance: gate`: find_osti_aec.relevant — building science or civil
    engineering, minus the off-domain vetoes);
  * its DOI, its title and its PDF URL are not known yet (dedup: persistent identity first, so a
    paper held through OpenAlex, OJS or IBPSA is not fetched again, and no venue request is made
    for it);
  * a PDF URL on a reviewed host of the venue is found without guessing (`pdf.mode`):
      link      a Crossref `link` with content-type application/pdf;
      template  a rewrite of the DOI or of the Crossref landing URL (a full match, else skipped);
      landing   ONE polite read of the landing page: the page must be about this work (its DOI,
                else its title), and its citation_pdf_url must match the venue's `pdf_pattern`.
    A work without such a URL is skipped and counted. A landing page that is gone (404 / 410)
    is skipped; any other refusal stops the venue's walk before that work (progress so far is
    kept) and is asked again on the venue's next turn. The same holds when the current
    robots.txt of the PDF host disallows the proposed URL, opts out of AI training, or cannot
    be read (checked before a work is proposed; the loader checks every hop again).

Licence (collect regardless of licence, classify exactly): only copy-specific evidence counts.
Crossref licence entries are read for the version that is fetched — the venue's own published
version (`content-version: vor`, with a valid start date that has passed;
scripts/oa_resolution.crossref_evidence). `unspecified` entries never grant on their own; they
are read only next to a `vor` entry. All statements must agree (oa_resolution.combine, fail
closed): one licence gives that tag and its canonical URL, anything unknown, missing or
conflicting gives `unverified`. A venue-wide licence statement on a website is recorded in the
venue's rights record as context; it never classifies a work.

Rotation (dynamic, `--cursor`): JSON {r: round-robin position over the enabled venues (sorted
keys), s: {key: {d, t, g, s: date this pass started, w: date the last pass ended}}}. START =
empty state.

    python scripts/find_crossref.py --only isarc --pages 1 --landings 5 --max 5
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import html
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import requests
import yaml
from bs4 import BeautifulSoup

import bes_relevance
import crossref_config
import dedup
import find_osti_aec
import host_policy
import oa_resolution
import registry
import robots_policy
import store
import stream_guard
from crossref_config import load_config, validate  # noqa: F401 — validate: tests + contracts
from finder_protocol import MAX_CURSOR, Report

API = "https://api.crossref.org/works"
API_HOST = "api.crossref.org"
API_DELAY = 1.0        # seconds between Crossref requests (the polite pool allows more)
MAILTO = oa_resolution.MAILTO   # the repository's configured contact, never a personal address
UA = {"User-Agent": "nekaise-corpus/find_crossref (research corpus; robots.txt honoured)"}
ROWS = 200
SELECT = ("DOI,type,title,subtitle,container-title,ISSN,link,license,issued,deposited,"
          "resource")
SORT = "deposited"
VERSION = "publishedVersion"   # the copy a venue host serves: Crossref content-version `vor`
ROBOTS_MAX_DELAY = 30.0    # a larger robots Crawl-delay defers the venue
MAX_REDIRECTS = 5
REDIRECTS = frozenset({301, 302, 303, 307, 308})
REQUEST_DEADLINE = 120.0   # hard total seconds per request (headers and body)
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})   # one retry of a Crossref page
RETRY_DEFAULT = 10.0   # seconds before the retry when the answer states no Retry-After
RETRY_MAX = 60.0       # a longer stated wait is not waited out in a run: the venue is held
MAX_API_BYTES = 16 * 1024 * 1024
MAX_LANDING_BYTES = 4 * 1024 * 1024
WATCH_DAYS = 7         # a walked venue is listed again this many days after its pass ended
OVERLAP_DAYS = 7       # a new pass re-reads this many days before the stored window
MAX_SKIP_PAGES = 60    # pages a run may read only to reach its position (12,000 works)
MAX_GROUP = 200        # works with ONE deposit timestamp whose hashes the cursor may hold
PREFIX = "crf-"
MIN_STAMP, MAX_STAMP = 946684800000, 4102444800000   # 2000-01-01 .. 2100-01-01, in ms
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
HASH = re.compile(r"[0-9a-f]{10}")
TAGS = re.compile(r"<[^>]{1,80}>")
# Titles that name a part of a volume, not a paper (matched on registry.norm of the title).
FRONT_MATTER = re.compile(
    r"(?:(?:the|full|complete|conference|symposium|proceedings|volume|issue|\d+) )*"
    r"(?:front ?matter|back ?matter|table of contents|contents|preface|foreword|prologue|"
    r"editorial(?: board| note)?|guest editorial|editors? (?:note|preface|introduction)|"
    r"introduction|welcome(?: message| address| note)?|committees?|organi[sz]ing committee|"
    r"scientific committee|programme? committee|sponsors?|acknowledge?ments?|author index|"
    r"keyword index|subject index|index|list of (?:reviewers|participants|authors|papers)|"
    r"reviewers|cover(?: page)?|title page|copyright(?: page| notice)?|"
    r"keynotes?(?: speech(?:es)?| lectures?| address(?:es)?| speakers?| abstracts?)?|"
    r"programme?|errat(?:um|a)|corrigend(?:um|a)|obituary|in memoriam|announcements?|"
    r"call for papers|book reviews?|masthead|proceedings|abstracts?)"
    r"(?: and (?:table of contents|contents|preface|committees?|index|foreword))*")
WITHDRAWN = re.compile(r"(?:retracted|retraction|withdrawn|withdrawal|erratum|corrigendum|"
                       r"correction|expression of concern)\b")
CHALLENGE = re.compile(rb"sgcaptcha|g-recaptcha|hcaptcha|challenge-platform|cf-chl|awswaf|"
                       rb"<title>\s*(?:access denied|request rejected|just a moment|"
                       rb"attention required)", re.I)
MOJIBAKE = re.compile(r"[Â-ô][\u0080-¿]")
STATE_KEYS = ("d", "t", "g", "s", "w")


class Unexpected(RuntimeError):
    """Not the expected answer, or a request that policy does not allow now: the venue keeps
    its state."""


class Deferred(Unexpected):
    """A venue host does not serve a landing page now: the walk stops before that work."""


class BudgetSpent(Exception):
    """This run's landing-page budget for the venue is used up."""


# ---------------------------------------------------------------------------------------------
# polite requests
POLICY: dict[str, dict] = {}      # pinned host fetch policy (install_policy)
_last: dict[str, float] = {}      # host -> start of its last request (monotonic)


def load_policy() -> dict:
    """The host fetch policy pinned with the data the round validates (never a working-tree
    file); raises when it cannot be established."""
    with store.open().read(timeout=60) as view:
        return store.pinned_policy(view)[1]


def venue_hosts(cfg: dict) -> frozenset[str]:
    return frozenset(cfg["hosts"])


def _pace(url: str, delay: float) -> None:
    """One clock per host: the next request starts `delay` seconds after the previous START."""
    host = host_policy.canonical_host(url)
    now = time.monotonic()
    start = now if host not in _last else max(now, _last[host] + delay)
    _last[host] = start
    if start > now:
        time.sleep(start - now)


@contextlib.contextmanager
def _robots_slot(url: str):
    """robots.txt requests share the host clock of the other requests."""
    _pace(url, API_DELAY if host_policy.canonical_host(url) == API_HOST
          else crossref_config.MIN_DELAY)
    yield


def install_policy(policy: dict, venues: dict[str, dict]) -> None:
    """Install the host policy for every request and for robots.txt requests; a robots.txt
    redirect may only go to the Crossref API host or to a host of a configured venue."""
    hosts = frozenset({API_HOST}).union(*(venue_hosts(cfg) for cfg in venues.values()))
    POLICY.clear()
    POLICY.update(policy or {})
    robots_policy.set_policy(policy)
    robots_policy.set_pacer(_robots_slot)
    robots_policy.set_hop_filter(lambda url: host_policy.canonical_host(url) in hosts)


def polite_get(url: str, params: dict | None, hosts: frozenset[str], delay: float,
               max_bytes: int) -> tuple[int, bytes, str, dict]:
    """GET with manual redirects: (status, body, final URL, response headers). Before EVERY
    hop, on the exact URL that will be sent: the hop is https on one of `hosts`, the host is not
    fetch-suspended (registry/host_policy.json), robots.txt (read at run time, cached 24 h)
    allows the path and carries no AI-training opt-out covering it, and the host clock waits
    max(delay, robots Crawl-delay). The request has a hard total deadline and a byte cap. A
    refusal by policy, an unavailable robots.txt, a Crawl-delay above ROBOTS_MAX_DELAY, a body
    over the cap or a passed deadline raises Unexpected; an HTTP status other than 200 is
    returned to the caller with an empty body."""
    hop = requests.Request("GET", url, params=params or None).prepare().url
    for _ in range(MAX_REDIRECTS + 1):
        host = host_policy.canonical_host(hop)
        if urlsplit(hop).scheme != "https" or host not in hosts:
            raise Unexpected(f"request or redirect to an unreviewed destination: {hop[:120]}")
        if host_policy.suspended(hop, POLICY):
            raise Unexpected(f"{host} is fetch-suspended (registry/host_policy.json)")
        try:
            allowed, robots_delay = robots_policy.decision(hop)
            opt_out = robots_policy.ai_training_refused(hop)
        except robots_policy.RobotsUnavailable as exc:
            raise Unexpected(f"robots.txt unavailable: {exc}") from exc
        if not allowed:
            raise Unexpected(f"robots.txt disallows {hop[:120]}")
        if opt_out:
            raise Unexpected(f"robots.txt of {host} opts out of AI training ({opt_out})")
        wait = max(float(delay), float(robots_delay or 0.0))
        if wait > ROBOTS_MAX_DELAY:
            raise Unexpected(f"robots.txt Crawl-delay {wait:g} s for {host} exceeds "
                             f"{ROBOTS_MAX_DELAY:g} s")
        _pace(hop, wait)
        deadline = time.monotonic() + REQUEST_DEADLINE
        try:
            with stream_guard.Deadline(deadline, hop) as guard:
                response = requests.get(hop, headers=UA, timeout=(10, 60),
                                        allow_redirects=False, stream=True)
                location = response.headers.get("location") if response.headers else None
                if response.status_code in REDIRECTS and location:
                    response.close()
                    hop = requests.Request("GET", urljoin(hop, location)).prepare().url
                    continue
                headers = dict(response.headers or {})
                if response.status_code != 200:
                    response.close()
                    return response.status_code, b"", hop, headers
                body = stream_guard.read_body(response, max_bytes=max_bytes, guard=guard)
        except stream_guard.BodyTooLarge as exc:
            raise Unexpected(f"{hop[:120]}: {exc}") from exc
        except stream_guard.DeadlineExceeded as exc:
            raise Unexpected(f"{hop[:120]}: {exc}") from exc
        return 200, bytes(body), hop, headers
    raise Unexpected(f"more than {MAX_REDIRECTS} redirects from {url[:120]}")


# ---------------------------------------------------------------------------------------------
# Crossref listing
def crossref_filter(cfg: dict, since: str) -> str:
    """The Crossref `filter` of a venue window: several values of one filter name are OR-ed,
    different names are AND-ed."""
    flt = cfg["filter"]
    parts = [f"prefix:{flt['prefix']}"] if flt.get("prefix") else []
    parts += [f"issn:{issn}" for issn in flt.get("issn", [])]
    parts += [f"type:{kind}" for kind in cfg.get("types", list(crossref_config.TYPES))]
    if since:
        parts.append(f"from-deposit-date:{since}")
    return ",".join(parts)


def fetch_page(cfg: dict, since: str, cursor: str) -> bytes:
    params = {"filter": crossref_filter(cfg, since), "sort": SORT, "order": "asc",
              "rows": ROWS, "cursor": cursor, "select": SELECT, "mailto": MAILTO}
    hosts = frozenset({API_HOST})
    status, body, _final, headers = polite_get(API, params, hosts, API_DELAY, MAX_API_BYTES)
    if status in RETRY_STATUSES:
        wait = retry_after(headers, datetime.now(timezone.utc))
        if wait is None:
            raise Unexpected(f"Crossref answered HTTP {status} with a Retry-After that is "
                             f"longer than {RETRY_MAX:g} s or unreadable: not retried now")
        time.sleep(wait)      # one bounded retry, never sooner than the server asked
        status, body, _final, headers = polite_get(API, params, hosts, API_DELAY,
                                                   MAX_API_BYTES)
    if status != 200:
        raise Unexpected(f"Crossref answered HTTP {status}")
    return body


def retry_after(headers: dict, now: datetime) -> float | None:
    """Seconds to wait before the one retry, or None when no retry may be made in this run.
    No Retry-After header: RETRY_DEFAULT. A header in delay-seconds or as an HTTP date: exactly
    that wait (a date in the past: 0), or None when it is longer than RETRY_MAX. An unreadable
    header: None — the wait the server asked for is never shortened or guessed."""
    values = [v for k, v in headers.items() if k.lower() == "retry-after"]
    if not values:
        return RETRY_DEFAULT
    value = str(values[0]).strip()
    if re.fullmatch(r"\d{1,9}", value):
        seconds = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = max(0.0, (when - now).total_seconds())
    return seconds if seconds <= RETRY_MAX else None


def deposited(work: dict) -> int:
    """The work's deposit time as Crossref states it: milliseconds since the epoch (UTC)."""
    return work["deposited"]["timestamp"]


def day_of(stamp: int) -> str:
    """The UTC date (YYYY-MM-DD) of a deposit timestamp: the unit of from-deposit-date."""
    return datetime.fromtimestamp(stamp / 1000, timezone.utc).date().isoformat()


def parse_page(body: bytes) -> tuple[list[dict], str, int]:
    """(works, next cursor or '', total-results) of one Crossref work-list page; anything else
    raises Unexpected."""
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise Unexpected(f"Crossref answer is not JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("status") != "ok" \
            or data.get("message-type") != "work-list":
        raise Unexpected("Crossref answer is not an ok work-list: "
                         f"{str(data)[:120] if not isinstance(data, dict) else data.get('status')}")
    message = data.get("message")
    if not isinstance(message, dict):
        raise Unexpected("Crossref work-list has no message object")
    items, total, cursor = message.get("items"), message.get("total-results"), \
        message.get("next-cursor")
    if not isinstance(items, list) or not isinstance(total, int) or isinstance(total, bool) \
            or total < 0:
        raise Unexpected("Crossref work-list has no items list or no total-results")
    for work in items:
        stamp = work.get("deposited") if isinstance(work, dict) else None
        stamp = stamp.get("timestamp") if isinstance(stamp, dict) else None
        if (not isinstance(work, dict) or not oa_resolution.normalize_doi(work.get("DOI"))
                or not isinstance(stamp, int) or isinstance(stamp, bool)
                or not MIN_STAMP <= stamp <= MAX_STAMP):
            raise Unexpected("Crossref work without a DOI or a deposit time")
    if cursor is not None and not isinstance(cursor, str):
        raise Unexpected("Crossref next-cursor is not a string")
    if len(items) > ROWS:
        raise Unexpected(f"Crossref page has {len(items)} works, more than the {ROWS} asked")
    if len(items) == ROWS and not cursor:
        raise Unexpected("a full Crossref page without a next-cursor")
    return items, cursor or "", total


def outside(work: dict, cfg: dict) -> bool:
    """Whether a listed work is NOT what the venue's filter asks for (its DOI prefix, one of
    its ISSNs): the answer of a listing that ignored the filter must never be harvested."""
    flt = cfg["filter"]
    doi = oa_resolution.normalize_doi(work.get("DOI")) or ""
    if flt.get("prefix") and not doi.startswith(flt["prefix"].lower() + "/"):
        return True
    if flt.get("issn"):
        stated = work.get("ISSN")
        if not isinstance(stated, list) or not set(stated) & set(flt["issn"]):
            return True
    return False


class Listing:
    """One venue window, read page by page within ONE run (the Crossref cursor is not kept)."""

    def __init__(self, cfg: dict, since: str):
        self.cfg, self.since = cfg, since
        self.cursor = "*"
        self.works: list[dict] = []
        self.pages = 0
        self.total: int | None = None
        self.done = False

    def fetch_next(self) -> list[dict]:
        """Append the next page; returns its works. The end of the listing is a page with
        fewer than ROWS works, and it must account for total-results."""
        if self.done:
            return []
        items, cursor, total = parse_page(fetch_page(self.cfg, self.since, self.cursor))
        self.pages += 1
        if self.works and items and deposited(items[0]) < deposited(self.works[-1]):
            raise Unexpected("Crossref listing is not sorted by deposit time")
        if any(deposited(b) < deposited(a) for a, b in zip(items, items[1:])):
            raise Unexpected("Crossref page is not sorted by deposit time")
        if self.since and any(day_of(deposited(work)) < self.since for work in items):
            raise Unexpected(f"Crossref returned a work deposited before {self.since}")
        if stray := next((work for work in items if outside(work, self.cfg)), None):
            raise Unexpected(f"Crossref returned {stray.get('DOI')}, a work outside the venue "
                             "filter")
        self.works.extend(items)
        self.total = total
        if len(items) < ROWS:
            if len(self.works) < total:
                raise Unexpected(f"Crossref listing ended after {len(self.works)} of {total} "
                                 "works")
            self.done = True
        else:
            if cursor == self.cursor:
                raise Unexpected("Crossref next-cursor did not change")
            self.cursor = cursor
        return items


# ---------------------------------------------------------------------------------------------
# one work
def demojibake(text: str) -> str:
    """UTF-8 that was deposited as Latin-1 ("FaÃ§ade") read back, when it decodes cleanly."""
    if not MOJIBAKE.search(text):
        return text
    try:
        return text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def clean(value: object) -> str:
    """Plain one-line text of a Crossref string (markup and entities removed)."""
    if not isinstance(value, str):
        return ""
    text = html.unescape(TAGS.sub(" ", html.unescape(value)))
    return demojibake(" ".join(text.split()))


def title_of(work: dict) -> str:
    titles = work.get("title")
    title = clean(titles[0]) if isinstance(titles, list) and titles else ""
    subtitles = work.get("subtitle")
    subtitle = clean(subtitles[0]) if isinstance(subtitles, list) and subtitles else ""
    if title and subtitle and registry.norm(subtitle) not in registry.norm(title):
        title = f"{title}: {subtitle}"
    return title


def front_matter(title: str) -> bool:
    normal = registry.norm(title)
    return (len(normal.split()) < 2 or bool(FRONT_MATTER.fullmatch(normal))
            or bool(WITHDRAWN.match(normal)))


def landing_of(work: dict) -> str:
    resource = work.get("resource")
    primary = resource.get("primary") if isinstance(resource, dict) else None
    url = primary.get("URL") if isinstance(primary, dict) else None
    return url.strip() if isinstance(url, str) else ""


def containers(work: dict) -> str:
    values = work.get("container-title")
    return " ; ".join(clean(v) for v in values) if isinstance(values, list) else ""


def issued(work: dict) -> str:
    parts = (work.get("issued") or {}).get("date-parts") if isinstance(
        work.get("issued"), dict) else None
    parts = parts[0] if isinstance(parts, list) and parts and isinstance(parts[0], list) else []
    if not parts or not all(isinstance(p, int) and not isinstance(p, bool) for p in parts):
        return ""
    if not 1800 <= parts[0] <= 2100:
        return ""
    try:
        if len(parts) >= 3:
            return date(parts[0], parts[1], parts[2]).isoformat()
    except ValueError:
        pass
    return str(parts[0])


def _on_venue(url: str, cfg: dict) -> str | None:
    """`url` as an https URL when it fully matches the venue's pdf_pattern, else None. An
    http URL on a reviewed host is asked over https."""
    parts = urlsplit(url)
    if parts.scheme == "http" and host_policy.canonical_host(url) in venue_hosts(cfg):
        url = "https://" + url[len("http://"):]
    try:
        url = requests.Request("GET", url).prepare().url
    except (requests.RequestException, ValueError):
        return None
    return url if re.fullmatch(cfg["pdf_pattern"], url) else None


def same_title(a: str, b: str) -> bool:
    """Two spellings of one title: equal normal forms, one a prefix of the other (a subtitle),
    or nearly equal (a typo corrected on one side)."""
    a, b = registry.norm(a), registry.norm(b)
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 25 and (a.startswith(b) or b.startswith(a))):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.92


def read_landing(body: bytes, base: str, doi: str, title: str, cfg: dict) -> tuple[str | None,
                                                                                    str]:
    """(PDF URL, "ok") from a landing page's Highwire / Dublin Core meta elements, or (None,
    why). The page must be about this work: a DOI it states must be this DOI; a page that
    states no DOI must carry this title."""
    soup = BeautifulSoup(body, "html.parser")
    meta: dict[str, list[str]] = {}
    for element in soup.find_all("meta"):
        name, content = element.get("name"), element.get("content")
        if isinstance(name, str) and isinstance(content, str) and content.strip():
            meta.setdefault(name.strip().lower(), []).append(content.strip())
    stated = [d for name in ("citation_doi", "dc.identifier", "dc.identifier.doi")
              for value in meta.get(name, [])
              if (d := oa_resolution.normalize_doi(value))]
    if stated:
        if doi not in stated:
            return None, "landing-mismatch"
    else:
        titles = meta.get("citation_title", []) + meta.get("dc.title", [])
        if not any(same_title(clean(t), title) for t in titles):
            return None, "landing-mismatch"
    for value in meta.get("citation_pdf_url", []):
        if url := _on_venue(urljoin(base, value), cfg):
            return url, "ok"
    return None, "no-pdf"


def expand(pattern: str, template: str, value: str) -> str | None:
    """`template` expanded with the groups of a FULL match of `pattern` on `value`."""
    match = re.fullmatch(pattern, value)
    try:
        return match.expand(template) if match else None
    except (re.error, IndexError):
        return None


def pdf_url(work: dict, cfg: dict, doi: str, title: str, budget: dict) -> tuple[str | None,
                                                                                str]:
    """(PDF URL on a reviewed host, "ok") or (None, why it has none). `budget["landings"]` is
    this run's remaining landing-page reads of the venue (BudgetSpent when none is left)."""
    pdf = cfg["pdf"]
    if pdf["mode"] == "link":
        links = work.get("link")
        for link in links if isinstance(links, list) else []:
            if (isinstance(link, dict) and link.get("content-type") == "application/pdf"
                    and isinstance(link.get("URL"), str)
                    and link.get("content-version") in (None, "vor", "unspecified")):
                if url := _on_venue(link["URL"].strip(), cfg):
                    return url, "ok"
        return None, "no-pdf"
    if pdf["mode"] == "template":
        value = doi if pdf["from"] == "doi" else landing_of(work)
        made = expand(pdf["match"], pdf["url"], value)
        url = _on_venue(made, cfg) if made else None
        return (url, "ok") if url else (None, "no-pdf")
    landing = expand(pdf["match"], pdf["url"], landing_of(work))
    if not landing or not re.fullmatch(pdf["landing_pattern"], landing):
        return None, "no-landing"
    if budget["landings"] <= 0:
        raise BudgetSpent
    budget["landings"] -= 1
    budget["read"] = budget.get("read", 0) + 1
    try:
        status, body, final, _headers = polite_get(
            landing, None, venue_hosts(cfg), float(cfg["crawl_delay"]), MAX_LANDING_BYTES)
    except Deferred:
        raise
    except Unexpected as exc:
        raise Deferred(f"landing page not read: {exc}") from exc
    except requests.RequestException as exc:
        raise Deferred(f"landing page request failed: {type(exc).__name__}") from exc
    if status in (404, 410):
        return None, "landing-gone"
    if status != 200:
        raise Deferred(f"landing page answered HTTP {status}")
    if CHALLENGE.search(body[:8000]):
        raise Deferred("landing page is a challenge page")
    if not re.fullmatch(pdf["landing_pattern"], final):
        return None, "no-landing"
    return read_landing(body, final, doi, title, cfg)


def pdf_permitted(url: str, cfg: dict) -> None:
    """Raise Deferred when the proposed PDF URL may not be fetched now: its host is not a
    reviewed host of the venue or is fetch-suspended, or the CURRENT robots.txt disallows the
    path, opts it out of AI training or cannot be read. The loader checks every hop again; this
    check stops a venue as soon as its host changes its rules, before rows are registered that
    the loader could only defer. robots.txt is cached: at most one request per host and day."""
    host = host_policy.canonical_host(url)
    if urlsplit(url).scheme != "https" or host not in venue_hosts(cfg):
        raise Deferred(f"PDF URL on an unreviewed destination: {url[:120]}")
    if host_policy.suspended(url, POLICY):
        raise Deferred(f"{host} is fetch-suspended (registry/host_policy.json)")
    try:
        allowed, _delay = robots_policy.decision(url)
        opt_out = robots_policy.ai_training_refused(url)
    except robots_policy.RobotsUnavailable as exc:
        raise Deferred(f"robots.txt unavailable for the PDF host: {exc}") from exc
    if not allowed:
        raise Deferred(f"robots.txt disallows the PDF path {url[:120]}")
    if opt_out:
        raise Deferred(f"robots.txt of {host} opts out of AI training ({opt_out})")


def rights(work: dict, cfg: dict, now: datetime) -> tuple[str, str | None, str]:
    """(licence tag, canonical licence URL or None, evidence text) for the venue's published
    copy of a work, from the Crossref record of that work alone — see the module docstring;
    fail closed to `unverified`."""
    direct, corroborating = oa_resolution.crossref_evidence(work, VERSION, now)
    evidence = [*direct, *corroborating] if direct else []
    combined = oa_resolution.combine(evidence)
    text = combined.evidence
    if not direct and corroborating:
        text = ("; ".join(f"{e.provider}={e.value}" for e in corroborating)
                + " (version not stated: no grant for the fetched copy)")
    doi = oa_resolution.normalize_doi(work.get("DOI"))
    text = f"{cfg['name']}, Crossref record {doi}, published version: {text}"[:300]
    if combined.status in ("accepted", "restricted") and combined.url:
        return combined.tag, combined.url, text
    return "unverified", None, text


def topic_of(title: str, cfg: dict) -> str:
    if cfg["topic"] != crossref_config.BY_TITLE:
        return cfg["topic"]
    return bes_relevance.topic_for(title)


def candidate(work: dict, key: str, cfg: dict, known, budget: dict, today: str,
              now: datetime) -> tuple[dict | None, str]:
    """(registry entry, "new") or (None, why the work is skipped). `known(pid, title, url)`
    says why a work is already known ("" when it is not); it is asked BEFORE any venue request.
    Raises Deferred / BudgetSpent with nothing decided about the work."""
    kind = work.get("type")
    if kind not in cfg.get("types", list(crossref_config.TYPES)):
        return None, "type"
    title = title_of(work)
    if not title or front_matter(title):
        return None, "front-matter"
    if cfg.get("skip_titles") and re.search(cfg["skip_titles"], title, re.I):
        return None, "front-matter"
    container = containers(work)
    if cfg.get("container") and not re.search(cfg["container"], container, re.I):
        return None, "container"
    if cfg.get("skip_container") and re.search(cfg["skip_container"], container, re.I):
        return None, "container"
    if cfg.get("relevance", "gate") == "gate" and not find_osti_aec.relevant(title):
        return None, "off-topic"
    doi = oa_resolution.normalize_doi(work.get("DOI"))
    pid = f"doi:{doi}"
    if why := known(pid, title, None):
        return None, why
    url, why = pdf_url(work, cfg, doi, title, budget)
    if not url:
        return None, why
    if why := known(None, None, url):
        return None, why
    pdf_permitted(url, cfg)
    tag, licence_url, evidence = rights(work, cfg, now)
    base = f"{PREFIX}{key[:10]}-"
    entry = {
        "id": f"{base}{registry.slug(title)[:50 - len(base)]}".rstrip("-"),
        "title": title[:150], "url": url, "source": cfg["source"], "license": tag,
        "topic": topic_of(title, cfg), "format": "pdf",
        "language": cfg.get("language", "en"),
        "document_type": crossref_config.TYPES[kind],
        "persistent_id": pid,
        "license_evidence": evidence, "rights_verified_at": today,
    }
    if published := issued(work):
        entry["published_at"] = published
    if licence_url:
        entry["license_url"] = licence_url
    return entry, "new"


# ---------------------------------------------------------------------------------------------
# rotation
def doi_hash(work: dict) -> str:
    doi = oa_resolution.normalize_doi(work.get("DOI")) or ""
    return hashlib.sha1(doi.encode()).hexdigest()[:10]


def parse_cursor(cursor: str) -> tuple[int, dict[str, dict]]:
    if cursor.strip() in ("", "START"):
        return 0, {}
    try:
        data = json.loads(cursor)
        position, states = data["r"], data["s"]
        if (not isinstance(position, int) or isinstance(position, bool) or position < 0
                or not isinstance(states, dict)):
            raise ValueError("r must be a non-negative integer and s an object")
        for key, state in states.items():
            if not isinstance(state, dict) or set(state) - set(STATE_KEYS):
                raise ValueError(f"bad state for {key}")
            stamp = state.get("t", 0)
            if (not isinstance(stamp, int) or isinstance(stamp, bool)
                    or (stamp and not MIN_STAMP <= stamp <= MAX_STAMP)):
                raise ValueError(f"bad t for {key}")
            if not all(isinstance(state.get(k, ""), str) for k in "dsw"):
                raise ValueError(f"bad state for {key}")
            if not all(not state.get(k) or DATE.fullmatch(state[k]) for k in "dsw"):
                raise ValueError(f"bad date for {key}")
            group = state.get("g", [])
            if (not isinstance(group, list) or len(group) > MAX_GROUP
                    or len(set(map(str, group))) != len(group)
                    or not all(isinstance(h, str) and HASH.fullmatch(h) for h in group)):
                raise ValueError(f"bad g for {key}")
            if bool(stamp) != bool(group) or (stamp and state.get("d") != day_of(stamp)):
                raise ValueError(f"t, g and d of {key} do not belong together")
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"cursor must be START or a find_crossref JSON cursor: {exc}") from exc
    return position, states


def dump_cursor(position: int, states: dict[str, dict]) -> str:
    compact = {key: {k: v for k, v in state.items() if v}
               for key, state in sorted(states.items())}
    return json.dumps({"r": position, "s": compact}, separators=(",", ":"), sort_keys=True)


def due(state: dict, today: date) -> bool:
    """A venue mid-pass (or never read) is always due; a finished one after WATCH_DAYS."""
    if not state.get("w") or state.get("s"):
        return True
    return today >= date.fromisoformat(state["w"]) + timedelta(days=WATCH_DAYS)


def walk(key: str, cfg: dict, state: dict, pages: int, landings: int, limit: int, keys,
         now: datetime) -> tuple[dict, list[dict], dict]:
    """Read one venue for one run. Returns (new state, entries, stats); raises Unexpected or a
    network error with nothing changed: `state` is copied and `keys` is only READ here. The
    entries' URLs, titles and identities are reserved in sets local to this walk; main() merges
    them into `keys` when it accepts the venue."""
    today = now.date().isoformat()
    state = {k: state[k] for k in STATE_KEYS if state.get(k)}
    if not state.get("s"):               # a new pass starts
        if state.get("w") and state.get("d"):
            # every pass after the first re-reads the days before the stored window
            start = date.fromisoformat(state["d"]) - timedelta(days=OVERLAP_DAYS)
            state.update(d=start.isoformat(), t=0, g=[])
        state["s"] = today
    listing = Listing(cfg, state.get("d", ""))
    stats: dict = {"pages": 0, "examined": 0, "skipped": 0, "landings": 0, "why": {},
                   "stopped": ""}
    # the boundary: works deposited before `stamp` are handled; of those deposited AT `stamp`,
    # exactly the ones whose DOI hash is in `group` (in whatever order Crossref lists them)
    stamp, group = state.get("t", 0), list(state.get("g", []))
    index = 0
    examined_pages = 0      # pages fetched after the position was reached
    urls: set[str] = set()
    titles: set[str] = set()
    pids: set[str] = set()

    def known(pid: str | None, title: str | None, url: str | None) -> str:
        if pid and (pid in pids or keys.identity_known({"persistent_id": pid})):
            return "known"
        if title and (registry.norm(title) in titles or registry.norm(title) in keys.titles):
            return "known-title"
        if url and (url.rstrip("/") in urls or url.rstrip("/") in keys.urls):
            return "known"
        return ""

    out: list[dict] = []
    budget = {"landings": landings}
    prefetched = 0
    while True:
        if len(out) >= limit:
            stats["stopped"] = "max"
            break
        if index >= len(listing.works):
            if listing.done:
                break
            if stats["examined"]:
                if examined_pages >= pages - 1:
                    stats["stopped"] = "page budget"
                    break
                examined_pages += 1
            elif listing.pages >= MAX_SKIP_PAGES:
                raise Unexpected(f"the stored position is beyond {MAX_SKIP_PAGES} listing pages")
            listing.fetch_next()
            continue
        if prefetched < len(listing.works):   # one batched store lookup per page of works
            fresh = listing.works[max(prefetched, index):]
            fresh_pids = [f"doi:{oa_resolution.normalize_doi(w.get('DOI'))}" for w in fresh]
            keys.prefetch(pids=fresh_pids, titles=[registry.norm(title_of(w)) for w in fresh],
                          ids=[i for i in map(dedup.identity_id, fresh_pids) if i])
            prefetched = len(listing.works)
        work = listing.works[index]
        at, mark = deposited(work), doi_hash(work)
        if at < stamp or (at == stamp and mark in group):
            index += 1
            stats["skipped"] += 1      # handled by an earlier run
            continue
        if at == stamp and len(group) >= MAX_GROUP:
            raise Unexpected(f"more than {MAX_GROUP} works share the deposit timestamp {at}")
        try:
            entry, why = candidate(work, key, cfg, known, budget, today, now)
        except BudgetSpent:
            stats["stopped"] = "landing budget"
            break
        except Deferred as exc:
            stats["stopped"] = f"deferred: {exc}"[:200]
            break
        index += 1
        stats["examined"] += 1
        stats["why"][why] = stats["why"].get(why, 0) + 1
        if at == stamp:
            group.append(mark)         # one more work of the boundary timestamp is handled
        else:
            stamp, group = at, [mark]  # every work deposited before `at` is handled
        if entry:
            urls.add(entry["url"].rstrip("/"))
            titles.add(registry.norm(entry["title"]))
            pids.add(entry["persistent_id"])
            out.append(entry)
    stats["pages"] = listing.pages
    stats["landings"] = budget.get("read", 0)
    stats["total"] = listing.total
    if stats["examined"]:
        state.update(d=day_of(stamp), t=stamp, g=group)
    if listing.done and index >= len(listing.works) and not stats["stopped"]:
        state["w"] = today               # pass complete; the next one starts after WATCH_DAYS
        state.pop("s", None)
    return state, out, stats


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cursor", default="START", help="rotation cursor (JSON) or START")
    ap.add_argument("--venues", type=int, default=2, help="venues read per run")
    ap.add_argument("--pages", type=int, default=3,
                    help="max Crossref pages per venue and run beyond its stored position")
    ap.add_argument("--landings", type=int, default=60,
                    help="max landing-page reads per venue and run")
    ap.add_argument("--max", type=int, default=120, help="max new entries per venue and run")
    ap.add_argument("--only", help="read only this venue key (manual probe)")
    ap.add_argument("--append", action="store_true", help="append into the registry")
    args = ap.parse_args()
    if min(args.venues, args.pages, args.max) < 1 or args.landings < 0:
        ap.error("--venues, --pages and --max must be positive, --landings not negative")
    try:
        position, states = parse_cursor(args.cursor)
    except ValueError as exc:
        ap.error(str(exc))
    configured = load_config()
    venues = {k: c for k, c in configured.items() if c.get("enabled")}
    if args.only and args.only not in venues:
        ap.error(f"{args.only} is not an enabled venue")
    report = Report()
    now = datetime.now(timezone.utc)
    order = sorted(venues)
    if not order:
        print("# 0 NEW Crossref venue papers (no enabled venue)")
        report.next(dump_cursor(position, states))
        return
    try:
        install_policy(load_policy(), configured)
    except Exception as exc:   # no policy, no request
        report.hold(f"host policy could not be established: {exc}"[:300])
        print("# 0 NEW Crossref venue papers (host policy unavailable)")
        return
    keys = dedup.open_keys()
    out: list[dict] = []
    held: list[str] = []
    read = 0
    for offset in range(len(order)):
        if read >= args.venues:
            break
        key = args.only or order[(position + offset) % len(order)]
        state = states.get(key) or {}
        if not due(state, now.date()):
            if args.only:
                break
            continue
        read += 1
        try:
            new_state, entries, stats = walk(key, venues[key], state, args.pages,
                                             args.landings, args.max, keys, now)
        except Unexpected as exc:
            held.append(f"{key}: {exc}")
            print(f"# {key}: {exc}; state kept, nothing proposed for it", file=sys.stderr)
        except requests.RequestException as exc:
            held.append(f"{key}: {type(exc).__name__}")
            print(f"# {key}: request failed ({exc}); state kept, nothing proposed for it",
                  file=sys.stderr)
        else:
            states[key] = new_state
            for entry in entries:     # accepted: only now do its keys count for later walks
                keys.urls.add(entry["url"].rstrip("/"))
                keys.titles.add(registry.norm(entry["title"]))
                keys.add_identity(entry)
            out.extend(entries)
            why = ", ".join(f"{k} {v}" for k, v in sorted(stats["why"].items()))
            print(f"# {key}: {len(entries)} new / {stats['examined']} works examined "
                  f"({why or 'none'}); {stats['pages']} Crossref pages, {stats['landings']} "
                  f"landing pages; listing {stats['total']} works from "
                  f"{state.get('d') or 'the beginning'}"
                  + (f", {stats['skipped']} skipped as handled" if stats["skipped"] else "")
                  + (f"; stopped: {stats['stopped']}" if stats["stopped"] else "; pass complete"))
        if args.only:
            break
    position = (position + max(read, 1)) % len(order)
    states = {k: v for k, v in states.items() if k in venues}   # a removed venue's state goes

    keys.uniquify_ids(out)
    by_source: dict[str, int] = {}
    by_licence: dict[str, int] = {}
    for entry in out:
        by_source[entry["source"]] = by_source.get(entry["source"], 0) + 1
        by_licence[entry["license"]] = by_licence.get(entry["license"], 0) + 1
    print(f"# {len(out)} NEW Crossref venue papers (deduped vs manifest + registry + blocklist)")
    print(f"# by source: {by_source}; by licence: {by_licence}")
    print("# --- review, then --append, then scripts/build_corpus.py ---")
    print(yaml.safe_dump(out, sort_keys=False, allow_unicode=True))
    if args.append and out:
        counts = registry.append_entries(out)
        print(f"# appended {len(out)} entries to the registry: {counts}", file=sys.stderr)
    cursor = dump_cursor(position, states)
    if len(cursor) > MAX_CURSOR:
        # cannot happen with tens of venues; never write a cursor the runner would refuse
        report.hold(f"cursor would be {len(cursor)} characters")
        return
    if held:
        # a failing venue keeps its own state; the round-robin still moves on, so one broken
        # listing can never starve the others
        print(f"# kept state for {len(held)} venues: {'; '.join(held)[:300]}")
    report.next(cursor)


if __name__ == "__main__":
    main()
