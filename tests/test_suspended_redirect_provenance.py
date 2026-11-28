"""A host can be suspended AFTER its documents were collected (2026-11-28: the storage host
behind the www.wbdg.org file URLs, robots.txt `Disallow: /`).

The registry URL of such a document is on an allowed host that redirects to the suspended one.
A machine without the text (a fresh clone) or a --force run requests the allowed URL, and the
redirect is refused before the suspended host is asked. That refusal must never replace the
successful manifest row: the provenance stays, the row gains the `suspended_redirect` hint, it
is not requested again while the suspension stands, and a machine without its text reports it
as locally unavailable."""
from __future__ import annotations

import hashlib
import sys

import pytest

import build_corpus
import host_policy
import pipeline_repo
import prune_corpus
import registry
from pipeline_repo import manifest_rows, write_repo
from test_pipeline_store import Resp, lentry, serve

FRONT = "https://www.front.example/FFC/doc-kept.md"     # allowed host, robots: allow
BUCKET = "https://bucket.store.example/FFC/doc-kept.md"  # the delivery host
SUSPENDED = {"bucket.store.example": {"decided_at": "2026-11-28"}}
BODY = ("Unified facilities criteria: heating, ventilating and air conditioning systems.\n"
        * 30).encode()
HINT = {"host": "bucket.store.example", "url": BUCKET, "decided_at": "2026-11-28"}
PROVENANCE = ("status", "sha256", "bytes", "raw_path", "text_path", "text_sha256",
              "text_chars", "fetched_at", "http_status", "license", "url")


def entry(sid: str = "doc-kept", url: str = FRONT) -> dict:
    return {**lentry(sid), "url": url}


def load(monkeypatch, root, policy, *args, bucket_serves: bool = True) -> list[str]:
    """Run the loader on `root` under `policy`; returns the urls it requested. The front host
    answers HTTP 302 to the delivery host."""
    requested: list[str] = []
    pipeline_repo.point(monkeypatch, root, policy=policy)
    serve(monkeypatch)

    def get(url, **_kw):
        requested.append(url)
        if url.startswith("https://www.front.example/"):
            return Resp(302, headers={"Location": url.replace("www.front.example",
                                                              "bucket.store.example")})
        if not bucket_serves:
            pytest.fail(f"the suspended host was requested: {url}")
        return Resp(200, BODY)
    monkeypatch.setattr(build_corpus.requests, "get", get)
    monkeypatch.setattr(sys, "argv", ["build_corpus.py", "--workers", "1", *args])
    build_corpus.main()
    return requested


@pytest.fixture
def collected(tmp_path, monkeypatch):
    """A repository whose one document was collected through the redirect before the delivery
    host was suspended: an ok row, its text held, its raw original released."""
    root = write_repo(tmp_path / "repo", entries=[entry()], policy={})
    assert load(monkeypatch, root, {}) == [FRONT, BUCKET]
    row = manifest_rows(root)["doc-kept"]
    assert row["status"] == "ok" and (root / row["text_path"]).is_file()
    assert row["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert "suspended_redirect" not in row
    return root, row


def test_a_fresh_clone_keeps_the_successful_row_and_gains_the_hint(collected, monkeypatch,
                                                                    capsys):
    root, before = collected
    (root / before["text_path"]).unlink()   # a fresh clone: the manifest row, no payload
    capsys.readouterr()

    requested = load(monkeypatch, root, SUSPENDED, bucket_serves=False)

    assert requested == [FRONT]             # the allowed hop only; the suspended one never
    after = manifest_rows(root)["doc-kept"]
    assert {k: after.get(k) for k in PROVENANCE} == {k: before.get(k) for k in PROVENANCE}
    assert after["suspended_redirect"] == HINT
    assert {k: v for k, v in after.items() if k != "suspended_redirect"} == before
    out = capsys.readouterr().out
    assert "doc-kept  KEPT" in out and "FAIL" not in out
    assert "1 ok | 0 failed" in out


def test_the_kept_row_is_not_requested_again_and_is_locally_unavailable(collected, monkeypatch,
                                                                         capsys):
    root, before = collected
    (root / before["text_path"]).unlink()
    load(monkeypatch, root, SUSPENDED, bucket_serves=False)
    tracked = pipeline_repo.tracked(root)
    capsys.readouterr()

    assert load(monkeypatch, root, SUSPENDED, bucket_serves=False) == []   # not even the front
    assert load(monkeypatch, root, SUSPENDED, "--force", bucket_serves=False) == []

    assert "host fetch suspended by registry/host_policy.json (not requested)" in \
        capsys.readouterr().out
    assert pipeline_repo.tracked(root) == tracked
    row = manifest_rows(root)["doc-kept"]
    policy = {h: {"status": "suspended", **r} for h, r in SUSPENDED.items()}
    assert registry.suspended_unavailable(row, policy, root)
    assert [r["id"] for r in registry.locally_unavailable_rows([row], policy, root)] == ["doc-kept"]
    assert prune_corpus.protected_ids([row], policy, set()) == {"doc-kept"}


def test_a_forced_refresh_keeps_the_row_and_the_held_text(collected, monkeypatch):
    root, before = collected
    text = (root / before["text_path"]).read_bytes()

    requested = load(monkeypatch, root, SUSPENDED, "--force", bucket_serves=False)

    assert requested == [FRONT]
    after = manifest_rows(root)["doc-kept"]
    assert {k: v for k, v in after.items() if k != "suspended_redirect"} == before
    assert after["suspended_redirect"] == HINT
    assert (root / after["text_path"]).read_bytes() == text   # the held text is untouched
    policy = {h: {"status": "suspended", **r} for h, r in SUSPENDED.items()}
    assert not registry.suspended_unavailable(after, policy, root)   # held here: available


def test_a_kept_row_frees_no_file_and_leaves_no_release_intent(collected, monkeypatch):
    """The load fetched nothing for a kept row: a raw original still lying under raw/ (a machine
    that fetched under the old policy) is not this load's to delete."""
    root, before = collected
    raw = root / before["raw_path"]
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(BODY)

    load(monkeypatch, root, SUSPENDED, "--force", bucket_serves=False)

    assert raw.read_bytes() == BODY
    assert not build_corpus.release_intents().exists()
    assert manifest_rows(root)["doc-kept"]["suspended_redirect"] == HINT


def test_a_document_that_never_succeeded_keeps_the_ordinary_refusal_record(tmp_path,
                                                                            monkeypatch):
    root = write_repo(tmp_path / "repo", entries=[entry()], policy={})

    assert load(monkeypatch, root, SUSPENDED, bucket_serves=False) == [FRONT]

    row = manifest_rows(root)["doc-kept"]
    assert row["status"] != "ok" and row["transient"] is True
    assert row["suspended_redirect"] == HINT and not row.get("sha256")
    assert row.get("retry_attempts") == 0   # the suspended host was never asked: no ageing
    policy = {h: {"status": "suspended", **r} for h, r in SUSPENDED.items()}
    assert not registry.suspended_unavailable(row, policy, root)   # never held: nothing lost


def test_lifting_the_suspension_restores_the_document_and_drops_the_hint(collected,
                                                                         monkeypatch):
    root, before = collected
    (root / before["text_path"]).unlink()
    load(monkeypatch, root, SUSPENDED, bucket_serves=False)
    assert "suspended_redirect" in manifest_rows(root)["doc-kept"]

    assert load(monkeypatch, root, {}) == [FRONT, BUCKET]   # the suspension is lifted

    row = manifest_rows(root)["doc-kept"]
    assert row["status"] == "ok" and "suspended_redirect" not in row
    assert row["sha256"] == before["sha256"] and (root / row["text_path"]).is_file()


# --- the predicates --------------------------------------------------------------------------

POLICY = {"bucket.store.example": {"status": "suspended", "reason": "robots",
                                   "decided_at": "2026-11-28"}}


def _ok(**extra) -> dict:
    return {"id": "doc-kept", "url": FRONT, "status": "ok", "text_path": "text/doc-kept.md",
            **extra}


def test_local_unavailability_recognises_the_hint_before_the_url_prefilter(tmp_path):
    hinted = _ok(suspended_redirect=dict(HINT))
    assert "bucket.store.example" not in hinted["url"]   # the prefilter alone would miss it
    assert registry.suspended_unavailable(hinted, POLICY, tmp_path)
    assert not registry.suspended_unavailable(_ok(), POLICY, tmp_path)   # no hint, allowed host
    assert not registry.suspended_unavailable(hinted, {}, tmp_path)      # no policy at all
    lifted = {"other.example": POLICY["bucket.store.example"]}
    assert not registry.suspended_unavailable(hinted, lifted, tmp_path)  # suspension lifted
    for junk in ("junk", {"url": 7}, {"host": "bucket.store.example"}, []):
        assert not registry.suspended_unavailable(_ok(suspended_redirect=junk), POLICY, tmp_path)
    (tmp_path / "text").mkdir()
    (tmp_path / "text" / "doc-kept.md").write_text("held")
    assert not registry.suspended_unavailable(hinted, POLICY, tmp_path)  # the text is here


def test_row_suspended_covers_the_own_host_and_the_refused_redirect():
    assert host_policy.row_suspended(_ok(url=BUCKET), POLICY)
    assert host_policy.row_suspended(_ok(suspended_redirect=dict(HINT)), POLICY)
    assert host_policy.row_suspended(_ok(), POLICY) is None
    assert host_policy.row_suspended(_ok(url=None), POLICY) is None
    assert host_policy.row_suspended(None, POLICY) is None
    assert host_policy.row_suspended(_ok(suspended_redirect=dict(HINT)), {}) is None


def test_keep_ok_provenance_only_for_a_refused_redirect_of_a_successful_row():
    refusal = {"id": "doc-kept", "status": "failed", "error": "redirect refused",
               "transient": True, "suspended_redirect": dict(HINT)}
    previous = _ok(sha256="a" * 64, text_sha256="b" * 64)
    kept = build_corpus.keep_ok_provenance(refusal, previous)
    assert kept == {**previous, "suspended_redirect": HINT} and kept is not previous
    assert "suspended_redirect" not in previous                      # the input is not changed
    assert build_corpus.keep_ok_provenance(refusal, None) is None    # new work
    assert build_corpus.keep_ok_provenance(refusal, {**previous, "status": "failed"}) is None
    assert build_corpus.keep_ok_provenance({**refusal, "suspended_redirect": "junk"},
                                           previous) is None
    plain = {k: v for k, v in refusal.items() if k != "suspended_redirect"}
    assert build_corpus.keep_ok_provenance(plain, previous) is None  # any other failure
    fetched = {**refusal, "raw_path": "raw/x/doc-kept.md"}
    assert build_corpus.keep_ok_provenance(fetched, previous) is None  # bytes arrived
