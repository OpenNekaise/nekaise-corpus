"""Raw originals are not stored (operator decision 2026-11-27).

raw/ is a download spool. The loader deletes a raw file only after its text is extracted,
verified, made durable and its manifest row is committed; the row keeps raw_path, sha256 and
bytes as the record of what was fetched. A document that yielded no text keeps its raw file.
A machine that holds the text never fetches the document again."""
from __future__ import annotations

import hashlib
import os
import sys

import pytest

import build_corpus
import pipeline_repo
from pipeline_repo import manifest_rows, write_repo
from test_pipeline_store import HEADER, Resp, body_for, lentry, serve

BLANK = "ost-r-blank"   # a document whose extraction yields no text


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entries(n: int = 3, blank: bool = True) -> list[dict]:
    out = [lentry(f"ost-r-{i}") for i in range(n)]
    if blank:
        out.append(lentry(BLANK))
    return sorted(out, key=lambda e: e["id"])


@pytest.fixture
def no_text_for_blank(monkeypatch):
    real = build_corpus.extract_for
    monkeypatch.setattr(build_corpus, "extract_for",
                        lambda fmt, data: "" if BLANK.encode() in data else real(fmt, data))


def load(monkeypatch, root, *args, get=None) -> list[str]:
    """Run the loader on `root`; returns the urls it requested."""
    requested: list[str] = []
    pipeline_repo.point(monkeypatch, root, policy={})
    serve(monkeypatch)
    served = get or build_corpus.requests.get

    def counting(url, **kw):
        requested.append(url)
        return served(url, **kw)
    monkeypatch.setattr(build_corpus.requests, "get", counting)
    monkeypatch.setattr(sys, "argv", ["build_corpus.py", "--workers", "1", *args])
    build_corpus.main()
    return requested


def no_network(url, **_kw):
    pytest.fail(f"nothing may be fetched, but {url} was requested")


# --- the loader ----------------------------------------------------------------------------------

def test_the_loader_releases_raw_once_text_is_committed_and_keeps_the_provenance(
        tmp_path, monkeypatch, no_text_for_blank):
    root = write_repo(tmp_path / "repo", entries=entries(), policy={})
    requested = load(monkeypatch, root)
    assert len(requested) == 4
    rows = manifest_rows(root)
    for i in range(3):
        r = rows[f"ost-r-{i}"]
        body = body_for(r["id"])
        text = root / r["text_path"]
        assert r["status"] == "ok" and text.is_file()
        assert not (root / r["raw_path"]).exists()                    # released
        # what was fetched stays on record: logical name, identity, size
        assert r["raw_path"] == f"raw/osti/{r['id']}.md"
        assert r["sha256"] == sha(body) and r["bytes"] == len(body)
        assert r["text_sha256"] == sha(text.read_bytes())
    blank = rows[BLANK]
    assert blank["status"] == "ok" and not blank.get("text_path")
    # no text was extracted: the raw file is this document's only payload, and it stays
    assert (root / blank["raw_path"]).read_bytes() == body_for(BLANK)


def test_a_second_load_fetches_nothing_when_the_text_is_held(tmp_path, monkeypatch, capsys,
                                                             no_text_for_blank):
    root = write_repo(tmp_path / "repo", entries=entries(), policy={})
    load(monkeypatch, root)
    before = pipeline_repo.tracked(root)
    capsys.readouterr()
    assert load(monkeypatch, root, get=no_network) == []
    out = capsys.readouterr().out
    assert "0 to fetch" in out
    assert "raw spool: 1 files stay under raw/" in out   # the document without text, reported
    assert pipeline_repo.tracked(root) == before


def test_a_machine_that_holds_neither_text_nor_raw_fetches_again(tmp_path, monkeypatch, capsys):
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})
    load(monkeypatch, root)
    lost = manifest_rows(root)["ost-r-1"]
    (root / lost["text_path"]).unlink()
    capsys.readouterr()
    requested = load(monkeypatch, root)
    assert requested == [lentry("ost-r-1")["url"]]
    assert "1 reproduced" in capsys.readouterr().out   # the manifest sha256 proves the same bytes
    again = manifest_rows(root)["ost-r-1"]
    assert (root / again["text_path"]).is_file() and not (root / again["raw_path"]).exists()
    assert again["sha256"] == lost["sha256"] and again["text_sha256"] == lost["text_sha256"]


def test_missing_text_is_repaired_from_a_held_raw_original_without_network(tmp_path, monkeypatch,
                                                                            capsys):
    body = body_for("ost-r-0")
    row = {**lentry("ost-r-0"), "status": "ok", "http_status": 200, "sha256": sha(body),
           "bytes": len(body), "raw_path": "raw/osti/ost-r-0.md", "text_path": "text/ost-r-0.md",
           "text_chars": 1, "error": None}
    root = write_repo(tmp_path / "repo", entries=entries(1, blank=False), manifest=[row],
                      policy={})
    (root / "raw" / "osti").mkdir(parents=True)
    (root / "raw" / "osti" / "ost-r-0.md").write_bytes(body)   # the text was lost, the raw is here
    assert load(monkeypatch, root, get=no_network) == []
    assert "repair: re-extracted 1 held documents" in capsys.readouterr().out
    fixed = manifest_rows(root)["ost-r-0"]
    text = root / fixed["text_path"]
    assert body.decode().strip() in text.read_text()
    assert fixed["text_sha256"] == sha(text.read_bytes())
    assert not (root / fixed["raw_path"]).exists()   # released once the repair was committed


def test_raw_is_released_only_after_its_rows_are_committed(tmp_path, monkeypatch):
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})
    seen = []
    real = build_corpus.release_raw

    def spy(rows, root_=None):
        committed = manifest_rows(root)
        seen.extend((r["id"], committed.get(r["id"], {}).get("status"),
                     (root / r["raw_path"]).exists()) for r in rows)
        return real(rows, root_)
    monkeypatch.setattr(build_corpus, "release_raw", spy)
    load(monkeypatch, root)
    # at release time every row was already in the committed manifest and its raw still there
    assert sorted(seen) == [(f"ost-r-{i}", "ok", True) for i in range(3)]


def test_a_failed_checkpoint_keeps_the_raw_originals_it_could_not_record(tmp_path, monkeypatch):
    import store
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})

    def fails(self, view, digest):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(store.FileStore, "_commit", fails)
        with pytest.raises(OSError):
            load(m, root)
    assert manifest_rows(root) == {}
    # nothing was committed, so nothing was released: the fetched bytes are still on disk
    assert sorted(p.name for p in (root / "raw" / "osti").iterdir()) == [
        "ost-r-0.md", "ost-r-1.md", "ost-r-2.md"]


def test_an_interrupted_release_is_completed_by_the_next_load(tmp_path, monkeypatch, capsys):
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})
    intents = root / "workspace" / "raw-release-pending.jsonl"
    with monkeypatch.context() as m:   # a load killed between its commit and the unlink
        m.setattr(build_corpus, "released_after_commit", lambda rows: 0)
        load(m, root)
    assert len(list((root / "raw" / "osti").iterdir())) == 3
    # its intent was recorded before the commit and survives it: the exact revision of each
    # committed row (what it fetched, what it extracted)
    import json
    recorded = [json.loads(line) for line in intents.read_text().splitlines()]
    rows = manifest_rows(root)
    assert sorted(i["raw_path"] for i in recorded) == [f"raw/osti/ost-r-{i}.md" for i in range(3)]
    assert all(i == {k: rows[i["id"]][k] for k in build_corpus.INTENT_FIELDS} for i in recorded)
    capsys.readouterr()
    assert load(monkeypatch, root, get=no_network) == []
    assert "raw spool: released 3 raw originals an interrupted load left behind" in \
        capsys.readouterr().out
    assert not (root / "raw").exists() and not intents.exists()


def test_a_load_never_deletes_raw_originals_it_has_no_intent_for(tmp_path, monkeypatch, capsys):
    """Originals of an earlier policy, or the rest of a partial purge, look exactly like
    interruption debris (an ok row, its text held). A load must not touch them, however few:
    deleting them is purge_raw.py's job, with a per-file record."""
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})
    with monkeypatch.context() as m:
        m.setattr(build_corpus, "released_after_commit", lambda rows: 0)
        load(m, root)
    (root / "workspace" / "raw-release-pending.jsonl").unlink()   # no intent names these files
    capsys.readouterr()
    assert load(monkeypatch, root, get=no_network) == []
    out = capsys.readouterr().out
    assert "raw spool: 3 files stay under raw/" in out and "scripts/purge_raw.py" in out
    assert "released" not in out
    assert len(list((root / "raw" / "osti").iterdir())) == 3


def test_an_intent_releases_only_committed_rows_whose_text_verifies(tmp_path, monkeypatch):
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})
    with monkeypatch.context() as m:
        m.setattr(build_corpus, "released_after_commit", lambda rows: 0)
        load(m, root)
    intents = root / "workspace" / "raw-release-pending.jsonl"
    stray = root / "raw" / "osti" / "ost-never-committed.md"
    stray.write_bytes(b"a download whose checkpoint never committed")
    import json
    with intents.open("a") as f:   # an intent whose transaction did not commit, junk, a torn line
        f.write(json.dumps({"id": "ost-never-committed", "sha256": "1" * 64, "text_sha256": "2" * 64,
                            "raw_path": "raw/osti/ost-never-committed.md",
                            "text_path": "text/ost-never-committed.md"}) + "\n")
        f.write('["raw/osti/ost-r-0.md", "../etc/passwd"]\n')
        f.write('{"id": "ost-r')
    (root / "text" / "ost-r-1.md").write_text("damaged\n")   # this one no longer verifies
    load(monkeypatch, root, "--only", "no-such-topic", get=no_network)
    assert sorted(p.name for p in (root / "raw" / "osti").iterdir()) == [
        "ost-never-committed.md", "ost-r-1.md"]
    assert (root / "text" / "ost-r-0.md").is_file() and not intents.exists()


def test_a_refresh_that_never_committed_is_not_released_on_the_strength_of_the_old_row(
        tmp_path, monkeypatch, capsys):
    """A refresh writes new raw and text bytes and its intent, then its checkpoint fails. The
    manifest still holds the PREVIOUS row. That row is ok and — being a legacy row without a
    text hash — the new text would pass every check against it. The intent names another
    revision, so only a new successful checkpoint may release the raw file."""
    import store
    old_body = b"An older body.\n"
    old_text = ("# Doc ost-r-0\n\nsource: " + lentry("ost-r-0")["url"]
                + "\nlicense: public-domain\ntopic: building_energy\n\n---\n\n" + old_body.decode())
    legacy = {**lentry("ost-r-0"), "status": "ok", "http_status": 200, "sha256": sha(old_body),
              "bytes": len(old_body), "raw_path": "raw/osti/ost-r-0.md",
              "text_path": "text/ost-r-0.md", "text_chars": 14, "error": None}  # no text_sha256
    root = write_repo(tmp_path / "repo", entries=entries(1, blank=False), manifest=[legacy],
                      policy={})
    (root / "text").mkdir()
    (root / "text" / "ost-r-0.md").write_text(old_text)

    def fails(self, view, digest):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(store.FileStore, "_commit", fails)
        with pytest.raises(OSError):
            load(m, root, "--force")
    raw = root / "raw" / "osti" / "ost-r-0.md"
    assert raw.read_bytes() == body_for("ost-r-0")             # the new, unrecorded download
    assert manifest_rows(root)["ost-r-0"] == legacy            # the previous row stands
    intents = root / "workspace" / "raw-release-pending.jsonl"
    assert intents.exists()
    capsys.readouterr()
    # Neither a filtered load nor a local re-extraction may adopt the new files, release
    # them against the legacy row or forget the conflict before a normal retry.
    assert load(monkeypatch, root, "--only", "other", get=no_network) == []
    assert load(monkeypatch, root, "--reextract", get=no_network) == []
    out = capsys.readouterr().out
    assert "1 release intents name a revision that was never committed" in out
    assert raw.read_bytes() == body_for("ost-r-0")
    assert manifest_rows(root)["ost-r-0"] == legacy and intents.exists()

    with pytest.raises(RuntimeError, match="interrupted fetch of ost-r-0"):
        load(monkeypatch, root, get=lambda *a, **kw: Resp(404))
    assert raw.read_bytes() == body_for("ost-r-0")
    assert manifest_rows(root)["ost-r-0"] == legacy and intents.exists()

    # The server now returns the OLD digest. Reusing the uncommitted text as its
    # extraction template would silently attach the wrong body to this digest.
    assert load(monkeypatch, root, get=lambda *a, **kw: Resp(200, old_body)) == [legacy["url"]]
    restored = manifest_rows(root)["ost-r-0"]
    text = (root / restored["text_path"]).read_bytes()
    assert restored["sha256"] == sha(old_body) and restored["text_sha256"] == sha(text)
    assert text.rstrip() == old_text.encode().rstrip()
    assert not raw.exists() and not intents.exists()


def test_suspension_blocks_a_conflicting_retry_without_repairing_from_its_spool(
        tmp_path, monkeypatch):
    row = {**lentry("ost-r-0"), "status": "ok", "sha256": "0" * 64,
           "raw_path": "raw/osti/ost-r-0.md", "text_path": "text/ost-r-0.md", "text_chars": 14}
    root = write_repo(tmp_path / "repo", entries=entries(1, blank=False), manifest=[row], policy={})
    pipeline_repo.point(monkeypatch, root)
    raw = root / row["raw_path"]
    raw.parent.mkdir(parents=True)
    raw.write_bytes(body_for(row["id"]))
    build_corpus.note_release([{**row, "sha256": sha(raw.read_bytes()), "text_sha256": "1" * 64}])
    with monkeypatch.context() as m:
        m.setattr(build_corpus.host_policy, "suspended", lambda *args: True)
        with pytest.raises(RuntimeError, match="unresolved interrupted fetches.*ost-r-0"):
            load(m, root, get=no_network)
    assert manifest_rows(root)[row["id"]] == row
    assert raw.exists() and not (root / row["text_path"]).exists()
    assert load(monkeypatch, root) == [row["url"]]
    assert not raw.exists() and not build_corpus.release_intents().exists()


def test_a_text_that_cannot_be_made_durable_stops_the_release(held, monkeypatch):
    """A failing fsync is not a verdict about the text: it must stop the caller, not be read as
    'keep this one and go on'."""
    root, row = held
    import errno

    def no_fsync(fd):
        raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(build_corpus.os, "fsync", no_fsync)
    with pytest.raises(OSError):
        build_corpus.release_raw([row])
    assert (root / "raw/osti/ost-a.pdf").exists()
    # without durable=True nothing is synced and the verdict is an ordinary one
    assert build_corpus.row_text_verdict(root, row) == (row["text_sha256"], None)


def test_verify_fails_on_a_text_that_no_longer_matches_its_hash(tmp_path, monkeypatch, capsys):
    root = write_repo(tmp_path / "repo", entries=entries(blank=False), policy={})
    load(monkeypatch, root)
    capsys.readouterr()
    load(monkeypatch, root, "--verify", get=no_network)   # intact: a successful check
    assert "verify: text 3 match | 0 sha256 MISMATCH | 0 held without a recorded hash | " \
           "0 not held (of 3 ok docs in manifest)" in capsys.readouterr().out
    damaged = root / "text" / "ost-r-2.md"
    damaged.write_text(damaged.read_text() + "tampered\n")
    with pytest.raises(SystemExit) as failed:
        load(monkeypatch, root, "--verify", get=no_network)
    out = capsys.readouterr().out
    assert failed.value.code == 1
    assert "MISMATCH text ost-r-2" in out and "verify: text 2 match | 1 sha256 MISMATCH" in out


def test_fresh_extract_never_reuses_a_held_extraction(tmp_path, monkeypatch):
    root = write_repo(tmp_path / "repo", entries=entries(1, blank=False), policy={})
    load(monkeypatch, root)
    calls = []
    real = build_corpus.extract_for
    monkeypatch.setattr(build_corpus, "extract_for",
                        lambda fmt, data: calls.append(fmt) or real(fmt, data))
    load(monkeypatch, root, "--force")   # identical bytes: the held extraction is reused
    assert calls == []
    load(monkeypatch, root, "--force", "--fresh-extract")
    assert calls == ["md"]               # fetched AND extracted again by the current extractor
    row = manifest_rows(root)["ost-r-0"]
    assert (root / row["text_path"]).is_file() and not (root / row["raw_path"]).exists()


# --- release_raw: the conditions, one by one ----------------------------------------------------------

@pytest.fixture
def held(tmp_path, monkeypatch):
    """One ok row with its raw original and its extracted text on disk."""
    root = tmp_path / "repo"
    monkeypatch.setattr(build_corpus, "HERE", root)
    monkeypatch.setattr(build_corpus, "RAW", root / "raw")
    monkeypatch.setattr(build_corpus, "TEXT", root / "text")
    (root / "raw" / "osti").mkdir(parents=True)
    (root / "text").mkdir()
    text = (HEADER + "Insulation and ventilation of timber buildings.\n").encode()
    (root / "raw" / "osti" / "ost-a.pdf").write_bytes(b"%PDF original")
    (root / "text" / "ost-a.md").write_bytes(text)
    row = {"id": "ost-a", "status": "ok", "url": "x", "raw_path": "raw/osti/ost-a.pdf",
           "text_path": "text/ost-a.md", "sha256": sha(b"%PDF original"), "bytes": 13,
           "text_sha256": sha(text)}   # HEADER's source line names the url "x"
    return root, row


def test_release_deletes_the_raw_file_and_is_idempotent(held):
    root, row = held
    before = dict(row)
    assert build_corpus.release_raw([row]) == 1
    assert not (root / "raw/osti/ost-a.pdf").exists() and (root / "text/ost-a.md").is_file()
    assert row == before                               # the row is never changed
    assert build_corpus.release_raw([row]) == 0        # already gone: nothing to do, no error


@pytest.mark.parametrize("damage, why", [
    (lambda root: (root / "text/ost-a.md").unlink(), None),
    (lambda root: (root / "text/ost-a.md").write_bytes(b""), "text file empty"),
    (lambda root: (root / "text/ost-a.md").write_text("no header at all\n"),
     "text has no provenance header"),
    (lambda root: (root / "text/ost-a.md").write_text(HEADER + "  \n\n"),
     "text has an empty body"),
    (lambda root: (root / "text/ost-a.md").write_text(HEADER + "another body\n"),
     "text does not hash to text_sha256"),
])
def test_release_keeps_the_raw_file_unless_the_text_verifies(held, capsys, damage, why):
    root, row = held
    damage(root)
    assert build_corpus.release_raw([row]) == 0
    assert (root / "raw/osti/ost-a.pdf").read_bytes() == b"%PDF original"
    out = capsys.readouterr().out
    assert (f"raw original kept: ost-a: {why}" in out) if why else out == ""


@pytest.mark.parametrize("recorded_hash", [True, False])
def test_release_never_accepts_another_documents_text(held, capsys, recorded_hash):
    """A text file that belongs to another document must not release this one's raw original —
    also for a legacy row that records no text hash, where nothing else would catch it."""
    root, row = held
    other = (HEADER.replace("source: x", "source: https://elsewhere.example/y")
             + "A different document entirely.\n").encode()
    (root / "text/ost-a.md").write_bytes(other)
    row = {**row, "text_sha256": sha(other)}
    if not recorded_hash:
        del row["text_sha256"]
    assert build_corpus.release_raw([row]) == 0
    assert (root / "raw/osti/ost-a.pdf").exists()
    assert "text header names another source than the row url" in capsys.readouterr().out
    assert build_corpus.release_raw([{**row, "url": None}]) == 0   # nothing to check against


def test_release_never_follows_a_link_in_place_of_the_text(held, tmp_path):
    root, row = held
    real = tmp_path / "elsewhere.md"
    os.replace(root / "text/ost-a.md", real)
    (root / "text/ost-a.md").symlink_to(real)
    assert build_corpus.release_raw([row]) == 0
    assert (root / "raw/osti/ost-a.pdf").exists()


@pytest.mark.parametrize("change", [
    {"status": "failed"},
    {"text_path": None},
    {"raw_path": "text/ost-a.md"},          # not below raw/: never a spool file
    {"raw_path": "raw/../text/ost-a.md"},
    {"raw_path": "raw"},
    {"raw_path": None},
])
def test_release_touches_only_ok_rows_and_files_below_raw(held, change):
    root, row = held
    assert build_corpus.release_raw([{**row, **change}]) == 0
    assert (root / "raw/osti/ost-a.pdf").exists() and (root / "text/ost-a.md").exists()


def test_release_never_unlinks_a_link_or_an_absolute_path(held, tmp_path):
    root, row = held
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"not ours")
    (root / "raw/osti/ost-a.pdf").unlink()
    (root / "raw/osti/ost-a.pdf").symlink_to(outside)
    assert build_corpus.release_raw([row]) == 0
    assert build_corpus.release_raw([{**row, "raw_path": str(outside)}]) == 0
    assert outside.read_bytes() == b"not ours" and (root / "raw/osti/ost-a.pdf").is_symlink()


def test_a_versioned_staged_run_releases_nothing(held, monkeypatch):
    root, row = held
    monkeypatch.setattr(build_corpus, "ACCESS", object())   # its artifact gate still reads raw
    assert build_corpus.release_raw([row]) == 0
    assert (root / "raw/osti/ost-a.pdf").exists()


def test_the_text_is_made_durable_before_the_raw_file_goes(held, monkeypatch):
    root, row = held
    order = []
    real_fsync = os.fsync
    monkeypatch.setattr(build_corpus.os, "fsync",
                        lambda fd: order.append("fsync") or real_fsync(fd))
    real_path_unlink = build_corpus.Path.unlink

    def unlink(self, *a, **kw):
        order.append("unlink")
        return real_path_unlink(self, *a, **kw)
    monkeypatch.setattr(build_corpus.Path, "unlink", unlink)
    assert build_corpus.release_raw([row]) == 1
    assert order == ["fsync", "fsync", "unlink"]   # the text file, its directory, then the raw


def test_text_verdict_reports_the_hash_and_accepts_a_legacy_row_without_one(held):
    root, row = held
    got, why = build_corpus.text_verdict(root / "text/ost-a.md")
    assert why is None and got == row["text_sha256"]
    assert build_corpus.text_verdict(root / "text/ost-a.md", "0" * 64) == \
        (row["text_sha256"], "text does not hash to text_sha256")
    assert build_corpus.text_verdict(root / "text/missing.md") == (None, "text file missing")
    # the source line is read from the header only, never from the body
    body = (HEADER + "source: https://elsewhere.example/y\n").encode()
    (root / "text/ost-a.md").write_bytes(body)
    assert build_corpus.text_verdict(root / "text/ost-a.md", source="x") == (sha(body), None)
    assert build_corpus.text_verdict(
        root / "text/ost-a.md", source="https://elsewhere.example/y")[1] == \
        "text header names another source than the row url"


def test_an_empty_spool_is_removed_after_a_load_and_recreated_by_the_next(tmp_path, monkeypatch):
    root = write_repo(tmp_path / "repo", entries=entries(1, blank=False), policy={})
    load(monkeypatch, root)
    assert not (root / "raw").exists()        # nothing is held there: the folder is gone
    (root / "text" / "ost-r-0.md").unlink()
    load(monkeypatch, root)                   # a fetch needs the spool again, then drops it
    assert (root / "text" / "ost-r-0.md").is_file() and not (root / "raw").exists()


def test_a_response_is_never_trusted_as_a_document_twice(tmp_path, monkeypatch):
    """Sanity of the fixture helper: the loader asks the network exactly once per document."""
    root = write_repo(tmp_path / "repo", entries=entries(2, blank=False), policy={})
    seen = []
    load(monkeypatch, root, get=lambda url, **_kw: seen.append(url) or Resp(
        200, body_for(url.rsplit("/", 1)[1].rsplit(".", 1)[0])))
    assert sorted(seen) == sorted(e["url"] for e in entries(2, blank=False))
