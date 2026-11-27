"""purge_raw.py: the one-time (and occasional) deletion of raw originals whose text is held.

It is irreversible, so every condition is pinned: what is deleted, what stays and why, that a dry
run deletes nothing, that the per-file ledger is complete, and that with --backup a raw original
goes only when the verified backup archive holds the same text."""
from __future__ import annotations

import gzip
import hashlib
import json
import os

import pytest

import backup_corpus
import purge_raw
from pipeline_repo import write_repo

URL = "https://example.org/{}.pdf"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_of(sid: str, body: str = "Thermal bridges in timber frame walls.\n") -> bytes:
    return (f"# Doc {sid}\n\nsource: {URL.format(sid)}\nlicense: cc-by\n"
            f"topic: building_energy\n\n---\n\n{body}").encode()


def row(sid: str, **kw) -> dict:
    raw = f"%PDF {sid}".encode()
    return {"id": sid, "title": f"Doc {sid}", "url": URL.format(sid), "source": "osti",
            "license": "cc-by", "topic": "building_energy", "format": "pdf", "status": "ok",
            "http_status": 200, "sha256": sha(raw), "bytes": len(raw),
            "raw_path": f"raw/osti/{sid}.pdf", "text_path": f"text/{sid}.md",
            "text_sha256": sha(text_of(sid)), "text_chars": 40, "error": None, **kw}


def put(root, rel: str, data: bytes) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(data)


def build(root, rows, *, raw=True, text=True):
    """A repository whose manifest holds `rows`, with their raw and text files on disk."""
    write_repo(root, manifest=rows, policy={})
    for r in rows:
        if raw and r.get("raw_path"):
            put(root, r["raw_path"], f"%PDF {r['id']}".encode())
        if text and r.get("text_path"):
            put(root, r["text_path"], text_of(r["id"]))
    return root


def run(root, *args) -> tuple[int, dict, list[dict]]:
    """(exit code, receipt, ledger lines) of one purge_raw run on `root`."""
    before = set((root / "workspace").glob("raw-purge-*.json")) \
        if (root / "workspace").exists() else set()
    code = purge_raw.main(["--root", str(root), "--lock-timeout", "5", *args])
    new = sorted(set((root / "workspace").glob("raw-purge-*.json")) - before) \
        if (root / "workspace").exists() else []
    if not new:
        return code, {}, []
    receipt = json.loads(new[-1].read_text())
    with gzip.open(root / receipt["ledger"], "rt") as f:
        lines = [json.loads(line) for line in f]
    return code, receipt, lines


def raw_files(root) -> list[str]:
    base = root / "raw"
    return sorted(str(p.relative_to(root)) for p in base.rglob("*") if not p.is_dir()) \
        if base.exists() else []


@pytest.fixture(autouse=True)
def distinct_receipts(monkeypatch):
    """Two runs in one test second must not collide on their receipt names."""
    import time
    clock = {"t": 1_800_000_000.0}

    def tick():
        clock["t"] += 1
        return clock["t"]
    monkeypatch.setattr(purge_raw.time, "time", tick)
    monkeypatch.setattr(time, "time", tick)


# --- the policy ----------------------------------------------------------------------------------

def test_a_dry_run_judges_and_records_everything_and_deletes_nothing(tmp_path):
    root = build(tmp_path / "repo", [row("ost-a"), row("ost-b")])
    files = raw_files(root)
    code, receipt, lines = run(root)
    assert code == 0 and raw_files(root) == files
    assert receipt["apply"] is False and receipt["released"] == 2 and receipt["kept"] == 0
    assert receipt["released_bytes"] == sum(len(f"%PDF {s}".encode()) for s in ("ost-a", "ost-b"))
    judged = [line for line in lines if "id" in line]
    assert [(line["id"], line["outcome"]) for line in judged] == [
        ("ost-a", "release"), ("ost-b", "release")]
    assert judged[0]["text_sha256"] == sha(text_of("ost-a")) and judged[0]["text_hash_recorded"]
    assert judged[0]["sha256"] == sha(b"%PDF ost-a") and judged[0]["raw_bytes"] == 10
    assert lines[-1] == {"progress": "dry-run", "count": 2, "final": True}


def test_apply_must_say_whether_a_backup_holds_the_text(tmp_path, capsys):
    root = build(tmp_path / "repo", [row("ost-a")])
    with pytest.raises(SystemExit):
        purge_raw.main(["--root", str(root), "--apply"])
    assert "--backup DIR" in capsys.readouterr().err
    assert raw_files(root) == ["raw/osti/ost-a.pdf"]


def test_apply_deletes_verified_originals_and_keeps_the_rows_unchanged(tmp_path):
    from pipeline_repo import tracked
    root = build(tmp_path / "repo", [row("ost-a"), row("ost-b")])
    before = tracked(root, journal=True)
    code, receipt, lines = run(root, "--apply", "--without-backup")
    assert code == 0 and raw_files(root) == []
    assert not (root / "raw").exists()                 # nothing is held there: the folder is gone
    assert receipt["released"] == 2 and receipt["directories_removed"] == 1
    assert receipt["raw_directory_removed"] is True
    assert receipt["text_hash_verified"] == 2 and receipt["text_hash_baseline_only"] == 0
    assert tracked(root, journal=True) == before         # no tracked state is written
    assert (root / "text" / "ost-a.md").is_file()
    assert lines[-1] == {"progress": "unlinked", "count": 2, "final": True}
    code, again, _ = run(root, "--apply", "--without-backup")   # idempotent
    assert code == 0 and again["released"] == 0 and again["already_released"] == 2


def test_a_row_without_a_recorded_text_hash_gets_a_baseline_hash_in_the_ledger(tmp_path):
    legacy = row("ost-old")
    del legacy["text_sha256"]
    root = build(tmp_path / "repo", [legacy])
    code, receipt, lines = run(root, "--apply", "--without-backup")
    assert code == 0 and receipt["released"] == 1 and receipt["text_hash_baseline_only"] == 1
    assert lines[0]["text_sha256"] == sha(text_of("ost-old"))
    assert lines[0]["text_hash_recorded"] is False


@pytest.mark.parametrize("case, reason", [
    ("no-text-claim", "no text claim (the raw file is the only payload)"),
    ("text-missing", "text file missing"),
    ("text-empty", "text file empty"),
    ("no-header", "text has no provenance header"),
    ("empty-body", "text has an empty body"),
    ("hash", "text does not hash to text_sha256"),
    ("source", "text header names another source than the row url"),
    ("failed-row", "row is not ok"),
    ("raw-link", "raw path is not a regular file"),
    ("text-link", "text unreadable: Too many levels of symbolic links"),
])
def test_a_raw_original_stays_unless_every_check_passes(tmp_path, case, reason):
    r = row("ost-x")
    if case == "no-text-claim":
        r["text_path"] = None
    if case == "failed-row":
        r["status"] = "failed"
    root = build(tmp_path / "repo", [row("ost-good"), r])
    text = root / "text" / "ost-x.md"
    if case == "text-missing":
        text.unlink()
    elif case == "text-empty":
        text.write_bytes(b"")
    elif case == "no-header":
        text.write_text("just words\n")
    elif case == "empty-body":
        text.write_bytes(text_of("ost-x", body=" \n"))
    elif case == "hash":
        text.write_bytes(text_of("ost-x", body="another extraction\n"))
    elif case == "source":
        other = text_of("ost-x").replace(b"ost-x.pdf", b"somewhere-else.pdf")
        text.write_bytes(other)
        r2 = {**r, "text_sha256": sha(other)}
        write_repo(root, manifest=[row("ost-good"), r2], policy={})
    elif case == "raw-link":
        target = tmp_path / "outside.pdf"
        target.write_bytes(b"not ours")
        (root / "raw/osti/ost-x.pdf").unlink()
        (root / "raw/osti/ost-x.pdf").symlink_to(target)
    elif case == "text-link":
        target = tmp_path / "outside.md"
        os.replace(text, target)
        text.symlink_to(target)
    code, receipt, lines = run(root, "--apply", "--without-backup")
    assert code == 0
    assert raw_files(root) == ["raw/osti/ost-x.pdf"]            # the good one went, this stayed
    assert receipt["released"] == 1 and receipt["kept"] == 1
    assert receipt["kept_reasons"] == {reason: 1} and receipt["kept_rows"] == {reason: ["ost-x"]}
    [kept] = [line for line in lines if line.get("outcome") == "keep"]
    assert kept["id"] == "ost-x" and kept["reason"] == reason
    if case == "raw-link":
        assert (tmp_path / "outside.pdf").read_bytes() == b"not ours"


def test_unclaimed_files_are_kept_and_listed_but_staging_debris_goes(tmp_path):
    root = build(tmp_path / "repo", [row("ost-a")])
    put(root, "raw/osti/ost-pruned.pdf", b"%PDF of a pruned document")
    put(root, "raw/bfs/bov-x.pdf.incoming", b"%PDF half a refresh")
    code, receipt, lines = run(root, "--apply", "--without-backup")
    assert code == 0 and raw_files(root) == ["raw/osti/ost-pruned.pdf"]
    assert receipt["unclaimed"] == 2 and receipt["unclaimed_kept"] == 1
    assert receipt["staging_deleted"] == 1
    assert receipt["unclaimed_listed"] == ["raw/osti/ost-pruned.pdf"]
    assert not (root / "raw" / "bfs").exists()
    by_path = {line["raw_path"]: line for line in lines if "raw_path" in line}
    assert by_path["raw/osti/ost-pruned.pdf"]["reason"] == "no manifest row claims this file"
    assert by_path["raw/bfs/bov-x.pdf.incoming"]["reason"] == "loader staging file"


def test_a_shared_raw_path_goes_only_when_every_owner_verifies(tmp_path):
    a, b = row("ost-a"), row("ost-b", raw_path="raw/osti/ost-a.pdf")
    root = build(tmp_path / "repo", [a, b])
    (root / "text" / "ost-b.md").unlink()            # one owner holds no text
    code, receipt, _ = run(root, "--apply", "--without-backup")
    assert code == 0 and raw_files(root) == ["raw/osti/ost-a.pdf"]
    assert receipt["shared_raw_paths"] == 1 and receipt["released"] == 0
    assert receipt["kept_reasons"] == {
        "text file missing": 1, "another row that claims this raw path does not verify": 1}
    put(root, "text/ost-b.md", text_of("ost-b"))     # now both verify
    code, receipt, _ = run(root, "--apply", "--without-backup")
    assert code == 0 and raw_files(root) == [] and receipt["released"] == 1


def test_a_raw_file_that_changed_after_its_judgment_is_not_deleted(tmp_path, monkeypatch):
    root = build(tmp_path / "repo", [row("ost-a")])
    real = purge_raw._Judge.__call__

    def judge_then_replace(self, r):
        line = real(self, r)
        (root / r["raw_path"]).write_bytes(b"%PDF a newer download")   # another writer
        return line
    monkeypatch.setattr(purge_raw._Judge, "__call__", judge_then_replace)
    code, receipt, _ = run(root, "--apply", "--without-backup")
    assert code == 0 and raw_files(root) == ["raw/osti/ost-a.pdf"]
    assert receipt["changed_before_unlink"] == 1 and receipt["released"] == 0
    assert receipt["kept_reasons"] == {"raw file changed after it was judged": 1}


def test_a_raw_claim_outside_raw_is_never_touched(tmp_path):
    odd = row("ost-odd", raw_path="text/ost-odd.md")
    root = build(tmp_path / "repo", [odd], raw=False)
    code, receipt, _ = run(root, "--apply", "--without-backup")
    assert code == 0 and receipt["unsafe_claims"] == 1 and receipt["released"] == 0
    assert (root / "text" / "ost-odd.md").is_file()


@pytest.mark.parametrize("pending", ["snapshot", "quarantine"])
def test_the_purge_refuses_while_recovery_or_a_quarantine_is_pending(tmp_path, capsys, pending):
    root = build(tmp_path / "repo", [row("ost-a")])
    if pending == "snapshot":
        put(root, "workspace/round-snapshots/rnd-1/snapshot.json", b"{}")
    else:
        put(root, "workspace/prune-quarantine/txn-1/record.json", b"{}")
    code, receipt, _ = run(root, "--apply", "--without-backup")
    assert code == 1 and receipt == {} and raw_files(root) == ["raw/osti/ost-a.pdf"]
    err = capsys.readouterr().err
    # the store's writer already refuses an interrupted round; the quarantine is this tool's check
    assert ("run_round.py --recover first" if pending == "snapshot"
            else "settle it first; nothing was deleted") in err


def test_the_purge_waits_for_the_round_lock_and_fails_when_it_is_held(tmp_path, capsys):
    import ops
    root = build(tmp_path / "repo", [row("ost-a")])
    with ops.named_lock("corpus-round", workspace=root / "workspace"):
        code = purge_raw.main(["--root", str(root), "--apply", "--without-backup",
                               "--lock-timeout", "0.2"])
    assert code == 1 and raw_files(root) == ["raw/osti/ost-a.pdf"]
    assert "ERROR" in capsys.readouterr().err


# --- backup coverage -----------------------------------------------------------------------------

@pytest.fixture
def backed_up(tmp_path, monkeypatch):
    """A repository of three documents and a real backup archive of it (backup_corpus.backup)."""
    root = build(tmp_path / "repo", [row("ost-a"), row("ost-b"), row("ost-c")])
    put(root, "corpus/.ruleset", b"none\n")
    put(root, "corpus/ost-a.md", b"cleaned\n")
    put(root, "requirements.lock", b"pyyaml==6.0\n")
    put(root, "scripts/clean_corpus.py", b"raise SystemExit(0)\n")
    mount = tmp_path / "ssd"
    mount.mkdir()
    monkeypatch.setattr(backup_corpus, "require_mount", lambda path, expected_uuid=None: None)
    monkeypatch.setattr(backup_corpus, "safety_margin", lambda mount: 0)
    return root, backup_corpus.backup(root, mount)


def test_with_a_backup_every_released_text_is_proven_to_be_in_the_archive(backed_up):
    root, archive = backed_up
    code, receipt, _ = run(root, "--apply", "--backup", str(archive))
    assert code == 0 and raw_files(root) == []
    assert receipt["released"] == 3 and receipt["backup_text_files"] == 3
    assert receipt["backup_archive"] == str(archive)
    assert receipt["backup_sha256"] == (archive / "SHA256SUMS").read_text().split()[0]


def test_a_text_the_backup_lacks_or_holds_differently_keeps_its_raw_original(backed_up):
    root, archive = backed_up
    # after the backup: one document is new, one text was re-extracted
    new = row("ost-new")
    write_repo(root, manifest=[row("ost-a"), row("ost-b"), row("ost-c"), new], policy={})
    put(root, new["raw_path"], b"%PDF ost-new")
    put(root, new["text_path"], text_of("ost-new"))
    changed = text_of("ost-b", body="a later extraction\n")
    put(root, "text/ost-b.md", changed)
    rows = [row("ost-a"), row("ost-b", text_sha256=sha(changed)), row("ost-c"), new]
    write_repo(root, manifest=rows, policy={})
    code, receipt, _ = run(root, "--apply", "--backup", str(archive))
    assert code == 0 and raw_files(root) == ["raw/osti/ost-b.pdf", "raw/osti/ost-new.pdf"]
    assert receipt["released"] == 2
    assert receipt["kept_reasons"] == {"text is not in the backup archive": 1,
                                       "backup copy of the text differs": 1}


def test_a_damaged_or_wrong_scope_archive_stops_the_purge_before_anything_is_deleted(
        backed_up, capsys):
    root, archive = backed_up
    blob = archive / "corpus.tar.gz"
    data = bytearray(blob.read_bytes())
    data += b"trailing garbage"                       # no longer the bytes SHA256SUMS names
    blob.write_bytes(bytes(data))
    code, receipt, _ = run(root, "--apply", "--backup", str(archive))
    assert code == 1 and receipt == {} and len(raw_files(root)) == 3
    scope = json.loads((archive / "SCOPE.json").read_text())
    (archive / "SCOPE.json").write_text(json.dumps(
        {**scope, "format": 2, "scope": "cleaned-views", "text": []}))
    code, receipt, _ = run(root, "--apply", "--backup", str(archive))
    assert code == 1 and receipt == {} and len(raw_files(root)) == 3
    err = capsys.readouterr().err
    assert "does not hold text/" in err and len(raw_files(root)) == 3


# --- durability and the journal -------------------------------------------------------------------

def test_every_verdict_and_the_text_are_durable_before_the_first_unlink(tmp_path, monkeypatch):
    root = build(tmp_path / "repo", [row("ost-a"), row("ost-b")])
    events = []
    real_fsync, real_unlink = os.fsync, os.unlink
    monkeypatch.setattr(purge_raw.os, "fsync", lambda fd: events.append("fsync") or real_fsync(fd))

    def unlink(path, *a, **kw):
        if str(path).startswith(str(root / "raw")):
            [journal] = (root / "workspace").glob("raw-purge-*.ledger.jsonl")
            lines = [json.loads(line) for line in journal.read_text().splitlines()]
            # at the first unlink the journal already holds, on disk, a release verdict for it
            assert {"ost-a", "ost-b"} <= {line.get("id") for line in lines
                                         if line.get("outcome") == "release"}
            events.append("unlink")
        return real_unlink(path, *a, **kw)
    monkeypatch.setattr(purge_raw.os, "unlink", unlink)
    code, receipt, _ = run(root, "--apply", "--without-backup")
    assert code == 0 and receipt["released"] == 2
    first = events.index("unlink")
    # before it: each text file (2), the journal, its directory, and the text directory
    assert events[:first].count("fsync") >= 5 and "unlink" not in events[:first]


def test_a_text_that_cannot_be_made_durable_stops_the_purge_before_any_unlink(tmp_path,
                                                                             monkeypatch, capsys):
    import errno
    root = build(tmp_path / "repo", [row("ost-a"), row("ost-b"), row("ost-c")])
    real_fsync = os.fsync

    def fsync(fd):
        if os.readlink(f"/proc/self/fd/{fd}").endswith("text/ost-b.md"):
            raise OSError(errno.EIO, "Input/output error")
        return real_fsync(fd)
    monkeypatch.setattr(purge_raw.os, "fsync", fsync)
    code = purge_raw.main(["--root", str(root), "--apply", "--without-backup"])
    assert code == 1 and "Input/output error" in capsys.readouterr().err
    assert len(raw_files(root)) == 3        # not one original went, the healthy ones included


def test_a_killed_run_leaves_a_journal_that_reads_line_by_line(tmp_path, monkeypatch, capsys):
    root = build(tmp_path / "repo", [row("ost-a"), row("ost-b"), row("ost-c")])
    real_unlink, calls = os.unlink, {"n": 0}

    def dies_on_the_second(path, *a, **kw):
        if str(path).startswith(str(root / "raw")):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("the machine stopped here")
        return real_unlink(path, *a, **kw)
    monkeypatch.setattr(purge_raw.os, "unlink", dies_on_the_second)
    code = purge_raw.main(["--root", str(root), "--apply", "--without-backup"])
    assert code == 1 and len(raw_files(root)) == 2             # one went, two are still there
    [journal] = (root / "workspace").glob("raw-purge-*.ledger.jsonl")   # plain, not compressed
    lines = [json.loads(line) for line in journal.read_text().splitlines()]
    assert sorted(line["id"] for line in lines if line.get("outcome") == "release") == [
        "ost-a", "ost-b", "ost-c"]
    monkeypatch.setattr(purge_raw.os, "unlink", real_unlink)
    code, receipt, _ = run(root, "--apply", "--without-backup")   # the rerun completes it
    assert code == 0 and raw_files(root) == []
    assert receipt["released"] == 2 and receipt["already_released"] == 1


def test_the_operator_can_dispose_of_unclaimed_leftovers_with_their_identity_recorded(tmp_path):
    root = build(tmp_path / "repo", [row("ost-a")])
    put(root, "raw/osti/ost-pruned.pdf", b"%PDF of a pruned document")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"not ours")
    (root / "raw" / "osti" / "ost-link.pdf").symlink_to(outside)   # never deleted, never followed
    code, receipt, lines = run(root, "--apply", "--without-backup", "--delete-unclaimed")
    assert code == 0 and raw_files(root) == ["raw/osti/ost-link.pdf"]
    assert receipt["unclaimed"] == 2 and receipt["unclaimed_deleted"] == 1
    assert receipt["unclaimed_kept"] == 1 and outside.read_bytes() == b"not ours"
    by_path = {line["raw_path"]: line for line in lines if "raw_path" in line}
    gone = by_path["raw/osti/ost-pruned.pdf"]
    assert gone["outcome"] == "release" and gone["sha256"] == sha(b"%PDF of a pruned document")
    assert by_path["raw/osti/ost-link.pdf"]["outcome"] == "keep"
