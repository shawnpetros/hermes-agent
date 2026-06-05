"""Tests for the Signal Workbench v1 preparation worker.

Mirrors the import pattern used by ``test_workbench_first_review.py``: the
script ships under ``/root/.hermes/scripts/`` rather than inside the repo, so
we load it by file path.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from textwrap import dedent

import pytest

SCRIPT_PATH = Path("/root/.hermes/scripts/avistar_workbench_prepare.py")
REVIEW_PATH = Path("/root/.hermes/scripts/avistar_workbench_review.py")
if not SCRIPT_PATH.exists() or not REVIEW_PATH.exists():
    pytest.skip(
        f"{SCRIPT_PATH} or {REVIEW_PATH} not present",
        allow_module_level=True,
    )

# Load the review module first so the prepare module's sibling-import succeeds
# even when tests run before any other test has loaded it.
_review_spec = importlib.util.spec_from_file_location("avistar_workbench_review", REVIEW_PATH)
assert _review_spec and _review_spec.loader
_review_mod = importlib.util.module_from_spec(_review_spec)
sys.modules["avistar_workbench_review"] = _review_mod
_review_spec.loader.exec_module(_review_mod)
wb = _review_mod

_spec = importlib.util.spec_from_file_location("avistar_workbench_prepare", SCRIPT_PATH)
assert _spec and _spec.loader
prep = importlib.util.module_from_spec(_spec)
sys.modules["avistar_workbench_prepare"] = prep
_spec.loader.exec_module(prep)


# --------------------------------------------------------------------------- #
# Helpers — re-uses lane scaffold pattern from the first-review test file.
# --------------------------------------------------------------------------- #


def _make_workbench(tmp_path: Path) -> Path:
    root = tmp_path / "signal-workbench"
    for lane in wb.VALID_LANES:
        (root / "cards" / lane).mkdir(parents=True, exist_ok=True)
    (root / "outputs").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    return root


_CARD_TEMPLATE = dedent(
    """\
    ---
    type: avistar_work_card
    id: {id}
    title: "{title}"
    status: approved-for-prep
    work_type: internal_synthesis
    category: gtm
    risk: low
    confidence: medium
    created: "2026-05-27"
    updated: "2026-05-27"
    source_object_key: "{source}"
    source_type: slack_thread
    sources:
      - {source}
    output: null
    approval:
      first: approved_for_preparation
      execution: required
    review:
      requested_by: shawn
      instruction: null
      reviewer_notes: null
    suppression:
      reason: null
      duplicate_of: null
    ---

    # {title}

    ## Why this matters

    This is the business reason. It explains why the card matters in one short
    paragraph that ends here.

    ## Proposed work

    Draft a concise internal synthesis covering the key points.

    ## Handoff prompt

    Read the source and prepare a draft. Do not post to source channels.

    ## Output

    Not prepared yet.

    ## Review notes

    Empty.

    ## Audit trail

    - 2026-05-27: Created by classifier.
    - 2026-05-27: First-review approved for preparation.
    """
)


def _write_card(
    root: Path,
    *,
    card_id: str,
    title: str = "Test card",
    lane: str = "approved-for-prep",
    source: str = "https://avistarai.slack.com/archives/C123/p1779860000",
) -> Path:
    body = _CARD_TEMPLATE.format(id=card_id, title=title, source=source)
    slug = title.lower().replace(" ", "-")
    path = root / "cards" / lane / f"{card_id}-{slug}.md"
    # ensure frontmatter status matches the lane we drop it in
    body = body.replace("status: approved-for-prep", f"status: {lane}")
    path.write_text(body, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #


class TestScan:
    def test_scan_returns_empty_when_lane_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        # remove the approved-for-prep dir
        import shutil
        shutil.rmtree(root / "cards" / "approved-for-prep")
        assert prep.scan_approved_for_prep(root) == []

    def test_scan_returns_only_approved_for_prep(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="1111111111111111", title="ready alpha")
        _write_card(root, card_id="2222222222222222", title="ready beta")
        _write_card(root, card_id="3333333333333333", title="other lane", lane="review")
        cards = prep.scan_approved_for_prep(root)
        ids = [c["frontmatter"]["id"] for c in cards]
        assert ids == ["1111111111111111", "2222222222222222"]


# --------------------------------------------------------------------------- #
# Draft output rendering
# --------------------------------------------------------------------------- #


class TestDraftOutput:
    def test_render_includes_card_metadata_and_sources(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(
            root,
            card_id="aaaa1111aaaa1111",
            title="Migration wedge synthesis",
            source="https://example.com/source",
        )
        card = wb.read_card(path)
        out = prep.render_draft_output(card, now_iso="2026-05-27")
        assert "# Migration wedge synthesis — draft" in out
        assert "type: avistar_work_card_draft" in out
        assert "card_id: aaaa1111aaaa1111" in out
        assert "## Sources" in out
        assert "https://example.com/source" in out
        # Why-this-matters carried over
        assert "This is the business reason" in out
        # The draft section is a SCAFFOLD, not synthesised content
        assert "## Draft" in out
        assert "does NOT" in out  # narrative warning about scaffolding

    def test_write_draft_output_creates_file_under_outputs(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(root, card_id="aaaa2222aaaa2222", title="alpha card")
        card = wb.read_card(path)
        out_path = prep.write_draft_output(card, root, now_iso="2026-05-27")
        assert out_path.exists()
        assert out_path.parent == (root / "outputs").resolve() or out_path.parent == root / "outputs"
        # name shape: <id>-<slug>.md
        assert out_path.name == "aaaa2222aaaa2222-alpha-card.md"

    def test_write_draft_refuses_overwrite_by_default(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(root, card_id="aaaa3333aaaa3333", title="conflicting card")
        card = wb.read_card(path)
        prep.write_draft_output(card, root, now_iso="2026-05-27")
        with pytest.raises(FileExistsError):
            prep.write_draft_output(card, root, now_iso="2026-05-27")

    def test_write_draft_allows_overwrite_when_explicit(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(root, card_id="aaaa4444aaaa4444", title="overwrite card")
        card = wb.read_card(path)
        first = prep.write_draft_output(card, root, now_iso="2026-05-27")
        first.write_text("old content", encoding="utf-8")
        second = prep.write_draft_output(card, root, now_iso="2026-05-27", overwrite=True)
        assert second.read_text().startswith("---")


# --------------------------------------------------------------------------- #
# Claim, complete, block, needs-context
# --------------------------------------------------------------------------- #


class TestClaim:
    def test_claim_moves_card_to_preparing(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb1111bbbb1111", title="claim me")
        card = prep.claim_card(
            "bbbb1111bbbb1111", root=root, worker="penny-coder", now_iso="2026-05-27"
        )
        assert wb.find_card_in_lane("bbbb1111bbbb1111", "approved-for-prep", root) is None
        moved = wb.find_card_in_lane("bbbb1111bbbb1111", "preparing", root)
        assert moved is not None
        fm = card["frontmatter"]
        assert fm["status"] == "preparing"
        assert "preparation worker claimed card (penny-coder)" in card["body"]

    def test_claim_refuses_non_approved_for_prep_cards(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(
            root, card_id="bbbb2222bbbb2222", title="wrong lane", lane="review"
        )
        with pytest.raises(FileNotFoundError):
            prep.claim_card("bbbb2222bbbb2222", root=root)

    def test_claim_raises_for_missing_card(self, tmp_path):
        root = _make_workbench(tmp_path)
        with pytest.raises(FileNotFoundError):
            prep.claim_card("ffffffffffffffff", root=root)


class TestCompletePreparation:
    def test_completion_moves_to_review_and_sets_output(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cccc1111cccc1111", title="complete me")
        card = prep.claim_card("cccc1111cccc1111", root=root, now_iso="2026-05-27")
        out_path = prep.write_draft_output(card, root, now_iso="2026-05-27")
        result = prep.complete_preparation(card, out_path, root=root, now_iso="2026-05-27")
        assert result["ok"] is True
        assert result["to_lane"] == "review"
        moved = wb.find_card_in_lane("cccc1111cccc1111", "review", root)
        assert moved is not None
        fm = wb.read_card(moved)["frontmatter"]
        assert fm["status"] == "review"
        assert fm["output"] == "outputs/cccc1111cccc1111-complete-me.md"

    def test_output_link_is_workbench_relative(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cccc2222cccc2222", title="rel link")
        card = prep.claim_card("cccc2222cccc2222", root=root, now_iso="2026-05-27")
        out_path = prep.write_draft_output(card, root, now_iso="2026-05-27")
        result = prep.complete_preparation(card, out_path, root=root, now_iso="2026-05-27")
        assert not result["output"].startswith("/")
        assert result["output"].startswith("outputs/")


class TestBlockAndNeedsContext:
    def test_block_card_moves_to_blocked_with_reason(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd1111dddd1111", title="block me")
        result = prep.block_card(
            "dddd1111dddd1111", "operator paused preparation",
            root=root, now_iso="2026-05-27",
        )
        assert result["to_lane"] == "blocked"
        moved = wb.find_card_in_lane("dddd1111dddd1111", "blocked", root)
        card = wb.read_card(moved)
        assert card["frontmatter"]["status"] == "blocked"
        assert "operator paused preparation" in card["body"]

    def test_needs_context_moves_card_and_records_instruction(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd2222dddd2222", title="ask shawn")
        result = prep.move_to_needs_context(
            "dddd2222dddd2222",
            "Need buyer persona before drafting GTM checklist",
            root=root,
            now_iso="2026-05-27",
        )
        assert result["to_lane"] == "needs-context"
        moved = wb.find_card_in_lane("dddd2222dddd2222", "needs-context", root)
        fm = wb.read_card(moved)["frontmatter"]
        assert fm["status"] == "needs-context"
        assert fm["review"]["instruction"] == "Need buyer persona before drafting GTM checklist"

    def test_block_finds_card_in_either_source_or_claim_lane(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd3333dddd3333", title="claimed then blocked")
        prep.claim_card("dddd3333dddd3333", root=root, now_iso="2026-05-27")
        # now in preparing/, block from there
        result = prep.block_card(
            "dddd3333dddd3333", "missing source after claim", root=root,
            now_iso="2026-05-27",
        )
        assert result["to_lane"] == "blocked"


# --------------------------------------------------------------------------- #
# prepare_card / prepare_all
# --------------------------------------------------------------------------- #


class TestPrepareCard:
    def test_prepare_card_happy_path(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee1111eeee1111", title="prep happy")
        result = prep.prepare_card("eeee1111eeee1111", root=root, now_iso="2026-05-27")
        assert result["ok"] is True
        assert result["to_lane"] == "review"
        # output file written
        assert (root / "outputs" / "eeee1111eeee1111-prep-happy.md").exists()
        # card moved to review lane
        assert wb.find_card_in_lane("eeee1111eeee1111", "review", root) is not None
        # source lane is clean
        assert wb.find_card_in_lane("eeee1111eeee1111", "approved-for-prep", root) is None
        assert wb.find_card_in_lane("eeee1111eeee1111", "preparing", root) is None

    def test_prepare_card_blocks_when_no_source(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(root, card_id="eeee2222eeee2222", title="no source")
        # strip the source links by hand
        text = path.read_text()
        text = text.replace(
            'source_object_key: "https://avistarai.slack.com/archives/C123/p1779860000"',
            'source_object_key: ""',
        )
        text = text.replace(
            "sources:\n  - https://avistarai.slack.com/archives/C123/p1779860000",
            "sources:\n  - \"\"",
        )
        path.write_text(text)
        result = prep.prepare_card("eeee2222eeee2222", root=root, now_iso="2026-05-27")
        assert result["ok"] is False
        assert result["to_lane"] == "blocked"
        assert "no source" in result["reason"]
        # No draft output written for sourceless card
        assert not (root / "outputs" / "eeee2222eeee2222-no-source.md").exists()

    def test_prepare_card_blocks_on_output_conflict(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee3333eeee3333", title="conflict card")
        # Pre-create the would-be output file so write_draft_output raises.
        (root / "outputs" / "eeee3333eeee3333-conflict-card.md").write_text("pre-existing")
        result = prep.prepare_card("eeee3333eeee3333", root=root, now_iso="2026-05-27")
        assert result["ok"] is False
        assert result["to_lane"] == "blocked"
        assert "output conflict" in result["reason"]

    def test_prepare_card_audit_log_emits_completion_event(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee4444eeee4444", title="audit me")
        audit = root / "logs" / "preparation-audit.jsonl"
        prep.prepare_card(
            "eeee4444eeee4444", root=root, now_iso="2026-05-27", audit_log=audit
        )
        lines = [json.loads(line) for line in audit.read_text().splitlines() if line.strip()]
        assert any(ev["kind"] == "preparation_completed" for ev in lines)


class TestPrepareAll:
    def test_prepare_all_drains_lane_in_id_order(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="00001111aaaaaaaa", title="card one")
        _write_card(root, card_id="00002222aaaaaaaa", title="card two")
        results = prep.prepare_all(root=root, now_iso="2026-05-27")
        assert [r["card_id"] for r in results] == ["00001111aaaaaaaa", "00002222aaaaaaaa"]
        assert all(r.get("ok") for r in results)
        assert wb.find_card_in_lane("00001111aaaaaaaa", "review", root) is not None
        assert wb.find_card_in_lane("00002222aaaaaaaa", "review", root) is not None

    def test_prepare_all_returns_empty_when_lane_empty(self, tmp_path):
        root = _make_workbench(tmp_path)
        assert prep.prepare_all(root=root) == []

    def test_prepare_all_honors_limit(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb1111aaaaaaaa", title="limit a")
        _write_card(root, card_id="bbbb2222aaaaaaaa", title="limit b")
        results = prep.prepare_all(root=root, now_iso="2026-05-27", limit=1)
        assert len(results) == 1
        # Only the first card was drained
        assert wb.find_card_in_lane("bbbb2222aaaaaaaa", "approved-for-prep", root) is not None


# --------------------------------------------------------------------------- #
# Safety boundaries
# --------------------------------------------------------------------------- #


class TestSafetyBoundaries:
    def test_module_does_not_import_http_client(self):
        """Worker must not have any source-channel mutation surface.

        Defensive check: the module body should not reference urllib, requests,
        slack_sdk, httpx, github, or linear API helpers.
        """
        source = SCRIPT_PATH.read_text()
        banned = [
            "urllib.request",
            "requests.",
            "slack_sdk",
            "httpx",
            "github3",
            "linear_sdk",
            "subprocess",
            "os.system",
        ]
        for bad in banned:
            assert bad not in source, f"preparation worker must not import {bad!r}"

    def test_prepare_card_writes_only_under_workbench_root(self, tmp_path):
        root = _make_workbench(tmp_path)
        # capture filesystem state outside root before
        before = set(p for p in tmp_path.rglob("*") if p.is_file())
        _write_card(root, card_id="ffff1111ffff1111", title="boundary")
        prep.prepare_card("ffff1111ffff1111", root=root, now_iso="2026-05-27")
        after = set(p for p in tmp_path.rglob("*") if p.is_file())
        new_files = after - before
        for p in new_files:
            assert str(p).startswith(str(root)), f"file written outside root: {p}"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


class TestCli:
    def test_scan_subcommand_emits_json(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli01111cli01111", title="cli scan")
        rc = prep._main(["--root", str(root), "scan"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert len(data) == 1
        assert data[0]["id"] == "cli01111cli01111"

    def test_prepare_subcommand_runs_one_card(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli02222cli02222", title="cli prep")
        rc = prep._main(["--root", str(root), "prepare", "cli02222cli02222"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["ok"] is True
        assert data["to_lane"] == "review"

    def test_prepare_all_subcommand(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli03333cli03333", title="bulk a")
        _write_card(root, card_id="cli04444cli04444", title="bulk b")
        rc = prep._main(["--root", str(root), "prepare-all"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert len(data) == 2

    def test_block_subcommand(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli05555cli05555", title="cli block")
        rc = prep._main([
            "--root", str(root), "block", "cli05555cli05555",
            "--reason", "operator paused",
        ])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["to_lane"] == "blocked"

    def test_needs_context_subcommand(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli06666cli06666", title="cli need ctx")
        rc = prep._main([
            "--root", str(root), "needs-context", "cli06666cli06666",
            "--instruction", "what shape should this take?",
        ])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["to_lane"] == "needs-context"
        assert data["instruction"] == "what shape should this take?"
