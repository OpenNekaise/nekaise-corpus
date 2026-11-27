#!/usr/bin/env python3
"""ops_health.py — operational alerts and the recoverability growth block (ADR 0001 stage 4
step 5).

    python scripts/ops_health.py check [--json]    # evaluate every check, record, exit 0/1/2

Checks (each: ok | warning | critical, with its facts):

* metadata recoverability — the WAL archiver (archive_mode, archive_timeout, failures) and the
  worst-case age of committed WAL not yet in the archive (pg_backup.exposure) against the RPO
  budget (15 min); the WAL chain from the oldest base has no gap; the newest base backup's age;
  the newest restore drill (its verdict, its measured RTO against 60 min, its age); capacity of
  the backup disk (free space and the projected 35-day WAL volume) and of the data disk;
* payload backups — reported SEPARATELY (backup_schedule's status): the metadata RPO says nothing
  about text/artifact bytes; whether the newest archive holds the extracted text (the only local
  copy of a document: raw originals are not stored) is reported apart from its freshness;
* file-authority shadow verification — the last daily verdict at its recorded watermark,
  including failures and stale receipts, without another full-corpus scan;
* the staged lifecycle (only where a PostgreSQL schema has runs): stalled open/frozen runs,
  promotion latency (a frozen run waiting, and the age of the newest promotion when rounds are
  expected), materialization lag (corpus/ behind the current generation), review backlog
  (unreviewed generations and their age, open findings), and the integrity sweeps' freshness and
  failures (scripts/integrity_sweep.py).

A check that cannot read its facts is critical, never "ok". Each evaluation replaces
workspace/ops-health.json atomically and appends every state change (an alert raised, changed
in severity or cleared) to logs/alerts.jsonl — the maintainer's snapshot and the review evidence
read them. Exit status: 2 when any check is critical, 1 for warnings, 0 otherwise.

`recoverability_block(conn)` is the growth block: a staged round refuses to start (and the
maintainer blocks growth) while the metadata's recoverability exceeds the RPO budget — the
archiver is off or failing, the exposure is unknown or above 15 minutes, or the chain from the
newest base cannot be replayed. Repairs (standalone and maintenance runs) stay allowed. It reads
the database the store uses (the same cluster the WAL comes from).
"""
from __future__ import annotations

import argparse
import calendar
import json
import math
import shutil
import sys
import time
from pathlib import Path

import pg_backup

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "workspace" / "ops-health.json"
ALERTS = ROOT / "logs" / "alerts.jsonl"
PAYLOAD_STATUS = ROOT / "workspace" / "backup-status.json"
SWEEP_STATE = ROOT / "workspace" / "integrity-sweep.json"
SHADOW_STATUS = ROOT / "workspace" / "pg-shadow-verify.json"
SHADOW_MARKER = ROOT / "workspace" / ".pg-shadow"

# thresholds (seconds unless named otherwise)
BASE_WARN_H, BASE_CRIT_H = 26, 50
DRILL_WARN_DAYS, DRILL_CRIT_DAYS = 8, 15
SSD_WARN_FREE, SSD_CRIT_FREE = 0.15, 0.05
DATA_WARN_FREE, DATA_CRIT_FREE = 0.10, 0.04
PAYLOAD_WARN_H, PAYLOAD_CRIT_H = 48, 96
SHADOW_WARN_H, SHADOW_CRIT_H = 26, 50
RUN_STALL_WARN, RUN_STALL_CRIT = 3 * 3600, 12 * 3600
FROZEN_WAIT_WARN = 30 * 60
PROMOTION_WARN = 6 * 3600
MATERIALIZE_WARN = 30 * 60
FOLD_LAG_WARN, FOLD_LAG_CRIT = 32, 128
REVIEW_WARN_GENERATIONS, REVIEW_WARN_AGE = 200, 24 * 3600
SWEEP_WARN_DAYS = 8
RETAIN_DAYS = 35
# the share of the (corpus-backup) SSD the metadata backups may use: WAL archive + base backups
METADATA_BUDGET_GB = 200


def _check(name: str, severity: str, summary: str, **facts) -> dict:
    return {"check": name, "severity": severity, "summary": summary, "facts": facts}


def _error(name: str, exc: BaseException) -> dict:
    return _check(name, "critical", f"cannot read the facts: {type(exc).__name__}: {exc}"[:300])


# --- the growth block ---------------------------------------------------------------------------------

def recoverability_block(conn, *, wal=None) -> str | None:
    """Why growth must stop because the metadata is not recoverable within the RPO budget, or
    None: pg_backup.recoverability() — the same judgement every health report shows — over the
    store's cluster. `conn` needs superuser or pg_monitor (the ready list). Any failure to read
    or evaluate the facts blocks."""
    try:
        problems = pg_backup.recoverability(pg_backup.archiver_state(conn), wal=wal)
    except Exception as exc:
        return f"recoverability unknown: {type(exc).__name__}: {exc}"[:400]
    return ("recoverability: " + "; ".join(problems)) if problems else None


def store_recoverability_block(st) -> str | None:
    """recoverability_block over the store's own database connection; never raises (a failure
    is a blocking reason)."""
    try:
        conn = st._connect(autocommit=True)
    except Exception as exc:
        return f"recoverability unknown: cannot connect ({type(exc).__name__}: {exc})"
    try:
        with conn:
            return recoverability_block(conn)
    except Exception as exc:
        return f"recoverability unknown: {type(exc).__name__}: {exc}"[:300]


# --- checks -------------------------------------------------------------------------------------------

def metadata_checks(facts: dict, now: float) -> list[dict]:
    out = []
    arch = facts.get("archiver", {})
    # the growth block's own judgement (pg_backup.recoverability): monitoring and blocking agree
    problems = facts.get("recoverability")
    if not isinstance(problems, list):
        problems = ["recoverability was not evaluated"]
    exposure = facts.get("exposure_s")
    if problems:
        out.append(_check("archive", "critical", "not recoverable within the RPO budget: "
                          + "; ".join(problems), problems=problems,
                          **({} if "error" in arch else arch)))
    elif arch.get("failing"):
        out.append(_check("archive", "warning", f"the archiver reports a failure "
                          f"({arch.get('last_failed_wal')}) — exposure still {exposure:.0f} s",
                          exposure_s=exposure, **arch))
    elif exposure > pg_backup.RPO_SECONDS * 2 / 3:
        out.append(_check("archive", "warning", f"archive lag: exposure {exposure:.0f} s",
                          exposure_s=exposure, **arch))
    else:
        out.append(_check("archive", "ok", f"recoverable; exposure <= {exposure:.0f} s",
                          exposure_s=exposure, **arch))
    b = facts.get("bases", {})
    if "error" in b:
        out.append(_check("base_backup", "critical", f"cannot read the bases: {b['error']}"))
    elif not b.get("count"):
        out.append(_check("base_backup", "critical", "no base backup"))
    else:
        age = b["newest_age_h"]
        sev = "critical" if age > BASE_CRIT_H else "warning" if age > BASE_WARN_H else "ok"
        out.append(_check("base_backup", sev, f"newest base {age:.1f} h old", **b))
        gaps = facts.get("wal_chain_gaps") or []
        out.append(_check("wal_chain", "critical" if gaps else "ok",
                          f"WAL chain gaps: {gaps[:5]}" if gaps else
                          f"contiguous from {b.get('oldest')}", gaps=gaps[:20]))
        # the retention target: once the drills have run longer than the retention window, the
        # recoverable window must reach back RETAIN_DAYS (a prune that dropped coverage warns)
        first = facts.get("first_drill_at")
        running = (now - calendar.timegm(time.strptime(first, "%Y-%m-%dT%H:%M:%SZ"))) / 86400 \
            if first else 0.0
        coverage = b.get("coverage_days") or 0.0
        short = running > RETAIN_DAYS + 1 and coverage < RETAIN_DAYS
        out.append(_check("retention", "warning" if short else "ok",
                          f"recoverable window {coverage:.1f} days (target {RETAIN_DAYS}; "
                          f"drills running for {running:.1f} days)",
                          coverage_days=coverage, running_days=round(running, 2)))
    drill = facts.get("last_drill")
    if drill is None:
        out.append(_check("restore_drill", "warning", "no restore drill has run"))
    else:
        at = calendar.timegm(time.strptime(drill["at"], "%Y-%m-%dT%H:%M:%SZ"))
        days = (now - at) / 86400
        if not drill.get("ok"):
            sev, text = "critical", f"the newest drill failed: {drill.get('error') or 'mismatch'}"
        elif (drill.get("rto_s") or 0) > pg_backup.RTO_SECONDS:
            sev, text = "critical", f"drill RTO {drill['rto_s']} s above {pg_backup.RTO_SECONDS} s"
        elif days > DRILL_CRIT_DAYS:
            sev, text = "critical", f"newest drill {days:.1f} days old"
        elif days > DRILL_WARN_DAYS:
            sev, text = "warning", f"newest drill {days:.1f} days old"
        else:
            sev, text = "ok", f"drill {days:.1f} days ago, RTO {drill.get('rto_s')} s"
        out.append(_check("restore_drill", sev, text, age_days=round(days, 2), **drill))
    cap = facts.get("capacity", {})
    if "error" in cap:
        out.append(_check("backup_capacity", "critical", f"cannot read: {cap['error']}"))
    else:
        # the backup disk is the corpus backups' (operator, 2026-09-25): the metadata backups
        # (WAL archive + bases) get at most METADATA_BUDGET_GB of it; a retention that would not
        # fit is reported with the retention that does, never silently shortened or overfilled
        need = cap["projected_wal_gb"] + cap["bases_gb"]
        growth = need - cap["wal_archive_gb"] - cap["bases_gb"]
        free = cap["free_fraction"]
        rate = (cap.get("wal_rate") or {}).get("gb_per_day") or 0.0
        fitting = (max(0.0, METADATA_BUDGET_GB - cap["bases_gb"]) / rate) if rate else None
        over = need > METADATA_BUDGET_GB
        sev = ("critical" if free < SSD_CRIT_FREE else
               "warning" if free < SSD_WARN_FREE or growth > cap["free_gb"] or over else "ok")
        text = (f"backup disk {free:.1%} free; metadata backups need ≈ {need:.0f} GB for "
                f"{RETAIN_DAYS} days (WAL at the last 24 h rate + bases; budget "
                f"{METADATA_BUDGET_GB} GB)")
        if over:
            text += (f" — over budget: {fitting:.0f} days of WAL fit" if fitting is not None
                     else " — over budget")
        out.append(_check("backup_capacity", sev, text, need_gb=round(need, 1),
                          budget_gb=METADATA_BUDGET_GB,
                          fitting_retention_days=None if fitting is None else round(fitting, 2),
                          **cap))
    return out


def data_disk_check(root: Path | None = None) -> dict:
    root = ROOT if root is None else root
    try:
        u = shutil.disk_usage(root)
        free = u.free / u.total
        sev = "critical" if free < DATA_CRIT_FREE else "warning" if free < DATA_WARN_FREE else "ok"
        return _check("data_capacity", sev, f"data disk {free:.1%} free",
                      free_gb=round(u.free / 1e9, 1), total_gb=round(u.total / 1e9, 1))
    except OSError as exc:
        return _error("data_capacity", exc)


def payload_check(now: float, path: Path | None = None) -> dict:
    """Payload backups (backup_schedule): freshness only, reported apart from the
    metadata RPO (the payload durability gap closes in stage 5). Whatever the status file holds
    — missing, unreadable, valid JSON of the wrong shape, a bad date — becomes a check result;
    nothing escapes (health publication and the review evidence depend on it)."""
    path = PAYLOAD_STATUS if path is None else path
    try:
        try:
            doc = json.loads(path.read_text())
        except FileNotFoundError:
            return _check("payload_backup", "warning", "no payload backup status recorded")
        if not isinstance(doc, dict):
            raise ValueError(f"the status is a {type(doc).__name__}, not an object")
        latest, result, error = doc.get("latest_backup"), doc.get("result"), doc.get("error")
        if not isinstance(latest, str) or not latest:
            raise ValueError(f"latest_backup is {latest!r}")
        if result is not None and not isinstance(result, str):
            raise ValueError(f"result is {result!r}")
        stamp = next((part for part in Path(latest).name.split("-") if len(part) == 16
                      and part.endswith("Z")), None)
        if stamp is None:
            raise ValueError(f"no backup time in {latest!r}")
        age_h = (now - calendar.timegm(time.strptime(stamp, "%Y%m%dT%H%M%SZ"))) / 3600
        bad = bool(error) or result not in ("ok", "up-to-date", "completed")
        sev = ("critical" if age_h > PAYLOAD_CRIT_H else
               "warning" if bad or age_h > PAYLOAD_WARN_H else "ok")
        return _check("payload_backup", sev,
                      f"newest payload backup {age_h:.1f} h old ({result}) — payload durability "
                      "is tracked apart from the metadata RPO", age_h=round(age_h, 2),
                      result=result, error=str(error)[:300] if error else None, latest=latest)
    except Exception as exc:
        return _error("payload_backup", exc)


def payload_scope_check(path: Path | None = None) -> dict:
    """Expose coverage of the extracted text separately from a fresh payload backup.

    Raw originals are not stored (operator decision 2026-11-27), so text/ is the only substrate
    the corpus can be re-cleaned from: an archive of the current scope AND format
    (backup_corpus.SCOPE, SCOPE_FORMAT) that names text/ covers it. The older "cleaned-views"
    scope does not, and a missing, unknown or future scope or format remains unverified until
    it has an explicit coverage and restore-verification contract. The
    check keeps its name (`original_backup`) so existing alert history stays comparable.
    """
    path = PAYLOAD_STATUS if path is None else path
    try:
        status = json.loads(path.read_text())
        latest = status.get("latest_backup")
        if not isinstance(latest, str) or not latest:
            raise ValueError("no latest backup path")
        scope = json.loads((Path(latest) / "SCOPE.json").read_text())
        if not isinstance(scope, dict):
            raise ValueError("backup scope is not an object")
        import backup_corpus   # the one definition of the current archive scope and format
        name, text = scope.get("scope"), scope.get("text")
        if (name == backup_corpus.SCOPE and scope.get("format") == backup_corpus.SCOPE_FORMAT
                and isinstance(text, list) and backup_corpus.TEXT_DIR in text):
            return _check("original_backup", "ok",
                          "backup covers the extracted text and the cleaned views; raw "
                          "originals are not stored",
                          scope=name, not_included=scope.get("not_included"),
                          text_covered=True, originals_verified=False, latest=latest)
        return _check("original_backup", "warning",
                      "backup covers cleaned views only; the extracted text is excluded"
                      if name == "cleaned-views"
                      else "extracted-text backup coverage and restore verification are unknown",
                      scope=name, not_included=scope.get("not_included"),
                      text_covered=False, originals_verified=False, latest=latest)
    except FileNotFoundError:
        return _check("original_backup", "warning",
                      "no backup scope evidence; recovery of the extracted text is unverified")
    except Exception as exc:
        return _error("original_backup", exc)


def shadow_check(now: float, path: Path | None = None) -> dict:
    """The last daily comparison at its recorded watermark; never a full scan here."""
    path = SHADOW_STATUS if path is None else path
    try:
        try:
            receipt = json.loads(path.read_text())
        except FileNotFoundError:
            return _check("shadow_verification", "warning", "no shadow verification receipt")
        at, ok = receipt["checked_at"], receipt["ok"]
        if (type(at) not in (int, float) or not math.isfinite(at) or at > now + 300
                or type(ok) is not bool):
            raise ValueError("invalid shadow verification time or verdict")
        age_h = max(0, now - at) / 3600
        if ok and (not receipt.get("watermark") or receipt.get("mismatches") or receipt.get("error")):
            raise ValueError("inconsistent successful shadow verification receipt")
        severity = ("critical" if not ok or age_h > SHADOW_CRIT_H else
                    "warning" if age_h > SHADOW_WARN_H else "ok")
        summary = (f"shadow verification passed {age_h:.1f} h ago at "
                   f"{str(receipt.get('watermark'))[:10]}" if ok else
                   f"shadow verification failed: {receipt.get('error') or receipt.get('mismatches')}")
        return _check("shadow_verification", severity, summary, age_h=round(age_h, 2), **receipt)
    except Exception as exc:
        return _error("shadow_verification", exc)


def lifecycle_checks(conn, now: float, root: Path | None = None) -> list[dict]:
    """Stalled runs, promotion latency, materialization lag, review backlog — over the schema
    `conn`'s search_path names (skipped where the schema has no staged lifecycle yet)."""
    out = []
    has = conn.execute("SELECT to_regclass('runs') IS NOT NULL AND to_regclass('review_state') "
                       "IS NOT NULL").fetchone()[0]
    if not has:
        return [_check("lifecycle", "ok", "no staged lifecycle in this schema")]
    rows = conn.execute("SELECT run_id, status, kind, extract(epoch FROM now() - started_at), "
                        "frozen_seq IS NOT NULL FROM runs WHERE status IN ('open', 'frozen') "
                        "ORDER BY started_at").fetchall()
    stalled = [{"run": r, "status": s, "kind": k, "age_s": round(float(a))}
               for r, s, k, a, _ in rows]
    oldest = max((x["age_s"] for x in stalled), default=0)
    sev = ("critical" if oldest > RUN_STALL_CRIT else "warning" if oldest > RUN_STALL_WARN
           else "ok")
    out.append(_check("stalled_runs", sev, f"{len(stalled)} unfinished run(s), oldest "
                      f"{oldest / 60:.0f} min", runs=stalled[:10]))
    frozen_wait = max((x["age_s"] for x in stalled if x["status"] == "frozen"), default=0)
    head, last_age = conn.execute(
        "SELECT d.current_generation, extract(epoch FROM now() - g.promoted_at) FROM dataset d "
        "LEFT JOIN generations g ON g.generation = d.current_generation").fetchone()
    lat = conn.execute(
        "SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM "
        "g.promoted_at - r.started_at)) FROM generations g JOIN runs r USING (run_id) WHERE "
        "g.promoted_at > now() - interval '1 day'").fetchone()[0]
    sev = ("warning" if frozen_wait > FROZEN_WAIT_WARN
           or (head is not None and last_age is not None and last_age > PROMOTION_WARN) else "ok")
    out.append(_check("promotion_latency", sev,
                      f"newest promotion {'-' if last_age is None else f'{last_age / 60:.0f} min'}"
                      f" ago; run→promotion p95 (24 h) "
                      f"{'-' if lat is None else f'{float(lat):.0f} s'}",
                      generation=head, newest_promotion_s=None if last_age is None
                      else round(float(last_age)), open_to_promoted_p95_s=None if lat is None
                      else round(float(lat), 1), frozen_waiting_s=frozen_wait))
    if head is not None:
        try:
            import materialize
            import registry
            base = Path(ROOT if root is None else root)
            lagging = []
            for v, stage in materialize.REQUIRED_VIEWS:   # every cleaned view, not only corpus/
                vdir = materialize.view_dir(base, v, stage)
                stamp = materialize.read_stamp(vdir) or {}
                if (stamp.get("state"), stamp.get("generation"), stamp.get("view"),
                        stamp.get("class_policy")) != ("complete", head, v,
                                                       registry.CLASS_POLICY_VERSION):
                    lagging.append(f"{vdir.relative_to(base)}/ {stamp.get('state') or 'absent'} "
                                   f"at {stamp.get('generation')}")
        except Exception as exc:
            out.append(_error("materialization_lag", exc))
        else:
            sev = "ok" if not lagging else ("warning" if last_age is None
                                            or last_age > MATERIALIZE_WARN else "ok")
            out.append(_check("materialization_lag", sev,
                              f"{len(materialize.REQUIRED_VIEWS) - len(lagging)}/"
                              f"{len(materialize.REQUIRED_VIEWS)} views complete at generation "
                              f"{head}" + (f"; behind: {'; '.join(lagging[:5])}" if lagging
                                           else ""),
                              lagging=len(lagging)))
    # fold lag: promoted generations the projection has not absorbed yet. Every read overlays
    # them, and its cost grows with their number (the basis benchmark: a hot document revised by
    # 256 unfolded generations makes a 400-row patch take ~10x longer and a first scan page
    # ~200x) — a retention pin (a triage, a sweep) or a stuck fold shows up here first
    folded, pins = conn.execute(
        "SELECT (SELECT generation FROM projection_state), (SELECT count(*) FROM "
        "generation_retention WHERE until IS NULL OR until > now())").fetchone()
    if head is not None:
        lag = head - (-1 if folded is None else folded)
        sev = ("critical" if lag > FOLD_LAG_CRIT else "warning" if lag > FOLD_LAG_WARN
               else "ok")
        out.append(_check("fold_lag", sev, f"{lag} promoted generation(s) not folded yet "
                          f"({pins} active retention pin(s))", unfolded=lag, pins=int(pins)))
    reviewed, endorsed, open_f, open_i = conn.execute(
        "SELECT reviewed_through, endorsed_through, open_findings, open_integrity FROM "
        "review_state").fetchone()
    backlog = 0 if head is None else head - (-1 if reviewed is None else reviewed)
    age = conn.execute("SELECT extract(epoch FROM now() - promoted_at) FROM generations WHERE "
                       "generation = %s", [(-1 if reviewed is None else reviewed) + 1]
                       ).fetchone() if backlog else None
    age_s = float(age[0]) if age else 0.0
    sev = ("critical" if open_i else
           "warning" if open_f or backlog > REVIEW_WARN_GENERATIONS or age_s > REVIEW_WARN_AGE
           else "ok")
    out.append(_check("review_backlog", sev,
                      f"{backlog} unreviewed generation(s), oldest {age_s / 3600:.1f} h; "
                      f"open findings {open_f}, integrity {open_i}",
                      backlog=backlog, oldest_unreviewed_s=round(age_s), reviewed_through=reviewed,
                      endorsed_through=endorsed, open_findings=open_f, open_integrity=open_i))
    return out


def sweep_check(now: float, path: Path | None = None) -> dict:
    """The integrity sweeps (scripts/integrity_sweep.py): a failure — of the last completed pass
    OR of the pass in progress — is critical, and stays critical until a later COMPLETED pass
    without failures replaces it; a kind whose last completed pass is older than
    SWEEP_WARN_DAYS (or that never completed) is a warning. An unreadable or malformed state
    file is critical."""
    path = SWEEP_STATE if path is None else path
    try:
        try:
            doc = json.loads(path.read_text())
        except FileNotFoundError:
            return _check("integrity_sweep", "warning", "no integrity sweep has run")
        if not isinstance(doc, dict):
            raise ValueError("the sweep state is not an object")
        failures, ages = {}, {}
        for kind in ("metadata", "artifacts"):
            part = doc.get(kind) or {}
            if not isinstance(part, dict):
                raise ValueError(f"{kind} is not an object")
            current = part.get("current") or {}
            if not isinstance(current, dict):
                raise ValueError(f"{kind}.current is not an object")
            found = [f"(completed pass) {f}" for f in part.get("failures") or []]
            found += [f"(pass in progress) {f}" for f in current.get("failures") or []]
            if part.get("failure_count") and not part.get("failures"):
                found.append(f"(completed pass) {part['failure_count']} failure(s)")
            if current.get("failure_count") and not current.get("failures"):
                found.append(f"(pass in progress) {current['failure_count']} failure(s)")
            if found:
                failures[kind] = found
            if part.get("completed_at") is not None:
                ages[kind] = (now - float(part["completed_at"])) / 86400
        stale = [k for k in ("metadata", "artifacts") if ages.get(k, 1e9) > SWEEP_WARN_DAYS]
        sev = "critical" if failures else "warning" if stale else "ok"
        return _check("integrity_sweep", sev,
                      f"failures: {sorted(failures)}" if failures else
                      f"stale or never completed: {stale}" if stale else "sweeps current",
                      ages_days={k: round(v, 2) for k, v in ages.items()},
                      failures={k: v[:10] for k, v in failures.items()})
    except Exception as exc:
        return _error("integrity_sweep", exc)


def lifecycle_target(root: Path | None = None) -> tuple[str, str]:
    """(DSN, schema) of the staged lifecycle to watch: the one the host authority record makes
    authoritative for `root`, else the shadow schema of this host (pg_backup's defaults). An
    unreadable record raises (reported as a critical check)."""
    import store_authority
    rec = store_authority.record_for(ROOT if root is None else root)
    if rec is not None and rec.mode == "postgres":
        return rec.dsn, rec.schema
    return f"host={pg_backup.SOCKET} dbname={pg_backup.DB}", pg_backup.SCHEMA


def _guarded(name: str, fn, *args) -> dict:
    """A check that raises becomes a critical check result, never a skipped evaluation."""
    try:
        return fn(*args)
    except Exception as exc:
        return _error(name, exc)


def evaluate(*, now: float | None = None, lifecycle_conn=None) -> list[dict]:
    """Every check. `lifecycle_conn`: a connection to the staged schema (or None: found from the
    host authority record, else the shadow schema pg_backup names)."""
    now = time.time() if now is None else now
    checks: list[dict] = []
    try:
        # the SAME server the lifecycle checks and the growth block judge: the one the host
        # authority record makes authoritative, else this host's shadow (Codex review 82)
        dsn, _schema = lifecycle_target()
        facts = pg_backup.status(retain_days=RETAIN_DAYS, dsn=dsn)
        checks += metadata_checks(facts, now)
    except Exception as exc:
        checks.append(_error("metadata_recoverability", exc))
    checks.append(_guarded("data_capacity", data_disk_check))
    checks.append(_guarded("payload_backup", payload_check, now))
    checks.append(_guarded("original_backup", payload_scope_check))
    try:
        if lifecycle_conn is None:
            import psycopg
            from psycopg import sql
            dsn, schema = lifecycle_target()
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                checks += lifecycle_checks(conn, now)
        else:
            checks += lifecycle_checks(lifecycle_conn, now)
    except Exception as exc:
        checks.append(_error("lifecycle", exc))
    try:
        import store_authority
        rec = store_authority.record_for(ROOT)
        staged = rec is not None and rec.mode == "postgres"
    except Exception as exc:   # an unreadable record: judge the sweeps as if staged
        checks.append(_error("authority_record", exc))
        staged = True
    checks.append(_guarded("integrity_sweep", sweep_check, now) if staged else _check(
        "integrity_sweep", "ok", "not applicable under file authority (lint_registry and "
        "check_contracts check the whole state every round)"))
    if not staged and SHADOW_MARKER.exists():
        checks.append(_guarded("shadow_verification", shadow_check, now))
    return checks


def record(checks: list[dict], *, state: Path | None = None, alerts: Path | None = None,
           now: float | None = None) -> list[dict]:
    """Replace the state file; append every change of a check's severity to the alert log.
    Returns the changes."""
    import ops
    now = time.time() if now is None else now
    state, alerts = (STATE if state is None else state), (ALERTS if alerts is None else alerts)
    try:
        previous = {c["check"]: c["severity"]
                    for c in json.loads(state.read_text()).get("checks", [])}
    except (FileNotFoundError, ValueError):
        previous = {}
    changes = []
    for c in checks:
        was = previous.get(c["check"], "ok")
        if c["severity"] != was:
            changes.append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                            "check": c["check"], "from": was, "to": c["severity"],
                            "summary": c["summary"]})
    worst = max((c["severity"] for c in checks), key=("ok", "warning", "critical").index,
                default="ok")
    ops.atomic_write_text(state, json.dumps({
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "worst": worst,
        "checks": checks}, indent=1, sort_keys=True, default=str) + "\n")
    for change in changes:
        ops.append_jsonl(alerts, change)
    return changes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("check",))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        checks = evaluate()
    except Exception as exc:   # never skip record(): the state file must say something is wrong
        checks = [_error("ops_health", exc)]
    changes = record(checks)
    if args.json:
        print(json.dumps(checks, indent=1, default=str))
    else:
        for c in checks:
            print(f"{c['severity'].upper():8s} {c['check']:20s} {c['summary']}")
        for ch in changes:
            print(f"ALERT {ch['check']}: {ch['from']} -> {ch['to']}: {ch['summary']}")
    severities = {c["severity"] for c in checks}
    return 2 if "critical" in severities else 1 if "warning" in severities else 0


if __name__ == "__main__":
    sys.exit(main())
