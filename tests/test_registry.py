import json
from copy import deepcopy

import pytest
from ringleader import overview, registry
from ringleader.registry import (
    apply_name_filters,
    commit_registry,
    empty_registry,
    load_registry,
    reconcile,
    reconcile_harvest_paths,
    save_registry,
)
from ringleader.sources.base import NormalizedSession


def _meta(sid, mtime, project="/p", title=None, git_label=None):
    return NormalizedSession(
        source="claude-code",
        session_id=sid,
        file=f"/x/{sid}.jsonl",
        cwd=project,
        custom_title=title,
        ai_title=None,
        summary=None,
        last_prompt="lp",
        mtime=mtime,
        size_bytes=10,
        message_count=2,
        tail_text="USER: hi",
        git_project_key=git_label,
        git_project_label=git_label,
    )


NOW = "2026-06-07T12:00:00+00:00"


EARLIER = "2026-06-01T00:00:00+00:00"


def test_a_scan_stamps_each_source_it_scanned():
    reg = empty_registry() | {"sourcesScannedAt": {"pi": EARLIER}}
    after = reconcile(reg, [], NOW, scanned_sources=["claude-code", "codex"])
    assert after["sourcesScannedAt"] == {"pi": EARLIER, "claude-code": NOW, "codex": NOW}


def test_an_unavailable_source_keeps_its_own_baseline_while_the_rest_advance():
    """What the missing source wrote meanwhile was not seen, so it is not yet a baseline."""
    reg = empty_registry() | {"sourcesScannedAt": {"claude-code": EARLIER, "codex": EARLIER}}
    after = reconcile(
        reg, [], NOW, unavailable_sources={"codex"}, scanned_sources=["claude-code", "codex"]
    )
    assert after["sourcesScannedAt"] == {"claude-code": NOW, "codex": EARLIER}


def test_a_partial_scan_moves_no_clock():
    reg = empty_registry() | {"lastScan": EARLIER, "sourcesScannedAt": {"codex": EARLIER}}
    after = reconcile(reg, [], NOW, partial=True, scanned_sources=["codex"])
    assert (after["lastScan"], after["sourcesScannedAt"]) == (EARLIER, {"codex": EARLIER})


def test_committing_a_scan_keeps_the_later_baseline_of_each_source(tmp_path):
    path = tmp_path / "registry.json"
    save_registry(path, empty_registry() | {"sourcesScannedAt": {"codex": EARLIER}})
    snapshot = load_registry(path)
    concurrent = load_registry(path)
    commit_registry(path, reconcile(concurrent, [], NOW, scanned_sources=["codex"]))

    commit_registry(path, reconcile(snapshot, [], NOW, scanned_sources=["claude-code"]))

    assert load_registry(path)["sourcesScannedAt"] == {"codex": NOW, "claude-code": NOW}


def test_reconcile_adds_new_threads_as_unclassified():
    reg = empty_registry()
    reg2 = reconcile(reg, [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    assert reg2["lastScan"] == NOW
    assert len(reg2["threads"]) == 1
    t = reg2["threads"][0]
    assert t["sessionId"] == "s1"
    assert t["status"] == "unclassified"
    assert t["classifiedAtMtime"] is None
    assert t["decision"] is None


def test_reconcile_refreshes_metadata_but_keeps_classification_and_decision():
    reg = empty_registry()
    reg = reconcile(reg, [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    # simulate a prior classification + user decision
    reg["threads"][0].update(
        status="unfinished",
        whatItIs="thing",
        suggestedName="thing-x",
        classifiedAtMtime="2026-06-01T00:00:00+00:00",
        decision="keep",
    )
    # same session re-scanned with a NEWER mtime + new title
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00", title="named")], NOW)
    t = reg2["threads"][0]
    assert t["mtime"] == "2026-06-05T00:00:00+00:00"  # metadata refreshed
    assert t["title"] == "named"
    assert t["status"] == "unfinished"  # classification preserved
    assert t["decision"] == "keep"  # decision preserved
    # mtime now differs from classifiedAtMtime → will need reclassification
    assert t["classifiedAtMtime"] == "2026-06-01T00:00:00+00:00"


def test_reconcile_tombstones_vanished_sessions():
    reg = empty_registry()
    reg = reconcile(reg, [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    reg["threads"][0]["harvestPath"] = "harvests/s1.md"
    # next scan no longer includes s1
    reg2 = reconcile(reg, [], "2026-06-08T00:00:00+00:00")
    assert reg2["threads"] == []
    assert len(reg2["deleted"]) == 1
    ts = reg2["deleted"][0]
    assert ts["sessionId"] == "s1"
    assert ts["harvestPath"] == "harvests/s1.md"
    assert ts["deletedAt"] == "2026-06-08T00:00:00+00:00"


def test_reconcile_preserves_last_roundup_at():
    reg = empty_registry()
    reg["lastRoundupAt"] = "2026-06-01T00:00:00+00:00"
    reg2 = reconcile(reg, [], NOW)
    assert reg2["lastRoundupAt"] == "2026-06-01T00:00:00+00:00"


def test_reconcile_preserves_git_project_when_cwd_vanishes():
    reg = reconcile(
        empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00", git_label="proj")], NOW
    )
    assert reg["threads"][0]["gitProjectLabel"] == "proj"
    # next scan can't resolve git (cwd gone) → git fields None, but cached value kept
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)
    assert reg2["threads"][0]["gitProjectLabel"] == "proj"
    assert reg2["threads"][0]["gitProjectKey"] == "proj"


def test_reconcile_ignores_a_transcript_whose_id_is_archived():
    reg = {
        "version": 2,
        "threads": [],
        "deleted": [],
        "archived": [{"sessionId": "s1", "archivedAt": "2026-08-28T09:00:00+00:00"}],
    }
    scanned = [
        {
            "source": "claude-code",
            "session_id": "s1",
            "file": "/p/s1.jsonl",
            "mtime": "2026-08-28T10:00:00+00:00",
            "project": "/w/x",
        }
    ]
    out = reconcile(reg, scanned, "2026-08-28T10:00:00+00:00")
    assert out["threads"] == []
    assert len(out["archived"]) == 1


def test_reconcile_keeps_a_thread_present_in_both_threads_and_archived():
    # a session that is somehow tracked in both lists must stay visible — dropping it
    # would make it vanish from the tool entirely, worse than the bug being fixed
    reg = empty_registry()
    reg = reconcile(reg, [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    reg["archived"] = [{"sessionId": "s1", "archivedAt": "2026-06-02T00:00:00+00:00"}]
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)
    assert len(reg2["threads"]) == 1
    assert reg2["threads"][0]["sessionId"] == "s1"


def test_load_save_roundtrip(tmp_path):
    p = tmp_path / "registry.json"
    assert load_registry(p) == empty_registry()  # missing file → empty
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    save_registry(p, reg)
    assert load_registry(p)["threads"][0]["sessionId"] == "s1"


def test_reconcile_persists_raw_git_clone_url():
    session = _meta("s1", NOW)
    session.git_clone_url = "git@github.com:me/repo.git"
    reg = reconcile(empty_registry(), [session], NOW)
    assert reg["threads"][0]["gitCloneUrl"] == "git@github.com:me/repo.git"


from ringleader.registry import (
    apply_classification,
    needs_classification,
    sessions_needing_classification,
)


def _reg_with_one(sid="s1", mtime="2026-06-01T00:00:00+00:00"):
    return reconcile(empty_registry(), [_meta(sid, mtime)], NOW)


def test_new_thread_needs_classification():
    reg = _reg_with_one()
    assert needs_classification(reg["threads"][0]) is True
    assert [t["sessionId"] for t in sessions_needing_classification(reg)] == ["s1"]


def test_apply_classification_marks_done_until_mtime_changes():
    reg = _reg_with_one()
    apply_classification(
        reg,
        "s1",
        status="finished",
        what_it_is="did the thing",
        suggested_name="thing",
        confidence=0.9,
    )
    t = reg["threads"][0]
    assert t["status"] == "finished"
    assert t["whatItIs"] == "did the thing"
    assert t["suggestedName"] == "thing"
    assert t["statusConfidence"] == 0.9
    assert t["classifiedAtMtime"] == t["mtime"]
    assert needs_classification(t) is False
    assert sessions_needing_classification(reg) == []


def test_changed_mtime_reopens_classification():
    reg = _reg_with_one()
    apply_classification(reg, "s1", status="finished", what_it_is="x", suggested_name="x")
    # session touched again → newer mtime
    reg = reconcile(reg, [_meta("s1", "2026-06-09T00:00:00+00:00")], NOW)
    assert needs_classification(reg["threads"][0]) is True


def test_apply_unknown_session_raises():
    reg = _reg_with_one()
    with pytest.raises(KeyError):
        apply_classification(reg, "nope", status="finished", what_it_is="x", suggested_name="x")


def test_reconcile_does_not_mutate_input_registry():
    """Fix 1: reconcile must copy-on-write — the input registry's thread dicts must be unchanged."""
    reg = empty_registry()
    reg = reconcile(reg, [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    original_thread = reg["threads"][0]
    original_mtime = original_thread["mtime"]

    # run reconcile again with a newer mtime
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)

    # the returned registry should have the updated mtime
    assert reg2["threads"][0]["mtime"] == "2026-06-05T00:00:00+00:00"
    # the original dict must be untouched
    assert original_thread["mtime"] == original_mtime


@pytest.mark.parametrize("bucket", ["archived", "deleted"])
def test_reconcile_owns_returned_tombstones(bucket):
    reg = empty_registry()
    reg[bucket] = [
        {
            "sessionId": "s1",
            "source": "claude-code",
            "harvestPath": ["old.md"],
            "thread": {"sessionId": "s1", "source": "claude-code", "tags": ["original"]},
        }
    ]
    before = deepcopy(reg)

    result = reconcile(reg, [], NOW)
    reconcile_harvest_paths(result, {"claude-code:s1": ["new.md"]})
    result[bucket][0]["thread"]["tags"].append("new")

    assert result[bucket][0]["harvestPath"] == ["new.md"]
    assert result[bucket][0]["thread"]["tags"] == ["original", "new"]
    assert reg == before


@pytest.mark.parametrize("mode", ["scanned", "partial", "unavailable", "gc", "resurrected"])
def test_reconcile_owns_nested_thread_values(mode):
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    reg["threads"][0].update(tags=["original"], harvestPath=["old.md"])
    if mode == "resurrected":
        reg = reconcile(reg, [], NOW)
    before = deepcopy(reg)

    result = reconcile(
        reg,
        [_meta("s1", NOW)] if mode in {"scanned", "resurrected"} else [],
        NOW,
        partial=mode == "partial",
        unavailable_sources={"claude-code"} if mode == "unavailable" else set(),
    )
    thread = result["deleted"][0]["thread"] if mode == "gc" else result["threads"][0]
    thread["tags"].append("new")
    thread["harvestPath"].append("new.md")

    assert thread["tags"] == ["original", "new"]
    assert thread["harvestPath"] == ["old.md", "new.md"]
    assert reg == before


def test_apply_classification_does_not_overwrite_user_fields():
    """Fix 5 guard: apply_classification must not touch decision, harvestPath, or tags."""
    reg = _reg_with_one()
    reg["threads"][0]["decision"] = "keep"
    reg["threads"][0]["harvestPath"] = "harvests/s1.md"
    reg["threads"][0]["tags"] = ["important"]

    apply_classification(
        reg,
        "s1",
        status="finished",
        what_it_is="did the thing",
        suggested_name="thing",
        confidence=0.8,
    )

    t = reg["threads"][0]
    assert t["decision"] == "keep"
    assert t["harvestPath"] == "harvests/s1.md"
    assert t["tags"] == ["important"]


from ringleader.registry import apply_name


def test_new_thread_has_null_name_provenance():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    t = reg["threads"][0]
    assert t["appliedName"] is None
    assert t["namedAtMtime"] is None


def test_apply_name_sets_title_and_provenance():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    apply_name(reg, "s1", "login-button")
    t = reg["threads"][0]
    assert t["title"] == "login-button"
    assert t["appliedName"] == "login-button"
    assert t["namedAtMtime"] == t["mtime"]


def test_apply_name_unknown_session_raises():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    with pytest.raises(KeyError):
        apply_name(reg, "nope", "x")


def test_reconcile_preserves_name_provenance():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    apply_name(reg, "s1", "thing-x")
    # rescan with a newer mtime → metadata refreshes, provenance preserved
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)
    t = reg2["threads"][0]
    assert t["mtime"] == "2026-06-05T00:00:00+00:00"
    assert t["appliedName"] == "thing-x"
    assert t["namedAtMtime"] == "2026-06-01T00:00:00+00:00"


from ringleader.registry import prune_session


def test_prune_session_removes_thread_and_tombstones():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    reg["threads"][0]["harvestPath"] = "harvests/s1.md"
    prune_session(reg, "s1", "2026-06-13T00:00:00+00:00")
    assert reg["threads"] == []
    assert len(reg["deleted"]) == 1
    ts = reg["deleted"][0]
    assert ts["sessionId"] == "s1"
    assert ts["deletedAt"] == "2026-06-13T00:00:00+00:00"
    assert ts["reason"] == "prune"
    assert ts["harvestPath"] == "harvests/s1.md"


def test_prune_session_is_idempotent():
    reg = reconcile(empty_registry(), [_meta("s1", NOW), _meta("s2", NOW)], NOW)
    prune_session(reg, "s1", NOW)
    prune_session(reg, "s1", NOW)  # second call: already gone + tombstoned
    assert [t["sessionId"] for t in reg["threads"]] == ["s2"]  # s2 untouched
    assert sum(1 for ts in reg["deleted"] if ts["sessionId"] == "s1") == 1


from ringleader.registry import archive_session, mark_harvested, mark_reviewed


def test_new_thread_has_null_reviewed_marker():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    assert reg["threads"][0]["reviewedAtMtime"] is None


def test_reconcile_preserves_reviewed_marker():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    reg["threads"][0]["reviewedAtMtime"] = "2026-06-01T00:00:00+00:00"
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)
    assert reg2["threads"][0]["reviewedAtMtime"] == "2026-06-01T00:00:00+00:00"


def test_mark_harvested_sets_decision_and_paths():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    mark_harvested(reg, "s1", ["docs/tech/auth.md"])
    t = reg["threads"][0]
    assert t["decision"] == "harvested"
    assert t["harvestPath"] == ["docs/tech/auth.md"]
    mark_harvested(reg, "s1", [])  # nothing found → None
    assert reg["threads"][0]["harvestPath"] is None


def test_mark_reviewed_records_current_mtime():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)
    mark_reviewed(reg, "s1")
    assert reg["threads"][0]["reviewedAtMtime"] == "2026-06-05T00:00:00+00:00"


def test_archive_session_removes_thread_and_tombstones():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    reg["threads"][0]["harvestPath"] = ["docs/x.md"]
    archive_session(reg, "s1", "archive/enc/s1.jsonl", "2026-06-23T00:00:00+00:00")
    assert reg["threads"] == []
    ts = reg["archived"][0]
    assert ts["sessionId"] == "s1"
    assert ts["archivePath"] == "archive/enc/s1.jsonl"
    assert ts["harvestPath"] == ["docs/x.md"]
    assert ts["archivedAt"] == "2026-06-23T00:00:00+00:00"


def test_mark_helpers_raise_for_unknown_id():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    for fn in (lambda: mark_harvested(reg, "nope", []), lambda: mark_reviewed(reg, "nope")):
        with pytest.raises(KeyError):
            fn()


def test_archive_session_stores_summary_and_project():
    reg = reconcile(empty_registry(), [_meta("s1", NOW)], NOW)
    archive_session(
        reg,
        "s1",
        "archive/enc/s1.jsonl",
        "2026-06-24T00:00:00+00:00",
        summary="fixed the thing",
        project="splashdown",
    )
    ts = reg["archived"][0]
    assert ts["summary"] == "fixed the thing"
    assert ts["project"] == "splashdown"


def test_reconcile_harvest_paths_preserves_direct_docs_and_replaces_pending_queue(
    tmp_path,
):
    pending_root = tmp_path / "harvests"
    consumed = pending_root / "consumed.md"
    remaining = pending_root / "remaining.md"
    escaped_direct = pending_root / ".." / "repo" / "docs" / "architecture.md"
    reg = empty_registry()
    reg["archived"] = [
        {
            "sessionId": "s1",
            "harvestPath": [
                "docs/architecture.md",
                str(escaped_direct),
                str(consumed),
                str(remaining),
            ],
            "thread": {
                "sessionId": "s1",
                "harvestPath": [
                    "docs/architecture.md",
                    str(escaped_direct),
                    str(consumed),
                    str(remaining),
                ],
            },
        }
    ]

    reconcile_harvest_paths(
        reg,
        {"s1": [str(remaining)]},
        pending_root=pending_root,
        recorded_pending_paths={"s1": [str(consumed)]},
    )

    assert reg["archived"][0]["harvestPath"] == [
        "docs/architecture.md",
        str(escaped_direct),
        str(remaining),
    ]
    assert reg["archived"][0]["thread"]["harvestPath"] == [
        "docs/architecture.md",
        str(escaped_direct),
        str(remaining),
    ]


def test_mark_reviewed_accepts_explicit_mtime():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    mark_reviewed(reg, "s1", "2026-06-20T00:00:00+00:00")  # live mtime override
    assert reg["threads"][0]["reviewedAtMtime"] == "2026-06-20T00:00:00+00:00"
    mark_reviewed(reg, "s1")  # falls back to thread mtime
    assert reg["threads"][0]["reviewedAtMtime"] == "2026-06-01T00:00:00+00:00"


from ringleader.registry import mark_project_cleaned


def test_mark_project_cleaned_sets_and_overwrites():
    reg = empty_registry()
    mark_project_cleaned(reg, "k1", "2026-06-26T00:00:00+00:00")
    assert reg["projectsCleanedAt"]["k1"] == "2026-06-26T00:00:00+00:00"
    mark_project_cleaned(reg, "k1", "2026-06-27T00:00:00+00:00")
    assert reg["projectsCleanedAt"]["k1"] == "2026-06-27T00:00:00+00:00"


def test_reconcile_preserves_projects_cleaned_at():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    mark_project_cleaned(reg, "k1", "2026-06-05T00:00:00+00:00")
    reg2 = reconcile(reg, [_meta("s1", "2026-06-06T00:00:00+00:00")], NOW)
    assert reg2["projectsCleanedAt"]["k1"] == "2026-06-05T00:00:00+00:00"


from ringleader.registry import pin_thread_location

_NEW_GIT = {"key": "k", "label": "newrepo", "root": "/new/path", "remote": "r"}


def test_pin_thread_location_pins_cwd_and_git_identity():
    reg = reconcile(
        empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00", project="/old")], NOW
    )
    pin_thread_location(reg["threads"][0], "/new/path", _NEW_GIT)
    t = reg["threads"][0]
    assert t["project"] == "/new/path"
    assert t["gitProjectLabel"] == "newrepo" and t["gitProjectKey"] == "k"
    assert t["locationPinned"] is True


def test_reconcile_preserves_pinned_location():
    reg = reconcile(
        empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00", project="/old")], NOW
    )
    pin_thread_location(reg["threads"][0], "/new/path", _NEW_GIT)
    # a later scan still reports the OLD cwd (baked into the transcript) + old git label
    reg2 = reconcile(
        reg, [_meta("s1", "2026-06-05T00:00:00+00:00", project="/old", git_label="oldrepo")], NOW
    )
    t = reg2["threads"][0]
    assert t["project"] == "/new/path"  # pinned — not reverted to /old
    assert t["gitProjectLabel"] == "newrepo"  # pinned git identity kept
    assert t["mtime"] == "2026-06-05T00:00:00+00:00"  # other metadata still refreshes


from ringleader.registry import snooze_thread, wake_thread


def test_snooze_and_wake():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    assert reg["threads"][0]["snoozedAt"] is None
    snooze_thread(reg, "s1", "2026-07-01T00:00:00+00:00", until="2026-08-01T00:00:00+00:00")
    assert reg["threads"][0]["snoozedAt"] == "2026-07-01T00:00:00+00:00"
    assert wake_thread(reg, "s1", NOW) is True
    t = reg["threads"][0]
    assert (t["snoozedAt"], t["snoozedUntil"]) == (None, None)


def test_wake_of_a_session_that_is_not_snoozed_changes_nothing():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    reg["threads"][0]["reviewedAtMtime"] = reg["threads"][0]["mtime"]
    assert wake_thread(reg, "s1", NOW) is False
    assert reg["threads"][0]["reviewedAtMtime"] == reg["threads"][0]["mtime"]


def test_wake_of_an_expired_snooze_keeps_a_later_reviewed_mark():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    snooze_thread(reg, "s1", "2026-06-02T00:00:00+00:00", until="2026-06-05T00:00:00+00:00")
    t = reg["threads"][0]
    t["reviewedAtMtime"] = t["mtime"]
    assert wake_thread(reg, "s1", NOW) is False
    assert (t["reviewedAtMtime"], t["snoozedAt"]) == (t["mtime"], "2026-06-02T00:00:00+00:00")


def test_woken_session_returns_to_the_inbox_past_a_reviewed_mark():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    t = reg["threads"][0]
    t["reviewedAtMtime"] = t["mtime"]
    snooze_thread(reg, "s1", "2026-07-01T00:00:00+00:00")
    wake_thread(reg, "s1", NOW)
    assert [x["sessionId"] for x in overview.triage_inbox(reg["threads"], NOW)] == ["s1"]


def test_reconcile_preserves_snoozed():
    reg = reconcile(empty_registry(), [_meta("s1", "2026-06-01T00:00:00+00:00")], NOW)
    snooze_thread(reg, "s1", "2026-07-01T00:00:00+00:00")
    reg2 = reconcile(reg, [_meta("s1", "2026-06-05T00:00:00+00:00")], NOW)
    assert reg2["threads"][0]["snoozedAt"] == "2026-07-01T00:00:00+00:00"


def test_session_reconcile_preserves_memory_keys():
    reg = registry.empty_registry()
    reg["memoryEntries"] = [{"path": "/m/a.md", "project": "/p", "mtime": "t"}]
    reg = registry.mark_memory_project_cleaned(reg, "k", "when")
    reg = registry.reconcile(reg, [], "now2")  # session scan must not drop memory
    assert len(reg["memoryEntries"]) == 1
    assert reg["memoryProjectsCleanedAt"] == {"k": "when"}


def _ns(**kw):
    from ringleader.sources.base import NormalizedSession

    base = {
        "source": "claude-code",
        "session_id": "s1",
        "cwd": "/p",
        "mtime": "t",
        "size_bytes": 10,
        "custom_title": None,
        "summary": None,
        "last_prompt": None,
        "file": "/p/s1.jsonl",
    }
    base.update(kw)
    return NormalizedSession(**base)


def test_reconcile_persists_source():
    reg = registry.empty_registry()
    reg = registry.reconcile(reg, [_ns(source="codex", session_id="c1")], "now")
    assert reg["threads"][0]["source"] == "codex"


def test_reconcile_backfills_source_on_legacy_thread():
    reg = registry.empty_registry()
    reg["threads"].append({"sessionId": "s1", "file": "/p/s1.jsonl"})  # legacy: no source
    reg = registry.reconcile(reg, [_ns(source="claude-code", session_id="s1")], "now")
    # matched (not duplicated / tombstoned) and stamped with source
    assert len(reg["threads"]) == 1
    assert reg["threads"][0]["source"] == "claude-code"
    assert reg["deleted"] == []


def test_reconcile_distinguishes_same_id_across_sources():
    reg = registry.empty_registry()
    reg = registry.reconcile(
        reg,
        [_ns(source="claude-code", session_id="x"), _ns(source="codex", session_id="x")],
        "now",
    )
    assert len(reg["threads"]) == 2
    assert {t["source"] for t in reg["threads"]} == {"claude-code", "codex"}


def test_apply_name_targets_source_when_ids_collide():
    reg = registry.empty_registry()
    reg = registry.reconcile(
        reg,
        [_ns(source="claude-code", session_id="x"), _ns(source="codex", session_id="x")],
        "now",
    )

    registry.apply_name(reg, "x", "codex-name", source="codex")

    by_source = {thread["source"]: thread for thread in reg["threads"]}
    assert by_source["claude-code"]["title"] is None
    assert by_source["codex"]["title"] == "codex-name"


def test_mark_finish_on_exit_sets_the_fields():
    reg = {"threads": [{"sessionId": "s1", "decision": "harvested"}]}
    t = registry.mark_finish_on_exit(reg, "s1", "2026-08-28T10:00:00+00:00")
    assert t["finishOnExit"] is True
    assert t["finishedAt"] == "2026-08-28T10:00:00+00:00"


def test_mark_finish_on_exit_is_idempotent():
    reg = {"threads": [{"sessionId": "s1", "decision": "harvested"}]}
    registry.mark_finish_on_exit(reg, "s1", "2026-08-28T10:00:00+00:00")
    registry.mark_finish_on_exit(reg, "s1", "2026-08-28T11:00:00+00:00")
    assert reg["threads"][0]["finishedAt"] == "2026-08-28T11:00:00+00:00"


def test_mark_finish_on_exit_raises_for_an_unknown_session():
    with pytest.raises(KeyError):
        registry.mark_finish_on_exit({"threads": []}, "nope", "2026-08-28T10:00:00+00:00")


def test_apply_name_filters_stamps_the_matching_pattern():
    reg = empty_registry()
    reg = reconcile(
        reg,
        [
            _meta("s1", NOW, title="[cadet-city] reviewer"),
            _meta("s2", NOW, title="real work"),
        ],
        NOW,
    )

    apply_name_filters(reg, ["[cadet-city]*"])

    by_id = {t["sessionId"]: t for t in reg["threads"]}
    assert by_id["s1"]["filteredBy"] == "[cadet-city]*"
    assert by_id["s2"]["filteredBy"] is None


def test_apply_name_filters_clears_the_stamp_when_the_pattern_goes_away():
    reg = empty_registry()
    reg = reconcile(reg, [_meta("s1", NOW, title="[cadet-city] reviewer")], NOW)
    apply_name_filters(reg, ["[cadet-city]*"])

    apply_name_filters(reg, [])

    assert reg["threads"][0]["filteredBy"] is None


def test_reconcile_preserves_the_filter_stamp():
    reg = empty_registry()
    reg = reconcile(reg, [_meta("s1", NOW, title="[cadet-city] reviewer")], NOW)
    apply_name_filters(reg, ["[cadet-city]*"])

    reg = reconcile(reg, [_meta("s1", NOW, title="[cadet-city] reviewer")], NOW)

    assert reg["threads"][0]["filteredBy"] == "[cadet-city]*"


def test_filtered_sessions_are_not_offered_for_classification():
    reg = empty_registry()
    reg = reconcile(
        reg,
        [
            _meta("s1", NOW, title="[cadet-city] reviewer"),
            _meta("s2", NOW, title="real work"),
        ],
        NOW,
    )
    apply_name_filters(reg, ["[cadet-city]*"])

    pending = sessions_needing_classification(reg)

    assert [t["sessionId"] for t in pending] == ["s2"]


def _rows():
    reg = empty_registry()
    reg["threads"] = [
        {"sessionId": "a", "source": "claude-code", "mtime": "m"},
        {"sessionId": "dup", "source": "claude-code"},
        {"sessionId": "dup", "source": "codex"},
    ]
    reg["archived"] = [{"sessionId": "b", "source": "codex", "thread": {"sessionId": "b"}}]
    reg["deleted"] = [{"sessionId": "c", "thread": {"sessionId": "c", "source": "pi"}}]
    return reg


def test_session_index_finds_what_find_session_finds():
    reg = _rows()
    index = registry.SessionIndex(reg)
    for selector, bucket in [
        ("a", "threads"),
        ("claude:a", "threads"),
        ("codex:dup", "threads"),
        ("b", "archived"),
        ("c", "deleted"),
        ("pi:c", "deleted"),
        ("missing", "threads"),
    ]:
        found = index.find(selector, bucket=bucket)
        assert found is registry.find_session(reg, selector, bucket=bucket)
    with pytest.raises(registry.AmbiguousSession, match="qualify it as AGENT:dup"):
        index.find("dup")
    with pytest.raises(registry.AmbiguousSession, match="qualify it as AGENT:dup"):
        registry.find_session(reg, "dup")
    assert index.session_identity("b") == ("codex", "b")
    assert index.session_identity("pi:zzz") == ("pi", "zzz")


def test_prune_session_with_an_index_tombstones_once_and_keeps_the_index_current():
    reg = _rows()
    index = registry.SessionIndex(reg)
    registry.prune_session(reg, "claude:a", "now", index=index)
    registry.prune_session(reg, "claude:a", "later", index=index)
    assert [t["sessionId"] for t in reg["threads"]] == ["dup", "dup"]
    assert [(d["sessionId"], d.get("deletedAt")) for d in reg["deleted"]] == [
        ("c", None),
        ("a", "now"),
    ]
    assert index.find("claude:a", bucket="deleted") is reg["deleted"][-1]


def test_committing_an_unchanged_snapshot_leaves_the_file_alone(tmp_path):
    path = tmp_path / "registry.json"
    save_registry(path, _rows())
    before = path.stat().st_mtime_ns, path.stat().st_ino
    reg = load_registry(path)
    registry.commit_registry(path, reg)
    registry.mutate_registry(path, lambda current: None)
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == before
    reg["threads"][0]["title"] = "named"
    registry.commit_registry(path, reg)
    assert load_registry(path)["threads"][0]["title"] == "named"
    assert reg.baseline["threads"][0]["title"] == "named"


def test_archive_session_with_an_index_moves_the_row_and_keeps_the_index_current():
    reg = _rows()
    index = registry.SessionIndex(reg)
    registry.archive_session(reg, "claude:a", "/archive/a.jsonl", "now", index=index)
    registry.archive_session(reg, "claude:a", "/archive/a.jsonl", "later", index=index)
    assert [t["sessionId"] for t in reg["threads"]] == ["dup", "dup"]
    assert [(a["sessionId"], a.get("archivedAt")) for a in reg["archived"]] == [
        ("b", None),
        ("a", "now"),
    ]
    assert index.find("claude:a", bucket="archived") is reg["archived"][-1]
    assert index.find("claude:a") is None


def test_purging_an_archived_session_with_an_index_moves_it_to_deleted():
    reg = _rows()
    index = registry.SessionIndex(reg)
    registry.purge_archived_session(reg, "codex:b", "now", index=index)
    assert [d["sessionId"] for d in reg["deleted"]] == ["c", "b"]
    assert index.find("codex:b", bucket="deleted") is reg["deleted"][-1]
    assert index.find("codex:b", bucket="archived") is None


def test_a_load_parses_once_and_a_write_does_not_reparse_what_it_wrote(tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    save_registry(path, _rows())
    parses = []
    loads = json.loads
    monkeypatch.setattr(registry.json, "loads", lambda text: parses.append(1) or loads(text))

    load_registry(path)
    loaded = len(parses)
    result = registry.mutate_registry(path, lambda reg: reg["threads"][0].update(title="named"))
    mutated = len(parses)
    result["threads"][0]["title"] = "edited in memory"

    assert (loaded, mutated) == (1, 3)
    assert result.baseline["threads"][0]["title"] == "named"


def _compactable():
    return {
        "version": 2,
        "threads": [],
        "archived": [{"sessionId": "a", "source": "claude-code", "archivedAt": "2026-01-01"}],
        "deleted": [],
    }


def test_mark_compacted_records_the_stats_once():
    reg = _compactable()
    stats = {"model": "m", "digestSha256": "abc"}

    registry.mark_compacted(reg, "a", compacted_at="2026-11-28T10:00:00+00:00", stats=stats)
    registry.mark_compacted(reg, "a", compacted_at="2026-12-01T00:00:00+00:00", stats={"x": 1})

    row = reg["archived"][0]
    assert row["compactedAt"] == "2026-11-28T10:00:00+00:00"
    assert row["compaction"] == {"model": "m", "digestSha256": "abc"}


def test_a_recorded_render_refusal_is_dropped_once_the_row_is_compacted():
    reg = _compactable()
    registry.mark_compaction_skipped(reg, "a", reason="too_large", render_version=1, at="t1")
    assert reg["archived"][0]["compactionSkipped"] == {
        "reason": "too_large",
        "renderVersion": 1,
        "at": "t1",
    }

    registry.mark_compacted(reg, "a", compacted_at="t2", stats={"model": "m"})

    assert set(reg["archived"][0]) == {
        "sessionId",
        "source",
        "archivedAt",
        "compactedAt",
        "compaction",
    }


def test_mark_originals_removed_keeps_the_first_timestamp():
    reg = _compactable()

    registry.mark_originals_removed(reg, "claude-code:a", "2026-12-05T10:00:00+00:00")
    registry.mark_originals_removed(reg, "a", "2026-12-06T10:00:00+00:00")

    assert reg["archived"][0]["originalsRemovedAt"] == "2026-12-05T10:00:00+00:00"


def test_clear_compaction_drops_every_compaction_field():
    reg = _compactable()
    registry.mark_compacted(reg, "a", compacted_at="t", stats={"model": "m"})
    registry.mark_originals_removed(reg, "a", "t2")

    registry.clear_compaction(reg, "a")

    assert reg["archived"][0] == {
        "sessionId": "a",
        "source": "claude-code",
        "archivedAt": "2026-01-01",
    }


@pytest.mark.parametrize(
    "helper",
    [
        lambda reg: registry.mark_compacted(reg, "zz", compacted_at="t", stats={}),
        lambda reg: registry.mark_originals_removed(reg, "zz", "t"),
        lambda reg: registry.clear_compaction(reg, "zz"),
        lambda reg: registry.mark_compaction_skipped(
            reg, "zz", reason="no_turns", render_version=1, at="t"
        ),
    ],
)
def test_compaction_helpers_need_an_archived_row(helper):
    reg = _compactable()
    reg["threads"].append({"sessionId": "zz", "source": "claude-code"})

    with pytest.raises(KeyError):
        helper(reg)
