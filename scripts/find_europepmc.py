#!/usr/bin/env python3
"""find_europepmc.py — open-access built-environment articles from Europe PMC, as JATS full text.

Europe PMC (europepmc.org, EMBL-EBI) holds the open-access subset of PubMed Central and serves
each article's structured full text (JATS XML) through its public REST service. The subset is
life-science led, but it carries the engineering side of the built environment too: Sensors,
Materials, Heliyon, Scientific Reports, PLOS ONE, Data in Brief, Building and Environment
author manuscripts — building energy, HVAC, indoor environment, concrete and structures,
construction, urban systems. The text arrives as the publisher's XML (the loader's `jats`
format, scripts/jats_text.py), so it has none of the damage of PDF extraction.

BOUNDED PILOT (Codex decision 2026-11-28). www.ebi.ac.uk/robots.txt sets `Crawl-delay: 10` for
`*` and allows the REST path. Per round the backend makes at most --pages search requests
(default 3) and proposes at most --max
articles (default 24), and the loader fetches at most 24 full texts (build_corpus.HOST_RUN_CAP),
every request one max(10 s, robots Crawl-delay) after the previous one: 27 content requests
plus one robots.txt read, about four and a half minutes of pacing. The 24 full texts are one
budget for new downloads, restorations and forced refreshes alike (state_codec.BUDGETED_PREFIXES:
on a fresh clone the held articles come back 24 per round). That is a request budget per
round, not a clock: nothing caps the number of rounds per day (about 30 today, so about 810
content requests) or the elapsed time of a slow answer. Sustained backfill of the whole subset
needs a measured decision between this route and Europe PMC's bulk files.

Search. Each query of the append-only family QUERIES asks for a built-environment phrase in the
TITLE or the author KEYWORDS, restricted to open-access records with full text in Europe PMC,
published from MIN_YEAR, and never a patent (`NOT SRC:PAT`, and a patent record is skipped in
code as well: no patents, operator decision). Results are read in ascending order of the date
Europe PMC received the full text (`sort=FT_CDATE_D asc`, verified live 2026-11-28; an unknown
sort field answers without a hitCount, which holds) with the service's `cursorMark` deep
paging. A record enters a result set when its full text arrives, so it sorts AFTER the cursor
of a walk in progress, not behind it.

A record is kept only when
  * it is not a patent, has a PMC id whose full text Europe PMC holds (`fullTextIdList`), and
    is open access;
  * it is an article, not a correction / retraction / editorial / letter / news item;
  * its TITLE passes the built-environment gate shared with the OSTI family
    (find_osti_aec.relevant: scripts/bes_relevance.py strict, or the civil gate) and names no
    clinical, veterinary or social-medicine subject (CLINICAL: "ventilation" of patients,
    dental and bone "cement", "capacity building", "residential care", "indoor residual
    spraying", animal "housing", cohort / therapy / obesity studies ...). The query alone never
    keeps a record. The quality gate (scripts/quality.py) is the second safeguard.

Licence (collect regardless of licence, classify exactly). The finder records what the search
record says in its `license` field ("cc by" -> cc-by, "cc by-sa", "cc by-nc", "cc by-nc-sa",
"cc by-nd", "cc by-nc-nd", "cc0"; a missing or any other value is `unverified`). That is
discovery evidence only: the LOADER reads the fetched article's own <license> statement and
keeps a Creative Commons tag only when the article's MACHINE-READABLE licence (the element's
xlink:href / <license_ref>) is that one licence and every sentence of its licence paragraphs is
a reviewed publisher text for it (jats_text.LICENCE_SENTENCES; prose can only veto, never
establish a licence). The URL with its version and the payload hash become the row's evidence;
everything else — no machine-readable licence, a conflict, an unreviewed sentence — makes the
row `unverified` (build_corpus.classify_payload_rights). Collection is not affected. The DOI is the
persistent id: an article already held through OpenAlex, an OJS venue or another finder is not
fetched again. Coverage limits of the pilot, on purpose: articles published before MIN_YEAR and
records without a PMC id (preprints) are not walked.

Rotation (dynamic, `--cursor`; never EXHAUSTED — Europe PMC keeps growing):
  * `q=<i> n=<read> c=<cursorMark>[ r=<replay>][ since=<YYYY-MM-DD>]` — the history walk.
    `c` is the cursorMark of the page to read (`*` = first page), `n` the records of the
    COMPLETED pages of this pass over the query, `since` the UTC date the walk started. A run
    that reaches --max inside a page leaves the cursor ON that page: the next run reads the
    whole page again and the store (the articles proposed meanwhile are known) decides what is
    still new. No position inside a page is ever stored, so a record that moves within the
    page between two runs cannot be skipped. A page counts once, when a run has handled every
    record of it.
  * `watch:<since>` — the walk is done. Every WATCH_DAYS days a watch pass reads every query
    again, restricted to records whose first-index date OR full-text date lies in
    [since - OVERLAP_DAYS, today] (`FIRST_IDATE`, `FT_CDATE`). Before that: no request.
  * `watch:<since>:<until> q=<i> n=<read> c=<cursorMark>[ r=<replay>]` — a watch pass in
    progress. When it ends the cursor becomes `watch:<until>`.
A query ends at a page without a usable continuation. If the pages of the pass then hold FEWER
records than the service reports for the query, some record was not read (it entered the result
set behind the cursor — a changed open-access flag or title — or a page came back short). No
count excuses that: the query is REPLAYED from its first page (`r=1`), every page again through
the store's dedup, so the missing record is read and proposed like any other. The replay is
bounded: a query that is still short at the end of its replay HOLDS for a person to look at
(MAX_REPLAYS).
HOLD (nothing proposed, nothing advances) on every unexpected answer: not HTTP 200, not JSON,
no integer hitCount, hits without a result array, a record without `id` and `source`, a full
page without a new cursorMark, an empty page that still offers one, a history query with no
hits at all (an unknown field also answers 0), a query still short after its replay. And on
robots.txt:
it is read afresh at the start of every run that makes a request (never a cached copy), and a
Disallow of the REST path, an AI-training opt-out, an unreadable file or a Crawl-delay above
MAX_DELAY holds the run before any search request.

    python scripts/find_europepmc.py --cursor "q=0 n=0 c=*" --pages 2 --max 10
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone

import requests
import yaml

import bes_relevance
import dedup
import find_osti_aec
import registry
import robots_policy
from finder_protocol import Report

REST = "https://www.ebi.ac.uk/europepmc/webservices/rest"
API = f"{REST}/search"
UA = {"User-Agent": "nekaise-corpus/find_europepmc (research corpus; robots.txt honoured)"}
DELAY = 10.0         # seconds between requests: the host's robots Crawl-delay on 2026-11-28
MAX_DELAY = 60.0     # a larger robots Crawl-delay holds the backend instead of stretching a run
PAGE = 50            # records per search page
SOURCE = "europepmc"
PREFIX = "epm-"
MIN_YEAR = 1980      # older PMC holdings are scanned medical journals
WATCH_DAYS = 7
OVERLAP_DAYS = 3     # a watch window starts this many days before the last one ended
MAX_REPLAYS = 1      # replays of a query that ended below its reported hit count, then HOLD
SORT = "FT_CDATE_D asc"   # the date Europe PMC received the full text, oldest first
BASE = f"OPEN_ACCESS:y AND HAS_FT:y AND NOT SRC:PAT AND PUB_YEAR:[{MIN_YEAR} TO 2100]"


def _phrases(*phrases: str) -> str:
    return "(" + " OR ".join(f'TITLE:"{p}" OR KW:"{p}"' for p in phrases) + ")"


# Append-only: the cursor indexes this tuple. (Europe PMC query, registry topic or None = by
# title through bes_relevance.topic_for). Ordered by yield of engineering text per request:
# simulation and building energy first, the public-health reading of "built environment" last.
QUERIES: tuple[tuple[str, str | None], ...] = (
    (_phrases("building simulation", "EnergyPlus", "building energy model",
              "urban building energy", "building performance simulation",
              "building energy simulation", "building energy modeling",
              "building energy modelling"), "simulation_modeling"),
    (_phrases("building energy", "energy efficient building", "building envelope",
              "building retrofit", "energy retrofit", "zero energy building", "building stock",
              "green building", "passive house", "building energy consumption",
              "residential building", "office building", "commercial building"), None),
    (_phrases("building automation", "smart building", "building management system",
              "occupancy detection", "building energy management", "smart thermostat",
              "fault detection and diagnosis"), "controls_bas"),
    (_phrases("HVAC", "air conditioning", "heat pump", "district heating", "chiller",
              "air handling unit", "thermal energy storage", "space heating", "space cooling",
              "ground source heat pump", "domestic hot water"), "equipment_systems"),
    (_phrases("thermal comfort", "indoor air quality", "indoor environmental quality",
              "natural ventilation", "indoor environment", "daylighting",
              "building ventilation", "indoor thermal environment"), "building_energy"),
    (_phrases("reinforced concrete", "structural health monitoring", "steel structure",
              "masonry", "cross-laminated timber", "seismic performance", "shear wall",
              "bridge deck", "prestressed concrete", "steel bridge", "timber structure"),
     "structures_civil"),
    (_phrases("construction industry", "construction site", "construction safety",
              "building information modeling", "building information modelling",
              "construction management", "prefabricated building", "modular construction",
              "construction worker", "3D concrete printing", "construction waste",
              "construction project"), "construction"),
    (_phrases("pavement", "water distribution network", "sewer", "stormwater",
              "urban drainage", "tunnel construction", "geotechnical", "retaining wall",
              "slope stability", "asphalt mixture"), "infrastructure"),
    (_phrases("cement mortar", "concrete", "geopolymer", "asphalt", "recycled aggregate",
              "cementitious", "building material", "thermal insulation material", "fly ash",
              "phase change material"), "materials"),
    (_phrases("architectural design", "heritage building", "historic building",
              "vernacular architecture", "building design", "facade"), "architecture"),
    (_phrases("fire safety", "fire resistance", "building fire", "smoke control",
              "fire evacuation"), "structures_civil"),
    (_phrases("built environment", "urban heat island", "urban planning", "urban design",
              "smart city", "green infrastructure", "land use planning", "housing quality"),
     "urban"),
)

# Europe PMC `license` values -> the registry vocabulary. Anything else is `unverified`.
LICENCES = {"cc by": "cc-by", "cc by-sa": "cc-by-sa", "cc by-nc": "cc-by-nc",
            "cc by-nc-sa": "cc-by-nc-sa", "cc by-nd": "cc-by-nd", "cc by-nc-nd": "cc-by-nc-nd",
            "cc0": "cc0"}
LANGUAGES = {"eng": "en", "ger": "de", "fre": "fr", "spa": "es", "por": "pt", "ita": "it",
             "chi": "zh", "jpn": "ja", "kor": "ko", "rus": "ru", "pol": "pl", "dut": "nl",
             "swe": "sv", "dan": "da", "nor": "no", "fin": "fi", "tur": "tr", "cze": "cs",
             "hun": "hu", "gre": "el", "ukr": "uk", "ara": "ar", "per": "fa"}
# Europe PMC publication types that are not an article's text.
SKIP_TYPES = frozenset(t.lower() for t in (
    "Published Erratum", "Retraction of Publication", "Retracted Publication",
    "Expression of Concern", "Editorial", "Letter", "Comment", "News", "Newspaper Article",
    "Biography", "Portrait", "Obituary", "Patient Education Handout", "Interview",
    "correction", "retraction", "editorial", "letter", "news", "obituary", "book-review",
    "article-commentary", "addendum", "expression-of-concern", "reply", "discussion",
    "calendar", "announcement", "in-brief", "product-review", "meeting-report", "Patent"))
NOTICE = re.compile(r"^\s*(?:retraction|retracted|correction|corrigendum|erratum|"
                    r"author correction|publisher correction|expression of concern|"
                    r"addendum|reply to|response to|comment on|withdrawn)\b", re.I)
TITLE_MARKUP = re.compile(r"<[^>]{1,40}>")
PMCID = re.compile(r"PMC\d{1,12}\Z")
WALK = re.compile(r"q=(\d+) n=(\d+) c=(\S+?)(?: r=(\d+))?(?: since=(\d{4}-\d{2}-\d{2}))?\Z")
WATCH_IDLE = re.compile(r"watch:(\d{4}-\d{2}-\d{2})\Z")
WATCH_PASS = re.compile(r"watch:(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2}) "
                        r"q=(\d+) n=(\d+) c=(\S+?)(?: r=(\d+))?\Z")

# Titles of a biomedical library in which a building word has a clinical, veterinary or
# social-medicine reading. A hit vetoes the record whatever else the title names. Calibrated
# 2026-11-28 on 1,155 live records (the first page of every query): 743 passed the shared
# title gate, 52 of them were vetoed here (physical-activity / obesity epidemiology of the
# "built environment", smoking studies, animal experiments, clinical work).
CLINICAL = re.compile(
    r"mechanical(?:ly)? ventilat\w+ (?:patients?|children|infants?|neonates?|adults?)|"
    r"\b(?:patients?|infants?|neonat\w+|preterm|icu|intensive care|ards)\b[^.]{0,60}"
    r"\bventilat|\bventilat\w+[^.]{0,40}\b(?:patients?|infants?|neonat\w+|preterm|weaning|"
    r"extubat\w+|tracheo\w+|pneumonia|lung injur\w+|respiratory failure|an(?:a)?esthe\w+)\b|"
    r"\bventilators?\b|(?:non-?invasive|invasive|one-lung|lung[- ]protective|high-frequency|"
    r"assisted|liquid|jet|bag[- ]mask|mouth-to-mouth|pulmonary|alveolar|minute|collateral) "
    r"ventilation|ventilation[-/ ]perfusion|"
    r"\bbone cements?\b|\bcement(?:ed|less|ation)\b|\bcement[- ](?:augment\w+|retained|"
    r"spacers?|leak\w*|fixation|mantle|line)|(?:dental|luting|resin|glass[- ]ionomer|"
    r"zinc[- ]phosphate|calcium[- ](?:phosphate|silicate)|endodontic|orthopa?edic|acrylic|"
    r"pmma|polymethyl\w*|self-adhesive|temporary|root canal) cements?|"
    r"\bdent(?:al|in|ist|ure)\w*|\btooth\b|\bteeth\b|\bendodont|\borthodont|\bperiodont|"
    r"\bprosth\w+|\bimplants?\b|\barthroplast|\bvertebr|\bkyphoplast|\bfemoral\b|\btibial?\b|"
    r"\bhip fractures?\b|\bfracture risk\b|\bknee\b|\bspinal\b|\bsurg(?:ery|ical|eons?)\b|"
    r"\b(?:capacity|team|peace|consensus|community|trust|nation|body|muscle|relationship|"
    r"coalition)[- ]?building\b|"
    r"\bresidential (?:care|treatment|aged|rehabilitation|schools?|program\w*|"
    r"facilit\w+ for|mobility|segregation|proximity|exposure to|addiction|respite|"
    r"child ?care|youth|substance|detox\w*|therap\w+|self-selection)|"
    r"\boccupant (?:injur\w+|kinematics?|restraints?|protection|ejection)|"
    r"\b(?:vehicle|car|aircraft|motor[- ]vehicle|rear[- ]seat|front[- ]seat) occupants?|"
    r"\bindoor (?:residual spray\w*|tanning|cycling|rowing|climbing|soccer|football|"
    r"athlet\w+|training|sports?|volleyball|track|tennis|handball|hockey|swimming|skiing|"
    r"exercise|walking|cats?|dogs?|resting|biting|vector\w*|mosquito\w*)|"
    r"\bmalaria|\banophel|\bmosquito|\bdaylight (?:saving|photodynamic|pdt)|"
    r"\blight(?:ing)? therap\w+|"
    r"\b(?:pigs?|sows?|piglets?|swine|broilers?|hens?|poultry|cattle|cows?|calves|dairy|"
    r"livestock|rabbits?|rodents?|rats?|laying|lambs?|sheep|goats?|horses?|equine|zebrafish|"
    r"drosophila|macaques?|primates?)\b|\b(?:animal|group|individual|social|cage|enriched|"
    r"loose) housing\b|"
    r"\bclinical(?:ly)?\b|\brandomi[sz]ed\b|\bplacebo\b|\btherap(?:y|ies|eutic)\b|"
    r"\bpharmac\w+|\bdrugs?\b|\bcarcinom|\bleuk[ae]mi|\bdiabet|\bstroke\b|\bdementia\b|"
    r"\balzheimer|\bobesity\b|\bbmi\b|\bbody mass\b|\bdepressi\w+|\bsuicid|\bpsychiatr|"
    r"\bmental (?:health|illness|disorder)|\bphysical activity\b|\bsedentary\b|"
    r"\bdiet(?:ary)?\b|\bnutrition|\bfood (?:environment|access|desert|outlet)|"
    r"(?<!polyvinyl )\balcohol|\btobacco|\bsmok(?:ing|ers?) (?:cessation|ban|prevalence|"
    r"status|behaviou?r|among)|\bpregnan|\bbirth ?weight|\bmaternal\b|\bmortality\b|"
    r"\bmorbidity\b|\bepidemiolog|\bcohort\b|\bcross-sectional\b|\bprevalence\b|"
    r"\bincidence of\b",
    re.I,
)


class Unexpected(RuntimeError):
    """Not the expected answer of the search service (outage, challenge, shape change)."""


@dataclass(frozen=True)
class Position:
    """A parsed cursor. `until` is set only inside a watch pass; q is None while watch is idle."""
    q: int | None
    read: int = 0
    mark: str = "*"
    since: date | None = None
    until: date | None = None
    replay: int = 0

    def cursor(self) -> str:
        if self.q is None:
            return f"watch:{self.since}"
        body = (f"q={self.q} n={self.read} c={self.mark}"
                + (f" r={self.replay}" if self.replay else ""))
        if self.until is not None:
            return f"watch:{self.since}:{self.until} {body}"
        return body + (f" since={self.since}" if self.since else "")


def parse_position(cursor: str) -> Position:
    """Every cursor form of the module docstring. Raises ValueError."""
    cursor = cursor.strip()
    try:
        if match := WALK.match(cursor):
            q, read, mark, replay, since = match.groups()
            position = Position(int(q), int(read), mark,
                                date.fromisoformat(since) if since else None,
                                replay=int(replay or 0))
        elif match := WATCH_IDLE.match(cursor):
            return Position(None, since=date.fromisoformat(match.group(1)))
        elif match := WATCH_PASS.match(cursor):
            since, until, q, read, mark, replay = match.groups()
            position = Position(int(q), int(read), mark, date.fromisoformat(since),
                                date.fromisoformat(until), replay=int(replay or 0))
            if position.until < position.since:
                raise ValueError("watch window ends before it starts")
        else:
            raise ValueError("unknown form")
    except ValueError as exc:
        raise ValueError(
            "cursor must be 'q=<i> n=<read> c=<cursorMark>[ r=<replay>][ since=<date>]', "
            f"'watch:<date>' or 'watch:<date>:<date> q=.. n=.. c=..[ r=..]': {cursor!r} ({exc})"
        ) from exc
    if position.replay > MAX_REPLAYS:
        raise ValueError(f"cursor replay count is above {MAX_REPLAYS}: {cursor!r}")
    return position


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def query_text(q: int, window: tuple[date, date] | None) -> str:
    text = f"{QUERIES[q][0]} AND {BASE}"
    if window:
        span = f"[{window[0].isoformat()} TO {window[1].isoformat()}]"
        text += f" AND (FIRST_IDATE:{span} OR FT_CDATE:{span})"
    return text


class Pacer:
    """One clock for every request this run sends to the host (robots.txt and searches)."""

    def __init__(self) -> None:
        self.delay = DELAY
        self.last: float | None = None

    def wait(self) -> None:
        if self.last is not None and (pause := self.last + self.delay - time.monotonic()) > 0:
            time.sleep(pause)
        self.last = time.monotonic()


def access_delay(pacer: Pacer) -> float:
    """Seconds between requests, from the host's robots.txt as it is NOW (read afresh, never a
    cached copy; the loader's later lookup in this round sees the same answer). Raises
    Unexpected when the REST path is not permitted, an AI-training opt-out covers it, the file
    cannot be read, or the Crawl-delay has grown beyond what a bounded run can honour."""
    pacer.wait()
    try:
        allowed, robots_delay, refusal = robots_policy.judge(robots_policy.refresh(API), API)
    except robots_policy.RobotsUnavailable as exc:
        raise Unexpected(f"robots.txt of www.ebi.ac.uk is unavailable: {exc}") from exc
    finally:
        pacer.last = time.monotonic()
    if not allowed:
        raise Unexpected("robots.txt of www.ebi.ac.uk now disallows the REST search path")
    if refusal:
        raise Unexpected(f"robots.txt of www.ebi.ac.uk states an AI-training opt-out: {refusal}")
    delay = max(DELAY, robots_delay or 0.0)
    if delay > MAX_DELAY:
        raise Unexpected(f"robots Crawl-delay of www.ebi.ac.uk is now {delay:g} s")
    pacer.delay = delay
    return delay


def _answer(text: str, mark: str, size: int) -> dict:
    params = {"query": text, "format": "json", "resultType": "core", "pageSize": size,
              "cursorMark": mark, "sort": SORT}
    response = requests.get(API, params=params, timeout=90,
                            headers={**UA, "Accept": "application/json"})
    if response.status_code != 200:
        raise Unexpected(f"Europe PMC answered HTTP {response.status_code}")
    try:
        answer = response.json()
    except ValueError as exc:
        raise Unexpected(f"Europe PMC answer is not JSON: {exc}") from exc
    if not isinstance(answer, dict) or isinstance(answer.get("hitCount"), bool) \
            or not isinstance(answer.get("hitCount"), int) or answer["hitCount"] < 0:
        raise Unexpected("Europe PMC answer has no integer hitCount")
    return answer


def fetch_page(q: int, mark: str,
               window: tuple[date, date] | None) -> tuple[list[dict], str | None, int]:
    """(records, the cursorMark of the next page or None at the end of the result set,
    hitCount). Raises Unexpected for anything that is not a well-formed page."""
    answer = _answer(query_text(q, window), mark, PAGE)
    hits = answer["hitCount"]
    result_list = answer.get("resultList")
    if result_list is None and hits == 0:
        records: list = []
    elif isinstance(result_list, dict) and isinstance(result_list.get("result"), list):
        records = result_list["result"]
    else:
        raise Unexpected("Europe PMC answer has no resultList.result array")
    if any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"].strip()
           or not isinstance(r.get("source"), str) or not r["source"].strip() for r in records):
        raise Unexpected("Europe PMC returned a record without id and source")
    if len(records) > PAGE:
        raise Unexpected(f"Europe PMC returned {len(records)} records for a page of {PAGE}")
    following = answer.get("nextCursorMark")
    if following is not None and (not isinstance(following, str) or not following.strip()
                                  or re.search(r"\s", following)):
        raise Unexpected("Europe PMC nextCursorMark is not a usable cursor")
    if following == mark:
        following = None  # the service repeats the cursor at the end of a result set
    if len(records) == PAGE and following is None:
        # A full page is followed by another request (possibly an empty last page). Without a
        # new cursor the walk could neither continue nor prove the end.
        raise Unexpected("Europe PMC returned a full page without a next cursorMark")
    if not records and following is not None:
        raise Unexpected("Europe PMC returned an empty page that still offers a next cursorMark")
    return records, following, hits


def clean_title(title: str) -> str:
    title = " ".join(TITLE_MARKUP.sub("", title.replace("&amp;", "&")).split())
    return title[:-1] if title.endswith(".") and not title.endswith("..") else title


def relevant(title: str) -> bool:
    """The shared built-environment title gate, minus biomedical readings of building words."""
    return bool(title) and find_osti_aec.relevant(title) and not CLINICAL.search(title)


def pmcid_of(record: dict) -> str | None:
    """The PMC id whose full text Europe PMC holds for this record, or None."""
    pmcid = str(record.get("pmcid") or "").strip().upper()
    if not PMCID.match(pmcid):
        return None
    held = record.get("fullTextIdList")
    ids = held.get("fullTextId") if isinstance(held, dict) else None
    if not isinstance(ids, list) or pmcid not in {str(i).strip().upper() for i in ids}:
        return None
    return pmcid


def is_patent(record: dict) -> bool:
    kinds = record.get("pubTypeList")
    kinds = kinds.get("pubType") if isinstance(kinds, dict) else None
    return (str(record.get("source") or "").upper() == "PAT"
            or any("patent" in str(k).lower() for k in (kinds if isinstance(kinds, list) else ())))


def licence(record: dict, pmcid: str) -> tuple[str, str]:
    """(licence tag, evidence) from the record's `license` field; fail closed to unverified."""
    stated = " ".join(str(record.get("license") or "").lower().split())
    if tag := LICENCES.get(stated):
        return tag, (f"discovery: Europe PMC search record {pmcid} (open-access subset), "
                     f"licence field '{stated}'; the loader verifies the fetched article's "
                     "own <license> statement")
    if stated:
        return "unverified", (f"discovery: Europe PMC search record {pmcid}: licence field "
                              f"'{stated[:80]}' is not a licence of the registry vocabulary")
    return "unverified", (f"discovery: Europe PMC search record {pmcid} is in the open-access "
                          "subset but states no licence")


def candidate(record: dict, today: str, q: int) -> dict | None:
    if is_patent(record) or str(record.get("isOpenAccess") or "").upper() != "Y":
        return None
    pmcid = pmcid_of(record)
    title = clean_title(str(record.get("title") or ""))
    if pmcid is None or len(title.split()) < 3 or NOTICE.match(title):
        return None
    kinds = record.get("pubTypeList")
    kinds = kinds.get("pubType") if isinstance(kinds, dict) else []
    if any(str(k).lower() in SKIP_TYPES for k in (kinds if isinstance(kinds, list) else ())):
        return None
    year = str(record.get("pubYear") or "")
    if not year.isdigit() or int(year) < MIN_YEAR:
        return None
    if not relevant(title):
        return None
    tag, evidence = licence(record, pmcid)
    entry = {
        "id": f"{PREFIX}{pmcid.lower()}-{registry.slug(title)[:44]}".rstrip("-"),
        "title": title[:150], "url": f"{REST}/{pmcid}/fullTextXML",
        "source": SOURCE, "license": tag,
        "topic": QUERIES[q][1] or bes_relevance.topic_for(title), "format": "jats",
        "document_type": "journal-article",
        "license_evidence": evidence, "rights_verified_at": today,
    }
    if language := LANGUAGES.get(str(record.get("language") or "").strip().lower()):
        entry["language"] = language
    published = str(record.get("firstPublicationDate") or "")[:10]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
        entry["published_at"] = published
    if (doi := dedup.normalize_pid(record.get("doi") or "")) and doi.startswith("doi:"):
        entry["persistent_id"] = doi
    return entry


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cursor", default="q=0 n=0 c=*",
                    help="'q=<i> n=<read> c=<cursorMark>[ r=<replay>][ since=<date>]', "
                         "'watch:<date>' or 'watch:<date>:<date> q=.. n=.. c=..[ r=..]'")
    ap.add_argument("--pages", type=int, default=3, help="max search requests this run")
    ap.add_argument("--max", type=int, default=24, help="max new entries this run (exact)")
    ap.add_argument("--append", action="store_true", help="append into the registry")
    args = ap.parse_args(argv)
    if args.pages < 1 or args.max < 1:
        ap.error("--pages and --max must be positive")
    report = Report()
    try:
        position = parse_position(args.cursor)
    except ValueError as exc:
        ap.error(str(exc))
    now = utc_today()
    today = now.isoformat()
    if (position.until or position.since or now) > now:
        ap.error(f"cursor date is in the future: {args.cursor!r}")
    if position.q is not None and position.q >= len(QUERIES):
        ap.error(f"cursor query index {position.q} is outside the {len(QUERIES)} queries: "
                 f"{args.cursor!r}")
    if position.q is None:  # watch, idle
        if now < position.since + timedelta(days=WATCH_DAYS):
            print(f"# 0 NEW Europe PMC articles (watching since {position.since}; next pass "
                  f"{position.since + timedelta(days=WATCH_DAYS)})")
            report.next(position.cursor())
            return
        position = Position(0, since=position.since, until=now)
    elif position.since is None:
        position = replace(position, since=now)
    window = None
    if position.until is not None:
        window = (position.since - timedelta(days=OVERLAP_DAYS), position.until)
    def hold(reason: str, *, failed: bool = False) -> None:
        report.hold(f"{reason} at {position.cursor()}; nothing proposed, retrying next round")
        print("# 0 NEW Europe PMC articles (unexpected answer)")
        if failed:
            print(f"# ERROR: {reason}", file=sys.stderr)
            raise SystemExit(1)

    pacer = Pacer()
    try:
        delay = access_delay(pacer)
    except Unexpected as exc:
        hold(str(exc))
        return

    requests_made = 0

    def ask(request, *arguments):
        """One paced search request; None after a hold (the caller returns)."""
        nonlocal requests_made
        pacer.wait()
        try:
            answer = request(*arguments)
        except Unexpected as exc:
            hold(str(exc))
            return None
        except Exception as exc:
            hold(f"Europe PMC request failed ({type(exc).__name__}): {exc}", failed=True)
        finally:
            pacer.last = time.monotonic()
        requests_made += 1
        return answer

    keys = dedup.open_keys()
    out: list[dict] = []
    scanned = 0
    replays: list[str] = []
    while position.q < len(QUERIES) and requests_made < args.pages and len(out) < args.max:
        page = ask(fetch_page, position.q, position.mark, window)
        if page is None:
            return
        records, following, hits = page
        if window is None and hits == 0:
            hold(f"history query {position.q} has no hits at all (filter or service change)")
            return
        entries = [candidate(r, today, position.q) for r in records]
        keys.prefetch(**dedup.page_keys([e for e in entries if e]))
        finished = True
        for entry in entries:
            if entry is None:
                continue
            u, t = entry["url"].rstrip("/"), registry.norm(entry["title"])
            if u in keys.urls or t in keys.titles or keys.identity_known(entry):
                continue
            if len(out) >= args.max:
                finished = False   # more new articles on this page: read it again next run
                break
            keys.urls.add(u)
            keys.titles.add(t)
            keys.add_identity(entry)
            out.append(entry)
        if not finished:
            break
        scanned += len(records)
        total = position.read + len(records)
        if following is not None:
            position = replace(position, read=total, mark=following)
            continue
        if (missing := hits - total) > 0:
            # The pages of this pass hold fewer records than the service reports: a record was
            # not read. Read the query again from its first page (once); never move on short.
            if position.replay >= MAX_REPLAYS:
                hold(f"query {position.q} ended after {total} of {hits} reported records, also "
                     "on the replay from its first page")
                return
            replays.append(f"query {position.q} ended after {total} of {hits} reported "
                           "records: replaying it from its first page")
            position = replace(position, read=0, mark="*", replay=position.replay + 1)
            continue
        position = replace(position, q=position.q + 1, read=0, mark="*", replay=0)

    keys.uniquify_ids(out)
    by_licence: dict[str, int] = {}
    for entry in out:
        by_licence[entry["license"]] = by_licence.get(entry["license"], 0) + 1
    mode = (f"watch pass {window[0]}..{window[1]}" if window else "history walk")
    print(f"# {len(out)} NEW Europe PMC articles ({mode}; {scanned} records in completed pages "
          f"over {requests_made} search requests at {delay:g} s; deduped vs manifest + registry "
          "+ blocklist + DOI)")
    print(f"# by licence (discovery record; the loader verifies the payload): {by_licence}")
    for line in replays:
        print(f"# {line}")
    print("# --- review, then --append, then scripts/build_corpus.py ---")
    print(yaml.safe_dump(out, sort_keys=False, allow_unicode=True))
    if args.append and out:
        counts = registry.append_entries(out)
        print(f"# appended {len(out)} entries to the registry: {counts}", file=sys.stderr)
    if position.q >= len(QUERIES):
        # Finished: a watch pass hands its end date to the next window, a history walk the day
        # it started. Never EXHAUSTED: Europe PMC keeps growing.
        done = position.until if position.until is not None else position.since
        report.next(Position(None, since=done).cursor())
    else:
        report.next(position.cursor())


if __name__ == "__main__":
    main()
