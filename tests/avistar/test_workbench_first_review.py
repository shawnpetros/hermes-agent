"""Tests for the Signal Workbench v1 first-review module.

The script lives outside the repo at ``/root/.hermes/scripts/`` because it
runs as a tower utility (similar to ``avistar_signal_pipeline.py``). We
import it by file path the same way the existing signal-pipeline test does.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from textwrap import dedent

import pytest

SCRIPT_PATH = Path("/root/.hermes/scripts/avistar_workbench_review.py")
if not SCRIPT_PATH.exists():
    pytest.skip(f"{SCRIPT_PATH} not present", allow_module_level=True)

spec = importlib.util.spec_from_file_location("avistar_workbench_review", SCRIPT_PATH)
assert spec and spec.loader
wb = importlib.util.module_from_spec(spec)
sys.modules["avistar_workbench_review"] = wb
spec.loader.exec_module(wb)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _make_workbench(tmp_path: Path) -> Path:
    root = tmp_path / "signal-workbench"
    for lane in wb.VALID_LANES:
        (root / "cards" / lane).mkdir(parents=True, exist_ok=True)
    (root / "outputs").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    return root


CARD_TEMPLATE = dedent(
    """\
    ---
    type: avistar_work_card
    id: {id}
    title: "{title}"
    status: proposed
    work_type: internal_synthesis
    category: gtm
    risk: low
    confidence: medium
    created: "2026-05-27"
    updated: "2026-05-27"
    source_object_key: "https://avistarai.slack.com/archives/C123/p1{id_short}"
    source_type: slack_thread
    sources:
      - https://avistarai.slack.com/archives/C123/p1{id_short}
    output: null
    approval:
      first: pending
      execution: not_required
    review:
      requested_by: null
      instruction: null
      reviewer_notes: null
    suppression:
      reason: null
      duplicate_of: null
    ---

    # {title}

    ## Why this matters

    This is the business reason in one short paragraph that explains why the
    card matters.

    ## Proposed work

    Draft a concise internal synthesis.

    ## Handoff prompt

    Read the source and prepare a draft.

    ## Output

    Not prepared yet.

    ## Review notes

    Empty.

    ## Audit trail

    - 2026-05-27: Created by classifier.
    """
)


def _write_card(root: Path, *, card_id: str, title: str = "Test card", lane: str = "proposed") -> Path:
    body = CARD_TEMPLATE.format(id=card_id, id_short=card_id[:8], title=title)
    path = root / "cards" / lane / f"{card_id}-{title.lower().replace(' ', '-')}.md"
    path.write_text(body, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Frontmatter parser
# --------------------------------------------------------------------------- #


class TestFrontmatter:
    def test_parses_nested_mapping_and_list(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(root, card_id="aaaaaaaaaaaaaaaa", title="Sample one")
        card = wb.read_card(path)
        fm = card["frontmatter"]
        assert fm["type"] == "avistar_work_card"
        assert fm["id"] == "aaaaaaaaaaaaaaaa"
        assert fm["title"] == "Sample one"
        assert fm["status"] == "proposed"
        assert fm["approval"]["first"] == "pending"
        assert fm["approval"]["execution"] == "not_required"
        assert fm["suppression"]["reason"] is None
        assert isinstance(fm["sources"], list) and len(fm["sources"]) == 1

    def test_round_trip_preserves_required_keys(self, tmp_path):
        root = _make_workbench(tmp_path)
        path = _write_card(root, card_id="bbbbbbbbbbbbbbbb", title="Sample two")
        card = wb.read_card(path)
        wb.write_card(card)
        reloaded = wb.read_card(path)
        for key in ["type", "id", "title", "status", "work_type", "category",
                    "risk", "confidence", "created", "updated",
                    "source_object_key", "source_type", "approval",
                    "review", "suppression"]:
            assert key in reloaded["frontmatter"], f"missing {key}"
        assert reloaded["frontmatter"]["approval"]["first"] == "pending"


# --------------------------------------------------------------------------- #
# scan + rollup payload
# --------------------------------------------------------------------------- #


class TestScanAndRollup:
    def test_scan_returns_empty_when_no_proposed_cards(self, tmp_path):
        root = _make_workbench(tmp_path)
        assert wb.scan_proposed_cards(root) == []

    def test_scan_returns_only_proposed_cards(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="1111111111111111", title="In proposed")
        _write_card(root, card_id="2222222222222222", title="In review", lane="review")
        cards = wb.scan_proposed_cards(root)
        ids = [c["frontmatter"]["id"] for c in cards]
        assert ids == ["1111111111111111"]

    def test_rollup_payload_is_compact_and_has_four_decision_buttons_per_card(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="1111111111111111", title="Card alpha")
        _write_card(root, card_id="2222222222222222", title="Card beta")
        cards = wb.scan_proposed_cards(root)
        payload = wb.build_rollup_blocks(cards, batch_label="2026-05-27")

        # Single message, two cards
        assert payload["card_ids"] == ["1111111111111111", "2222222222222222"]
        assert "2026-05-27" in payload["blocks"][0]["text"]["text"]
        assert "2 card" in payload["blocks"][0]["text"]["text"]

        # Each card has an actions block with all four decision action_ids
        actions = [b for b in payload["blocks"] if b.get("type") == "actions"]
        assert len(actions) == 2
        for action_block in actions:
            ids = [el["action_id"] for el in action_block["elements"]]
            assert ids == [
                "avistar_wb_prepare",
                "avistar_wb_no_action",
                "avistar_wb_needs_context",
                "avistar_wb_something_else",
            ]
            # Each value is JSON with card_id + decision
            for el in action_block["elements"]:
                v = json.loads(el["value"])
                assert "card_id" in v and "decision" in v

    def test_rollup_payload_for_empty_batch_is_empty(self, tmp_path):
        root = _make_workbench(tmp_path)
        payload = wb.build_rollup_blocks(wb.scan_proposed_cards(root))
        assert payload == {"text": "", "blocks": [], "card_ids": []}


# --------------------------------------------------------------------------- #
# State transitions
# --------------------------------------------------------------------------- #


class TestApplyTransition:
    def test_prepare_moves_to_approved_for_prep_and_updates_frontmatter(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cccccccccccccccc", title="Prepare me")
        result = wb.apply_transition(
            "cccccccccccccccc", "prepare", root=root,
            reviewer="shawn", now_iso="2026-05-27",
        )
        assert result["ok"] is True
        assert result["to_lane"] == "approved-for-prep"
        # original gone
        assert wb.find_card_in_lane("cccccccccccccccc", "proposed", root) is None
        moved = wb.find_card_in_lane("cccccccccccccccc", "approved-for-prep", root)
        assert moved is not None
        card = wb.read_card(moved)
        fm = card["frontmatter"]
        assert fm["status"] == "approved-for-prep"
        assert fm["approval"]["first"] == "approved_for_preparation"
        assert fm["approval"]["execution"] == "required"
        assert fm["review"]["requested_by"] == "shawn"
        assert fm["updated"] == "2026-05-27"
        assert "first-review=prepare by shawn" in card["body"]

    def test_no_action_archives_and_sets_suppression_and_cancels_execution(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddddddddddddddd", title="Dismiss me")
        result = wb.apply_transition(
            "dddddddddddddddd", "no_action", root=root, reviewer="shawn",
            now_iso="2026-05-27",
        )
        assert result["to_lane"] == "archived"
        moved = wb.find_card_in_lane("dddddddddddddddd", "archived", root)
        card = wb.read_card(moved)
        fm = card["frontmatter"]
        assert fm["status"] == "archived"
        assert fm["approval"]["first"] == "no_action"
        assert fm["approval"]["execution"] == "cancelled"
        assert fm["suppression"]["reason"] == "first-review no_action"

    def test_needs_context_routes_to_needs_context_with_instruction(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeeeeeeeeeeeeeee", title="Ambiguous")
        result = wb.apply_transition(
            "eeeeeeeeeeeeeeee", "needs_context", root=root,
            reviewer="shawn", instruction="Who is the buyer here?",
            now_iso="2026-05-27",
        )
        assert result["to_lane"] == "needs-context"
        moved = wb.find_card_in_lane("eeeeeeeeeeeeeeee", "needs-context", root)
        card = wb.read_card(moved)
        fm = card["frontmatter"]
        assert fm["status"] == "needs-context"
        assert fm["approval"]["first"] == "needs_context"
        assert fm["review"]["instruction"] == "Who is the buyer here?"

    def test_something_else_routes_to_needs_context_with_marker(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="ffffffffffffffff", title="Not on offer")
        result = wb.apply_transition(
            "ffffffffffffffff", "something_else", root=root, reviewer="shawn",
            now_iso="2026-05-27",
        )
        assert result["to_lane"] == "needs-context"
        moved = wb.find_card_in_lane("ffffffffffffffff", "needs-context", root)
        fm = wb.read_card(moved)["frontmatter"]
        assert fm["approval"]["first"] == "something_else"

    def test_transition_rejects_unknown_decision(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="9999999999999999", title="x")
        with pytest.raises(KeyError):
            wb.apply_transition("9999999999999999", "merge", root=root)

    def test_transition_rejects_non_proposed_card(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="8888888888888888", title="already approved", lane="approved-for-prep")
        with pytest.raises(FileNotFoundError):
            wb.apply_transition("8888888888888888", "prepare", root=root)

    def test_transition_rejects_missing_card(self, tmp_path):
        root = _make_workbench(tmp_path)
        with pytest.raises(FileNotFoundError):
            wb.apply_transition("0000000000000000", "prepare", root=root)


# --------------------------------------------------------------------------- #
# Reducer event log
# --------------------------------------------------------------------------- #


class TestReducerEvents:
    def _record(self, root: Path, **fields) -> Path:
        ev = {
            "kind": "avistar_wb_first_review",
            "selected_at": 1779860000,
            **fields,
        }
        return wb.record_reducer_event(ev, root=root)

    def test_record_and_reduce_applies_transition(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa1111aaaa1111", title="Reduce me")
        self._record(root, card_id="aaaa1111aaaa1111", decision="prepare",
                     user_id="U1", user_name="shawn")
        results = wb.reduce_pending_events(root=root)
        assert len(results) == 1
        assert results[0]["ok"] is True
        assert results[0]["to_lane"] == "approved-for-prep"
        assert wb.find_card_in_lane("aaaa1111aaaa1111", "approved-for-prep", root) is not None

    def test_reduce_is_idempotent(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa2222aaaa2222", title="Idempotent")
        self._record(root, card_id="aaaa2222aaaa2222", decision="prepare",
                     user_id="U1", user_name="shawn")
        first = wb.reduce_pending_events(root=root)
        second = wb.reduce_pending_events(root=root)
        assert len(first) == 1
        assert second == []  # already applied

    def test_reduce_ignores_unrelated_events(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa3333aaaa3333", title="Card three")
        wb.record_reducer_event(
            {"kind": "something_else_entirely", "card_id": "aaaa3333aaaa3333",
             "decision": "prepare", "selected_at": 1779860000},
            root=root,
        )
        results = wb.reduce_pending_events(root=root)
        assert results == []
        # card stays in proposed
        assert wb.find_card_in_lane("aaaa3333aaaa3333", "proposed", root) is not None

    def test_reduce_records_failure_for_missing_card_without_blocking_next_runs(self, tmp_path):
        root = _make_workbench(tmp_path)
        self._record(root, card_id="ffff0000ffff0000", decision="prepare",
                     user_id="U1", user_name="shawn")
        results = wb.reduce_pending_events(root=root)
        assert len(results) == 1
        assert results[0]["ok"] is False
        # second run does not retry the missing-card event (marked applied)
        assert wb.reduce_pending_events(root=root) == []


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


class TestCli:
    def test_scan_subcommand_emits_json(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="abc1abc1abc1abc1", title="CLI scan card")
        rc = wb._main(["--root", str(root), "scan"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert len(data) == 1
        assert data[0]["id"] == "abc1abc1abc1abc1"

    def test_rollup_subcommand_emits_block_kit_payload(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="abc2abc2abc2abc2", title="CLI rollup card")
        rc = wb._main(["--root", str(root), "rollup"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["card_ids"] == ["abc2abc2abc2abc2"]
        assert any(b.get("type") == "actions" for b in data["blocks"])

    def test_transition_subcommand_moves_card(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="abc3abc3abc3abc3", title="CLI transition card")
        rc = wb._main([
            "--root", str(root), "transition",
            "abc3abc3abc3abc3", "no_action", "--reviewer", "shawn",
        ])
        captured = capsys.readouterr()
        assert rc == 0
        result = json.loads(captured.out)
        assert result["to_lane"] == "archived"
        assert wb.find_card_in_lane("abc3abc3abc3abc3", "archived", root) is not None
