"""scripts/find_europepmc.py: bounded Europe PMC walk — gate, licence, cursor, holds, watch."""
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import find_europepmc as fe
import lint_registry
import registry
import robots_policy


def _today():
    return datetime.now(timezone.utc).date()


def record(n, title="Model predictive control of a heat pump in an office building", **over):
    pmcid = f"PMC{1000 + n}"
    rec = {"id": str(n), "source": "MED", "pmcid": pmcid, "doi": f"10.3390/s{n:05d}",
           "title": f"{title} {n}.", "license": "cc by", "language": "eng", "pubYear": "2024",
           "firstPublicationDate": "2024-05-02", "isOpenAccess": "Y", "inEPMC": "Y",
           "fullTextIdList": {"fullTextId": [pmcid]},
           "pubTypeList": {"pubType": ["research-article", "Journal Article"]}}
    rec.update(over)
    return rec


def page(records, following="NEXT1", hits=None):
    body = {"version": "6.9", "hitCount": len(records) if hits is None else hits,
            "resultList": {"result": records}}
    if following is not None:
        body["nextCursorMark"] = following
    return body


def _setup(monkeypatch, tmp_path, answers, known=None, robots=(True, 10.0), refusal=None):
    """Canned search answers, a private dedup session, a fresh-robots answer and a fake clock
    (sleep advances it), so pacing is measured without waiting."""
    known = known or (set(), set(), set())
    calls, queue = [], iter(answers)

    def get(url, params=None, **kwargs):
        calls.append(dict(params or {}))
        assert kwargs["headers"]["User-Agent"].startswith("nekaise-corpus/find_europepmc")
        item = next(queue)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, SimpleNamespace):
            return item
        return SimpleNamespace(status_code=200, json=lambda: item)

    monkeypatch.setattr(fe.requests, "get", get)
    monkeypatch.setattr(fe.dedup, "open_keys", lambda: fe.dedup.from_sets(*known))
    appended = []
    monkeypatch.setattr(fe.registry, "append_entries", appended.extend)
    robots_reads = []

    def refresh(url):
        robots_reads.append(url)
        if isinstance(robots, Exception):
            raise robots
        return {"status": "ok", "text": "", "fetched_at": 0.0}

    monkeypatch.setattr(fe.robots_policy, "refresh", refresh)
    monkeypatch.setattr(fe.robots_policy, "judge",
                        lambda rec, url: (robots[0], robots[1], refusal))
    clock = {"now": 1000.0}
    sleeps = []

    def sleep(seconds):
        sleeps.append(round(seconds, 3))
        clock["now"] += seconds

    monkeypatch.setattr(fe.time, "sleep", sleep)
    monkeypatch.setattr(fe.time, "monotonic", lambda: clock["now"])
    files = {n: tmp_path / n for n in ("next", "exhausted", "hold")}
    monkeypatch.setenv("NEKAISE_ROTATION_NEXT_FILE", str(files["next"]))
    monkeypatch.setenv("NEKAISE_BACKEND_EXHAUSTED_FILE", str(files["exhausted"]))
    monkeypatch.setenv("NEKAISE_ROTATION_HOLD_FILE", str(files["hold"]))
    files["robots"] = robots_reads
    return calls, appended, files, sleeps


def run(*argv):
    fe.main([*argv, "--append"])


# ------------------------------------------------------------------------------- pure functions
def test_entry_shape_licence_identity_and_lint():
    e = fe.candidate(record(7), "2026-11-28", 3)
    assert e["id"].startswith("epm-pmc1007-model-predictive-control")
    assert e["url"] == "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC1007/fullTextXML"
    assert e["title"] == "Model predictive control of a heat pump in an office building 7"
    assert (e["source"], e["format"], e["license"]) == ("europepmc", "jats", "cc-by")
    assert e["topic"] == "equipment_systems" and e["language"] == "en"
    assert e["persistent_id"] == "doi:10.3390/s00007" and e["published_at"] == "2024-05-02"
    assert "PMC1007" in e["license_evidence"] and "license_url" not in e
    assert registry.shard_filename(e["id"]) == "europepmc.yaml"
    assert not lint_registry.entry_errors(e, "europepmc.yaml")


@pytest.mark.parametrize("stated, tag", [
    ("cc by", "cc-by"), ("CC BY-SA", "cc-by-sa"), ("cc by-nc", "cc-by-nc"),
    ("cc by-nc-sa", "cc-by-nc-sa"), ("cc by-nd", "cc-by-nd"), ("cc by-nc-nd", "cc-by-nc-nd"),
    ("cc0", "cc0"), (None, "unverified"), ("", "unverified"), ("publisher specific", "unverified"),
    ("cc by 4.0 or later maybe", "unverified"),
])
def test_licence_field_maps_exactly_and_fails_closed(stated, tag):
    e = fe.candidate(record(1, license=stated), "2026-11-28", 0)
    assert e["license"] == tag
    assert e["license"] in registry.KNOWN_LICENSES


def test_topic_by_title_when_the_query_has_none():
    assert fe.QUERIES[1][1] is None
    e = fe.candidate(record(1, title="Fault detection for chillers in a commercial building"),
                     "2026-11-28", 1)
    assert e["topic"] == "commissioning_fdd"


@pytest.mark.parametrize("over", [
    {"source": "PAT"},
    {"pubTypeList": {"pubType": ["Patent"]}},
    {"isOpenAccess": "N"},
    {"pmcid": None},
    {"pmcid": "PPR123"},
    {"fullTextIdList": {"fullTextId": ["PMC999999"]}},      # full text of another record
    {"fullTextIdList": None},
    {"pubYear": "1921"},
    {"pubYear": ""},
    {"pubTypeList": {"pubType": ["Published Erratum"]}},
    {"pubTypeList": {"pubType": ["research-article", "Retraction of Publication"]}},
    {"pubTypeList": {"pubType": ["Editorial"]}},
    {"title": "Correction: heat pump control in an office building"},
    {"title": "HVAC"},
    {"title": ""},
])
def test_records_that_are_never_proposed(over):
    rec = record(1)
    rec.update(over)
    assert fe.candidate(rec, "2026-11-28", 0) is None


@pytest.mark.parametrize("title", [
    "Thermal comfort and energy use of office buildings in a hot climate",
    "Chloride ingress in reinforced concrete bridge decks",
    "Indoor air quality audit in a hotel building",
    "Hospital ventilation simulation for exposure to contaminants",
    "Fatigue of polyvinyl alcohol fiber reinforced concrete beams",
    "Occupancy detection for HVAC control with CO2 sensors",
])
def test_gate_keeps_engineering_titles(title):
    assert fe.relevant(title)


@pytest.mark.parametrize("title", [
    "Lung-protective mechanical ventilation in patients with ARDS",
    "Noninvasive ventilation after extubation in preterm infants",
    "Bone cement implantation syndrome in hip arthroplasty",
    "Bond strength of glass ionomer cement to dentin",
    "Capacity building for district health teams",
    "Residential care homes and dementia outcomes: a cohort study",
    "Indoor residual spraying and malaria incidence",
    "Built environment and physical activity in older adults",
    "Housing conditions and welfare of laying hens",
    "Building blocks of the genome",
    "Seat belt use and occupant injury in vehicle crashes",
    "Daylight saving time and myocardial infarction",
    "A randomized trial of air conditioning for heat illness",
])
def test_gate_drops_biomedical_readings(title):
    assert not fe.relevant(title)


def test_queries_never_admit_patents_and_always_filter_open_full_text():
    for index in range(len(fe.QUERIES)):
        text = fe.query_text(index, None)
        assert "NOT SRC:PAT" in text and "OPEN_ACCESS:y" in text and "HAS_FT:y" in text
        assert f"PUB_YEAR:[{fe.MIN_YEAR} TO" in text
        assert all(topic is None or topic in lint_registry.TOPICS
                   for _q, topic in fe.QUERIES)
    windowed = fe.query_text(0, (_today() - timedelta(days=9), _today()))
    assert "FIRST_IDATE:[" in windowed and "FT_CDATE:[" in windowed  # both dates (Codex)


@pytest.mark.parametrize("cursor", [
    "q=0 n=0 c=*", "q=3 n=120 c=AoJ4zdzInsECKDMx+/= since=2026-11-28",
    "q=3 n=0 c=* r=1 since=2026-11-28", "q=3 n=50 c=AoJ4 r=1",
    "watch:2026-11-28", "watch:2026-11-20:2026-11-28 q=2 n=50 c=AoIIQCE3",
    "watch:2026-11-20:2026-11-28 q=2 n=0 c=* r=1",
])
def test_cursor_round_trip(cursor):
    assert fe.parse_position(cursor).cursor() == cursor


@pytest.mark.parametrize("cursor", [
    "", "END", "q=0 p=1", "q=0 n=0", "q=0 n=0 o=3 c=*", "q=x n=0 c=*",
    "watch:2026-13-40", "watch:2026-11-28:2026-11-20 q=0 n=0 c=*", "q=0 n=0 c=a b",
    "q=0 n=0 c=* r=2", "q=0 n=0 c=* r=x",
])
def test_bad_cursors_are_refused(cursor):
    with pytest.raises(ValueError):
        fe.parse_position(cursor)


# ------------------------------------------------------------------------------------ the walk
def test_walk_proposes_exactly_max_and_leaves_the_cursor_on_the_unfinished_page(monkeypatch,
                                                                              tmp_path):
    records = [record(n) for n in range(10)]
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [page(records, "M2", hits=400)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=0 n=0 c=*", "--pages", "3", "--max", "4")
    assert len(appended) == 4 and len(calls) == 1
    # oldest full-text date first: a record that gains its full text sorts after the cursor
    assert calls[0]["cursorMark"] == "*" and calls[0]["sort"] == "FT_CDATE_D asc"
    # no position inside the page is stored: same page, nothing counted yet
    assert files["next"].read_text() == f"q=0 n=0 c=* since={_today()}\n"
    assert not files["hold"].exists()


def _known_after(entries):
    return ({e["url"].rstrip("/") for e in entries}, {registry.norm(e["title"]) for e in entries},
            set())


def test_replayed_page_cannot_skip_a_record_that_moved_between_runs(monkeypatch, tmp_path):
    """Review regression: after records 0-3 were proposed, record 0 leaves the result set and
    everything shifts by one. A stored offset would skip record 4; the replay proposes it."""
    first = [record(n) for n in range(10)]
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [page(first, "M2", hits=400)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=0 n=0 c=*", "--pages", "1", "--max", "4")
    proposed = list(appended)
    assert [e["url"].rsplit("/", 2)[1] for e in proposed] == ["PMC1000", "PMC1001", "PMC1002",
                                                               "PMC1003"]
    shifted = [record(n) for n in range(1, 11)]          # record 0 withdrawn, record 10 enters
    calls, appended, files, _ = _setup(monkeypatch, tmp_path,
                                       [page(shifted, "M2", hits=399)],
                                       known=_known_after(proposed))
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", files_cursor := "q=0 n=0 c=* since=2026-11-20", "--pages", "1", "--max", "4")
    assert calls[0]["cursorMark"] == "*"
    assert [e["url"].rsplit("/", 2)[1] for e in appended] == ["PMC1004", "PMC1005", "PMC1006",
                                                               "PMC1007"]
    assert files["next"].read_text() == files_cursor + "\n"   # three more new records wait


def test_a_page_counts_once_when_every_record_is_handled(monkeypatch, tmp_path):
    records = [record(n) for n in range(10)]
    more = [record(n) for n in range(10, 13)]
    known = _known_after([fe.candidate(r, "2026-11-28", 0) for r in records[:4]])
    calls, appended, files, sleeps = _setup(
        monkeypatch, tmp_path, [page(records, "M2", hits=13), page(more, None, hits=13)],
        known=known)
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=0 n=0 c=* since=2026-11-20", "--pages", "2", "--max", "20")
    assert [e["url"].rsplit("/", 2)[1] for e in appended] == [f"PMC{1000 + n}"
                                                              for n in range(4, 13)]
    assert [c["cursorMark"] for c in calls] == ["*", "M2"]
    # one clock for robots.txt and the searches: a full delay before EACH search request
    assert sleeps == [10.0, 10.0] and len(files["robots"]) == 1
    # the short page without a continuation ended query 0: next query, first page
    assert files["next"].read_text() == "q=1 n=0 c=* since=2026-11-20\n"
    assert not files["hold"].exists()


def test_page_budget_stops_the_run_at_a_page_boundary(monkeypatch, tmp_path):
    first = [record(n, title="Zebrafish genome assembly") for n in range(10)]   # none kept
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [page(first, "M2", hits=90)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=2 n=30 c=M1 since=2026-11-20", "--pages", "1", "--max", "24")
    assert appended == [] and len(calls) == 1
    assert files["next"].read_text() == "q=2 n=40 c=M2 since=2026-11-20\n"


def test_a_short_page_with_a_continuation_is_followed_not_taken_as_the_end(monkeypatch,
                                                                         tmp_path):
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [
        page([record(1), record(2)], "M2", hits=5), page([record(3)], "M3", hits=5),
        page([record(4), record(5)], None, hits=5)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=0 n=0 c=* since=2026-11-20", "--pages", "3")
    assert [c["cursorMark"] for c in calls] == ["*", "M2", "M3"] and len(appended) == 5
    assert files["next"].read_text() == "q=1 n=0 c=* since=2026-11-20\n"


def test_a_repeated_cursor_is_the_end_of_the_result_set(monkeypatch, tmp_path):
    calls, appended, files, _ = _setup(monkeypatch, tmp_path,
                                       [page([record(1)], "M1", hits=21)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=0 n=20 c=M1 since=2026-11-20", "--pages", "1")
    assert len(appended) == 1
    assert files["next"].read_text() == "q=1 n=0 c=* since=2026-11-20\n"


def test_known_url_title_and_doi_are_skipped(monkeypatch, tmp_path):
    records = [record(1), record(2), record(3), record(4)]
    known = ({"https://www.ebi.ac.uk/europepmc/webservices/rest/PMC1001/fullTextXML"},
             {registry.norm(fe.clean_title(records[1]["title"]))}, set())
    keys = fe.dedup.from_sets(*known, pids={"doi:10.3390/s00003"})
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [page(records, None)])
    monkeypatch.setattr(fe.dedup, "open_keys", lambda: keys)
    run("--cursor", "q=0 n=0 c=*", "--pages", "1")
    assert [e["persistent_id"] for e in appended] == ["doi:10.3390/s00004"]


def test_last_query_hands_over_to_watch_on_the_day_the_walk_started(monkeypatch, tmp_path):
    last = len(fe.QUERIES) - 1
    _, appended, files, _ = _setup(monkeypatch, tmp_path, [page([record(1)], None)])
    run("--cursor", f"q={last} n=0 c=* since=2026-11-01")
    assert len(appended) == 1
    assert files["next"].read_text() == "watch:2026-11-01\n"
    assert not files["exhausted"].exists()         # never EXHAUSTED


def test_recent_watch_cursor_makes_no_request_at_all(monkeypatch, tmp_path):
    calls, _, files, _ = _setup(monkeypatch, tmp_path, [])
    cursor = f"watch:{_today()}"
    run("--cursor", cursor)
    assert calls == [] and files["robots"] == []
    assert files["next"].read_text() == cursor + "\n"


def test_due_watch_pass_overlaps_and_ends_on_today(monkeypatch, tmp_path):
    since = _today() - timedelta(days=fe.WATCH_DAYS)
    answers = [page([], None, hits=0)] * len(fe.QUERIES)
    answers[0] = page([record(5)], None)
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, answers)
    run("--cursor", f"watch:{since}", "--pages", str(len(fe.QUERIES)))
    start = since - timedelta(days=fe.OVERLAP_DAYS)
    span = f"[{start} TO {_today()}]"
    assert all(f"FIRST_IDATE:{span} OR FT_CDATE:{span}" in c["query"] for c in calls)
    assert len(calls) == len(fe.QUERIES) and len(appended) == 1
    assert files["next"].read_text() == f"watch:{_today()}\n"


def test_watch_pass_in_progress_keeps_its_window(monkeypatch, tmp_path):
    since, until = _today() - timedelta(days=9), _today() - timedelta(days=1)
    calls, _, files, _ = _setup(monkeypatch, tmp_path, [page([], None, hits=0)])
    run("--cursor", f"watch:{since}:{until} q=4 n=0 c=*", "--pages", "1")
    assert f"TO {until}]" in calls[0]["query"]
    assert files["next"].read_text() == f"watch:{since}:{until} q=5 n=0 c=*\n"


# -------------------------------------------------------------------- the end of a query
def test_a_query_that_ends_short_is_replayed_from_its_first_page_not_excused(monkeypatch,
                                                                           tmp_path):
    """Review regression: the last page returns one RECENT article and the service reports 2
    records. A count of recent full texts would 'explain' the gap with that same article and
    skip an old record for good. The query is read again instead, and the old record (now
    first in the result set) is proposed."""
    recent = record(9, firstPublicationDate="2026-11-20")
    old = record(3, firstPublicationDate="2012-01-01")
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [
        page([recent], None, hits=2),                 # the walk's last page: 1 read, 2 reported
        page([old, recent], None, hits=2)])           # the replay from the first page
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=1 n=0 c=* since=2026-11-20", "--pages", "2")
    assert [c["cursorMark"] for c in calls] == ["*", "*"]
    assert "FT_CDATE" not in calls[1]["query"]        # no aggregate count, the plain query
    assert [e["url"].rsplit("/", 2)[1] for e in appended] == ["PMC1009", "PMC1003"]
    assert files["next"].read_text() == "q=2 n=0 c=* since=2026-11-20\n"


def test_a_replay_keeps_its_place_between_runs(monkeypatch, tmp_path):
    calls, appended, files, _ = _setup(monkeypatch, tmp_path,
                                       [page([record(1), record(2)], None, hits=25)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=1 n=20 c=M1 since=2026-11-20", "--pages", "1")
    assert len(appended) == 2 and len(calls) == 1
    assert files["next"].read_text() == "q=1 n=0 c=* r=1 since=2026-11-20\n"
    full = [record(n) for n in range(10, 20)]
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, [page(full, "R2", hits=25)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=1 n=0 c=* r=1 since=2026-11-20", "--pages", "1")
    assert files["next"].read_text() == "q=1 n=10 c=R2 r=1 since=2026-11-20\n"


def test_a_query_still_short_after_its_replay_holds(monkeypatch, tmp_path):
    reason, calls = _held(monkeypatch, tmp_path, [page([record(1), record(2)], None, hits=900)],
                          cursor="q=1 n=20 c=M1 r=1 since=2026-11-20")
    assert "ended after 22 of 900" in reason and "also on the replay" in reason
    assert len(calls) == 1


def test_a_complete_replay_moves_on_and_clears_the_replay_mark(monkeypatch, tmp_path):
    calls, appended, files, _ = _setup(monkeypatch, tmp_path,
                                       [page([record(1), record(2)], None, hits=22)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=1 n=20 c=M1 r=1 since=2026-11-20", "--pages", "1")
    assert files["next"].read_text() == "q=2 n=0 c=* since=2026-11-20\n"


def test_watch_pass_replays_within_its_own_window(monkeypatch, tmp_path):
    since, until = _today() - timedelta(days=9), _today() - timedelta(days=1)
    calls, _, files, _ = _setup(monkeypatch, tmp_path, [
        page([record(1)], None, hits=2), page([record(2), record(1)], None, hits=2)])
    run("--cursor", f"watch:{since}:{until} q=4 n=0 c=*", "--pages", "2")
    assert calls[0]["query"] == calls[1]["query"] and f"TO {until}]" in calls[1]["query"]
    assert files["next"].read_text() == f"watch:{since}:{until} q=5 n=0 c=*\n"


def test_more_records_than_reported_is_not_a_shortfall(monkeypatch, tmp_path):
    calls, appended, files, _ = _setup(monkeypatch, tmp_path,
                                       [page([record(1), record(2)], None, hits=21)])
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=1 n=20 c=M1 since=2026-11-20", "--pages", "1")
    assert len(calls) == 1 and files["next"].read_text() == "q=2 n=0 c=* since=2026-11-20\n"


# ----------------------------------------------------------------------------------- the holds
def _held(monkeypatch, tmp_path, answers, cursor="q=1 n=20 c=M1 since=2026-11-20", **kw):
    calls, appended, files, _ = _setup(monkeypatch, tmp_path, answers, **kw)
    monkeypatch.setattr(fe, "PAGE", 10)
    fe.main(["--cursor", cursor, "--append"])
    assert appended == [] and not files["next"].exists()
    return files["hold"].read_text(), calls


@pytest.mark.parametrize("answer, why", [
    (SimpleNamespace(status_code=503, json=lambda: {}), "HTTP 503"),
    (SimpleNamespace(status_code=202, json=lambda: {}), "HTTP 202"),
    (SimpleNamespace(status_code=200, json=lambda: (_ for _ in ()).throw(ValueError("html"))),
     "not JSON"),
    ([], "no integer hitCount"),
    ({"errCode": 500, "errMsg": "x"}, "no integer hitCount"),
    ({"hitCount": True, "resultList": {"result": []}}, "no integer hitCount"),
    ({"hitCount": -1, "resultList": {"result": []}}, "no integer hitCount"),
    ({"hitCount": 5}, "no resultList.result array"),
    ({"hitCount": 5, "resultList": {}}, "no resultList.result array"),          # review F1
    ({"hitCount": 5, "resultList": {"result": None}}, "no resultList.result array"),
    ({"hitCount": 5, "resultList": {"result": "x"}}, "no resultList.result array"),
    ({"hitCount": 5, "resultList": {"result": ["x"]}}, "without id and source"),
    ({"hitCount": 5, "resultList": {"result": [{}]}}, "without id and source"),
    ({"hitCount": 5, "resultList": {"result": [{"id": "1"}]}}, "without id and source"),
    ({"hitCount": 5, "resultList": {"result": [{"id": " ", "source": "MED"}]}},
     "without id and source"),
    ({"hitCount": 5, "resultList": {"result": [{"id": "1", "source": "MED"}]},
      "nextCursorMark": "a b"}, "nextCursorMark"),
    ({"hitCount": 5, "resultList": {"result": [{"id": "1", "source": "MED"}]},
      "nextCursorMark": 7}, "nextCursorMark"),
    ({"hitCount": 5, "resultList": {"result": []}, "nextCursorMark": "M9"}, "empty page"),
])
def test_unexpected_answers_hold_the_cursor(monkeypatch, tmp_path, answer, why):
    reason, _ = _held(monkeypatch, tmp_path, [answer])
    assert why in reason and "q=1 n=20 c=M1" in reason


def test_a_full_page_of_empty_record_objects_holds(monkeypatch, tmp_path):
    """Review regression F1: 50 empty objects must not read as 50 rejected candidates."""
    reason, _ = _held(monkeypatch, tmp_path, [page([{} for _ in range(10)], "M2", hits=500)])
    assert "without id and source" in reason


def test_full_page_without_a_new_cursor_holds(monkeypatch, tmp_path):
    full = [record(n) for n in range(10)]
    reason, _ = _held(monkeypatch, tmp_path, [page(full, None, hits=500)])
    assert "full page without a next cursorMark" in reason
    reason, _ = _held(monkeypatch, tmp_path, [page(full, "M1", hits=500)])
    assert "full page without a next cursorMark" in reason


def test_history_query_without_hits_is_a_filter_or_service_change(monkeypatch, tmp_path):
    reason, _ = _held(monkeypatch, tmp_path, [page([], None, hits=0)],
                      cursor="q=1 n=0 c=* since=2026-11-20")
    assert "no hits at all" in reason


def test_a_hold_after_a_good_page_proposes_nothing_of_that_run(monkeypatch, tmp_path):
    full = [record(n) for n in range(10)]
    reason, calls = _held(monkeypatch, tmp_path, [page(full, "M2", hits=500), {"hitCount": 5}],
                          cursor="q=1 n=0 c=* since=2026-11-20")
    assert len(calls) == 2 and "no resultList.result array" in reason


def test_network_failure_holds_and_fails_the_run(monkeypatch, tmp_path):
    _, appended, files, _ = _setup(monkeypatch, tmp_path, [ConnectionError("down")])
    with pytest.raises(SystemExit) as exit_info:
        fe.main(["--cursor", "q=1 n=20 c=M1 since=2026-11-20", "--append"])
    assert exit_info.value.code == 1 and appended == []
    assert "request failed" in files["hold"].read_text() and not files["next"].exists()


@pytest.mark.parametrize("kw, why", [
    ({"robots": (False, None)}, "disallows"),
    ({"refusal": "Disallow for AI crawler gptbot"}, "AI-training opt-out"),
    ({"robots": robots_policy.RobotsUnavailable("HTML page")}, "unavailable"),
    ({"robots": (True, 120.0)}, "Crawl-delay"),
])
def test_robots_changes_hold_before_any_search_request(monkeypatch, tmp_path, kw, why):
    reason, calls = _held(monkeypatch, tmp_path, [], **kw)
    assert why in reason and calls == []


def test_larger_robots_delay_paces_every_request_of_the_run(monkeypatch, tmp_path):
    full = [record(n, title="Zebrafish genome assembly") for n in range(10)]
    calls, _, files, sleeps = _setup(monkeypatch, tmp_path,
                                     [page(full, "M2", hits=90), page(full, "M3", hits=90)],
                                     robots=(True, 30.0))
    monkeypatch.setattr(fe, "PAGE", 10)
    run("--cursor", "q=0 n=0 c=* since=2026-11-20", "--pages", "2")
    assert sleeps == [30.0, 30.0] and len(calls) == 2 and len(files["robots"]) == 1


def test_robots_is_read_afresh_by_every_run_never_from_the_cache(monkeypatch, tmp_path):
    """Review regression F6: a cached Allow from an earlier run must not hide a live Disallow.
    The real robots_policy with a warm memory and disk cache; only the transport is canned."""
    monkeypatch.setattr(robots_policy, "CACHE_DIR", tmp_path / "robots-cache")
    robots_policy.clear_memory()
    served = {"text": "User-agent: *\nCrawl-delay: 10\nAllow: /\n"}
    asked = []

    def transport(url):
        asked.append(url)
        return 200, served["text"].encode()

    monkeypatch.setattr(robots_policy, "_get_manual", transport)
    assert robots_policy.decision(fe.API) == (True, 10.0)       # warms memory and disk
    assert fe.access_delay(fe.Pacer()) == 10.0 and len(asked) == 2
    served["text"] = "User-agent: *\nDisallow: /europepmc/webservices/\n"
    with pytest.raises(fe.Unexpected, match="disallows"):
        fe.access_delay(fe.Pacer())
    assert len(asked) == 3
    # the loader's later lookup in the same round decides from the refreshed record
    assert robots_policy.decision(fe.API)[0] is False and len(asked) == 3
    served["text"] = "<html><title>Just a moment...</title>captcha</html>"
    with pytest.raises(fe.Unexpected, match="unavailable"):
        fe.access_delay(fe.Pacer())
    # an unreadable robots.txt drops the cached record: nobody trusts the last readable answer
    assert not list((tmp_path / "robots-cache").glob("*.json"))
    robots_policy.clear_memory()


@pytest.mark.parametrize("argv", [
    ["--cursor", "q=99 n=0 c=*"], ["--cursor", "watch:2999-01-01"], ["--pages", "0"],
    ["--max", "0"], ["--cursor", "nonsense"], ["--cursor", "q=0 n=0 o=0 c=*"],
])
def test_bad_arguments_exit_without_a_report(monkeypatch, tmp_path, argv):
    _, appended, files, _ = _setup(monkeypatch, tmp_path, [])
    with pytest.raises(SystemExit) as exit_info:
        fe.main(argv)
    assert exit_info.value.code == 2 and appended == []
    assert not files["next"].exists() and not files["hold"].exists()


# ------------------------------------------------------------------------- the loader's side
import build_corpus  # noqa: E402
import jats_text  # noqa: E402

ARTICLE = (b'<?xml version="1.0" encoding="UTF-8"?><article><front><article-meta><title-group>'
           b"<article-title>Heat pump control</article-title></title-group></article-meta>"
           b"</front><body><sec><title>Method</title><p>"
           + b"Ventilation and heating of office buildings need control. " * 30
           + b"</p></sec></body></article>")


def _epm(n=1):
    return {"id": f"epm-pmc{n}-heat-pump-control", "title": "Heat pump control",
            "source": "europepmc", "license": "cc-by", "topic": "equipment_systems",
            "url": f"https://www.ebi.ac.uk/europepmc/webservices/rest/PMC{n}/fullTextXML",
            "format": "jats"}


def _answer(status, body):
    return SimpleNamespace(
        status_code=status, content=body, headers={},
        raise_for_status=lambda: (_ for _ in ()).throw(RuntimeError(f"HTTP {status}"))
        if status >= 400 else None)


def _loader(monkeypatch, tmp_path, answer, robots=(True, 10.0)):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs["headers"]["User-Agent"]))
        return answer(url)

    monkeypatch.setattr(build_corpus.requests, "get", get)
    monkeypatch.setattr(build_corpus.subprocess, "run",
                        lambda *_a, **_k: pytest.fail("Europe PMC rows never use curl"))
    monkeypatch.setattr(build_corpus, "HERE", tmp_path)
    monkeypatch.setattr(build_corpus, "RAW", tmp_path / "raw")
    monkeypatch.setattr(build_corpus, "TEXT", tmp_path / "text")
    monkeypatch.setattr(build_corpus, "HOST_DELAY", {})
    monkeypatch.setattr(build_corpus, "HOST_POLICY", {})
    monkeypatch.setattr(build_corpus, "_tripped_hosts", {})
    monkeypatch.setattr(build_corpus, "_robots_down", {})
    monkeypatch.setattr(build_corpus, "_wait_for_host", lambda *_a, **_k: None)
    monkeypatch.setattr(robots_policy, "decision", lambda url: robots)
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    return calls


def test_loader_host_is_polite_serial_paced_capped_and_robots_checked():
    host = "www.ebi.ac.uk"
    assert host in build_corpus.POLITE_HOSTS
    assert build_corpus.HOST_CONCURRENCY[host] == 1
    assert build_corpus.HOST_DELAY[host] >= fe.DELAY          # robots Crawl-delay: 10
    assert build_corpus.HOST_UA[host] == build_corpus.HONEST_UA
    # the pilot budget: full texts x pace stays near four minutes of the host per round
    assert build_corpus.HOST_RUN_CAP[host] * build_corpus.HOST_DELAY[host] <= 300
    assert build_corpus.is_robots_checked_row(_epm()["id"])
    assert "jats" in lint_registry.FORMATS and "jats" in build_corpus.XML_FORMATS


def test_loader_downloads_and_extracts_a_jats_article(monkeypatch, tmp_path):
    calls = _loader(monkeypatch, tmp_path, lambda _url: _answer(200, ARTICLE))
    row = build_corpus.download_one(_epm())
    assert row["raw_path"] == "raw/europepmc/epm-pmc1-heat-pump-control.xml"
    assert calls == [(_epm()["url"], build_corpus.HONEST_UA)]
    assert build_corpus.HOST_DELAY["www.ebi.ac.uk"] == 10.0   # the live robots Crawl-delay
    done = build_corpus.extract_downloaded(row)
    assert done["status"] == "ok" and done["text_chars"] > 1000
    rendered = (tmp_path / done["text_path"]).read_text()
    assert "# Heat pump control" in rendered and "## Method" in rendered
    assert "<article" not in rendered and "<p>" not in rendered


@pytest.mark.parametrize("body", [
    b"<html><body><p>Full text is not available for this article.</p></body></html>",
    b'<?xml version="1.0"?><error><message>no full text</message></error>',
    b"%PDF-1.7 a pdf where an article was asked",
    b"",
])
def test_a_payload_that_is_not_an_article_is_a_failed_download(monkeypatch, tmp_path, body):
    _loader(monkeypatch, tmp_path, lambda _url: _answer(200, body))
    row = build_corpus.download_one(_epm())
    assert row["status"] == "failed" and not row["raw_path"]
    assert row["error"]
    assert not (tmp_path / "raw").exists() or not list((tmp_path / "raw").rglob("*.xml"))


def test_a_challenge_is_transient_and_opens_the_circuit_without_another_client(monkeypatch,
                                                                             tmp_path):
    calls = _loader(monkeypatch, tmp_path, lambda _url: _answer(
        200, b"<html><head><title>Just a moment...</title></head><body>cf-chl</body></html>"))
    first = build_corpus.download_one(_epm(1))
    second = build_corpus.download_one(_epm(2))
    assert first["transient"] is True and second["transient"] is True
    assert len(calls) == 1 and calls[0][1] == build_corpus.HONEST_UA


@pytest.mark.parametrize("robots, why", [((False, None), "disallows"),
                                         ((True, 60.0), "Crawl-delay")])
def test_loader_defers_when_robots_changes(monkeypatch, tmp_path, robots, why):
    calls = _loader(monkeypatch, tmp_path, lambda _url: pytest.fail("must not request"),
                    robots=robots)
    row = build_corpus.download_one(_epm())
    assert calls == [] and row["status"] == "failed" and row.get("transient") is True
    assert why in row["error"]


def test_extract_for_refuses_a_non_article_instead_of_returning_empty_text():
    with pytest.raises(jats_text.NotJats):
        build_corpus.extract_for("jats", b"<html><body>nope</body></html>")


# ------------------------------------------- rights bound to the fetched payload (review F3)
import hashlib  # noqa: E402
import sys as _sys  # noqa: E402

import licenses  # noqa: E402

CC_BY = "https://creativecommons.org/licenses/by/4.0/"
CC_NC = "https://creativecommons.org/licenses/by-nc/4.0/"
XLINK = 'xmlns:xlink="http://www.w3.org/1999/xlink"'


def _article(licence="", inside="", after=""):
    """`inside`: extra body content (a figure, a table); `after`: sub-articles / responses."""
    return (f'<?xml version="1.0" encoding="UTF-8"?><article {XLINK}><front><article-meta>'
            "<title-group><article-title>Heat pump control</article-title></title-group>"
            f"<permissions><copyright-statement>© 2024 The Authors</copyright-statement>{licence}"
            "</permissions></article-meta></front><body><sec><title>Method</title><p>"
            + "Ventilation and heating of office buildings need control. " * 30
            + f"</p>{inside}</sec></body>{after}</article>").encode()


def _sub(licence="", copyright_line="", tag="sub-article"):
    rights = (f"<permissions>{copyright_line}{licence}</permissions>"
              if licence or copyright_line else "")
    return (f"<{tag}><front-stub><title-group><article-title>Reviewer report</article-title>"
            f"</title-group>{rights}</front-stub><body><p>"
            + "The reviewer discusses the ventilation rates of the building. " * 20
            + f"</p></body></{tag}>")


def _licence(href="", prose="", refs=()):
    attribute = f' xlink:href="{href}"' if href else ""
    inner = "".join(f'<ali:license_ref xmlns:ali="http://www.niso.org/schemas/ali/1.0/">{r}'
                    "</ali:license_ref>" for r in refs)
    return f"<license{attribute}>{inner}<license-p>{prose}</license-p></license>"


@pytest.mark.parametrize("urls, expected", [
    ([CC_BY], ("cc-by", CC_BY)),
    ([CC_BY, "http://creativecommons.org/licenses/by/4.0"], ("cc-by", CC_BY)),
    ([CC_NC], ("cc-by-nc", CC_NC)),
    (["https://creativecommons.org/licenses/by-nc-nd/3.0/"],
     ("cc-by-nc-nd", "https://creativecommons.org/licenses/by-nc-nd/3.0/")),
    (["https://creativecommons.org/licenses/by-sa/4.0/legalcode"],
     ("cc-by-sa", "https://creativecommons.org/licenses/by-sa/4.0/legalcode")),
    (["https://creativecommons.org/publicdomain/zero/1.0/"],
     ("cc0", "https://creativecommons.org/publicdomain/zero/1.0/")),
    ([CC_BY, CC_NC], (None, None)),                                   # two licences
    ([CC_BY, "https://creativecommons.org/licenses/by/3.0/"], (None, None)),   # two versions
    ([CC_BY, "https://creativecommons.org/publicdomain/zero/1.0/"], (None, None)),
    ([CC_BY, "https://www.elsevier.com/open-access/userlicense/1.0/"], (None, None)),
    (["https://example.org/creativecommons.org/licenses/by/4.0/"], (None, None)),
    (["licensed under https://creativecommons.org/licenses/by/4.0/"], (None, None)),
    ([], (None, None)),
])
def test_cc_exact_names_one_licence_and_version_or_nothing(urls, expected):
    assert licenses.cc_exact(urls) == expected


ELSEVIER = "This is an open access article under the {short} license ({url})."
ELS_BY = ELSEVIER.format(short="CC BY", url=CC_BY)
ELS_NC = ELSEVIER.format(short="CC BY-NC", url=CC_NC)
MDPI = ("Licensee MDPI, Basel, Switzerland. This article is an open access article distributed "
        "under the terms and conditions of the Creative Commons Attribution (CC BY) license "
        f"({CC_BY}).")


@pytest.mark.parametrize("licence, expected", [
    # the machine-readable licence, with a reviewed paragraph or none
    (_licence(href=CC_BY, prose=ELS_BY), ("cc-by", CC_BY)),
    (_licence(refs=[CC_NC], prose=ELS_NC), ("cc-by-nc", CC_NC)),
    (_licence(refs=[CC_BY], prose=MDPI), ("cc-by", CC_BY)),
    (_licence(href=CC_BY), ("cc-by", CC_BY)),
    (_licence(href=CC_BY, refs=["http://creativecommons.org/licenses/by/4.0"]),
     ("cc-by", CC_BY)),
    (_licence(href=CC_BY, prose=ELS_BY) + _licence(refs=[CC_BY]), ("cc-by", CC_BY)),
    # a paragraph alone never establishes a licence (review round 5)
    (_licence(prose=ELS_BY), (None, None)),
    (_licence(prose=MDPI), (None, None)),
    (_licence(prose=f"This article may be licensed under CC BY ({CC_BY}) upon payment of a "
                    "fee."), (None, None)),
    (_licence(prose=f'Distributed under <ext-link xlink:href="{CC_BY}">CC BY</ext-link>.'),
     (None, None)),
    # ... and it can only take the machine-readable licence away: any unreviewed sentence
    (_licence(href=CC_BY, prose="Open access."), (None, None)),
    (_licence(href=CC_BY, prose=ELS_BY + " Permission from the publisher is required for "
                                "reuse."), (None, None)),
    (_licence(href=CC_BY, prose="The CC0 waiver applies to the data, but this article cannot "
                                "be reused."), (None, None)),
    (_licence(href=CC_BY, prose=f"This article is not licensed under {CC_BY}."), (None, None)),
    (_licence(href=CC_BY, prose="This article is not licensed under a Creative Commons license. "
                                "All rights reserved."), (None, None)),
    (_licence(href=CC_BY, prose=ELS_BY + " Commercial use is not allowed."), (None, None)),
    (_licence(href=CC_BY, prose=ELS_BY + " Derivative works are prohibited."), (None, None)),
    (_licence(href=CC_BY, prose=ELS_BY + " The article cannot be reused."), (None, None)),
    (_licence(href=CC_BY, prose="This article is licensed CC BY-NC-ND."), (None, None)),
    # a reviewed sentence for another licence than the machine-readable one
    (_licence(href=CC_BY, prose=ELS_NC), (None, None)),
    (_licence(href=CC_BY, prose=ELSEVIER.format(short="CC BY-NC-ND", url=CC_BY)), (None, None)),
    (_licence(href=CC_NC, prose=MDPI), (None, None)),
    # machine-readable values that disagree, inside one element and across two
    (_licence(href=CC_BY, refs=[CC_NC]), (None, None)),
    (_licence(href=CC_BY, prose=ELS_BY) + _licence(href=CC_NC, prose=ELS_NC), (None, None)),
    (_licence(href=CC_BY) + _licence(refs=["https://creativecommons.org/licenses/by/3.0/"]),
     (None, None)),
    # an element without a machine-readable value still has to pass the paragraph check
    (_licence(href=CC_BY, prose=ELS_BY) + _licence(prose="All rights reserved."), (None, None)),
    (_licence(href=CC_BY) + _licence(prose=ELS_BY), ("cc-by", CC_BY)),
    # not Creative Commons, nothing
    (_licence(href="https://www.elsevier.com/open-access/userlicense/1.0/", prose="x"),
     (None, None)),
    (_licence(href=CC_BY, refs=["https://www.elsevier.com/tdm/userlicense/1.0/"]), (None, None)),
    ("", (None, None)),
])
def test_payload_licence_reads_the_articles_own_statement(licence, expected):
    tag, url, how = build_corpus.payload_licence(_article(licence))
    assert (tag, url) == expected and how


COPYRIGHT = "<copyright-statement>© 2010 Elsevier. Reproduced with permission.</copyright-statement>"


@pytest.mark.parametrize("inside, after, expected", [
    # review round 6: the text of a sub-article is extracted with the parent, so its own
    # rights must be the parent's licence
    ("", _sub(_licence(href=CC_NC, prose=ELS_NC)), None),
    ("", _sub(_licence(href=CC_NC, prose=ELS_NC), tag="response"), None),
    ("", _sub(_licence(prose=ELS_BY)), None),                      # prose-only component
    ("", _sub(copyright_line=COPYRIGHT), None),                    # a copyright line, no licence
    ("", _sub(_licence(href=CC_BY, prose="The report cannot be reused.")), None),
    ("", _sub(_licence(href="https://creativecommons.org/licenses/by/3.0/")), None),
    # a reproduced table or figure with rights of its own
    (f"<table-wrap><permissions>{COPYRIGHT}</permissions><table><tbody><tr><td>1</td></tr>"
     "</tbody></table></table-wrap>", "", None),
    (f"<fig><label>Fig. 1</label><permissions>{_licence(href=CC_NC)}</permissions></fig>", "",
     None),
    # components that state exactly the article's licence, or nothing, change nothing
    ("", _sub(_licence(href=CC_BY, prose=ELS_BY)), "cc-by"),
    ("", _sub(), "cc-by"),
    (f"<fig><label>Fig. 1</label><permissions>{_licence(href=CC_BY)}</permissions></fig>",
     _sub(_licence(refs=[CC_BY])), "cc-by"),
])
def test_rights_of_a_rendered_component_can_veto_the_articles_licence(inside, after, expected):
    body = _article(_licence(href=CC_BY, prose=ELS_BY), inside=inside, after=after)
    tag, url, how = build_corpus.payload_licence(body)
    assert tag == expected and how
    if expected is None:
        assert "rendered component" in how


def test_a_component_licence_never_establishes_the_parents():
    body = _article("", after=_sub(_licence(href=CC_BY, prose=ELS_BY)))
    assert build_corpus.payload_licence(body)[:2] == (None, None)
    body = _article(_licence(prose=ELS_BY), after=_sub(_licence(href=CC_BY, prose=ELS_BY)))
    assert build_corpus.payload_licence(body)[:2] == (None, None)


def _fetched(monkeypatch, tmp_path, src, body):
    _loader(monkeypatch, tmp_path, lambda _url: _answer(200, body))
    return build_corpus.download_one(src)


def _source(licence="cc-by"):
    src = {**_epm(), "license": licence, "rights_verified_at": "2026-11-28",
           "license_evidence": "discovery: Europe PMC search record PMC1"}
    return src


def test_matching_payload_licence_is_kept_with_its_url_version_and_payload_hash(monkeypatch,
                                                                             tmp_path):
    body = _article(_licence(href=CC_BY, prose=ELS_BY))
    row = _fetched(monkeypatch, tmp_path, _source("cc-by"), body)
    digest = hashlib.sha256(body).hexdigest()
    assert (row["license"], row["license_url"]) == ("cc-by", CC_BY)
    assert row["license_evidence"].startswith(
        "payload: the <license> element's machine-readable URL")
    assert f"payload sha256={digest}" in row["license_evidence"]
    assert row["payload_rights"] == {
        "reason": "jats-license", "payload_sha256": digest, "licence": "cc-by", "url": CC_BY,
        "original": {"license": "cc-by", "rights_verified_at": "2026-11-28",
                     "license_evidence": "discovery: Europe PMC search record PMC1"}}
    assert row["rights_verified_at"].endswith("Z") and row["raw_path"]


@pytest.mark.parametrize("discovered, licence, expected, why", [
    ("cc-by", _licence(href=CC_NC, prose=ELS_NC), "unverified", "conflict"),    # metadata lied
    ("cc-by-nc", _licence(href=CC_BY, prose=ELS_BY), "unverified", "conflict"),
    ("cc-by", "", "unverified", "no verifiable licence"),                       # nothing stated
    ("cc-by", _licence(prose=ELS_BY), "unverified", "no verifiable licence"),   # prose only
    ("cc-by", _licence(href=CC_BY, refs=[CC_NC]), "unverified", "no verifiable licence"),
    ("cc-by", _licence(href=CC_BY, prose=ELS_BY + " The article cannot be reused."),
     "unverified", "not a reviewed publisher text"),
    ("unverified", "", "unverified", "no verifiable licence"),
    ("unverified", _licence(prose=f"This article may be licensed under CC BY ({CC_BY}) upon "
                                  "payment of a fee."), "unverified", "no verifiable licence"),
    # the search record named no licence, the article itself states one (Codex E1)
    ("unverified", _licence(href=CC_NC, prose=ELS_NC), "cc-by-nc", "states"),
])
def test_missing_ambiguous_or_conflicting_payload_rights_are_unverified(
        monkeypatch, tmp_path, discovered, licence, expected, why):
    row = _fetched(monkeypatch, tmp_path, _source(discovered), _article(licence))
    assert row["license"] == expected and why in row["license_evidence"]
    assert row["raw_path"] and row["error"] is None          # collection never depends on it
    assert ("license_url" in row) is (expected != "unverified")
    assert row["payload_rights"]["original"]["license"] == discovered


def test_a_second_fetch_decides_from_the_discovery_evidence_again(monkeypatch, tmp_path):
    """A conflict must stay a conflict: the reclassified recipe is not its own evidence."""
    body = _article(_licence(href=CC_NC, prose=ELS_NC))
    first = _fetched(monkeypatch, tmp_path, _source("cc-by"), body)
    assert first["license"] == "unverified"
    recipe = {k: first[k] for k in registry.FIELDS if k in first}
    second = _fetched(monkeypatch, tmp_path, recipe, body)
    assert second["license"] == "unverified" and "conflict" in second["license_evidence"]
    assert second["payload_rights"]["original"] == first["payload_rights"]["original"]
    assert second["license_evidence"] == first["license_evidence"]


def test_a_failed_download_keeps_the_discovery_rights_untouched(monkeypatch, tmp_path):
    row = _fetched(monkeypatch, tmp_path, _source("cc-by"), b"<html><body>no</body></html>")
    assert row["status"] == "failed" and row["license"] == "cc-by"
    assert "payload_rights" not in row
    assert row["license_evidence"] == "discovery: Europe PMC search record PMC1"


def test_malformed_article_xml_is_a_recorded_extraction_error_without_text(monkeypatch,
                                                                         tmp_path):
    """Codex D5: the head looks like an article, the body is not well-formed."""
    body = b'<?xml version="1.0"?><article><front><article-meta></article-meta></front><body><p>cut'
    row = _fetched(monkeypatch, tmp_path, _source("cc-by"), body)
    assert row["raw_path"] and row["license"] == "unverified"
    assert "could not be read" in row["license_evidence"]
    done = build_corpus.extract_downloaded(row)
    assert done["error"].startswith("text-extract:") and not done["text_path"]
    assert done["text_chars"] == 0 and not list((tmp_path / "text").glob("*.md"))


@pytest.mark.parametrize("discovered, licence, expected, view", [
    ("cc-by", _licence(href=CC_BY, prose=ELS_BY), "cc-by", "corpus/{id}.md"),
    ("cc-by", _licence(href=CC_NC, prose=ELS_NC), "unverified",
     "collection/unverified/corpus/{id}.md"),
    ("cc-by", _licence(prose=ELS_BY), "unverified", "collection/unverified/corpus/{id}.md"),
    ("unverified", _licence(href=CC_NC, prose=ELS_NC), "cc-by-nc",
     "collection/nc/corpus/{id}.md"),
    # review round 6: a CC BY parent whose sub-article is CC BY-NC is not an open document
    ("cc-by", _licence(href=CC_BY, prose=ELS_BY) + "SUBARTICLE", "unverified",
     "collection/unverified/corpus/{id}.md"),
])
def test_pipeline_puts_the_payload_decision_in_registry_manifest_and_view(
        tmp_path, monkeypatch, discovered, licence, expected, view):
    import clean_corpus
    import pipeline_repo
    import store
    from test_openalex_sim import fake_transport

    src = _source(discovered)
    root = pipeline_repo.write_repo(tmp_path / "repo", entries=[src], policy={})
    pipeline_repo.point(monkeypatch, root, policy={})
    if licence.endswith("SUBARTICLE"):
        body = _article(licence[:-len("SUBARTICLE")],
                        after=_sub(_licence(href=CC_NC, prose=ELS_NC)))
    else:
        body = _article(licence)
    fake_transport(monkeypatch, {src["url"]: (200, {}, body)})
    monkeypatch.setattr(robots_policy, "decision", lambda url: (True, None))
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    monkeypatch.setattr(build_corpus, "_robots_down", {})
    monkeypatch.setattr(build_corpus, "_tripped_hosts", {})
    monkeypatch.setattr(build_corpus, "HOST_DELAY", {})
    monkeypatch.setattr(_sys, "argv", ["build_corpus.py", "--workers", "1"])
    build_corpus.main()
    monkeypatch.setattr(_sys, "argv", ["clean_corpus.py", "--workers", "1", "--rules", "none"])
    clean_corpus.main()
    rec = pipeline_repo.manifest_rows(root)[src["id"]]
    with store.FileStore(root).read() as stored:
        entry = stored.get_entries([src["id"]])[src["id"]]
    assert lint_registry.manifest_errors(rec, entry) == []
    assert lint_registry.entry_errors(entry, "registry") == []
    assert entry["license"] == rec["license"] == expected
    assert entry["license_evidence"] == rec["license_evidence"]
    assert entry["license_evidence"].startswith("payload: ")
    assert entry.get("license_url") == rec.get("license_url")
    assert rec["corpus_path"] == view.format(id=src["id"])
    assert (root / rec["corpus_path"]).exists()
    rendered = (root / rec["text_path"]).read_text()
    assert f"license: {expected}" in rendered.split("---")[0]
    if licence.endswith("SUBARTICLE"):     # the sub-article IS in the text, hence the veto
        assert "The reviewer discusses the ventilation rates" in rendered
        assert "rendered component (<sub-article>)" in rec["license_evidence"]
    # the raw original was released after the commit; its hash stays as provenance
    assert not (root / rec["raw_path"]).exists()
    assert rec["sha256"] == hashlib.sha256(body).hexdigest()


# ------------------------------------- the pilot budget also bounds restorations (review 7)
def _epm_rows(numbers):
    return [_epm(n) for n in numbers]


def _ok(rows):
    return {r["id"]: {"id": r["id"], "status": "ok", "text_path": f"text/{r['id']}.md"}
            for r in rows}


def test_host_cap_bounds_restorations_and_forced_refreshes_of_the_pilot():
    """A fresh clone (every row ok, no local text) or --force must not exceed the per-round
    budget promised to the host: 30 held Europe PMC rows admit 24 and defer 6."""
    cap = build_corpus.HOST_RUN_CAP["www.ebi.ac.uk"]
    rows = _epm_rows(range(cap + 6))
    kept, deferred = build_corpus.cap_per_host(rows, _ok(rows))
    assert len(kept) == cap and len(deferred) == 6
    assert deferred == [r["id"] for r in rows[cap:]]
    # the same rows as new work: the same budget
    kept_new, deferred_new = build_corpus.cap_per_host(rows)
    assert len(kept_new) == cap and deferred_new == deferred


def test_new_and_restoring_pilot_rows_share_one_budget():
    cap = build_corpus.HOST_RUN_CAP["www.ebi.ac.uk"]
    rows = _epm_rows(range(cap + 10))
    held = _ok(rows[::2])                      # every second row is a restoration
    kept, deferred = build_corpus.cap_per_host(rows, held)
    assert len(kept) == cap and len(deferred) == 10
    assert {r["id"] for r in kept} == {r["id"] for r in rows[:cap]}


def test_other_hosts_still_restore_without_a_cap(monkeypatch):
    monkeypatch.setitem(build_corpus.HOST_RUN_CAP, "unmethours.com", 1)
    other = [{"id": f"umh-{n}", "url": f"https://unmethours.com/question/{n}/x/"}
             for n in range(3)]
    kept, deferred = build_corpus.cap_per_host(other, {s["id"]: {"status": "ok"} for s in other})
    assert len(kept) == 3 and deferred == []


def test_a_deferred_pilot_restoration_is_locally_unavailable_not_failed(tmp_path, monkeypatch):
    import prune_corpus

    held = {**_epm(7), "status": "ok", "text_path": "text/epm-pmc7-heat-pump-control.md",
            "sha256": "0" * 64}
    assert registry.restoration_budgeted(held["id"])
    assert not registry.restoration_budgeted("umh-12")
    assert registry.programme_unavailable(held, tmp_path)
    assert registry.locally_unavailable_rows([held, {**held, "id": "umh-1"}], {}, tmp_path) == [held]
    monkeypatch.setattr(prune_corpus, "HERE", tmp_path / "elsewhere")
    monkeypatch.setattr(prune_corpus, "ACCESS", None)
    documents = {"regdocs.json": {}, "eurlex.json": {}, "esef.json": {}}
    plan = prune_corpus.decide([held], {}, {}, set(), documents)
    assert held["id"] not in plan.drop           # never "no-text": its restoration resumes later
    (tmp_path / "text").mkdir()
    (tmp_path / held["text_path"]).write_text("x")
    assert not registry.programme_unavailable(held, tmp_path)
    # a pilot row that never produced text is an ordinary no-text row
    empty = {**held, "id": "epm-pmc8-x", "text_path": None}
    assert "epm-pmc8-x" in prune_corpus.decide([empty], {}, {}, set(), documents).drop


def test_fresh_clone_restores_within_the_budget_and_the_rest_waits(tmp_path, monkeypatch):
    """Pipeline: three held articles, no local text, a budget of two. Two are restored, the
    third keeps its successful row untouched, and the cleaner's check passes."""
    import clean_corpus
    import pipeline_repo
    import store
    from test_openalex_sim import fake_transport

    rows = _epm_rows([1, 2, 3])
    body = _article(_licence(href=CC_BY, prose=ELS_BY))
    held = [{**r, "status": "ok", "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
             "raw_path": f"raw/europepmc/{r['id']}.xml", "text_path": f"text/{r['id']}.md",
             "text_chars": 1800, "fetched_at": "2026-11-28T10:00:00Z"} for r in rows]
    root = pipeline_repo.write_repo(tmp_path / "repo", entries=rows, manifest=held, policy={})
    pipeline_repo.point(monkeypatch, root, policy={})
    asked = fake_transport(monkeypatch, {r["url"]: (200, {}, body) for r in rows})
    monkeypatch.setattr(robots_policy, "decision", lambda url: (True, None))
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    monkeypatch.setattr(build_corpus, "_robots_down", {})
    monkeypatch.setattr(build_corpus, "_tripped_hosts", {})
    monkeypatch.setattr(build_corpus, "HOST_DELAY", {})
    monkeypatch.setitem(build_corpus.HOST_RUN_CAP, "www.ebi.ac.uk", 2)
    monkeypatch.setattr(_sys, "argv", ["build_corpus.py", "--workers", "1"])
    build_corpus.main()
    assert len(asked) == 2                                   # the budget, not the backlog
    after = pipeline_repo.manifest_rows(root)
    restored = [r for r in after.values() if (root / r["text_path"]).exists()]
    waiting = [r for r in after.values() if not (root / r["text_path"]).exists()]
    assert len(restored) == 2 and len(waiting) == 1
    assert waiting[0]["status"] == "ok" and waiting[0] == next(
        h for h in held if h["id"] == waiting[0]["id"])       # provenance untouched
    monkeypatch.setattr(_sys, "argv", ["clean_corpus.py", "--workers", "1", "--rules", "none"])
    clean_corpus.main()
    monkeypatch.setattr(_sys, "argv", ["clean_corpus.py", "--check"])
    clean_corpus.main()                                       # the waiting row is not expected
    with store.FileStore(root).read() as stored:
        assert len(stored.get_manifest([r["id"] for r in rows])) == 3


def test_a_waiting_pilot_row_never_displaces_an_available_copy(tmp_path, monkeypatch):
    """Byte-duplicate gate: the copy whose text is here stays; the row that waits for its
    restoration neither wins nor is dropped."""
    import prune_corpus

    digest = "a" * 64
    waiting = {**_epm(1), "status": "ok", "sha256": digest,
               "text_path": "text/epm-pmc1-heat-pump-control.md"}
    available = {"id": "ope-same-article", "title": "The same article", "status": "ok",
                 "url": "https://example.org/a.pdf", "source": "openalex", "license": "cc-by",
                 "topic": "equipment_systems", "format": "pdf", "sha256": digest,
                 "text_path": "text/ope-same-article.md",
                 "quality": {"total": 9000, "w20": {"chars": 9000, "alpha": 0.8, "words": 1400,
                                                    "cjk": 0, "en": 500, "domain": 200,
                                                    "uwords": 900},
                             "w100": {"chars": 9000, "alpha": 0.8, "words": 1400, "cjk": 0,
                                      "en": 500, "domain": 200, "uwords": 900}}}
    monkeypatch.setattr(prune_corpus, "HERE", tmp_path)
    monkeypatch.setattr(prune_corpus, "ACCESS", None)
    (tmp_path / "text").mkdir()
    (tmp_path / available["text_path"]).write_text("# t\n\n---\n\n" + "building ventilation " * 400)
    documents = {"regdocs.json": {}, "eurlex.json": {}, "esef.json": {}}
    plan = prune_corpus.decide([waiting, available], {}, {}, set(), documents)
    assert waiting["id"] not in plan.drop and available["id"] not in plan.drop


# ------------------------------------ rights rows commit together (round duration, 2026-11-28)
def test_rights_rows_commit_in_one_checkpoint_not_one_per_batch(tmp_path, monkeypatch):
    """Each transaction that updates a registry entry loads the whole registry in the file
    store (445 s at 1.8M entries). With a checkpoint after every document, five articles must
    still cost ONE entry update, at the end, holding all five; their raw files are released
    only after that commit; an ordinary row keeps its ordinary checkpoints."""
    import pipeline_repo
    import store
    from test_openalex_sim import fake_transport

    rows = _epm_rows([1, 2, 3, 4, 5])
    plain = {"id": "umh-7-how-to-model", "title": "Unmet Hours Q7: how to model",
             "url": "https://unmethours.com/question/7/how-to-model/", "source": "unmethours",
             "license": "cc-by-sa", "topic": "simulation_modeling", "format": "html"}
    root = pipeline_repo.write_repo(tmp_path / "repo", entries=[*rows, plain], policy={})
    pipeline_repo.point(monkeypatch, root, policy={})
    body = _article(_licence(href=CC_BY, prose=ELS_BY))
    page = b"<html><body><main>" + b"<p>Ventilation of the office building.</p>" * 80 \
        + b"</main></body></html>"
    fake_transport(monkeypatch, {**{r["url"]: (200, {}, body) for r in rows},
                                 plain["url"]: (200, {}, page)})
    monkeypatch.setattr(robots_policy, "decision", lambda url: (True, None))
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    for name in ("_robots_down", "_tripped_hosts", "HOST_DELAY"):
        monkeypatch.setattr(build_corpus, name, {})
    monkeypatch.setattr(build_corpus, "CHECKPOINT_EVERY", 1)
    entry_updates, manifest_batches = [], []
    upsert_entries, upsert_manifest = store.WriteView.upsert_entries, store.WriteView.upsert_manifest

    def spy_entries(self, entries):
        entries = list(entries)
        entry_updates.append([e["id"] for e in entries])
        # nothing of these rows is durable before this commit: their raw files are still here
        assert all((root / f"raw/europepmc/{e['id']}.xml").exists() for e in entries)
        return upsert_entries(self, entries)

    def spy_manifest(self, manifest_rows):
        manifest_rows = list(manifest_rows)
        manifest_batches.append([r["id"] for r in manifest_rows])
        return upsert_manifest(self, manifest_rows)

    monkeypatch.setattr(store.WriteView, "upsert_entries", spy_entries)
    monkeypatch.setattr(store.WriteView, "upsert_manifest", spy_manifest)
    monkeypatch.setattr(_sys, "argv", ["build_corpus.py", "--workers", "1"])
    build_corpus.main()
    assert len(entry_updates) == 1 and sorted(entry_updates[0]) == sorted(r["id"] for r in rows)
    # the ordinary row went through an ordinary checkpoint of its own, the five rows together
    assert [plain["id"]] in manifest_batches
    assert sorted(max(manifest_batches, key=len)) == sorted(r["id"] for r in rows)
    after = pipeline_repo.manifest_rows(root)
    assert all(after[r["id"]]["status"] == "ok" and after[r["id"]]["license"] == "cc-by"
               for r in rows)
    with store.FileStore(root).read() as stored:
        entries = stored.get_entries([r["id"] for r in rows])
    assert all(e["license_evidence"].startswith("payload: ") for e in entries.values())
    assert not list((root / "raw").rglob("*.xml")) if (root / "raw").exists() else True


def test_rights_rows_are_flushed_when_enough_wait(tmp_path, monkeypatch):
    import pipeline_repo
    import store
    from test_openalex_sim import fake_transport

    rows = _epm_rows([1, 2, 3, 4, 5])
    root = pipeline_repo.write_repo(tmp_path / "repo", entries=rows, policy={})
    pipeline_repo.point(monkeypatch, root, policy={})
    body = _article(_licence(href=CC_BY, prose=ELS_BY))
    fake_transport(monkeypatch, {r["url"]: (200, {}, body) for r in rows})
    monkeypatch.setattr(robots_policy, "decision", lambda url: (True, None))
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    for name in ("_robots_down", "_tripped_hosts", "HOST_DELAY"):
        monkeypatch.setattr(build_corpus, name, {})
    monkeypatch.setattr(build_corpus, "RIGHTS_CHECKPOINT_EVERY", 2)
    sizes = []
    upsert_entries = store.WriteView.upsert_entries
    monkeypatch.setattr(store.WriteView, "upsert_entries",
                        lambda self, entries: sizes.append(len(entries := list(entries)))
                        or upsert_entries(self, entries))
    monkeypatch.setattr(_sys, "argv", ["build_corpus.py", "--workers", "1"])
    build_corpus.main()
    assert sizes == [2, 2, 1]
    assert len(pipeline_repo.manifest_rows(root)) == 5
