#!/usr/bin/env python3
"""build_corpus.py — fetch & verify the corpus from the registry.

Reads the registry (registry/*.yaml), downloads each source into raw/<source>/<id>.<ext>, extracts
plain text into text/<id>.md, and records everything (incl. sha256 and quality metrics) in the
sharded manifest (manifest/<shard>.jsonl) through the store (scripts/store.py). The committed
manifest is the REPRODUCIBILITY record: a fresh clone runs this to fetch the SAME bytes, and the
run reports how many reproduced exactly (sha256 matches the manifest) vs drifted (the source
changed upstream) vs new.

Raw originals are NOT stored (operator decision 2026-11-27). raw/ is a download spool: once a
document's text is extracted and its manifest row is committed, the raw file is deleted
(release_raw). The row keeps raw_path, sha256 and bytes as the record of what was fetched. A
document that yielded no text keeps its raw file, because that file is its only payload.

  python scripts/build_corpus.py            # fetch missing; report reproduced / drifted / new vs manifest
  python scripts/build_corpus.py --force    # re-fetch everything
  python scripts/build_corpus.py --force --fresh-extract   # ... and extract it all again
  python scripts/build_corpus.py --only controls_bas
  python scripts/build_corpus.py --workers 16 --extract-workers 8
  python scripts/build_corpus.py --verify   # no download: re-hash held text (and any held raw) against the manifest

Idempotent, dedups identical bytes by sha256, checkpoints the manifest every 25 fetches — each
checkpoint one short store transaction holding exactly the rows recorded since the previous one
(ADR 0001 stage 3, step 6; through the round's broker inside a round, under this command's own
writer standalone; downloads and extraction never run inside a transaction). Downloads
are fairly interleaved across hosts with conservative host-specific request caps; extraction runs
in a separate process pool so CPU work never holds a network slot. raw/ and text/ are git-ignored;
respect each source's license (see README.md).

text/ is the VERBATIM extraction and stays that way — the cleaned, training-ready copy is built
from it by the next stage, scripts/clean_corpus.py, into corpus/. Keeping the two separate is what
lets an improved cleaning ruleset be re-applied in minutes. With no raw originals held, text/ is
also the only local substrate: a better EXTRACTOR needs a re-fetch (--force --fresh-extract),
which the manifest sha256 checks for upstream drift.
"""
from __future__ import annotations

import argparse
import contextlib
from collections import Counter
import hashlib
import importlib.metadata
import io
import json
import multiprocessing
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import (
    FIRST_COMPLETED,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

import artifact_store
import compliance_common
import host_policy
import jats_text
import licenses
import ojs_sites
import fetch_backoff
import ops
import corpus_stats
import markup_text
import quality
import registry
import store
import store_broker

HERE = Path(__file__).resolve().parents[1]  # repo root (this file lives in scripts/)
RAW = HERE / "raw"
TEXT = HERE / "text"
# The provenance header extract_downloaded writes ends with this rule; it fits well inside the probe.
TEXT_HEADER_END = b"\n---\n\n"
TEXT_HEADER_PROBE = 64 * 1024
# Payload access of a versioned staged run (ADR 0001 stage 4 step 3), set by run() for its
# duration: new raw and text bytes become immutable versions under artifacts/ and raw/ and text/
# are never written. None: the legacy file-authoritative behaviour (writes raw/ and text/).
ACCESS: "artifact_store.VersionedAccess | None" = None
# Browser-like UA: publisher / repository bot-walls (eScholarship, Frontiers, PMC, …) 403 a generic
# UA even for openly-licensed (CC-BY / OA) PDFs we're entitled to fetch. (MDPI sits behind Cloudflare
# and still blocks; those need a headless browser — skipped for now.)
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")
TIMEOUT = 45
EXTRACTION_CONTEXT = multiprocessing.get_context("spawn")
# plain-text source formats (GitHub READMEs / docs, .rst, etc.): stored verbatim, no parsing.
TEXT_FORMATS = {"md", "rst", "txt"}
# documentation markup converted to readable text by conservative strippers (scripts/markup_text.py):
# LaTeX manuals (NIST FDS / CFAST) and troff man/ms pages (Radiance). Raw bytes keep the markup.
MARKUP_FORMATS = {"tex": markup_text.tex_to_text, "troff": markup_text.troff_to_text}
# structured article XML rendered to text from the BYTES (scripts/jats_text.py: no DTD, no
# entity resolution, no network): JATS full texts of the Europe PMC open-access subset
# (find_europepmc). A payload that is not an <article> is a failed download, never an ok row.
XML_FORMATS = {"jats": jats_text.jats_to_text}
# Politeness: never more than this many in-flight requests against one host, however many workers.
# Hosts listed below have handled four concurrent public-document transfers reliably.  Parsing is
# deliberately outside these limits: a 100MB PDF must not hold a network slot while pypdf works.
PER_HOST = 2
HOST_CONCURRENCY: dict[str, int] = {
    "www.osti.gov": 4,
    "library.oapen.org": 4,
    "patents.google.com": 4,
    "documents.worldbank.org": 1,   # find_worldbank: serial, paced (was 4 unpaced)
    "documents1.worldbank.org": 1,  # the host documents.worldbank.org redirects every PDF to
    "www.scielo.br": 4,
    # SiteGround's rate-triggered sgcaptcha (HTTP 202 + HTML) poisoned 881 of 917 IBPSA fetches
    # on 2026-08-05; one request at a time, spaced by HOST_DELAY, keeps it off.
    "publications.ibpsa.org": 1,
    "escholarship.org": 1,  # robots Crawl-delay: 4 means serial
    "unmethours.com": 1,    # small community Q&A site (find_unmethours): serial, paced
    "www.diva-portal.org": 1,  # find_diva: robots Crawl-delay 10 means serial
    "docs.nlr.gov": 1,         # find_nlr report PDFs: serial, paced
    "publikationen.bibliothek.kit.edu": 1,  # find_kitopen full texts: serial, paced
    "archive.org": 1,       # Internet Archive downloads and their storage-node hop: serial, paced
    "arxiv.org": 1,            # robots Crawl-delay 15 means serial (find_arxiv, OpenAlex copies)
    # SciELO national hosts added 2026-10-12 (find_scielo): small old servers, serial and paced
    "www.scielo.org.mx": 1, "www.scielo.org.ar": 1, "scielo.pt": 1, "www.scielo.sa.cr": 1,
    "www.scielo.org.za": 1, "www.scielo.org.co": 1,
    "www.gov.uk": 1,                        # find_govuk HTML publications: serial, paced
    "assets.publishing.service.gov.uk": 1,  # find_govuk PDF attachments: serial, paced
    "www.ebi.ac.uk": 1,        # find_europepmc full texts: robots Crawl-delay 10 means serial
}
# politeness overrides for hosts that need them (currently none). HOST_DELAY: minimum seconds
# between request STARTS against a host, enforced under its semaphore — for hosts that tarpit at
# volume. HOST_UA: per-host User-Agent override, applied to both the requests call and the curl
# fallback — for hosts that block the spoofed-browser UA but pass an honest bot UA. Before adding
# a host here to work around its wall, check its ToS/robots.txt — a wall is sometimes the host
# enforcing terms we must respect (nrc-publications.canada.ca, 07-12: "systematic downloading is
# not permitted" — that vein was reverted, NO-GO).
#
# Same verdict, 07-28 — NO-GO, do not rebuild these:
#   erdc-library.erdc.dren.mil  US Army Corps ERDC Library. Content is public-domain and a
#     find_erdc.py backend worked (400 entries appended, then REVERTED). But the 403 it serves a
#     python UA is a wall, and robots.txt names the AI/dataset crawlers — ClaudeBot, Claude-Web,
#     GPTBot, PerplexityBot, img2dataset, Google-Extended — with `Disallow: /`. An LLM-training
#     corpus is precisely what that opts out of; public-domain content does not override the
#     operator's stated access policy.
#   www.scielo.cl · www.scielo.org.pe  SciELO Chile / Peru: robots.txt `User-agent: * Disallow: /`
#     (Peru additionally names anthropic-ai and Claude-Web). www.scielo.br is `Allow: /` and IS
#     mined — check each SciELO national host separately, they do not share a policy.
HOST_DELAY: dict[str, float] = {
    "www.jstage.jst.go.jp": 2.0,  # J-STAGE throttles bulk fetches; nightly ~00:00 JST 503 window
    "www.boverket.se": 10.0,      # robots.txt Crawl-delay: 10 — respect it
    "publications.ibpsa.org": 3.0,  # rate-triggered sgcaptcha poisons bulk fetches (08-05 pause);
                                    # serial (HOST_CONCURRENCY 1) at 1 req/3s keeps it off
    "escholarship.org": 4.0,      # robots.txt Crawl-delay: 4 — respect it (find_escholarship)
    "bigladdersoftware.com": 10.0,  # robots.txt Crawl-delay: 10 — respect it
    "unmethours.com": 2.0,        # no robots Crawl-delay; one page per 2 s keeps a small site calm
    "www.diva-portal.org": 10.0,  # robots.txt Crawl-delay: 10 — respect it (find_diva)
    # no robots Crawl-delay; a download is two requests (archive.org, then a storage node), both
    # on this clock (pace_key): at most one request per second to the Archive
    "archive.org": 1.0,
    # EC documents download module (find_cordis / find_openaire deliverables): no robots
    # Crawl-delay; one request start per second per host keeps a bulk walk calm.
    "ec.europa.eu": 1.0,
    "www.ec.europa.eu": 1.0,
    # No robots Crawl-delay on either host (www.nlr.gov/robots.txt allows all and docs.nlr.gov
    # has none; KITopen robots `Allow: /`): one request start per 2 s is a conservative pace.
    "docs.nlr.gov": 2.0,
    "publikationen.bibliothek.kit.edu": 2.0,
    "arxiv.org": 15.0,            # robots.txt Crawl-delay: 15 (Allow: /pdf) — respect it
    # SciELO national hosts (find_scielo): no robots Crawl-delay; one PDF per 2 s per host
    # (www.scielo.br, the large Brazilian platform: one request start per second)
    "www.scielo.br": 1.0,
    "www.scielo.org.mx": 2.0, "www.scielo.org.ar": 2.0, "scielo.pt": 2.0,
    "www.scielo.sa.cr": 2.0, "www.scielo.org.za": 2.0, "www.scielo.org.co": 2.0,
    # GOV.UK (find_govuk): robots.txt has no Crawl-delay; one request start per second per host.
    "www.gov.uk": 1.0,
    "assets.publishing.service.gov.uk": 1.0,
    # Europe PMC REST full texts (find_europepmc): www.ebi.ac.uk/robots.txt Crawl-delay: 10 for
    # `*` — respect it. The rows are robots-checked too, so a larger live value raises this.
    "www.ebi.ac.uk": 10.0,
    # World Bank Documents & Reports (find_worldbank): robots.txt has no Crawl-delay; one
    # request start per second per host. A PDF is 1 request on documents and 2 on documents1.
    "documents.worldbank.org": 1.0,
    "documents1.worldbank.org": 1.0,
}
HONEST_UA = "nekaise-corpus/build_corpus"
ARCHIVE_UA = "nekaise-corpus-build_corpus/3.0 (research corpus loader)"
HOST_UA: dict[str, str] = {
    # The SiteGround WAF 403s the spoofed-Chrome UA (75 KB block page) but serves the PDF to a
    # short honest tool UA (verified 2026-09-24; UAs with "(...)" comments were also 403'd).
    "publications.ibpsa.org": HONEST_UA,
    # CloudFront refuses this identified UA (403, 2026-09-24). Presenting as a browser instead
    # would be WAF avoidance (Codex policy decision 2026-09-24), so eScholarship rows fail
    # transiently until an honest route works; they are retried, never blocklisted.
    "escholarship.org": HONEST_UA,
    # Unmet Hours (find_unmethours) serves the honest tool UA (verified 2026-10-02).
    "unmethours.com": HONEST_UA,
    # DiVA (find_diva) serves full-text PDFs to the honest tool UA (verified 2026-10-02).
    "www.diva-portal.org": HONEST_UA,
    # archive.org/developers/bots.html asks every automated request for the tool name AND a
    # version number, so this host gets the versioned form of the honest UA (served: verified
    # 2026-10-12); the storage-node hop (dnNNNNNN.ca.archive.org, iaNNNNNN.us.archive.org)
    # shares the entry.
    "archive.org": ARCHIVE_UA,
    # The EC documents download module serves deliverables to the honest tool UA (verified
    # 2026-10-12); its second hop is on www.ec.europa.eu. Both are POLITE hosts: a refusal or
    # challenge opens the circuit, never the browser UA or the curl fallback.
    "ec.europa.eu": HONEST_UA,
    "www.ec.europa.eu": HONEST_UA,
    # OSTI serves /servlets/purl/<id> PDFs to the honest tool UA (verified 2026-10-12, 3 of 3),
    # the identity its finders (find_osti_sim / find_osti_aec) already use. The override also
    # binds the curl fallback, so no OSTI request presents as a browser.
    "www.osti.gov": HONEST_UA,
    # NLR report PDFs (find_nlr) and KITopen full texts (find_kitopen) are served to the honest
    # tool UA (3 PDFs per host, 200 application/pdf, verified 2026-10-12). Both are POLITE hosts.
    "docs.nlr.gov": HONEST_UA,
    "publikationen.bibliothek.kit.edu": HONEST_UA,
    # arXiv serves /pdf/<id>vN to the honest tool UA (verified 2026-10-12). Its robots page
    # warns that requests continued after a 403 are treated as an attack: polite host, circuit.
    "arxiv.org": HONEST_UA,
    # The SciELO national hosts serve PDFs to the honest tool UA (verified 2026-10-12). POLITE
    # hosts: a refusal or challenge opens the circuit, never the browser UA or the curl fallback.
    "www.scielo.br": HONEST_UA,
    "www.scielo.org.mx": HONEST_UA, "www.scielo.org.ar": HONEST_UA, "scielo.pt": HONEST_UA,
    "www.scielo.sa.cr": HONEST_UA, "www.scielo.org.za": HONEST_UA,
    "www.scielo.org.co": HONEST_UA,
    # GOV.UK pages and its asset host serve the honest tool UA (verified 2026-10-12, 3 documents
    # per host). POLITE hosts: no browser UA, no curl fallback.
    "www.gov.uk": HONEST_UA,
    "assets.publishing.service.gov.uk": HONEST_UA,
    # World Bank document hosts serve the honest tool UA (verified 2026-10-12, 3 documents per
    # host; documents.worldbank.org redirects to documents1.worldbank.org). POLITE hosts.
    "documents.worldbank.org": HONEST_UA,
    "documents1.worldbank.org": HONEST_UA,
    # The Europe PMC REST service answers the honest tool UA (search and fullTextXML, verified
    # 2026-11-28). POLITE host: a refusal or challenge opens the circuit, no other client.
    "www.ebi.ac.uk": HONEST_UA,
}
# POLITE hosts: a refusal or challenge means "stop and come back later", never "try another
# identity". For these hosts the loader uses only HOST_UA, never the browser UA or the curl
# fallback, classifies the answer BEFORE doing anything else, and after the first challenge
# (HTTP 202/403/429/503, or a captcha page served as 200) opens a per-run circuit: every later
# download for the host fails fast WITHOUT a request. Such failures and network timeouts are
# marked `transient`, stay in the registry and are retried by later rounds (bounded by
# prune_corpus.RETRY_MAX_*), and are never blocklisted.
POLITE_HOSTS = frozenset({"publications.ibpsa.org", "escholarship.org", "unmethours.com",
                          "www.diva-portal.org", "ec.europa.eu", "www.ec.europa.eu",
                          "docs.nlr.gov", "publikationen.bibliothek.kit.edu",
                          "archive.org",
                          "arxiv.org",
                          # every SciELO national host find_scielo proposes (2026-10-12)
                          "www.scielo.br", "www.scielo.org.mx", "www.scielo.org.ar", "scielo.pt",
                          "www.scielo.sa.cr", "www.scielo.org.za", "www.scielo.org.co",
                          "www.gov.uk", "assets.publishing.service.gov.uk",
                          "documents.worldbank.org", "documents1.worldbank.org",
                          "www.ebi.ac.uk"})
CHALLENGE_STATUSES = frozenset({202, 403, 429, 503})
CHALLENGE_BODY = re.compile(
    rb"sgcaptcha|captcha|challenge-platform|cf-chl|awswaf|request blocked|access denied", re.I
)
HTML_CHALLENGE_BODY = re.compile(
    rb"sgcaptcha|g-recaptcha|hcaptcha|challenge-platform|cf-chl|awswaf|"
    rb"<title>\s*(?:access denied|request rejected|just a moment|attention required)", re.I)
# Per-run download cap for polite hosts, so a retry backlog paced at HOST_DELAY cannot stretch a
# round's fetch step: the excess stays in the registry untouched (no manifest row) until later.
HOST_RUN_CAP: dict[str, int] = {
    "publications.ibpsa.org": 80,  # 80 x 3 s = 4 min
    "escholarship.org": 60,        # 60 x 4 s = 4 min
    "unmethours.com": 120,         # 120 x 2 s = 4 min
    "www.diva-portal.org": 60,     # 60 x 10 s = 10 min (find_diva + find_diva_aec)
    "archive.org": 60,             # 60 x 2 hops at 1 s, slow storage nodes: ~4-8 min
    "ec.europa.eu": 150,           # deliverables: 150 x 2 hops at 1 s per host = ~3-5 min
    "docs.nlr.gov": 120,           # 120 x 2 s = 4 min
    "publikationen.bibliothek.kit.edu": 120,  # 120 x 2 s = 4 min
    "arxiv.org": 20,               # 20 x 15 s = 5 min
    # SciELO national hosts: 120 x 2 s = 4 min each (Brazil: 150 x 2 hops at 1 s = 5 min)
    "www.scielo.br": 150,
    "www.scielo.org.mx": 120, "www.scielo.org.ar": 120, "scielo.pt": 120,
    "www.scielo.sa.cr": 120, "www.scielo.org.za": 120, "www.scielo.org.co": 120,
    "www.gov.uk": 240,                        # 240 x 1 s = 4 min
    "assets.publishing.service.gov.uk": 240,  # 240 x 1 s = 4 min
    "documents.worldbank.org": 120,   # 120 PDFs x 2 requests on documents1 at 1 s = 4 min
    "documents1.worldbank.org": 120,
    # Europe PMC bounded pilot (Codex decision 2026-11-28): about five minutes of the host per
    # round for the whole backend. 24 full texts x 10 s = 4 min here; find_europepmc adds at
    # most 3 search requests (30 s) and proposes at most 24 articles per round.
    "www.ebi.ac.uk": 24,
}
# Compliance/ESG programme (Codex decision 2026-09-25; ids bov-bfs- / reg- / eur- / esf-, see
# scripts/compliance_common.py, which owns the reviewed delivery-host table): a programme row's
# EVERY hop must be on a reviewed delivery host (compliance_common.PROGRAMME_HOSTS; anything else
# — e.g. the TCFD site's assets.bbhub.io CDN — is refused before it is requested), is checked
# against robots.txt, uses the honest UA, is challenge-classified (HTML challenge markers too)
# with a per-host circuit, never falls back to curl, and is serial/paced/capped per host group
# (aliases share one budget: pace_key). Programme budgets per run — for ALL programme work,
# restorations included: PROGRAMME_RUN_CAP documents (ESEF_RUN_CAP of them ESEF), PROGRAMME_BYTES
# decoded bytes and PROGRAMME_WALL seconds, and per document a streamed byte cap and a total
# DOCUMENT_DEADLINE (waits included; elapsed time is a retryable failure). Work refused by a
# budget is DEFERRED (no manifest change; handed to the pruner like HOST_RUN_CAP deferrals); a
# held programme row whose text is not restored yet is "locally unavailable"
# (registry.programme_unavailable), so a deferred restoration resumes in a later round.
PROGRAMME_RUN_CAP = compliance_common.PROGRAMME_RUN_CAP
ESEF_RUN_CAP = compliance_common.ESEF_RUN_CAP
PROGRAMME_MAX_BYTES = 128 * 1024 * 1024
ESEF_MAX_BYTES = 64 * 1024 * 1024
PROGRAMME_BYTES = 1024 * 1024 * 1024
ESEF_BYTES = 256 * 1024 * 1024
PROGRAMME_WALL = 900.0
DOCUMENT_DEADLINE = 180.0
READ_CHUNK = 8192
for _host, (_delay, _cap) in compliance_common.PROGRAMME_HOSTS.items():
    HOST_DELAY[_host] = max(HOST_DELAY.get(_host, 0.0), _delay)
    HOST_CONCURRENCY[_host] = 1
    HOST_RUN_CAP[_host] = min(HOST_RUN_CAP.get(_host, _cap), _cap)
    HOST_UA[_host] = HONEST_UA
POLITE_HOSTS = POLITE_HOSTS | frozenset(compliance_common.PROGRAMME_HOSTS)
# Open Journal Systems venues (find_ojs, scripts/ojs_sites.py; reviewed 2026-10-12): mostly small
# university and society hosts. Each is a polite host: one connection, at least 1 s (or the
# robots Crawl-delay seen at review) between request starts, the honest UA only (a sampled
# galley of every venue was served to it), a challenge opens the per-run circuit, and at most
# OJS_RUN_CAP downloads per run (a portal may host several venues). Their rows are also
# robots-checked on every hop (ROBOTS_CHECKED_PREFIXES below).
OJS_RUN_CAP = 60
for _host in ojs_sites.HOSTS:
    HOST_DELAY[_host] = max(HOST_DELAY.get(_host, 0.0), ojs_sites.HOST_DELAYS[_host])
    HOST_CONCURRENCY[_host] = 1
    HOST_RUN_CAP[_host] = min(HOST_RUN_CAP.get(_host, OJS_RUN_CAP), OJS_RUN_CAP)
    HOST_UA.setdefault(_host, HONEST_UA)
POLITE_HOSTS = POLITE_HOSTS | frozenset(ojs_sites.HOSTS)
# ROBOTS-CHECKED rows (generic; independent of the compliance programme's reviewed-host
# allowlist and budgets): for a row whose id starts with one of these prefixes, robots.txt is
# read (scripts/robots_policy.py, product token nekaise-corpus) for the ACTUAL download URL and
# for every redirect hop, whatever its host, before the hop is requested. A Disallow, an
# AI-training opt-out (a Disallow for a named AI / dataset crawler or Content-Signal
# ai-train=no: robots_policy.ai_training_refused), an unavailable robots.txt (asked once per
# origin and run) or a Crawl-delay above ROBOTS_MAX_DELAY defers the row (transient, not
# requested, no retry ageing, never blocklisted); a smaller Crawl-delay raises that host's
# pacing for the rest of the run. Such rows use the honest UA on every hop, each hop host gets
# the paced defaults, and a refusal is never retried through another client. A finder that
# wants its rows robots-checked appends its id prefix here.
# rep-: find_repo rows (university repositories, registry/repositories.json)
# crf-: find_crossref rows (open AEC venues listed through Crossref, registry/crossref_venues.json)
# epm-: find_europepmc rows (Europe PMC REST full texts on www.ebi.ac.uk)
ROBOTS_CHECKED_PREFIXES: tuple[str, ...] = ("ojs-", "rep-", "crf-", "epm-")
ROBOTS_MAX_DELAY = 15.0


# origins whose robots.txt could not be established in THIS run (robots-checked rows)
_robots_down: dict[str, str] = {}
_robots_down_locks: dict[str, threading.Lock] = {}
_robots_down_lock = threading.Lock()


def is_robots_checked_row(sid: str) -> bool:
    return sid.startswith(ROBOTS_CHECKED_PREFIXES)


# An Internet Archive download redirects to a numbered storage node (dn790007.ca.archive.org,
# ia801004.us.archive.org). The nodes share archive.org's pacing clock, connection limit,
# honest UA and challenge circuit; web.archive.org (the Wayback Machine) is another service.
ARCHIVE_STORAGE_HOST = re.compile(r"(?:ia|dn)\d+\.[a-z]{2}\.archive\.org")


def pace_key(host: str) -> str:
    """The pacing/cap/politeness group of a canonical hostname (aliases share one budget)."""
    if host == "www.archive.org" or ARCHIVE_STORAGE_HOST.fullmatch(host):
        return "archive.org"
    return compliance_common.pace_key(host)


def is_programme_row(sid: str) -> bool:
    return compliance_common.is_programme_id(sid)


COOLDOWN_DAYS = 7


def _cooldown_path() -> Path:
    return HERE / "workspace" / "programme-cooldowns.json"  # scratch: loss only costs a retry


def _cooldowns() -> set[str]:
    """Held snapshots found unrestorable within COOLDOWN_DAYS (their version is gone upstream)."""
    try:
        data = json.loads(_cooldown_path().read_text())
    except (OSError, ValueError):
        return set()
    now = time.time()
    return {sid for sid, at in data.items()
            if isinstance(at, (int, float)) and now - at < COOLDOWN_DAYS * 86400}


_cool_lock = threading.Lock()


def _cool(sid: str) -> None:
    with _cool_lock:
        try:
            data = json.loads(_cooldown_path().read_text())
        except (OSError, ValueError):
            data = {}
        data[sid] = time.time()
        try:
            _cooldown_path().parent.mkdir(parents=True, exist_ok=True)
            ops.atomic_write_text(_cooldown_path(), json.dumps(data, sort_keys=True))
        except OSError:
            pass


def _log_restore_failure(rec: dict) -> None:
    """Scratch evidence of a failed restoration of a held programme row (its manifest row is
    kept): workspace/programme-restore-failures.jsonl."""
    try:
        path = HERE / "workspace" / "programme-restore-failures.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(json.dumps({"id": rec["id"], "url": rec.get("url"),
                                 "http_status": rec.get("http_status"), "error": rec.get("error"),
                                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                     + "\n")
    except OSError:
        pass


class ProgrammeBudget:
    """This run's programme byte/time accounting (thread-safe)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self, now: float | None = None) -> None:
        with self.lock:
            self.bytes = self.esef_bytes = 0
            self.deadline = (now if now is not None else time.monotonic()) + PROGRAMME_WALL

    def admit(self, sid: str) -> bool:
        """Whether NEW programme work may still start."""
        with self.lock:
            if time.monotonic() > self.deadline or self.bytes >= PROGRAMME_BYTES:
                return False
            return not (sid.startswith("esf-") and self.esef_bytes >= ESEF_BYTES)

    def charge(self, sid: str, n: int) -> None:
        """Account n decoded bytes; any programme work past a budget raises BudgetExceeded
        (restorations included: see cap_per_host)."""
        with self.lock:
            self.bytes += n
            if sid.startswith("esf-"):
                self.esef_bytes += n
            over = self.bytes > PROGRAMME_BYTES or (
                sid.startswith("esf-") and self.esef_bytes > ESEF_BYTES)
        if over:
            raise BudgetExceeded(f"programme byte budget exhausted at {sid}")


PROGRAMME = ProgrammeBudget()


# Every request hop — the registry URL, each HTTP redirect (DOI resolvers, download/CDN links,
# mirrors), each curl-fallback hop — goes through ONE path (_get_hops / _curl_follow) that, BEFORE
# requesting it: checks the pinned host policy (registry/host_policy.json, set by _run) on the
# canonical hostname (host_policy.canonical_host: no port/userinfo, no trailing dot, IDNA); for
# rows whose licence evidence is bound to one scholarly COPY (COPY_BOUND_SOURCES) also refuses
# NO-GO hosts and conflicting repository identities. A permitted hop that is not provably the
# same copy invalidates the rights evidence: collect it as unverified, never as the origin's
# licence. Each hop applies its host's semaphore, delay, User-Agent and
# polite-host circuit. The chain is recorded on the row (redirect_chain, final_url). A redirect to
# a SUSPENDED host is recorded as `suspended_redirect` (never requested, no retry ageing, and the
# pruner protects the row while the suspension stands). When the row had ALREADY succeeded (the
# host was suspended after its documents were collected), the successful row is kept and only
# gains that hint (keep_ok_provenance): a refused restoration never erases provenance.
HOST_POLICY: dict[str, dict] = {}
MAX_REDIRECTS = 10
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
COPY_BOUND_SOURCES = frozenset({"openalex", "openalex_sim", "openalex_ai"})
ACCEPT = "application/pdf,text/html;q=0.9,*/*;q=0.8"
# Scholarly-metadata sources fetch from many hosts this loader has never seen: for NEW work on a
# host with no configured cap, one connection and 2 s between request starts (a longer declared
# HOST_DELAY wins). Restoring rows already held is not slowed.
PACED_SOURCES = COPY_BOUND_SOURCES
PACED_DELAY = 2.0


class HopRefused(Exception):
    """A request hop was refused before it was requested."""

    def __init__(self, url: str, why: str):
        super().__init__(f"{why}; not requested")
        self.url = url


class HostSuspended(HopRefused):
    """The hop's host is fetch-suspended (registry/host_policy.json)."""

    def __init__(self, url: str, rule: dict):
        host = host_policy.canonical_host(url) or url
        super().__init__(url, f"redirect to fetch-suspended host {host} refused "
                              f"(registry/host_policy.json, {rule.get('decided_at')})")
        self.host, self.rule = host, rule


class CopyChanged(HopRefused):
    """A redirect explicitly names a different repository object (an identity failure)."""


class AccessRefused(HopRefused):
    """A destination has an explicit access prohibition."""


class AccessPage(Exception):
    """A response is an access barrier, not a document; never retry via another transport."""

    def __init__(self, url: str, status: int):
        super().__init__(f"access-restricted response at {url} (HTTP {status}); no fallback")
        self.status = status


class RobotsRefused(HopRefused):
    """robots.txt disallows the hop (compliance programme rows): a hard, policy failure."""


class RouteRefused(HopRefused):
    """A programme row's hop leaves the reviewed delivery hosts (compliance_common): refused."""


class TooLarge(Exception):
    """The decoded response body exceeded the row's byte cap (or its total deadline)."""


class BudgetExceeded(Exception):
    """The programme's per-run byte/time budget is spent: the NEW row is deferred."""


class DeadlineExceeded(Exception):
    """The document's total time budget ran out (waits included): retryable, never durable."""


class ChallengeRefused(Exception):
    """A polite host answered with a challenge, or its per-run circuit is open."""

    def __init__(self, message: str, status: int | None = None, requested: bool = True):
        super().__init__(message)
        self.status, self.requested = status, requested


class Hops:
    """One download chain: the origin, whether its rights are copy-bound, whether new hosts get
    the paced defaults, the chain of requested hops, and the chain's OWN cookie session (a
    302 + Set-Cookie + relative Location chain needs the cookie on the next hop)."""

    def __init__(self, origin: str, copy_bound: bool, paced: bool = False,
                 robots: bool = False, max_bytes: int | None = None, sid: str = "",
                 robots_checked: bool = False):
        self.origin, self.copy_bound, self.paced = origin, copy_bound, paced
        # compliance programme rows: every hop on a reviewed host, robots.txt checked, honest
        # UA, challenge-classified, decoded body capped and charged to the programme budget
        self.robots, self.max_bytes = robots, max_bytes
        # generic robots-checked rows (ROBOTS_CHECKED_PREFIXES): robots.txt on every hop of any
        # host, honest UA, no fallback client; none of the programme's allowlist or budgets
        self.robots_checked = robots_checked and not robots
        # rep- rows: the repository's reviewed hosts (registry/repositories.json); every hop
        # and every robots.txt redirect must stay on them (None: no such confinement)
        self.hosts: frozenset[str] | None = None
        self.sid = sid
        self.started = time.monotonic()
        self.chain: list[str] = []
        self.copy_changed = False
        self.session = ChainSession()


class ChainSession:
    """One download chain's session: a persistent cookie jar (cookielib domain/path rules)
    shared by every hop, while each hop still carries its own host's headers and User-Agent.
    Requests go through requests.get with the jar, so the transport stays the module's."""

    def __init__(self):
        self.cookies = requests.cookies.RequestsCookieJar()

    def get(self, url, **kwargs):
        resp = requests.get(url, cookies=self.cookies, **kwargs)
        # Apply the response's Set-Cookie headers to THIS jar exactly as requests.Session does
        # (cookielib: deletions, Max-Age/Expires, Path and Domain rules), not a merge of
        # resp.cookies, which can only add. A response without raw headers sets nothing.
        request = getattr(resp, "request", None)
        raw = getattr(resp, "raw", None)
        if request is not None and raw is not None:
            requests.cookies.extract_cookies_to_jar(self.cookies, request, raw)
        return resp


_hops = threading.local()


def _current_hops() -> "Hops | None":
    return getattr(_hops, "value", None)


def check_hop(url: str, hops: "Hops | None" = None) -> None:
    """Refuse a hop before it is requested (see the block comment above); log it otherwise."""
    import oa_resolution

    hops = hops if hops is not None else _current_hops()
    if rule := host_policy.suspended(url, HOST_POLICY):
        raise HostSuspended(url, rule)
    if hops is not None and hops.hosts is not None \
            and host_policy.canonical_host(url) not in hops.hosts:
        # a repository row never leaves its reviewed hosts, not even for robots.txt
        raise RouteRefused(url, f"{host_policy.canonical_host(url)} is not a reviewed host of "
                                "this repository (registry/repositories.json)")
    if hops is not None and hops.robots_checked:
        import robots_policy
        url = requests.Request("GET", url).prepare().url  # dot segments, escapes: as sent
        # serial defaults BEFORE the host's semaphore can first be created (a cold robots.txt
        # lookup takes it through _robots_pace)
        _pace_host(pace_key(host_policy.canonical_host(url)))
        org = robots_policy.origin(url)
        with _robots_down_lock:
            origin_lock = _robots_down_locks.setdefault(org, threading.Lock())
        # One robots.txt attempt per origin and run: a refusal, challenge or timeout is
        # remembered, and every later row (and every caller that waited here) defers WITHOUT
        # another request.
        with origin_lock:
            if why := _robots_down.get(org):
                raise ChallengeRefused(f"robots.txt unavailable ({why}; not asked again this "
                                       "run)", requested=False)
            try:
                ok, delay = robots_policy.decision(url)
                opt_out = robots_policy.ai_training_refused(url)
            except robots_policy.RobotsUnavailable as exc:
                _robots_down[org] = str(exc)
                raise ChallengeRefused(f"robots.txt unavailable ({exc})",
                                       requested=False) from exc
        if not ok:
            raise ChallengeRefused(f"robots.txt disallows {url}: deferred", requested=False)
        if opt_out:
            raise ChallengeRefused(f"robots.txt AI-training opt-out ({opt_out}) for {url}: "
                                   "deferred", requested=False)
        if delay and float(delay) > ROBOTS_MAX_DELAY:
            raise ChallengeRefused(f"robots.txt Crawl-delay {float(delay):g} s for {url} exceeds "
                                   f"{ROBOTS_MAX_DELAY:g} s: deferred", requested=False)
        if delay:
            key = pace_key(host_policy.canonical_host(url))
            with _host_sems_lock:
                HOST_DELAY[key] = max(HOST_DELAY.get(key, 0.0), float(delay))
    if hops is not None and hops.robots:
        import robots_policy
        url = requests.Request("GET", url).prepare().url  # dot segments, escapes: as sent
        if not compliance_common.reviewed_host(url):
            raise RouteRefused(url, f"{host_policy.canonical_host(url)} is not a reviewed "
                                    "delivery host of the compliance programme")
        try:
            ok, delay = robots_policy.decision(url)
        except robots_policy.RobotsUnavailable as exc:
            # robots.txt cannot be established now: defer, never request the document
            raise ChallengeRefused(f"robots.txt unavailable ({exc})", requested=False) from exc
        if not ok:
            raise RobotsRefused(url, f"robots.txt disallows {url}")
        if delay:
            key = pace_key(host_policy.canonical_host(url))
            with _host_sems_lock:
                HOST_DELAY[key] = max(HOST_DELAY.get(key, 0.0), float(delay))
    if hops is not None and hops.copy_bound:
        host = host_policy.canonical_host(url)
        never = oa_resolution.host_matches(
            host, oa_resolution.NEVER_FETCH_HOSTS | oa_resolution.WORK_EXCLUDED_HOSTS)
        if never:
            raise AccessRefused(url, f"access: hop to NO-GO host {host} refused")
        if not oa_resolution.same_copy(hops.origin, url):
            if oa_resolution.conflicting_copy_ids(hops.origin, url):
                raise CopyChanged(url, "redirect identifies a different repository object")
            hops.copy_changed = True
    if hops is not None:
        hops.chain.append(url)


def _header(resp, name: str) -> str | None:
    headers = getattr(resp, "headers", None) or {}
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _pace_host(host: str) -> None:
    """The paced defaults for a host with no configured cap: one connection, PACED_DELAY
    between request starts (a longer configured delay wins). Installed BEFORE the host's
    semaphore is first created, under the same lock."""
    with _host_sems_lock:
        if host not in _host_sems:
            HOST_CONCURRENCY.setdefault(host, 1)
        HOST_DELAY[host] = max(HOST_DELAY.get(host, 0.0), PACED_DELAY)


def _get_hops(url: str, fmt: str, *, session=None, headers: dict | None = None):
    """requests with MANUAL redirects inside ONE session per chain (the caller's, else the
    download's ChainSession, so cookies set by a hop reach the next): every hop is checked
    (check_hop), paced (its host's semaphore and delay; a paced chain installs the paced
    defaults for a NEW destination host first), identified (its host's HOST_UA) and, on a polite
    host, circuit-checked and challenge-classified — the same rules as a registry URL there."""
    hops = _current_hops()
    if session is None:
        session = hops.session if hops is not None else ChainSession()
    get = session.get
    hop = url
    for _ in range(MAX_REDIRECTS + 1):
        check_hop(hop)
        host = pace_key(host_policy.canonical_host(hop))
        if hops is not None and (hops.paced or hops.robots_checked):
            _pace_host(host)
        with _host_sem(hop):
            _check_fetch_backoff(hop)
            _wait_for_host(host)
            _check_fetch_backoff(hop)
            programme = hops is not None and hops.robots
            if programme:  # the waits above count: recheck the budgets BEFORE requesting
                if time.monotonic() - hops.started > DOCUMENT_DEADLINE:
                    raise DeadlineExceeded(f"{DOCUMENT_DEADLINE:.0f} s document deadline spent "
                                           "before the request")
                if not PROGRAMME.admit(hops.sid):
                    raise BudgetExceeded("programme budget spent while waiting")
            capped = hops is not None and hops.max_bytes is not None
            honest = programme or (hops is not None and hops.robots_checked)
            ua = HONEST_UA if honest else HOST_UA.get(host, UA)
            if capped:
                # one watchdog over the whole hop: header reception and every body read
                import stream_guard
                try:
                    with stream_guard.Deadline(hops.started + DOCUMENT_DEADLINE,
                                               "document") as guard:
                        resp = get(hop, headers={"User-Agent": ua, "Accept": ACCEPT,
                                                 **(headers or {})},
                                   timeout=TIMEOUT, allow_redirects=False, stream=True)
                        _read_capped(resp, hops.max_bytes, hops, guard)
                except stream_guard.DeadlineExceeded as exc:
                    raise DeadlineExceeded(f"{DOCUMENT_DEADLINE:.0f} s document deadline: "
                                           f"{exc}") from exc
            else:
                resp = get(hop, headers={"User-Agent": ua, "Accept": ACCEPT, **(headers or {})},
                           timeout=TIMEOUT, allow_redirects=False)
            # Classify under the host slot: a queued request must see this hold before it
            # starts. No fallback or identity/header experiment on a refusal response.
            _refuse_406(hop, getattr(resp, "status_code", 200), _header(resp, "retry-after"))
        status = getattr(resp, "status_code", 200)
        check_access_response(hop, status, getattr(resp, "content", b"") or b"", fmt)
        if (host in POLITE_HOSTS or honest) and is_challenge(
                status, getattr(resp, "content", b"") or b"", fmt):
            why = f"HTTP {status} challenge"
            _trip_host(host, why, force=honest)
            raise ChallengeRefused(f"{why} (polite host: no fallback)", status)
        location = _header(resp, "location")
        if status in REDIRECT_STATUSES and location:
            hop = urljoin(getattr(resp, "url", None) or hop, location)
            continue
        return resp
    raise requests.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects from {url}")


PACED_IDS: set[str] = set()  # this run's new work of PACED_SOURCES (pace_new_hosts)
HELD_OK_IDS: set[str] = set()  # programme rows whose manifest row is ok (restored or forced)


def pace_new_hosts(todo: list[dict], manifest: dict) -> None:
    """One connection and PACED_DELAY between requests for new work of PACED_SOURCES on hosts
    without a configured cap (called before any download starts); the same defaults reach
    every redirect destination of such a download (_get_hops -> _pace_host)."""
    for src in todo:
        if src.get("source") not in PACED_SOURCES:
            continue
        if (manifest.get(src["id"]) or {}).get("status") == "ok":
            continue
        PACED_IDS.add(src["id"])
        host = host_policy.canonical_host(src["url"])
        HOST_CONCURRENCY.setdefault(host, 1)
        HOST_DELAY[host] = max(HOST_DELAY.get(host, 0.0), PACED_DELAY)


try:  # vendor-literature hosts declare their politeness delay once, in registry/vendors.json
    import find_vendor
    HOST_DELAY.update(find_vendor.host_delays(find_vendor.load_vendors()))
except Exception as exc:  # a broken vendors.json fails the contracts gate; fetching stays usable
    print(f"vendors.json host delays not applied: {exc}", file=sys.stderr)


def apply_repository_hosts(hosts: dict[str, dict]) -> None:
    """University / institute repositories (find_repo, scripts/repo_config.py) are polite
    hosts: serial, paced at the robots Crawl-delay the config records, honest UA only, a per-run
    cap of about RUN_SECONDS of downloads. Stricter values already configured here win."""
    global POLITE_HOSTS
    for host, limits in hosts.items():
        HOST_CONCURRENCY[host] = 1
        HOST_DELAY[host] = max(HOST_DELAY.get(host, 0.0), float(limits["delay"]))
        HOST_UA[host] = HONEST_UA
        HOST_RUN_CAP[host] = min(HOST_RUN_CAP.get(host, int(limits["cap"])), int(limits["cap"]))
    POLITE_HOSTS = POLITE_HOSTS | frozenset(hosts)
    REPOSITORY_HOSTS.update(hosts)


# Hosts of every configured repository (enabled or not), and why they are unknown when the
# configuration could not be loaded. A `rep-` row is downloaded only from a host with these
# protections: with no usable configuration, or on any other host, it is DEFERRED (no request,
# no manifest change), never fetched with the default UA, concurrency and fallback clients.
REPOSITORY_HOSTS: set[str] = set()
# source (repo_<name>) -> that repository's reviewed hosts: a rep- row's download URL, every
# redirect hop and every robots.txt redirect stay on them (download_one -> Hops.hosts)
REPOSITORY_SOURCE_HOSTS: dict[str, frozenset[str]] = {}
REPOSITORY_CONFIG_ERROR = ""
REPOSITORY_PREFIX = "rep-"
try:  # repository hosts declare their politeness once, in registry/repositories.json
    import repo_config
    _repositories = repo_config.load_config()
    apply_repository_hosts(repo_config.loader_hosts(_repositories))
    REPOSITORY_SOURCE_HOSTS.update(repo_config.source_hosts(_repositories))
except Exception as exc:
    REPOSITORY_CONFIG_ERROR = f"{type(exc).__name__}: {exc}"[:200]
    if not isinstance(exc, FileNotFoundError):  # absent: a checkout without the find_repo vein
        print(f"repositories.json host settings not applied, rep- rows are deferred: {exc}",
              file=sys.stderr)


def repository_deferral(sid: str, url: str, source: str | None = None) -> str | None:
    """Why a `rep-` row must not be requested now, or None. With its source, the URL must be on
    THAT repository's reviewed hosts."""
    if not sid.startswith(REPOSITORY_PREFIX):
        return None
    if REPOSITORY_CONFIG_ERROR:
        return f"repository policy configuration unavailable ({REPOSITORY_CONFIG_ERROR})"
    host = host_policy.canonical_host(url)
    if host not in REPOSITORY_HOSTS:
        return f"{host} is not a host of a configured repository (registry/repositories.json)"
    if source is not None and host not in REPOSITORY_SOURCE_HOSTS.get(source, frozenset()):
        return (f"{host} is not a reviewed host of the repository of source {source} "
                "(registry/repositories.json)")
    return None


# Crossref venues (find_crossref, scripts/crossref_config.py; reviewed 2026-11-28): the hosts
# of every configured venue (enabled or not) are polite hosts with the protections of the
# repository hosts above — serial, paced at the configured crawl delay, honest UA only, a
# per-run cap of about RUN_SECONDS of downloads, a challenge opens the per-run circuit. A `crf-`
# row is downloaded only from the reviewed hosts of ITS venue (download URL, every redirect hop
# and every robots.txt redirect: download_one -> Hops.hosts) and is robots-checked on every hop
# (ROBOTS_CHECKED_PREFIXES). With no usable configuration, or on any other host, it is DEFERRED
# (no request, no manifest change).
CROSSREF_HOSTS: set[str] = set()
CROSSREF_SOURCE_HOSTS: dict[str, frozenset[str]] = {}
CROSSREF_CONFIG_ERROR = ""
CROSSREF_PREFIX = "crf-"


def apply_crossref_hosts(hosts: dict[str, dict]) -> None:
    global POLITE_HOSTS
    for host, limits in hosts.items():
        HOST_CONCURRENCY[host] = 1
        HOST_DELAY[host] = max(HOST_DELAY.get(host, 0.0), float(limits["delay"]))
        HOST_UA[host] = HONEST_UA
        HOST_RUN_CAP[host] = min(HOST_RUN_CAP.get(host, int(limits["cap"])), int(limits["cap"]))
    POLITE_HOSTS = POLITE_HOSTS | frozenset(hosts)
    CROSSREF_HOSTS.update(hosts)


try:  # venue hosts declare their politeness once, in registry/crossref_venues.json
    import crossref_config
    _venues = crossref_config.load_config()
    apply_crossref_hosts(crossref_config.loader_hosts(_venues))
    CROSSREF_SOURCE_HOSTS.update(crossref_config.source_hosts(_venues))
except Exception as exc:
    CROSSREF_CONFIG_ERROR = f"{type(exc).__name__}: {exc}"[:200]
    if not isinstance(exc, FileNotFoundError):  # absent: a checkout without the find_crossref vein
        print(f"crossref_venues.json host settings not applied, crf- rows are deferred: {exc}",
              file=sys.stderr)


def crossref_deferral(sid: str, url: str, source: str | None = None) -> str | None:
    """Why a `crf-` row must not be requested now, or None. With its source, the URL must be on
    THAT venue's reviewed hosts."""
    if not sid.startswith(CROSSREF_PREFIX):
        return None
    if CROSSREF_CONFIG_ERROR:
        return f"venue policy configuration unavailable ({CROSSREF_CONFIG_ERROR})"
    host = host_policy.canonical_host(url)
    if host not in CROSSREF_HOSTS:
        return f"{host} is not a host of a configured venue (registry/crossref_venues.json)"
    if source is not None and host not in CROSSREF_SOURCE_HOSTS.get(source, frozenset()):
        return (f"{host} is not a reviewed host of the venue of source {source} "
                "(registry/crossref_venues.json)")
    return None


def _version(package: str) -> str:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return "missing"


def _binary_version(name: str) -> str:
    if not shutil.which(name):
        return "missing"
    try:
        out = subprocess.run(
            [name, "-v"], capture_output=True, text=True, timeout=5,
        )
        line = (out.stdout or out.stderr).splitlines()[0]
        return line.strip().replace(";", ",")
    except Exception:
        return "unknown"


# Stored on newly extracted rows. Old rows remain valid and gain it only when re-extracted.
EXTRACTOR_VERSION = (
    f"build_corpus/3;pypdf={_version('pypdf')};beautifulsoup4={_version('beautifulsoup4')};"
    f"pdftotext={_binary_version('pdftotext')}"
)

_host_sems: dict[str, threading.BoundedSemaphore] = {}
_host_sems_lock = threading.Lock()
_host_last: dict[str, float] = {}  # the last reserved request START per host group
_host_next_lock = threading.Lock()
_tripped_hosts: dict[str, str] = {}
_tripped_lock = threading.Lock()


def _trip_host(host: str, why: str, force: bool = False) -> None:
    if host not in POLITE_HOSTS and not force:
        return
    with _tripped_lock:
        if host in _tripped_hosts:
            return
        _tripped_hosts[host] = why
    print(f"challenge circuit OPEN for {host}: {why}; skipping its remaining downloads this run",
          file=sys.stderr, flush=True)


def _tripped(host: str) -> str | None:
    with _tripped_lock:
        return _tripped_hosts.get(host)


def _check_fetch_backoff(url: str) -> None:
    if why := _tripped(pace_key(host_policy.canonical_host(url))):
        raise ChallengeRefused(f"challenge circuit open for {host_policy.canonical_host(url)} "
                               f"({why})", requested=False)
    if until := fetch_backoff.active(url, root=HERE):
        raise ChallengeRefused(
            f"HTTP 406 host cooldown for {host_policy.canonical_host(url)} until {until:.0f}",
            requested=False)


def _refuse_406(url: str, status: int | None, retry_after: str | None) -> None:
    if status != 406:
        return
    why = "HTTP 406 negotiation/refusal"
    _trip_host(pace_key(host_policy.canonical_host(url)), why, force=True)
    try:
        until = fetch_backoff.defer(url, retry_after, root=HERE)
        why += f"; host cooldown until {until:.0f}"
    except (OSError, RuntimeError, ValueError) as exc:
        # Still stop this run and preserve the transient verdict if scratch persistence fails.
        # Surface the failure in the manifest/log rather than turning it into a dead URL.
        why += f"; cooldown persistence failed: {exc}"
    raise ChallengeRefused(why, status=406)


@contextlib.contextmanager
def _robots_pace(url: str):
    """A robots.txt request of a programme row runs under its host group's semaphore (held
    through the transport) and clock. check_hop — and so this — runs before the document hop
    takes the same semaphore, never inside it: no nested acquisition."""
    host = pace_key(host_policy.canonical_host(url))
    hops = _current_hops()
    if hops is not None and hops.robots_checked:
        _pace_host(host)  # a robots.txt redirect host too: serial before its first semaphore
    with _host_sem(url):
        _wait_for_host(host)
        yield


def _robots_hop_allowed(url: str) -> bool:
    """Whether a robots.txt request (or a redirect of one) may go to this host: a reviewed
    programme host, or any host while the current download is a generic robots-checked row —
    for a repository row only that repository's reviewed hosts (suspended hosts are refused by
    robots_policy itself)."""
    hops = _current_hops()
    if hops is not None and hops.hosts is not None:
        return host_policy.canonical_host(url) in hops.hosts
    return compliance_common.reviewed_host(url) or (hops is not None and hops.robots_checked)


def _host_sem(url: str) -> threading.BoundedSemaphore:
    host = pace_key(host_policy.canonical_host(url))
    with _host_sems_lock:
        limit = HOST_CONCURRENCY.get(host, PER_HOST)
        return _host_sems.setdefault(host, threading.BoundedSemaphore(limit))


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def clean_text(s: str) -> str:
    """Drop lone surrogates etc. that pypdf sometimes emits — they crash write_text()."""
    return s.encode("utf-8", "replace").decode("utf-8")


def extract_text_plain(data: bytes) -> str:
    """Decode an already-human-readable text file (markdown / rst / txt) verbatim."""
    return data.decode("utf-8", "ignore").strip()


def extract_for(fmt: str, data: bytes) -> str:
    if fmt == "pdf":
        return extract_pdf(data)
    if fmt == "html":
        return extract_html(data)
    if fmt in TEXT_FORMATS:
        return extract_text_plain(data)
    if fmt in MARKUP_FORMATS:
        return MARKUP_FORMATS[fmt](extract_text_plain(data)).strip()
    if fmt in XML_FORMATS:
        return XML_FORMATS[fmt](data).strip()
    return ""


def extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for i, page in enumerate(reader.pages):
            try:
                parts.append(page.extract_text() or "")
            except Exception as e:  # keep going on a bad page
                parts.append(f"[page {i} extract error: {e}]")
        txt = "\n\n".join(parts).strip()
    except Exception:  # broken xref/trailer — pypdf can't even open it; poppler usually can
        txt = ""
    # pdftotext (poppler) rescues three pypdf failure classes: (a) legacy scans whose OCR text
    # layer has no space glyphs ("ThermalAnalysisofEffect...", 259 NBS docs wrongly pruned 07-09),
    # (b) CID-keyed CJK fonts where pypdf extracts NOTHING (413 Japanese NILIM PDFs, 07-10), and
    # (c) subset CJK fonts where pypdf extracts PLENTY of text but maps glyphs to WRONG codepoints
    # (2019 AIJ kouzou PDFs, 07-23: "⪏ⅆ⿕そCFT..." — never trips the length/glue checks). For (c)
    # the tell is a CJK-ish doc with a depressed alpha ratio; the arbiter is which extractor
    # yields more true-CJK chars.
    if shutil.which("pdftotext"):
        if len(txt) < 500 or _word_glued(txt):
            alt = _pdftotext(data)
            if len(alt) > max(len(txt), 400) and not _word_glued(alt):
                return alt
        else:
            head = txt[:20_000]
            cjk = len(quality.CJK.findall(head))
            alpha = sum(c.isalpha() for c in head) / max(len(head), 1)
            if cjk > 50 and alpha < 0.60:
                alt = _pdftotext(data)
                if len(quality.CJK.findall(alt[:20_000])) > cjk * 1.3:
                    return alt
    return txt


def _word_glued(t: str) -> bool:
    head = t[:20_000]
    if not head:
        return False
    if len(quality.CJK.findall(head)) / len(head) > 0.10:
        return False  # CJK scripts don't space-separate — that's not gluing
    return head.count(" ") / len(head) < 0.05  # spaced prose runs ~15-18%


def _pdftotext(data: bytes) -> str:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        out = subprocess.run(["pdftotext", f.name, "-"], capture_output=True, timeout=300)
    return out.stdout.decode("utf-8", "ignore").strip() if out.returncode == 0 else ""


def extract_html(data: bytes) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(data, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    # main content: MediaWiki first, then common doc-site (sphinx/readthedocs/mkdocs) containers, else body
    main = (soup.select_one("div.mw-parser-output") or soup.select_one("[role=main]")
            or soup.select_one("main") or soup.select_one("article")
            or soup.select_one("div.body") or soup.select_one("div.document")
            or soup.select_one(".md-content") or soup.select_one(".rst-content")
            or soup.body or soup)
    # MediaWiki citation markers are <sup class="reference">. A bare ".reference" also matched
    # every Sphinx hyperlink (<a class="reference internal">), silently deleting link text from
    # readthedocs pages ("See <Running a Project> for ..." -> "See for ...").
    drop = ("sup.reference", ".mw-editsection", "table.navbox", ".navbox",
            ".vertical-navbox", ".reflist", "#toc", ".toc",
            ".navigation-not-searchable", ".hatnote", ".ambox", "table.ambox",
            ".mbox-small", ".metadata", ".sistersitebox", ".shortdescription",
            ".noprint", ".mw-empty-elt", ".mw-jump-link", "#References",
            "#External_links", "#Further_reading", "#See_also",
            # doc-site chrome (sphinx / readthedocs / mkdocs):
            "nav", "header", "footer", ".sphinxsidebar", ".wy-nav-side",
            ".toctree-wrapper", ".headerlink", ".md-sidebar", ".md-header",
            ".md-footer", ".rst-footer-buttons", ".related", "#searchbox",
            ".breadcrumbs", ".wy-breadcrumbs", "[role=navigation]")
    for sel in drop:
        for t in main.select(sel):
            t.decompose()
    text = main.get_text("\n")
    out, blanks = [], 0
    for ln in (l.strip() for l in text.splitlines()):
        if ln:
            out.append(ln)
            blanks = 0
        else:
            blanks += 1
            if blanks <= 1:
                out.append("")
    return "\n".join(out).strip()


def load_entries(view) -> list[dict]:
    """Every registry entry, in the store's order (by id). The legacy loader read shard files in
    registry order; the store keeps no file order, so per-host caps now pick by id (see
    cap_per_host)."""
    out, cursor = [], None
    while True:
        page = view.scan(store.Table.ENTRIES, cursor=cursor, limit=store.MAX_PAGE)
        out.extend(page.rows)
        if page.next_cursor is None:
            return out
        cursor = page.next_cursor


def load_manifest(view) -> dict:
    """Every manifest row by id, in the legacy manifest order (which row serves as the
    extraction template for shared bytes depends on it)."""
    return {r["id"]: r for r in corpus_stats.iter_manifest(view)}


class Checkpoints:
    """The loader's manifest writes: every CHECKPOINT_EVERY recorded results become ONE short
    store transaction (upsert_manifest of exactly the rows recorded since the previous one), named
    ckpt-0001, ckpt-0002, ... within the step — "<round>.fetch.ckpt-NNNN" through the round's
    broker — so an interrupted run loses fewer than CHECKPOINT_EVERY results and a lost reply
    can be retried exactly. Nothing is written when nothing was recorded.

    `before_commit(rows)` runs just before the transaction that records `rows`, and
    `after_commit(rows)` once it has committed: the loader records its release intent in the
    first and releases the rows' raw originals in the second, never before they are durable."""

    def __init__(self, session, prefix: str = "ckpt", after_commit=None, before_commit=None):
        self.session, self.prefix = session, prefix
        self.pending: dict[str, dict] = {}
        self.count = 0
        self.after_commit, self.before_commit = after_commit, before_commit

    def record(self, rec: dict) -> None:
        self.pending[rec["id"]] = rec

    def flush(self) -> None:
        if not self.pending:
            return
        # Immutable copies, as single-line text: a fetched value (a redirect Location decoded as
        # latin-1, an exception message) can hold U+0085 / U+2028 / U+2029, which json.dumps
        # writes raw and the store's line-based manifest shard index splits on (2026-10-12: one
        # such row failed the checkpoint and rolled the whole round back, every round).
        rows = [registry.single_line(json.loads(json.dumps(r))) for r in self.pending.values()]
        self.count += 1
        if self.before_commit is not None:
            self.before_commit(rows)
        with self.session.batch(f"{self.prefix}-{self.count:04d}") as b:
            # Rights changed at fetch time. Keep the recipe and payload classification in the
            # SAME checkpoint so lint and future restores cannot inherit the old copy's grant.
            changed = [r for r in rows if r.get("redirect_rights") or r.get("payload_rights")]
            if changed:
                entries = self.session.view.get_entries([r["id"] for r in changed])
                updates = []
                for r in changed:
                    entry = dict(entries[r["id"]])
                    for key in REDIRECT_RIGHTS_FIELDS:
                        entry.pop(key, None)
                        if key in r:
                            entry[key] = r[key]
                    updates.append(entry)
                b.upsert_entries(updates)
            b.upsert_manifest(rows)
        self.pending.clear()
        if self.after_commit is not None:
            self.after_commit(rows)


def is_spool_path(rel) -> bool:
    """Whether `rel` is a safe repository-relative path of a file below raw/ (the only place a
    raw original is ever deleted from)."""
    if not isinstance(rel, str) or not rel or os.path.isabs(rel):
        return False
    parts = Path(rel).parts
    return len(parts) >= 2 and parts[0] == RAW.name and ".." not in parts


def text_verdict(path: Path, expected_sha256: str | None = None, *, source: str | None = None,
                 durable: bool = False) -> tuple[str | None, str | None]:
    """Judge the extracted text at `path`: (sha256 of its bytes, None) when it is a regular file
    that opens with the loader's provenance header, has a non-empty body, names `source` (the
    row's url) on its header's `source:` line when `source` is given, and — when
    `expected_sha256` is given — hashes to it; else (sha256 or None, the reason it fails).
    `durable`: also fsync the file, so the verdict holds across a power loss; a failing fsync
    is not a verdict, it RAISES OSError (the caller must stop before it deletes anything). Never
    follows a symbolic link. Everything is judged from the one opened file. This is the one rule for
    "this document's text is held" wherever a raw original is about to be deleted (row_text_verdict:
    release_raw, scripts/purge_raw.py)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, "text file missing"
    except OSError as exc:  # ELOOP: a symbolic link
        return None, f"text unreadable: {exc.strerror or exc}"
    try:
        try:
            got, why = _judge_text(fd, expected_sha256, source)
        except OSError as exc:
            return None, f"text unreadable: {exc.strerror or exc}"
        if why is None and durable:
            # NOT a verdict: a text that cannot be made durable must stop the caller before it
            # deletes anything, so this OSError propagates (the descriptor is still closed)
            os.fsync(fd)
        return got, why
    finally:
        os.close(fd)


def _judge_text(fd: int, expected_sha256: str | None, source: str | None
                ) -> tuple[str | None, str | None]:
    """text_verdict's reading half: (sha256, reason or None) of the open file `fd`."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        return None, "text is not a regular file"
    if info.st_size <= 0:
        return None, "text file empty"
    digest = hashlib.sha256()
    head, header, body_seen = b"", None, False
    while chunk := os.read(fd, 1 << 20):
        digest.update(chunk)
        if header is None and head is not None:
            head += chunk
            cut = head.find(TEXT_HEADER_END)
            if cut >= 0:
                header = head[:cut + 1]
                body_seen = bool(head[cut + len(TEXT_HEADER_END):].strip())
                head = None
            elif len(head) >= TEXT_HEADER_PROBE:
                head = None  # no header rule within the probe
        elif header is not None and not body_seen:
            body_seen = bool(chunk.strip())
    got = digest.hexdigest()
    if header is None or not header.startswith(b"# ") or b"\nsource: " not in header:
        return got, "text has no provenance header"
    if not body_seen:
        return got, "text has an empty body"
    if source is not None and (b"source: " + source.encode()) not in header.split(b"\n"):
        return got, "text header names another source than the row url"
    if expected_sha256 and got != expected_sha256:
        return got, "text does not hash to text_sha256"
    return got, None


def row_text_verdict(root: Path, row: dict, *, durable: bool = False
                     ) -> tuple[str | None, str | None]:
    """text_verdict of the text payload a manifest row claims, checked against that row: its
    url on the header's source line and its text_sha256 when it records one. The verifier the
    loader and scripts/purge_raw.py share: a text file of another document never passes, also
    for a legacy row without a recorded hash."""
    text_rel, url, sha = row.get("text_path"), row.get("url"), row.get("text_sha256")
    if not isinstance(text_rel, str) or not text_rel or os.path.isabs(text_rel) \
            or ".." in Path(text_rel).parts:
        return None, "text path is not a safe relative path"
    if not isinstance(url, str) or not url:
        return None, "row has no url to check the text header against"
    return text_verdict(Path(root) / text_rel, sha if isinstance(sha, str) and sha else None,
                        source=url, durable=durable)


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def release_raw(rows, root: Path | None = None) -> int:
    """Delete the raw original of every row in `rows` whose extracted text is held (operator
    decision 2026-11-27: raw originals are not stored). Call it only AFTER the manifest
    transaction that records these rows has committed. Returns the number of files deleted.

    Order, per row: the text is read back and must verify (row_text_verdict: a regular file, the
    provenance header naming the row's url, a non-empty body, and the row's text_sha256 when it
    records one); the text file and then its directory are fsynced; only then is the raw file
    unlinked. So a crash at any point leaves the raw file or a durable, verified text, never
    neither. Idempotent: a raw file that is already gone is skipped. A run killed before the
    unlink is completed by the next load from the release intent its checkpoint recorded
    (note_release, settle_spool), or by scripts/purge_raw.py.

    A document that yielded no text keeps its raw file (its only payload; --reextract can still
    read it, and the pruner removes it with the row). A raw path that is not a regular file below
    raw/ is never touched. The row is not changed: raw_path, sha256 and bytes stay as the record
    of what was fetched; they do not say the bytes are held.

    File authority only. A versioned staged run (ACCESS) writes its raw bytes as an immutable
    version that its artifact gate must still read; nothing is released there."""
    if ACCESS is not None:
        return 0
    root = HERE if root is None else Path(root)
    verified: list[Path] = []
    text_dirs: set[Path] = set()
    for row in rows:
        raw_rel, text_rel = row.get("raw_path"), row.get("text_path")
        if row.get("status") != "ok" or not text_rel or not is_spool_path(raw_rel):
            continue
        raw = root / raw_rel
        try:
            if not stat.S_ISREG(os.lstat(raw).st_mode):
                continue  # a link or special file is never unlinked here
        except OSError:
            continue  # already released
        text = root / text_rel
        _, why = row_text_verdict(root, row, durable=True)
        if why is not None:
            if why != "text file missing":
                print(f"  raw original kept: {row.get('id')}: {why}", flush=True)
            continue  # no verified text held: the raw file is the only payload, keep it
        verified.append(raw)
        text_dirs.add(text.parent)
    for directory in text_dirs:
        fsync_dir(directory)  # the text files' names are durable before any raw file goes
    released = 0
    for raw in verified:
        try:
            raw.unlink()
            released += 1
        except FileNotFoundError:
            pass
    return released


# --- release intents: what a load may complete for an interrupted one ------------------------------
#
# A load deletes raw files in exactly one situation: the rows it has just committed. If it is
# killed between that commit and the unlink, the files stay. The NEXT load must be able to finish
# the job, but it must never treat "a raw file whose text is held" as its own debris: that also
# describes every original of a machine that fetched under the old policy, or the rest of a
# partial purge — and deleting those is scripts/purge_raw.py's job, with a per-file record, never
# a side effect of a load. So a load records its INTENT durably before the commit — the exact
# revision of each row the transaction is about to record (id, raw path and sha256, text path
# and sha256) — retires it once that row's file is released, and a later load settles a
# surviving intent only when the manifest row of that document IS that revision: proof that the
# transaction committed. A refresh whose checkpoint failed leaves the previous row, which is a
# different revision, so its new raw file is never deleted on the strength of the old row.

def release_intents() -> Path:
    return HERE / "workspace" / "raw-release-pending.jsonl"  # == ops.WORKSPACE; tests move HERE


INTENT_FIELDS = ("id", "raw_path", "sha256", "text_path", "text_sha256")


def _intent_of(row: dict) -> dict | None:
    """The revision of `row` a release would act on, or None when it is not releasable: an ok
    row with a path below raw/, a text claim and BOTH identities (what it fetched, what it
    extracted)."""
    if row.get("status") != "ok" or not is_spool_path(row.get("raw_path")):
        return None
    intent = {k: row.get(k) for k in INTENT_FIELDS}
    return intent if all(isinstance(v, str) and v for v in intent.values()) else None


def _read_intents() -> list[dict]:
    path = release_intents()
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            intent = json.loads(line)
        except ValueError:
            continue  # a torn last line: the write it belonged to never reached its commit
        if isinstance(intent, dict) and all(isinstance(intent.get(k), str) and intent.get(k)
                                            for k in INTENT_FIELDS):
            out.append({k: intent[k] for k in INTENT_FIELDS})
    return out


def note_release(rows) -> None:
    """Durably record, BEFORE their manifest transaction commits, the revisions of `rows` whose
    raw originals the commit will make releasable: one JSON line each (id, raw path and sha256,
    text path and sha256). File authority only."""
    if ACCESS is not None:
        return
    intents = [i for i in map(_intent_of, rows) if i is not None]
    if not intents:
        return
    path = release_intents()
    created = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write("".join(json.dumps(i, ensure_ascii=False, sort_keys=True) + "\n"
                        for i in intents))
        f.flush()
        os.fsync(f.fileno())
    if created:
        fsync_dir(path.parent)


def retire_intents(ids) -> None:
    """Drop the intents of the documents `ids`: each one has been acted on (released, or kept
    with its reason). Intents of other documents stay for the load that settles them."""
    if ACCESS is not None:
        return
    ids = set(ids)
    _replace_intents([i for i in _read_intents() if i["id"] not in ids])


def _replace_intents(keep: list[dict]) -> None:
    path = release_intents()
    if keep:
        ops.atomic_write_text(path, "".join(json.dumps(i, ensure_ascii=False, sort_keys=True)
                                            + "\n" for i in keep))
    else:
        path.unlink(missing_ok=True)


def released_after_commit(rows) -> int:
    """Checkpoints.after_commit: release the committed rows' raw originals, then retire the
    intents that covered exactly these rows."""
    released = release_raw(rows)
    retire_intents(r["id"] for r in rows)
    return released


# How many files a load counts under raw/ to report what stays there (a report, never a deletion).
SPOOL_REPORT_MAX = 5000


def settle_spool(manifest: dict) -> set[str]:
    """Complete what an interrupted load could not: release the raw original of every surviving
    release intent (note_release) whose transaction demonstrably committed — the manifest row of
    that document IS the intended revision (same raw path and sha256, same text path and
    sha256) — and whose text verifies. An intent whose row is absent or is another revision (a
    refresh whose checkpoint failed leaves the PREVIOUS row) releases nothing: its raw file
    stays and is reported. Return the ids whose PREVIOUS ok row could mistake these files for
    its own. Keep their intents until a replacement commits, including across filtered loads
    and interrupted retries. Absent and failed rows already retry without a marker.
    Nothing else under raw/ is deleted here. File authority only."""
    retry = set()
    if ACCESS is not None:
        return retry
    # A retry interrupted after note_release can leave two revisions for one id. Only
    # the last write can describe the files now at its paths.
    intents = {i["id"]: i for i in _read_intents()}
    if intents or release_intents().exists():
        rows = []
        for sid, intent in intents.items():
            row = manifest.get(sid)
            if row is not None and _intent_of(row) == intent:
                rows.append(row)
            elif row is not None and row.get("status") == "ok":
                retry.add(sid)
        released = release_raw(rows, root=RAW.parent)
        _replace_intents([i for sid, i in intents.items() if sid in retry])
        if released:
            print(f"raw spool: released {released} raw originals an interrupted load left "
                  "behind (their rows are committed and their text is held)")
        if len(intents) > len(rows):
            print(f"raw spool: {len(intents) - len(rows)} release intents name a revision "
                  "that was never committed; their raw files stay")
    if not RAW.is_dir():
        return retry
    count = 0
    for _dirpath, _dirs, files in os.walk(RAW):
        count += len(files)
        if count > SPOOL_REPORT_MAX:
            break
    if count:
        more = "more than " if count > SPOOL_REPORT_MAX else ""
        print(f"raw spool: {more}{min(count, SPOOL_REPORT_MAX):,} files stay under {RAW.name}/ "
              "(documents without extracted text, leftovers no row claims, or originals of an "
              "earlier policy); a load never deletes them — scripts/purge_raw.py lists and "
              "settles them")
    return retry


def drop_empty_spool() -> None:
    """Remove the directories a load left empty under raw/, and raw/ itself when nothing is
    held there (it is recreated on the next download). Called when no download is in flight."""
    if ACCESS is not None or not RAW.is_dir():
        return
    for dirpath, _dirs, _files in os.walk(RAW, topdown=False):
        try:
            os.rmdir(dirpath)  # only an empty directory goes
        except OSError:
            pass


CHECKPOINT_EVERY = 25
# Rows whose RIGHTS were decided at fetch time (a redirect to another copy: redirect_rights; a
# payload-bound licence decision: payload_rights) change their registry entry in the same
# transaction as their manifest row, and the file store answers an entry lookup or update by
# loading the WHOLE registry: minutes at 1.8M entries (measured 2026-11-28: 445 s for each
# such checkpoint, ten of them in one round = 74 of the fetch step's 80 minutes). They are
# therefore collected in their own checkpoint sequence ("rights-NNNN") and committed together,
# once this many wait and at the end of the run: one registry load per run instead of one per
# 25 documents. An interrupted run loses at most these rows; they are fetched again.
RIGHTS_CHECKPOINT_EVERY = 200
# Rows per --reextract transaction (bounded, in manifest shard order).
REEXTRACT_BATCH_ROWS = 5_000


# The EC download module's own second hop: a JS location (until 2026) or a meta refresh (verified
# 2026-10-12), always inside the same module path on ec.europa.eu / www.ec.europa.eu.
EC_NEXT_HOP = re.compile(
    r"""(?:window\.location=|http-equiv="refresh"\s+content="0;\s*url=)['"]?"""
    r"""(https://(?:www\.)?ec\.europa\.eu/research/participants/documents/downloadPublic"""
    r"""[^'"<>\s]*)""")


def _fetch_ec_deliverable(url: str) -> requests.Response:
    """EC 'Documents download module' (Horizon project deliverables, eud- ids): the stable public
    URL returns an interstitial ("the requested document is being prepared for download") that
    sends the browser on to a session-bound tokenized URL of the same module, by a JS location
    or a meta refresh. Follow that one hop with the same cookie jar to get the actual PDF."""
    with requests.Session() as s:
        s.headers.update({"User-Agent": HONEST_UA})
        first = _get_hops(url, "pdf", session=s)
        if not (_header(first, "content-type") or "").startswith("text/html"):
            return first
        m = EC_NEXT_HOP.search(first.text)
        if not m:
            return first
        return _get_hops(m.group(1), "pdf", session=s)


def _fetch_publications_gc_ca(url: str) -> requests.Response:
    """Fetch archived Government of Canada PDFs.

    publications.gc.ca redirects older documents to a bilingual archive notice.  Continuing to
    the publication requires the notice's session cookie and Referer; a stateless retry receives
    the notice forever and fails the PDF magic-byte check.
    """
    with requests.Session() as s:
        s.headers.update({"User-Agent": UA, "Accept": ACCEPT})
        first = _get_hops(url, "pdf", session=s)
        if first.content.startswith(b"%PDF-"):
            return first
        if "/site/archivee-archived.html" not in first.url:
            return first
        return _get_hops(url, "pdf", session=s, headers={"Referer": first.url})


def _new_record(src: dict) -> tuple[dict, str]:
    sid = src["id"]
    fmt = src.get("format", "pdf")
    source = src.get("source", "misc")
    ext = {"pdf": "pdf", "html": "html", "jats": "xml"}.get(
        fmt, fmt if fmt in TEXT_FORMATS or fmt in MARKUP_FORMATS else "bin")
    rec = {
        "id": sid, "title": src.get("title", sid), "url": src["url"],
        "source": source, "license": src.get("license", "unknown"),
        "topic": src.get("topic", "misc"), "format": fmt,
        "status": "failed", "http_status": None, "sha256": None, "bytes": 0,
        "raw_path": None, "text_path": None, "text_chars": 0,
        # corpus_path / corpus_chars are written by the next stage (clean_corpus.py), not here.
        "corpus_path": None, "corpus_chars": 0,
        "error": None, "fetched_at": None,
    }
    for key in registry.OPTIONAL_FIELDS:
        if src.get(key) not in (None, ""):
            rec[key] = src[key]
    return rec, ext


def _wait_for_host(host: str) -> None:
    """Reserve this host's next request start: max(now, previous start + the delay that applies
    NOW) — a delay raised meanwhile (a robots Crawl-delay learnt between two requests) is honoured
    against the previous actual start, not the delay that was in force when it was reserved."""
    delay = HOST_DELAY.get(host) or 0.0
    with _host_next_lock:
        last = _host_last.get(host)
        start = time.monotonic() if last is None else max(time.monotonic(), last + delay)
        _host_last[host] = start
    if (wait := start - time.monotonic()) > 0:
        time.sleep(wait)


def is_challenge(status: int, body: bytes, fmt: str) -> bool:
    """A polite host's refusal/captcha: challenge status, or a captcha page served as 200 —
    for a PDF row any HTML-ish challenge body, for an HTML/text row only unambiguous challenge
    markers in the head of the page (prose may mention "challenge")."""
    if status in CHALLENGE_STATUSES:
        return True
    if status != 200:
        return False
    if fmt == "pdf":
        return not body.startswith(b"%PDF-") and bool(CHALLENGE_BODY.search(body[:4000]))
    return bool(HTML_CHALLENGE_BODY.search(body[:4000]))


ACCESS_PAGE = re.compile(
    rb"<input\b[^>]*\btype\s*=\s*['\"]?password\b|"
    rb"<title[^>]*>\s*(?:log\s*in|sign\s*in|authentication required|"
    rb"purchase access|subscribe to (?:read|access)|payment required)\b", re.I)
REDIRECT_RIGHTS_FIELDS = ("license", "license_url", "license_evidence", "rights_verified_at",
                         "selected_version")


def check_access_response(url: str, status: int, body: bytes, fmt: str) -> None:
    """Newly reachable changed-copy responses must not turn access barriers into content.
    Explicit barriers stop before fallback; PDF signature checking still rejects landing pages.
    The existing behaviour for proven same-copy routes is unchanged."""
    hops = _current_hops()
    if hops is None or not hops.copy_changed:
        return
    if status in {401, 402, 403} or is_challenge(status, body, fmt) or (
            not body.startswith(b"%PDF-") and ACCESS_PAGE.search(body[:16000])):
        raise AccessPage(url, status)


def classify_redirect(rec: dict, hops: Hops) -> None:
    """Bind the unresolved rights decision to these bytes, retaining the origin's evidence."""
    original = {k: rec.pop(k) for k in REDIRECT_RIGHTS_FIELDS if k in rec}
    # A later restoration starts from the already reclassified recipe. Preserve the initial
    # evidence without recursively quoting our own prior decision on every fetch.
    prior = original.get("license_evidence", "")
    if original.get("license") == "unverified" and prior.startswith("redirect:"):
        try:
            initial = json.loads(prior.split("; original evidence: ", 1)[1])
            if isinstance(initial, dict) and "license" in initial:
                original = initial
        except (IndexError, ValueError):
            pass
    rec["redirect_rights"] = {"reason": "redirect", "original": original,
                              "payload_sha256": rec["sha256"]}
    rec["license"] = "unverified"
    rec["license_evidence"] = (
        f"redirect: rights of requested copy {hops.origin} do not transfer to "
        f"{hops.chain[-1]}; payload sha256={rec['sha256']}; original evidence: "
        + json.dumps(original, ensure_ascii=False, sort_keys=True))
    rec["rights_verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Rights bound to the fetched PAYLOAD (Codex decision 2026-11-28, find_europepmc). A `jats`
# article states its own licence in <permissions>; the finder's licence is only what a search
# record said about it. Before a Creative Commons tag is kept, the loader reads the fetched XML
# (jats_text.rights_statements: every <license> element of the article's own permissions):
#   * ONLY machine-readable evidence establishes a licence: the elements' xlink:href and
#     <license_ref> values. ALL of them, across ALL elements, must be canonical Creative Commons
#     URLs of ONE licence in ONE version (licenses.cc_exact). An article with a licence
#     paragraph but no machine-readable licence is `unverified`, whatever the paragraph says;
#   * the licence paragraphs can only VETO that candidate, and they fail closed: every sentence
#     of every element must be a reviewed, complete publisher sentence for exactly that licence
#     (jats_text.LICENCE_SENTENCES). A condition, a denial, another licence, or simply a
#     wording nobody reviewed makes the row `unverified`;
#   * the text of sub-articles, responses, figures and tables is extracted with the article:
#     a component that carries permissions of its own (another licence, a copyright line for a
#     reproduced table) must state exactly the article's licence, or the whole document is
#     `unverified`. A component can veto, never establish, the licence;
#   * the payload licence is kept only when the discovery record named the same licence or
#     none; otherwise the row is `unverified`.
# Collection never depends on it. The decision, the URL with its version and the payload hash go
# on the row (license, license_url, license_evidence, rights_verified_at, payload_rights) and,
# in the same checkpoint, into the registry entry (Checkpoints.flush), like a redirect's.
PAYLOAD_RIGHTS_FORMATS = frozenset({"jats"})
PAYLOAD_EVIDENCE = "; discovery evidence: "


def payload_licence(data: bytes) -> tuple[str | None, str | None, str]:
    """(exact licence tag, its URL, how it was read) of a JATS payload; (None, None, why)."""
    try:
        rights = jats_text.rights_statements(data)
    except jats_text.NotJats as exc:
        return None, None, f"the article XML could not be read ({str(exc)[:80]})"
    statements = rights["article"]
    if not statements:
        return None, None, "the article has no <license> element"
    structured = [url for statement in statements for url in statement["structured"]]
    if not structured:
        return None, None, ("the article states no machine-readable licence (no xlink:href on "
                            "<license>, no <license_ref>); a licence paragraph alone is not "
                            "evidence")
    tag, url = licenses.cc_exact(structured)
    if tag is None:
        return None, None, ("the machine-readable licence values are not one canonical Creative "
                            f"Commons licence and version: {' '.join(structured)[:240]}")
    for statement in statements:
        if (sentence := jats_text.unreviewed_sentence(statement["sentences"], url)) is not None:
            return None, None, (f"a licence paragraph sentence is not a reviewed publisher text "
                                f"for {tag}: {sentence[:200]}")
    # Text of sub-articles, responses, figures and tables is extracted with the article, so a
    # component that states rights of its own must state exactly the article's licence; it
    # can take the classification away, never establish it.
    for component in rights["components"]:
        where, own = component["where"], component["statements"]
        if not own:
            if component["copyright"]:
                return None, None, (f"a rendered component (<{where}>) carries its own copyright "
                                    f"statement and no licence: {component['copyright'][0][:160]}")
            continue
        values = [value for statement in own for value in statement["structured"]]
        if not values or licenses.cc_exact([url, *values])[0] is None:
            return None, None, (f"a rendered component (<{where}>) states rights of its own that "
                                f"are not the article's licence {url}: "
                                f"{' '.join(values)[:200] or 'no machine-readable licence'}")
        for statement in own:
            if (sentence := jats_text.unreviewed_sentence(statement["sentences"], url)) is not None:
                return None, None, (f"a licence paragraph sentence of a rendered component "
                                    f"(<{where}>) is not a reviewed publisher text for {tag}: "
                                    f"{sentence[:200]}")
    return tag, url, ("the <license> element's machine-readable URL; every sentence of the "
                      "licence paragraphs is a reviewed publisher text for it")


def classify_payload_rights(rec: dict, data: bytes) -> None:
    """Bind the row's rights to these bytes (see the block comment above)."""
    original = {k: rec[k] for k in REDIRECT_RIGHTS_FIELDS if k in rec}
    # A later restoration starts from the already classified recipe: decide again from the
    # discovery evidence, never from our own earlier decision.
    prior = original.get("license_evidence", "")
    if prior.startswith("payload:") and PAYLOAD_EVIDENCE in prior:
        try:
            initial = json.loads(prior.split(PAYLOAD_EVIDENCE, 1)[1])
            if isinstance(initial, dict) and "license" in initial:
                original = initial
        except ValueError:
            pass
    discovered = original.get("license")
    tag, url, how = payload_licence(data)
    for key in REDIRECT_RIGHTS_FIELDS:
        rec.pop(key, None)
    if tag and discovered in (tag, "unverified", None):
        rec["license"], rec["license_url"] = tag, url
        verdict = f"{how} states {url}"
    elif tag:
        rec["license"] = "unverified"
        verdict = (f"conflict: {how} states {url} ({tag}) but the discovery record said "
                   f"{discovered}")
    else:
        rec["license"] = "unverified"
        verdict = f"no verifiable licence: {how}"
    rec["payload_rights"] = {"reason": "jats-license", "original": original,
                             "payload_sha256": rec["sha256"], "licence": tag, "url": url}
    rec["license_evidence"] = (f"payload: {verdict}; payload sha256={rec['sha256']}"
                               + PAYLOAD_EVIDENCE
                               + json.dumps(original, ensure_ascii=False, sort_keys=True))
    rec["rights_verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_capped(resp, max_bytes: int, hops: "Hops | None" = None, guard=None) -> None:
    """Materialise a streamed response's decoded body, refusing it past `max_bytes` or past the
    chain's DOCUMENT_DEADLINE, and charging every chunk to the programme byte budget."""
    declared = _header(resp, "content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        resp.close()
        raise TooLarge(f"declared {declared} bytes exceeds the {max_bytes}-byte cap")
    import stream_guard

    # a watchdog enforces the deadline even when a trickling stream keeps one read blocked
    deadline = (hops.started if hops is not None else time.monotonic()) + DOCUMENT_DEADLINE
    try:
        stream_guard.read_body(
            resp, max_bytes=max_bytes, deadline=deadline, chunk=READ_CHUNK, guard=guard,
            on_chunk=(lambda n: PROGRAMME.charge(hops.sid, n)) if hops is not None else None)
    except stream_guard.BodyTooLarge as exc:
        raise TooLarge(str(exc)) from exc
    except stream_guard.DeadlineExceeded as exc:
        raise DeadlineExceeded(f"{DOCUMENT_DEADLINE:.0f} s document deadline: {exc}") from exc


def download_one(src: dict) -> dict:
    """Download and persist original bytes; every hop holds its own host slot (see _get_hops)."""
    rec, ext = _new_record(src)
    sid = rec["id"]
    fmt = rec["format"]
    source = rec["source"]
    url = src["url"]
    host = host_policy.canonical_host(url)
    programme = is_programme_row(sid)
    if why := repository_deferral(sid, url, source) or crossref_deferral(sid, url, source):
        rec["_deferred"] = why
        return rec
    if programme and not PROGRAMME.admit(sid):
        rec["_deferred"] = "programme budget (bytes/time) spent this run"
        return rec
    hops = Hops(url, source in COPY_BOUND_SOURCES, paced=sid in PACED_IDS or programme,
                robots=programme, robots_checked=is_robots_checked_row(sid),
                max_bytes=(ESEF_MAX_BYTES if sid.startswith("esf-") else PROGRAMME_MAX_BYTES)
                if programme else None, sid=sid)
    if sid.startswith(REPOSITORY_PREFIX):
        hops.hosts = REPOSITORY_SOURCE_HOSTS.get(source, frozenset())
    if sid.startswith(CROSSREF_PREFIX):
        hops.hosts = CROSSREF_SOURCE_HOSTS.get(source, frozenset())
    _hops.value = hops
    try:
        if "ec.europa.eu/research/participants/documents/downloadPublic" in url:
            data = _fetch_with_fallback(url, fmt, rec, _fetch_ec_deliverable(url))
        elif (host.removeprefix("www.") == "publications.gc.ca"
              and "/collections/" in urlparse(url).path):
            data = _fetch_with_fallback(url, fmt, rec, _fetch_publications_gc_ca(url))
        else:
            data = _fetch_with_fallback(url, fmt, rec)
        if compliance_common.snapshot_matches(src, data) is False:
            # upstream serves only the CURRENT consolidation: a held or restoring snapshot keeps
            # its manifest row and bytes untouched (deferred); a never-held one is superseded
            if sid in HELD_OK_IDS:
                rec["_deferred"] = ("snapshot version no longer served upstream; the held "
                                    "provenance and bytes are kept")
                _cool(sid)  # do not spend the next rounds' allocation on it again
            else:
                rec["error"] = (f"snapshot-superseded: upstream no longer serves "
                                f"{compliance_common.snapshot_token(src['url'])}")
            return rec
        if fmt == "pdf" and not data.startswith(b"%PDF-"):
            # a 200 that isn't a PDF is a WAF interstitial / captcha / error page — without this
            # check it lands in the corpus as an ok row with 0 text chars (IBPSA sgcaptcha, 07-09)
            rec["error"] = f"not-a-pdf (got {data[:12]!r})"
            if rec["http_status"] in RECOVERABLE_STATUSES:
                rec["transient"] = True  # a 202/429/503 interstitial, not a fake PDF
            return rec
        if fmt == "jats" and not jats_text.looks_like_jats(data):
            # a 200 that is not an <article> is an error / challenge page or a service fault:
            # without this check it would become an ok row with no text
            rec["error"] = f"not-jats (got {data[:12]!r})"
            if rec["http_status"] in RECOVERABLE_STATUSES:
                rec["transient"] = True
            return rec
        rec["sha256"] = sha256_bytes(data)
        rec["bytes"] = len(data)
        if fmt in PAYLOAD_RIGHTS_FORMATS:
            classify_payload_rights(rec, data)

        raw_dir = RAW / source
        raw_path = raw_dir / f"{sid}.{ext}"
        access = ACCESS
        if access is not None:
            # an immutable version; raw_path stays the logical name the row always carried
            art = access.local.put_bytes("raw", data)
            rec["raw_path"] = str(raw_path.relative_to(HERE))
            rec["_raw_file"] = str(access.local.path("raw", art.sha256))
            rec["_root"] = str(HERE)
            rec["_text_dir"] = str(TEXT)
            rec["_versions"] = str(access.root)
            return rec
        raw_dir.mkdir(parents=True, exist_ok=True)
        target = raw_path
        if sid in HELD_OK_IDS:
            # a refresh or restoration of a HELD programme document: stage the new bytes; they
            # become the raw file only after extraction succeeds (settle_held), never before —
            # a failed restoration must not leave bytes that disagree with the kept provenance
            target = raw_path.with_name(raw_path.name + ".incoming")
            rec["_incoming"], rec["_final_raw"] = str(target), str(raw_path)
        target.write_bytes(data)
        rec["raw_path"] = str(raw_path.relative_to(HERE))
        # Absolute process-local paths are removed by extract_downloaded before the row can reach
        # the manifest. Carrying them makes the extraction stage safe under both fork and spawn.
        rec["_raw_file"] = str(target)
        rec["_root"] = str(HERE)
        rec["_text_dir"] = str(TEXT)
    except HostSuspended as e:
        rec["error"] = str(e)
        rec["transient"] = True
        rec["_not_requested"] = True  # the suspended host was never asked: no retry ageing
        rec["suspended_redirect"] = {"host": e.host, "url": e.url,
                                     "decided_at": e.rule.get("decided_at")}
        rec["refused_hop"] = e.url
    except CopyChanged as e:
        rec["error"] = str(e)  # conflicting identity, not uncertain rights
        rec["refused_hop"] = e.url
    except (AccessRefused, RobotsRefused, RouteRefused) as e:
        rec["error"] = str(e)  # policy: robots.txt or an unreviewed route (never requested)
        rec["refused_hop"] = e.url
    except AccessPage as e:
        rec["error"] = str(e)
        rec["http_status"] = e.status
        if e.status in RECOVERABLE_STATUSES:
            rec["transient"] = True
    except TooLarge as e:
        rec["error"] = f"too-large: {e}"
    except BudgetExceeded as e:
        rec["_deferred"] = str(e)  # not judged: no manifest row, handed to the pruner
    except DeadlineExceeded as e:
        rec["error"] = f"deadline: {e}"
        rec["transient"] = True  # slow now is not bad forever: retried by later rounds
    except ChallengeRefused as e:
        rec["error"] = str(e)
        rec["transient"] = True
        if e.status is not None:
            rec["http_status"] = e.status
        if not e.requested:
            rec["_not_requested"] = True
    except Exception as e:
        rec["error"] = str(e)
        if isinstance(e, (requests.Timeout, requests.ConnectionError)):
            rec["error"] = f"network: {e}"
        if (recoverable_failure(e, rec.get("http_status"))
                or rec.get("http_status") in HOST_RECOVERABLE_STATUSES.get(pace_key(host), ())):
            rec["transient"] = True
    finally:
        _hops.value = None
        if rec.get("raw_path") and hops.copy_changed:
            classify_redirect(rec, hops)
        if len(hops.chain) > 1 or rec.get("refused_hop"):
            rec["redirect_chain"] = list(hops.chain)  # the hops actually requested
            if hops.chain:
                rec["final_url"] = hops.chain[-1]
    return rec


# Recoverable failures on ANY host: the discovery cursor has usually advanced already, so these
# rows are kept and retried (prune_corpus.retry_pending) instead of being pruned. Hard failures
# (404/410, fake PDFs, non-polite 403s, TLS errors) and DNS failures (which have their own
# repeated-evidence blocklist rule in prune_corpus) keep today's behaviour.
RECOVERABLE_STATUSES = frozenset({202, 406, 429, 503})
# Statuses that are a passing fault on ONE host only. archive.org's storage nodes answer an
# intermittent HTTP 500 for files that exist (measured 2026-10-12 on Building Technology Heritage
# Library OCR texts: 3 of 30 answered 500, one of them 200 minutes later). A hard failure would
# blocklist the URL; as transient it is retried by later rounds within the usual retry bounds.
HOST_RECOVERABLE_STATUSES: dict[str, frozenset[int]] = {"archive.org": frozenset({500})}


def recoverable_failure(exc: BaseException, status: int | None) -> bool:
    if status in RECOVERABLE_STATUSES:
        return True
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    if isinstance(exc, (requests.Timeout, requests.ConnectionError, subprocess.TimeoutExpired)):
        import prune_corpus  # lazy: the pruner owns the DNS-failure classification

        return not prune_corpus._is_dns_resolution_error(str(exc))
    return False


def _fetch_with_fallback(url: str, fmt: str, rec: dict, resp=None) -> bytes:
    """requests over _get_hops, then — only when no hop is a polite host — a bounded curl retry
    on 403/410/429/503 that follows the same per-hop rules (_curl_follow)."""
    if resp is None:
        resp = _get_hops(url, fmt)
    rec["http_status"] = resp.status_code
    if resp.status_code not in (403, 410, 429, 503):
        resp.raise_for_status()
        return resp.content
    hops = _current_hops()
    if (hops is not None and (hops.robots or hops.robots_checked)) or any(
            pace_key(host_policy.canonical_host(h)) in POLITE_HOSTS
            for h in (hops.chain if hops else [])):
        resp.raise_for_status()  # a polite host's refusal is never retried with another client
        return resp.content
    # WAFs (Akamai/Cloudflare/Google) block the python client's TLS fingerprint but pass curl's.
    # Only accept a fallback with the expected content. Do not capture curl stdout through a
    # pipe: extraction workers are spawned while downloads are active, and a fork can inherit the
    # pipe's write end, so communicate() would never observe EOF. A temporary file also avoids
    # buffering large patent HTML responses in a pipe.
    if hops is not None:
        hops.chain.clear()  # the fallback re-walks (and re-logs) the chain from the start
    body = _curl_follow(url)
    good = len(body) > 512 and (
        body[:5] == b"%PDF-" if fmt == "pdf"
        else (
            b"automated queries" not in body[:4000]
            and b"unusual traffic" not in body[:4000]
            and b"Too many requests" not in body[:4000]
            and b"too many requests" not in body[:4000]
        )
    )
    if good:
        rec["http_status"] = 200
        return body
    resp.raise_for_status()
    return resp.content


def _curl_follow(url: str, ua: str | None = None) -> bytes:
    """The curl fallback, following redirects ITSELF (no -L): each hop is checked (check_hop),
    paced (host semaphore + delay) and identified (its host's HOST_UA, else `ua`/UA); a polite
    host is never reached through curl. Returns the final body, or b"" on a curl error, a polite
    hop or too many redirects."""
    hop = url
    hops = _current_hops()
    with tempfile.TemporaryDirectory(prefix="curl-") as tmp:
        headers = Path(tmp) / "headers"
        cookies = Path(tmp) / "cookies"  # one cookie engine for the whole chain
        for _ in range(MAX_REDIRECTS + 1):
            check_hop(hop)
            host = pace_key(host_policy.canonical_host(hop))
            if host in POLITE_HOSTS:
                return b""
            if hops is not None and hops.paced:
                _pace_host(host)
            headers.write_bytes(b"")
            with _host_sem(hop), tempfile.TemporaryFile() as curl_body:
                _check_fetch_backoff(hop)
                _wait_for_host(host)
                _check_fetch_backoff(hop)
                out = subprocess.run(
                    ["curl", "-sS", "--max-time", str(TIMEOUT), "-A",
                     HOST_UA.get(host, ua or UA), "-b", str(cookies), "-c", str(cookies),
                     "-D", str(headers), hop],
                    stdout=curl_body,
                    stderr=subprocess.DEVNULL,
                    timeout=TIMEOUT + 15,
                )
                curl_body.seek(0)
                body = curl_body.read() if out.returncode == 0 else b""
                raw_headers = headers.read_bytes()
                status, location = _last_status_and_location(raw_headers)
                retry_after = None
                for line in raw_headers.decode("latin-1").splitlines():
                    if line.startswith("HTTP/"):
                        retry_after = None
                    elif line.lower().startswith("retry-after:"):
                        retry_after = line.split(":", 1)[1].strip()
                _refuse_406(hop, status, retry_after)
            if out.returncode != 0:
                return b""
            check_access_response(hop, status or 0, body, "pdf" if body.startswith(b"%PDF-")
                                  else "html")
            if status in REDIRECT_STATUSES and location:
                hop = urljoin(hop, location)
                continue
            return body
    return b""


def _last_status_and_location(raw: bytes) -> tuple[int | None, str | None]:
    """Status and Location of the LAST response block curl dumped with -D."""
    status, location = None, None
    for line in raw.decode("latin-1").splitlines():
        if m := re.match(r"HTTP/\S+\s+(\d{3})", line):
            status, location = int(m.group(1)), None
        elif line.lower().startswith("location:"):
            location = line.split(":", 1)[1].strip()
    return status, location


def extract_downloaded(rec: dict) -> dict:
    """Extract one already-downloaded record. Safe to run in a separate process."""
    sid = rec["id"]
    try:
        root = Path(rec.pop("_root", HERE))
        text_dir = Path(rec.pop("_text_dir", TEXT))
        versions = rec.pop("_versions", None)
        raw_path = Path(rec.pop("_raw_file", root / rec["raw_path"]))
        data = raw_path.read_bytes()
        try:
            txt = clean_text(extract_for(rec["format"], data))
        except Exception as e:
            txt, rec["error"] = "", f"text-extract: {e}"
        if txt:
            header = (f"# {rec['title']}\n\n"
                      f"source: {rec['url']}\nlicense: {rec['license']}\n"
                      f"topic: {rec['topic']}\n\n---\n\n")
            tp = text_dir / f"{sid}.md"
            rendered = header + txt
            if versions is not None:   # a versioned staged run: text/ is never written
                artifact_store.LocalArtifacts(Path(versions)).put_bytes("text", rendered.encode())
            else:
                text_dir.mkdir(parents=True, exist_ok=True)
                tp.write_text(rendered)
            rec["text_path"] = str(tp.relative_to(root))
            rec["text_chars"] = len(txt)
            rec["text_sha256"] = sha256_bytes(rendered.encode())
            rec["extractor_version"] = EXTRACTOR_VERSION
            rec["quality"] = metrics_for(rec, txt)  # prune verdicts read this, not the file

        rec["status"] = "ok"
        rec["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    except Exception as e:
        rec["error"] = str(e)
    return rec


def metrics_for(rec: dict, txt: str) -> dict:
    """Quality metrics of one extraction; programme rows also record whether the text carries
    their instrument's identifiers (`anchor`, compliance_common.instrument_anchor)."""
    return anchored(rec, None, txt)


def anchored(rec: dict, template_metrics: dict | None, txt: str) -> dict:
    m = dict(template_metrics) if template_metrics else quality.metrics(txt)
    m.pop("anchor", None)  # a byte-identical template's anchor belongs to ITS identity
    if is_programme_row(rec.get("id", "")):
        anchor = compliance_common.instrument_anchor(rec, txt)
        if anchor is not None:
            m["anchor"] = anchor
    return m


def reuse_extraction(rec: dict, template: dict) -> dict:
    """Reuse text for identical bytes while rendering this record's own provenance header."""
    root = Path(rec.pop("_root", HERE))
    text_dir = Path(rec.pop("_text_dir", TEXT))
    versions = rec.pop("_versions", None)
    rec.pop("_raw_file", None)
    template_path = template.get("text_path")
    if versions is not None:
        source = artifact_store.VersionedAccess(Path(versions)).path(template, "text")
    else:
        source = root / template_path if template_path else None
    if template_path and source is not None and source.exists():
        txt = quality.body(source.read_text())
        if txt:
            header = (
                f"# {rec['title']}\n\n"
                f"source: {rec['url']}\nlicense: {rec['license']}\n"
                f"topic: {rec['topic']}\n\n---\n\n"
            )
            rendered = header + txt
            target = text_dir / f"{rec['id']}.md"
            if versions is not None:   # a versioned staged run: text/ is never written
                artifact_store.LocalArtifacts(Path(versions)).put_bytes("text", rendered.encode())
            else:
                text_dir.mkdir(parents=True, exist_ok=True)
                target.write_text(rendered)
            rec["text_path"] = str(target.relative_to(root))
            rec["text_chars"] = len(txt)
            rec["text_sha256"] = sha256_bytes(rendered.encode())
            rec["quality"] = anchored(rec, template.get("quality"), txt)
            if template.get("extractor_version"):
                rec["extractor_version"] = template["extractor_version"]
    rec["status"] = "ok"
    rec["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return rec


def fetch_one(src: dict) -> dict:
    """Compatibility path for callers/tests that fetch and extract one document synchronously."""
    rec = download_one(src)
    return extract_downloaded(rec) if rec.get("raw_path") else rec


def note_retry(rec: dict, previous: dict | None) -> None:
    """Carry transient-failure bookkeeping across rounds (read by prune_corpus.retry_pending).

    Only a real request starts or extends the retry window: a download skipped by an open
    challenge circuit keeps the previous count, and a candidate that was never requested keeps
    retry_attempts 0 with no first_failed_at, so it is preserved until actually attempted.
    Successful and hard-failed rows carry no retry state.
    """
    not_requested = rec.pop("_not_requested", False)
    if rec.get("status") == "ok" or not rec.get("transient"):
        rec.pop("transient", None)
        return
    previous = previous if previous and previous.get("transient") else {}
    attempts = int(previous.get("retry_attempts") or 0) + (0 if not_requested else 1)
    rec["retry_attempts"] = attempts
    if attempts:
        rec["first_failed_at"] = (previous.get("first_failed_at")
                                  or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))


def keep_ok_provenance(rec: dict, previous: dict | None) -> dict | None:
    """The row to keep when a restoration or forced refresh of a document that ALREADY succeeded
    was stopped at a redirect to a fetch-suspended host, else None.

    A host can be suspended after its documents were collected (2026-11-28: the storage host
    behind www.wbdg.org file URLs). The registry URL is then still on an allowed host, so a
    machine without the text (a fresh clone) or a --force run requests it, and the redirect is
    refused before the suspended host is asked. That refusal says nothing about the document
    held: its successful row — what was fetched and extracted, hashes, paths, licence evidence —
    stays exactly as it is, and only the refusal hint (`suspended_redirect`) is attached. With
    the hint the loader does not request the row again while the suspension stands
    (host_policy.suspended_redirect), the pruner protects it, and a machine without its text
    reports it as locally unavailable (registry.suspended_unavailable). A row that never
    succeeded keeps the ordinary transient failure record."""
    hint = rec.get("suspended_redirect")
    if not isinstance(hint, dict) or rec.get("raw_path"):
        return None
    if not previous or previous.get("status") != "ok":
        return None
    return {**previous, "suspended_redirect": dict(hint)}


def cap_per_host(srcs: list[dict], manifest: dict | None = None) -> tuple[list[dict], list[str]]:
    """Apply HOST_RUN_CAP to NEW work, in the order of `srcs` (the store's entry order, by id);
    return (kept sources, deferred ids).

    Restoring a previously successful row (manifest status ok, local files missing, e.g. a fresh
    clone) is never capped: it would otherwise stay "ok without text" and be pruned as no-text.
    Two families are the exception, because their ok rows without local text are "locally
    unavailable" (registry.programme_unavailable) — the cleaner does not expect them and the
    pruner keeps them — so a deferred restoration simply resumes in a later round:
      * compliance-programme rows: their own budgets bound restorations too;
      * bounded-pilot rows (state_codec.BUDGETED_PREFIXES, e.g. Europe PMC): the host cap is
        the pilot's traffic promise to the host, so new downloads, restorations and forced
        refreshes share it — a fresh clone or --force never exceeds it.
    """
    manifest = manifest or {}
    counts: dict[str, int] = defaultdict(int)
    kept, deferred = [], []
    programme = esef = 0
    for src in srcs:
        host = pace_key(host_policy.canonical_host(src["url"]))
        cap = HOST_RUN_CAP.get(host)
        programme_row = is_programme_row(src["id"])
        restoring = ((manifest.get(src["id"]) or {}).get("status") == "ok" and not programme_row
                     and not src["id"].startswith(registry.BUDGETED_PREFIXES))
        if programme_row:
            # the compliance programme's own budgets (count; bytes are capped per download)
            if programme >= PROGRAMME_RUN_CAP or (
                    src["id"].startswith("esf-") and esef >= ESEF_RUN_CAP):
                deferred.append(src["id"])
                continue
        if cap is not None and not restoring:
            if counts[host] >= cap:
                deferred.append(src["id"])
                continue
            counts[host] += 1
        if programme_row:
            programme += 1
            esef += src["id"].startswith("esf-")
        kept.append(src)
    return kept, deferred


def deferred_path() -> Path:
    return HERE / "workspace" / "fetch-deferred.json"  # == ops.WORKSPACE; tests move HERE


def write_deferred(ids: list[str], path: Path | None = None) -> None:
    """Tell this round's pruner which rows were only deferred (never judged this run).

    Keyed by the round's non-empty NEKAISE_RUN_ID; a standalone load (no run id) writes nothing,
    and its pruner ignores handoffs entirely.
    """
    run_id = os.environ.get("NEKAISE_RUN_ID") or ""
    if not run_id:
        if ids:
            print(f"standalone load: {len(ids)} deferred rows (no run id, no pruner handoff)")
        return
    path = path or deferred_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ops.atomic_write_text(path, json.dumps({"run_id": run_id, "ids": sorted(ids)}) + "\n")


def fair_sources(srcs: list[dict]) -> list[dict]:
    """Round-robin sources by host so semaphore waiters cannot starve unrelated hosts."""
    queues: dict[str, deque] = defaultdict(deque)
    for src in srcs:
        queues[urlparse(src["url"]).netloc.lower()].append(src)
    ordered = []
    hosts = deque(queues)
    while hosts:
        host = hosts.popleft()
        ordered.append(queues[host].popleft())
        if queues[host]:
            hosts.append(host)
    return ordered


def reextract_selector(sources: str = "", formats: str = "", ids_from: str = "") -> dict:
    """Parse --reextract row filters into {"source": set, "format": set, "id": set} (only the
    filters that were given). An empty dict selects every eligible row, as before."""
    selection: dict[str, set[str]] = {}
    if sources.strip():
        selection["source"] = {v.strip() for v in sources.split(",") if v.strip()}
    if formats.strip():
        selection["format"] = {v.strip() for v in formats.split(",") if v.strip()}
    if ids_from.strip():
        ids = set()
        for line in Path(ids_from).read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                ids.add(line)
        if not ids:
            raise SystemExit(f"--ids-from {ids_from}: no ids")
        selection["id"] = ids
    return selection


def reextract(manifest: dict, restrictions: dict, selection: dict | None = None,
              topics: set[str] | None = None,
              touched: list | None = None, extracted: list | None = None) -> tuple[int, int]:
    """Re-extract text/ (and manifest text metadata) for SELECTED eligible rows from their raw
    bytes. All given filters must match (AND). Returns (docs re-extracted, total ok chars over
    the selected rows). Never downloads; rows without raw bytes are skipped. The rows it changed
    (in place) are appended to `touched`, and those whose text this call wrote to `extracted`
    (a failed or empty re-extraction keeps its raw original for another attempt).

    Raw originals are released once their text is held (release_raw), so only rows that still
    hold a raw file can be re-extracted: a document that yielded no text, or one fetched by an
    interrupted run. Re-extracting any other row needs a re-fetch (--force --fresh-extract)."""
    selection = selection or {}
    access = ACCESS
    if access is None:
        TEXT.mkdir(parents=True, exist_ok=True)
    # every raw original still held, across licence classes (re-extraction never downloads)
    chosen = [
        r for r in manifest.values()
        if all(r.get(key) in values for key, values in selection.items())
        and (not topics or r.get("topic") in topics)
    ]
    done = 0
    for r in sorted(chosen, key=lambda x: x["id"]):
        rp = r.get("raw_path")
        if access is not None:
            raw_file = access.path(r, "raw")
            if raw_file is None:
                continue
            data = raw_file.read_bytes()
        else:
            if not rp or not (HERE / rp).exists():
                continue
            data = (HERE / rp).read_bytes()
        fmt = r.get("format", "pdf")
        try:
            txt = clean_text(extract_for(fmt, data))
        except Exception as e:
            txt, r["error"] = "", f"reextract: {e}"
        if txt:
            header = (f"# {r['title']}\n\nsource: {r['url']}\n"
                      f"license: {r['license']}\ntopic: {r['topic']}\n\n---\n\n")
            if access is not None:   # an immutable version; text/ is never written
                access.local.put_bytes("text", (header + txt).encode())
            else:
                (TEXT / f"{r['id']}.md").write_text(header + txt)
            r["text_path"] = f"text/{r['id']}.md"
            r["text_chars"] = len(txt)
            r["text_sha256"] = sha256_bytes((header + txt).encode())
            r["extractor_version"] = EXTRACTOR_VERSION
            r["quality"] = metrics_for(r, txt)
            if extracted is not None:
                extracted.append(r)
        done += 1
        if touched is not None:
            touched.append(r)
    tot = sum(r["text_chars"] for r in chosen if r.get("status") == "ok")
    return done, tot


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="re-fetch everything")
    ap.add_argument("--fresh-extract", action="store_true",
                    help="extract every fetched document again; never reuse a held extraction "
                         "of identical bytes (with --force: re-fetch and re-extract)")
    ap.add_argument("--workers", type=int, default=16,
                    help="parallel downloads (host-specific caps still apply; default 16)")
    ap.add_argument(
        "--extract-workers",
        type=int,
        default=min(8, max(1, os.cpu_count() or 1)),
        help="separate PDF/text extraction processes (default min(8, CPU count))",
    )
    ap.add_argument("--only", default="", help="comma-separated topics to limit to")
    ap.add_argument("--reextract", action="store_true",
                    help="re-extract text from the raw files still held; no download")
    ap.add_argument("--source", default="",
                    help="with --reextract: comma-separated source tags to limit to")
    ap.add_argument("--format", default="",
                    help="with --reextract: comma-separated registry formats (e.g. html)")
    ap.add_argument("--ids-from", default="",
                    help="with --reextract: file of document ids, one per line ('#' comments)")
    ap.add_argument("--verify", action="store_true",
                    help="re-hash held text (and any held raw file) against the manifest; "
                         "no download")
    ap.add_argument("--lock-timeout", type=float, default=30,
                    help="standalone runs wait this long for the round lock (default 30 s)")
    args = ap.parse_args()
    only = {t.strip() for t in args.only.split(",") if t.strip()}
    selection = reextract_selector(args.source, args.format, args.ids_from)
    if selection and not args.reextract:
        ap.error("--source/--format/--ids-from select rows for --reextract only")

    st = store.open(root=HERE)
    if args.verify and not args.reextract:  # read-only: a plain view (inherited in a round)
        with st.read(timeout=args.lock_timeout) as view:
            run(view, None, args, only, selection)
        return
    # Inside a round: the inherited view and the round's broker. Standalone: this command's own
    # writer — the round lock, held for the whole run, so nothing else writes between its reads
    # and its checkpoints (a round started meanwhile waits or fails, as it would on any writer).
    with store_broker.step_session(st, "fetch", timeout=args.lock_timeout) as session:
        run(session.view, session, args, only, selection)


def run(view, session, args, only: set[str], selection: dict) -> None:
    """The loader over one read view; `session` (None for --verify) receives its writes. Every
    read happens before the first write."""
    global ACCESS, HOST_POLICY
    ACCESS = artifact_store.for_view(view, HERE)
    pacing = dict(HOST_CONCURRENCY), dict(HOST_DELAY)
    try:
        if ACCESS is not None:
            ACCESS.local.sweep_incoming()
        _run(view, session, args, only, selection)
    finally:
        ACCESS = None
        HOST_POLICY = {}
        PACED_IDS.clear()
        for table, saved in zip((HOST_CONCURRENCY, HOST_DELAY), pacing):
            table.clear()
            table.update(saved)


def _have(row: dict, stage: str) -> bool:
    """Whether this machine holds the row's `stage` payload (its raw_path / text_path claim)."""
    if ACCESS is not None:
        return ACCESS.exists(row, stage)
    rel = row.get("raw_path" if stage == "raw" else "text_path")
    if not rel:
        return False
    try:
        info = os.lstat(HERE / rel)
    except OSError:
        return False
    # a payload is a regular file; an empty text file holds no extraction
    return stat.S_ISREG(info.st_mode) and (stage == "raw" or info.st_size > 0)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_held(rows) -> dict:
    """Re-hash the payloads this machine holds for the ok rows of `rows` (read-only): text
    against text_sha256, and a raw original against sha256 where one is still held. Prints one
    line per mismatch; returns the counts."""
    c = Counter(text_match=0, text_mismatch=0, text_unhashed=0, text_missing=0,
                raw_match=0, raw_mismatch=0)
    for r in rows:
        if r.get("status") != "ok":
            continue
        if r.get("text_path"):
            if not _have(r, "text"):
                c["text_missing"] += 1
            elif not r.get("text_sha256"):
                c["text_unhashed"] += 1
            else:
                held = ACCESS.path(r, "text") if ACCESS is not None else HERE / r["text_path"]
                if _file_sha256(held) == r["text_sha256"]:
                    c["text_match"] += 1
                else:
                    c["text_mismatch"] += 1
                    print(f"  MISMATCH text {r['id']}")
        if r.get("sha256") and r.get("raw_path") and _have(r, "raw"):
            held = ACCESS.path(r, "raw") if ACCESS is not None else HERE / r["raw_path"]
            if _file_sha256(held) == r["sha256"]:
                c["raw_match"] += 1
            else:
                c["raw_mismatch"] += 1
                print(f"  MISMATCH raw {r['id']}")
    return dict(c)


def _run(view, session, args, only: set[str], selection: dict) -> None:
    global HOST_POLICY
    restrictions, policy = store.pinned_policy(view)  # the view's pinned configuration
    HOST_POLICY = policy  # enforced on every request hop (check_hop)
    import robots_policy
    robots_policy.set_policy(policy)  # robots.txt redirects obey the same suspensions
    robots_policy.set_hop_filter(_robots_hop_allowed)
    robots_policy.set_pacer(_robots_pace)
    _robots_down.clear()
    all_srcs = load_entries(view)
    # Collect regardless of licence (operator directive 2026-09-25): only an explicit
    # collection-deny rule (eligibility.json) keeps a source unfetched; its licence decides the
    # use view later. Host/access policy still governs every request (suspended hosts, pacing).
    srcs = [source for source in all_srcs
            if registry.is_collection_eligible(source, restrictions)]
    held = Counter(next(name for name, rule in registry.matching_rules(source, restrictions)
                        if registry.rule_effects(rule)["collection"] == "deny")
                   for source in all_srcs
                   if not registry.is_collection_eligible(source, restrictions))
    for rule, n in sorted(held.items()):
        print(f"collection-denied sources: {n} held by eligibility rule {rule!r}")
    classes = Counter(registry.use_class(source, restrictions) for source in srcs)
    if set(classes) - {"open"}:
        print("collectable sources by use class: "
              + " · ".join(f"{c} {n:,}" for c, n in classes.most_common()))
    manifest = load_manifest(view)

    if args.reextract:
        # A failed checkpoint's raw bytes do not belong to the old manifest revision.
        for sid in settle_spool(manifest):
            del manifest[sid]  # exclude from this in-memory re-extraction selection only
        touched: list[dict] = []
        fresh: list[dict] = []
        done, tot = reextract(manifest, restrictions, selection, only, touched, fresh)
        by_id = {r["id"]: r for r in touched}
        fresh_ids = {r["id"] for r in fresh}
        for n, chunk in enumerate(store_broker.shard_batches(by_id, REEXTRACT_BATCH_ROWS), 1):
            extracted_now = [by_id[sid] for sid in chunk if sid in fresh_ids]
            note_release(extracted_now)
            with session.batch(f"reextract-{n:04d}") as b:
                b.upsert_manifest([registry.single_line(by_id[sid]) for sid in chunk])
            # committed: the rows this call extracted hold their text now
            released_after_commit(extracted_now)
        print(f"re-extracted {done} docs | total text {tot / 1e6:.2f} M chars")
        return

    if args.verify:
        # integrity check: re-hash the held payloads against the committed manifest. The text
        # (text_sha256) is what this machine keeps; a raw original (sha256) is checked only
        # where one is still held (a document that yielded no text, or one not yet released).
        counts = verify_held(manifest.values())
        n_ok = sum(1 for r in manifest.values() if r.get("status") == "ok")
        print(f"verify: text {counts['text_match']} match | {counts['text_mismatch']} sha256 "
              f"MISMATCH | {counts['text_unhashed']} held without a recorded hash | "
              f"{counts['text_missing']} not held (of {n_ok} ok docs in manifest)")
        print(f"verify: raw originals still held: {counts['raw_match']} match | "
              f"{counts['raw_mismatch']} sha256 MISMATCH")
        if counts["text_mismatch"] or counts["raw_mismatch"]:
            raise SystemExit(1)  # an integrity failure is never a successful check
        return

    retry = settle_spool(manifest)
    # A failed refresh can overwrite BOTH paths before its manifest transaction commits.
    # Neither local repair nor template reuse may trust those files for the old revision.
    held_text = {sid for sid, r in manifest.items()
                 if r.get("status") == "ok" and sid not in retry and _have(r, "text")}
    todo = []
    suspended: dict[str, int] = defaultdict(int)
    for s in srcs:
        if only and s.get("topic") not in only:
            continue
        cur = manifest.get(s["id"])
        if cur and cur.get("status") == "ok" and cur["id"] not in retry and not args.force:
            # held: its text or, failing that, its raw original. Raw originals are released once
            # their text is held, so a missing raw file alone never means "fetch again"; a row
            # holding neither (a fresh clone) is fetched. Raw without text is repaired below.
            if cur["id"] in held_text or _have(cur, "raw"):
                continue
        if host_policy.suspended(s["url"], policy) or host_policy.suspended_redirect(cur, policy):
            # Fetch suspension: never requested, no failure row, nothing ages toward pruning.
            suspended[urlparse(s["url"]).hostname or ""] += 1
            continue
        todo.append(s)
    if suspended:
        print(f"host fetch suspended by registry/host_policy.json (not requested): "
              f"{dict(suspended)}")

    # a row whose raw bytes are here but whose text is missing is REPAIRED by local
    # re-extraction before anything is fetched (no network, no review needed): a held programme
    # row (never "unavailable"), and any other row that claims a text payload. A row with no
    # text claim yielded no text; its raw original just stays.
    repair = sorted(r["id"] for r in manifest.values()
                    if r.get("status") == "ok" and r["id"] not in held_text and r["id"] not in retry
                    and (is_programme_row(r["id"]) or r.get("text_path"))
                    and registry.is_collection_eligible(r, restrictions)
                    and _have(r, "raw"))
    if repair and not args.force:
        touched: list[dict] = []
        fresh: list[dict] = []
        done_repair, _ = reextract(manifest, restrictions, {"id": set(repair)}, None, touched,
                                   fresh)
        if touched:
            note_release(fresh)
            with session.batch("repair-text") as b:
                b.upsert_manifest([registry.single_line(dict(r)) for r in touched])
            released_after_commit(fresh)  # committed: a repaired row holds its text now
            held_text.update(r["id"] for r in fresh if _have(r, "text"))
        print(f"repair: re-extracted {done_repair} held documents whose text was missing "
              "locally (from their raw original, no network)")

    # the committed manifest's sha256 = what WE fetched; compare to detect upstream drift.
    expected = {sid: r.get("sha256") for sid, r in manifest.items() if r.get("sha256")}
    # --fresh-extract: every fetched document is extracted again by the current extractor (with
    # --force, the way to re-extract documents whose raw originals were released). Without it a
    # held extraction of byte-identical content is reused — the document's own included.
    extraction_templates = {} if args.fresh_extract else {
        row["sha256"]: row
        for row in manifest.values()
        if row.get("sha256") and row["id"] in held_text
    }
    repro = drift = new = done = 0
    # raw originals are released only after the checkpoint holding their rows has committed
    checkpoints = Checkpoints(session, before_commit=note_release,
                              after_commit=released_after_commit)
    # rows whose registry entry changes with them (RIGHTS_CHECKPOINT_EVERY): same release rule
    rights_rows = Checkpoints(session, prefix="rights", before_commit=note_release,
                              after_commit=released_after_commit)
    # successful rows kept through a refused restoration / refresh (keep_ok_provenance): this
    # load fetched nothing for them, so their commit carries no release intent and frees no file
    kept_rows = Checkpoints(session, prefix="kept")
    print(
        f"sources: {len(srcs)} total, {len(todo)} to fetch "
        f"({'forced' if args.force else 'missing only'}, {args.workers} download workers, "
        f"{args.extract_workers} extract workers)"
    )

    def settle_held(rec: dict) -> dict | None:
        """A HELD programme row's refresh/restoration is recorded only when it produced text:
        otherwise its successful row (and held text) stay, the failure is logged and cooled down,
        and the row is handed to the pruner as deferred. Staged bytes of a success become the
        raw file now; it is released after the checkpoint that records the row."""
        incoming, final = rec.pop("_incoming", None), rec.pop("_final_raw", None)
        if rec["id"] in HELD_OK_IDS and not rec.get("text_path"):
            if incoming:
                Path(incoming).unlink(missing_ok=True)
            if not rec.get("error"):
                rec["error"] = "refresh produced no text"
            _log_restore_failure(rec)
            _cool(rec["id"])
            budget_deferred.append(rec["id"])
            return None
        if incoming and final:
            os.replace(incoming, final)
        return rec

    def record_extracted(rec: dict) -> None:
        settled = settle_held(rec)
        if settled is not None:
            record_result(settled)

    def record_result(rec: dict) -> None:
        nonlocal done, repro, drift, new
        if rec["id"] in retry and _intent_of(rec) is None:
            # A failure row would erase the previous provenance and retire the only
            # evidence that the files at its paths belong to a different revision.
            raise RuntimeError(f"could not reconcile interrupted fetch of {rec['id']}: "
                               f"{rec.get('error') or 'no extracted text'}")
        done += 1
        note_retry(rec, manifest.get(rec["id"]))
        manifest[rec["id"]] = rec
        if rec.get("redirect_rights") or rec.get("payload_rights"):
            rights_rows.record(rec)
        else:
            checkpoints.record(rec)
        if rec["status"] == "ok":
            exp = expected.get(rec["id"])
            tag = "reproduced" if exp == rec["sha256"] else ("DRIFTED" if exp else "new")
            repro += exp == rec["sha256"]
            drift += bool(exp) and exp != rec["sha256"]
            new += not exp
            print(
                f"[{done}/{len(todo)}] {rec['id']}  ok  {rec['bytes'] // 1024}KB  "
                f"{rec['text_chars']} chars  [{tag}]",
                flush=True,
            )
        else:
            print(
                f"[{done}/{len(todo)}] {rec['id']}  FAIL http={rec['http_status']} "
                f"{rec.get('error')}",
                flush=True,
            )
        if done % CHECKPOINT_EVERY == 0:
            checkpoints.flush()  # an interrupted run loses <25 extractions
        if len(rights_rows.pending) >= RIGHTS_CHECKPOINT_EVERY:
            rights_rows.flush()

    def record_kept(kept: dict, rec: dict) -> None:
        """A document that already succeeded and whose restoration / refresh was refused at a
        suspended redirect: its row stays, with the refusal hint (keep_ok_provenance)."""
        nonlocal done
        done += 1
        manifest[kept["id"]] = kept
        kept_rows.record(kept)
        print(f"[{done}/{len(todo)}] {kept['id']}  KEPT  {rec.get('error')} — the successful "
              "row stays as it is", flush=True)

    documents = view.config_get().documents  # the programme configuration pinned with the rows
    # an access-terms review older than RIGHTS_REVIEW_DAYS stops EVERY network request of the
    # source — new work, retries, restorations and --force refreshes alike; held artifacts stay
    stale = [s["id"] for s in todo if is_programme_row(s["id"])
             and compliance_common.review_due_for_row(s, documents)]
    if stale:
        print(f"compliance programme: {len(stale)} rows wait for an access-terms re-review "
              f"(older than {compliance_common.RIGHTS_REVIEW_DAYS} days; not requested)")
    cooling = [s["id"] for s in todo if s["id"] in _cooldowns()]
    if cooling:
        print(f"compliance programme: {len(cooling)} held snapshots whose version is no longer "
              f"served upstream are not retried before {COOLDOWN_DAYS} days")
    skip = set(stale) | set(cooling)
    todo = [s for s in todo if s["id"] not in skip]
    stale = sorted(skip)
    todo, deferred_ids = cap_per_host(todo, manifest)
    deferred_ids = [*deferred_ids, *stale]
    pace_new_hosts(todo, manifest)
    HELD_OK_IDS.clear()
    HELD_OK_IDS.update(s["id"] for s in todo if is_programme_row(s["id"])
                       and (manifest.get(s["id"]) or {}).get("status") == "ok")
    PROGRAMME.reset()
    write_deferred(deferred_ids)
    if deferred_ids:
        print(f"deferred by per-run host caps (left in the registry for later rounds): "
              f"{len(deferred_ids)} sources")
    ordered = fair_sources(todo)
    with (
        ThreadPoolExecutor(max_workers=max(1, args.workers)) as downloads,
        # Spawned workers cannot inherit sockets or subprocess bookkeeping pipes from active
        # download threads.  Forking the pool lazily while curl/requests work is in flight can
        # otherwise keep an internal Popen pipe alive forever after its child exits.
        ProcessPoolExecutor(
            max_workers=max(1, args.extract_workers),
            mp_context=EXTRACTION_CONTEXT,
        ) as extractors,
    ):
        download_futures = {downloads.submit(download_one, src) for src in ordered}
        budget_deferred: list[str] = []
        extract_futures = set()
        extract_sha = {}
        waiting_by_sha: dict[str, list[dict]] = defaultdict(list)
        # Drain both stages continuously: extraction overlaps downloads, progress remains visible,
        # and the manifest checkpoint still bounds hard-kill rework to fewer than 25 completions.
        while download_futures or extract_futures:
            completed, _ = wait(
                download_futures | extract_futures,
                return_when=FIRST_COMPLETED,
            )
            for future in completed:
                if future in download_futures:
                    download_futures.remove(future)
                    rec = future.result()
                    if not rec.get("_deferred") and not rec.get("raw_path") \
                            and rec["id"] in HELD_OK_IDS:
                        # a restoration/refresh of a HELD programme document failed: its
                        # successful provenance row stays; the failure is logged, cooled down
                        _log_restore_failure(rec)
                        _cool(rec["id"])
                        rec["_deferred"] = f"restoration failed: {rec.get('error')}"
                    if rec.get("_deferred"):
                        budget_deferred.append(rec["id"])  # never judged: no manifest change
                        continue
                    if rec.get("raw_path"):
                        digest = rec["sha256"]
                        if digest in extraction_templates:
                            record_extracted(reuse_extraction(rec, extraction_templates[digest]))
                        elif digest in extract_sha.values():
                            waiting_by_sha[digest].append(rec)
                        else:
                            extract_future = extractors.submit(extract_downloaded, rec)
                            extract_futures.add(extract_future)
                            extract_sha[extract_future] = digest
                    elif (kept := keep_ok_provenance(rec, manifest.get(rec["id"]))) is not None:
                        record_kept(kept, rec)
                    else:
                        record_result(rec)
                else:
                    extract_futures.remove(future)
                    digest = extract_sha.pop(future)
                    extracted = future.result()
                    extraction_templates[digest] = extracted
                    record_extracted(extracted)
                    for duplicate in waiting_by_sha.pop(digest, []):
                        record_extracted(reuse_extraction(duplicate, extracted))
    checkpoints.flush()
    rights_rows.flush()
    kept_rows.flush()
    if retry and not only:
        # A suspension or deferral can prevent even a scheduled retry. A full load must
        # stop before prune/clean can use the conflicting text under the old provenance.
        unresolved = retry.intersection(i["id"] for i in _read_intents())
        if unresolved:
            raise RuntimeError(f"unresolved interrupted fetches: {sorted(unresolved)}")
    drop_empty_spool()  # both pools are done: nothing is being downloaded into raw/ any more
    if budget_deferred:
        write_deferred(sorted(set(deferred_ids) | set(budget_deferred)))
        print(f"deferred by the programme byte/time budget (left in the registry for later "
              f"rounds): {len(budget_deferred)} sources")

    seen: dict = {}
    for r in manifest.values():
        if r.get("sha256"):
            seen.setdefault(r["sha256"], []).append(r["id"])
    dups = {h: ids for h, ids in seen.items() if len(ids) > 1}

    ok = sum(1 for r in manifest.values() if r["status"] == "ok")
    eligible_ok = [
        r for r in manifest.values()
        if r["status"] == "ok" and registry.is_default_corpus_eligible(r, restrictions)
    ]
    by_class = Counter(registry.use_class(r, restrictions)
                       for r in manifest.values() if r["status"] == "ok")
    by_topic: dict = {}
    for r in eligible_ok:
        by_topic[r["topic"]] = by_topic.get(r["topic"], 0) + 1
    print(f"\nmanifest: {len(manifest)} rows | {ok} ok | {len(manifest) - ok} failed")
    print(f"default-view eligible: {len(eligible_ok)} | collected by use class: "
          + " · ".join(f"{c} {n:,}" for c, n in by_class.most_common()))
    print("eligible by topic:", by_topic)
    if repro or drift or new:
        print(f"reproducibility vs manifest: {repro} reproduced (sha256 match) | "
              f"{drift} DRIFTED (source changed) | {new} new")
    if dups:
        print("duplicate bytes (same sha256):", dups)


if __name__ == "__main__":
    main()
