"""Tests for the Signal Workbench v1 second-review module.

Mirrors the import pattern used by ``test_workbench_first_review.py`` and
``test_workbench_prepare.py``: the script ships under ``/root/.hermes/scripts/``
rather than inside the repo, so we load it by file path.

The second-review module is the Phase 6 HITL gate that approves a concrete
prepared draft for execution, asks for a revision, or cancels the card. The
tests exercise the file-backed state machine (lane transitions, frontmatter,
audit trail) plus the Slack rollup shape and the reducer event drain.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from textwrap import dedent

import pytest

SCRIPT_PATH = Path("/root/.hermes/scripts/avistar_workbench_second_review.py")
REVIEW_PATH = Path("/root/.hermes/scripts/avistar_workbench_review.py")
if not SCRIPT_PATH.exists() or not REVIEW_PATH.exists():
    pytest.skip(
        f"{SCRIPT_PATH} or {REVIEW_PATH} not present",
        allow_module_level=True,
    )

# Load the review module first so the second-review module's sibling-import
# succeeds even when tests run before any other test has loaded it.
_review_spec = importlib.util.spec_from_file_location(
    "avistar_workbench_review", REVIEW_PATH
)
assert _review_spec and _review_spec.loader
_review_mod = importlib.util.module_from_spec(_review_spec)
sys.modules["avistar_workbench_review"] = _review_mod
_review_spec.loader.exec_module(_review_mod)
wb = _review_mod

_spec = importlib.util.spec_from_file_location(
    "avistar_workbench_second_review", SCRIPT_PATH
)
assert _spec and _spec.loader
sr = importlib.util.module_from_spec(_spec)
sys.modules["avistar_workbench_second_review"] = sr
_spec.loader.exec_module(sr)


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


# A card already in review/ with an output linked. Tests can tweak fields by
# string-replace after rendering.
_REVIEW_CARD_TEMPLATE = dedent(
    """\
    ---
    type: avistar_work_card
    id: {id}
    title: "{title}"
    status: review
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
    output: outputs/{id}-{slug}.md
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

    See linked draft under outputs/.

    ## Review notes

    Empty.

    ## Audit trail

    - 2026-05-27: Created by classifier.
    - 2026-05-27: First-review approved for preparation.
    - 2026-05-27: draft output prepared at outputs/{id}-{slug}.md
    """
)


_OUTPUT_TEMPLATE = dedent(
    """\
    ---
    type: avistar_work_card_draft
    card_id: {id}
    title: "{title}"
    status: draft
    created: "2026-05-27"
    updated: "2026-05-27"
    ---

    # {title} — draft

    ## Why this matters

    This is the business reason for the card.

    ## Sources

    - {source}

    ## Draft

    This is the prepared draft content the reviewer is approving. It is concrete
    text that will be reused by the executor, not a vague intent. The second-
    review gate must be able to surface this excerpt so approval is over the
    exact draft.

    ## Audit trail

    - 2026-05-27: Draft scaffold written by avistar_workbench_prepare.
    """
)


def _write_card(
    root: Path,
    *,
    card_id: str,
    title: str = "Review card",
    source: str = "https://avistarai.slack.com/archives/C123/p1779860001",
    lane: str = "review",
    write_output: bool = True,
) -> Path:
    slug = title.lower().replace(" ", "-")
    card_text = _REVIEW_CARD_TEMPLATE.format(
        id=card_id, title=title, source=source, slug=slug
    )
    if lane != "review":
        card_text = card_text.replace("status: review", f"status: {lane}")
    card_path = root / "cards" / lane / f"{card_id}-{slug}.md"
    card_path.write_text(card_text, encoding="utf-8")
    if write_output:
        out_path = root / "outputs" / f"{card_id}-{slug}.md"
        out_path.write_text(
            _OUTPUT_TEMPLATE.format(id=card_id, title=title, source=source),
            encoding="utf-8",
        )
    return card_path


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #


class TestScan:
    def test_scan_returns_empty_when_lane_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        import shutil
        shutil.rmtree(root / "cards" / "review")
        assert sr.scan_review_cards(root) == []

    def test_scan_returns_only_review_lane_cards(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa1111aaaa1111", title="alpha")
        _write_card(root, card_id="aaaa2222aaaa2222", title="beta")
        _write_card(
            root, card_id="aaaa3333aaaa3333", title="other lane",
            lane="approved-for-prep", write_output=False,
        )
        cards = sr.scan_review_cards(root)
        ids = [c["frontmatter"]["id"] for c in cards]
        assert ids == ["aaaa1111aaaa1111", "aaaa2222aaaa2222"]


# --------------------------------------------------------------------------- #
# Draft excerpt extraction
# --------------------------------------------------------------------------- #


class TestDraftExcerpt:
    def test_read_output_file_resolves_relative_path(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb1111bbbb1111", title="excerpt me")
        text = sr._read_output_file(root, "outputs/bbbb1111bbbb1111-excerpt-me.md")
        assert text is not None
        assert "## Draft" in text

    def test_read_output_file_refuses_outside_root(self, tmp_path):
        root = _make_workbench(tmp_path)
        # write a file in tmp_path but outside root
        outside = tmp_path / "evil.md"
        outside.write_text("nope")
        # use a relative link that, naively joined to root, would escape via ..
        assert sr._read_output_file(root, "../evil.md") is None

    def test_read_output_file_returns_none_when_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        assert sr._read_output_file(root, "outputs/missing.md") is None
        assert sr._read_output_file(root, "") is None
        assert sr._read_output_file(root, None) is None  # type: ignore[arg-type]

    def test_extract_draft_prefers_draft_section(self):
        text = _OUTPUT_TEMPLATE.format(
            id="x", title="t", source="https://example.com"
        )
        excerpt = sr._extract_draft_excerpt(text)
        assert "prepared draft content" in excerpt
        # excerpt comes from ## Draft, not ## Why this matters
        assert excerpt.startswith("This is the prepared draft content")

    def test_extract_draft_falls_back_to_why_when_draft_empty(self):
        text = (
            "---\nfoo: bar\n---\n\n"
            "## Why this matters\n\n"
            "This is the rationale paragraph.\n\n"
            "## Draft\n\n\n"
        )
        excerpt = sr._extract_draft_excerpt(text)
        assert "rationale paragraph" in excerpt


# --------------------------------------------------------------------------- #
# Rollup (Slack Block Kit)
# --------------------------------------------------------------------------- #


class TestRollup:
    def test_rollup_empty_when_no_review_cards(self, tmp_path):
        root = _make_workbench(tmp_path)
        payload = sr.build_rollup_blocks([], root=root)
        assert payload == {"text": "", "blocks": [], "card_ids": []}

    def test_rollup_emits_three_decision_buttons_per_card(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cccc1111cccc1111", title="rollup me")
        cards = sr.scan_review_cards(root)
        payload = sr.build_rollup_blocks(cards, root=root)

        assert payload["card_ids"] == ["cccc1111cccc1111"]
        # find the actions block for this card
        actions_block = next(
            b for b in payload["blocks"]
            if b.get("type") == "actions"
            and b.get("block_id", "").endswith("cccc1111cccc1111")
        )
        action_ids = [el["action_id"] for el in actions_block["elements"]]
        assert action_ids == [
            "avistar_wb_2nd_approve",
            "avistar_wb_2nd_revise",
            "avistar_wb_2nd_cancel",
        ]
        # primary on approve, danger on cancel
        styles = {el["action_id"]: el.get("style") for el in actions_block["elements"]}
        assert styles["avistar_wb_2nd_approve"] == "primary"
        assert styles["avistar_wb_2nd_cancel"] == "danger"
        # revise has no style (neutral)
        assert "style" not in actions_block["elements"][1]

    def test_rollup_section_carries_draft_excerpt(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cccc2222cccc2222", title="excerpt rollup")
        cards = sr.scan_review_cards(root)
        payload = sr.build_rollup_blocks(cards, root=root)
        text_blob = "\n".join(
            b["text"]["text"] for b in payload["blocks"] if b.get("type") == "section"
        )
        assert "prepared draft content" in text_blob

    def test_rollup_falls_back_when_output_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        # card without an output file on disk
        _write_card(
            root, card_id="cccc3333cccc3333", title="no output",
            write_output=False,
        )
        cards = sr.scan_review_cards(root)
        payload = sr.build_rollup_blocks(cards, root=root)
        text_blob = "\n".join(
            b["text"]["text"] for b in payload["blocks"] if b.get("type") == "section"
        )
        assert "no draft excerpt available" in text_blob

    def test_rollup_button_value_is_compact_json_with_card_id_and_decision(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cccc4444cccc4444", title="payload check")
        cards = sr.scan_review_cards(root)
        payload = sr.build_rollup_blocks(cards, root=root)
        approve_btn = next(
            el for b in payload["blocks"] if b.get("type") == "actions"
            for el in b["elements"]
            if el["action_id"] == "avistar_wb_2nd_approve"
        )
        value = json.loads(approve_btn["value"])
        assert value["card_id"] == "cccc4444cccc4444"
        assert value["decision"] == "approve"


# --------------------------------------------------------------------------- #
# State transitions
# --------------------------------------------------------------------------- #


class TestApproveTransition:
    def test_approve_moves_card_to_approved_to_execute(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd1111dddd1111", title="approve me")
        result = sr.apply_transition(
            "dddd1111dddd1111", "approve",
            root=root, reviewer="shawn", now_iso="2026-05-27",
        )
        assert result["ok"] is True
        assert result["from_lane"] == "review"
        assert result["to_lane"] == "approved-to-execute"
        # card moved on disk
        assert wb.find_card_in_lane("dddd1111dddd1111", "review", root) is None
        moved = wb.find_card_in_lane(
            "dddd1111dddd1111", "approved-to-execute", root
        )
        assert moved is not None
        card = wb.read_card(moved)
        assert card["frontmatter"]["status"] == "approved-to-execute"
        assert card["frontmatter"]["approval"]["execution"] == "approved"
        # audit bullet present
        assert "second-review=approve" in card["body"]
        assert "by shawn" in card["body"]


class TestReviseTransition:
    def test_revise_keeps_card_in_review_lane(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd2222dddd2222", title="revise me")
        result = sr.apply_transition(
            "dddd2222dddd2222", "revise",
            root=root, reviewer="shawn",
            instruction="tighten the value prop in the first paragraph",
            now_iso="2026-05-27",
        )
        assert result["ok"] is True
        assert result["from_lane"] == "review"
        assert result["to_lane"] == "review"  # stays put per design spec
        moved = wb.find_card_in_lane("dddd2222dddd2222", "review", root)
        assert moved is not None
        card = wb.read_card(moved)
        assert card["frontmatter"]["status"] == "review"
        # instruction recorded for the next prep pass
        assert (
            card["frontmatter"]["review"]["instruction"]
            == "tighten the value prop in the first paragraph"
        )
        assert "second-review=revise" in card["body"]
        assert "tighten the value prop" in card["body"]

    def test_revise_records_default_instruction_when_none_given(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd2223dddd2223", title="revise no instr")
        result = sr.apply_transition(
            "dddd2223dddd2223", "revise", root=root, now_iso="2026-05-27",
        )
        assert result["ok"] is True
        moved = wb.find_card_in_lane("dddd2223dddd2223", "review", root)
        card = wb.read_card(moved)
        assert "no instruction" in str(
            card["frontmatter"]["review"]["instruction"]
        )


class TestCancelTransition:
    def test_cancel_moves_to_archived_with_suppression_reason(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd3333dddd3333", title="cancel me")
        result = sr.apply_transition(
            "dddd3333dddd3333", "cancel",
            root=root, reviewer="shawn",
            reason="superseded by AVI-181 ticket",
            now_iso="2026-05-27",
        )
        assert result["ok"] is True
        assert result["to_lane"] == "archived"
        moved = wb.find_card_in_lane("dddd3333dddd3333", "archived", root)
        assert moved is not None
        card = wb.read_card(moved)
        assert card["frontmatter"]["status"] == "archived"
        assert card["frontmatter"]["approval"]["execution"] == "cancelled"
        assert card["frontmatter"]["suppression"]["reason"] == \
            "superseded by AVI-181 ticket"
        assert "second-review=cancel" in card["body"]

    def test_cancel_uses_default_reason_when_none_supplied(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="dddd3334dddd3334", title="cancel default")
        result = sr.apply_transition(
            "dddd3334dddd3334", "cancel", root=root, now_iso="2026-05-27",
        )
        assert result["ok"] is True
        moved = wb.find_card_in_lane("dddd3334dddd3334", "archived", root)
        card = wb.read_card(moved)
        assert "second-review cancel" in str(
            card["frontmatter"]["suppression"]["reason"]
        )


class TestTransitionGuards:
    def test_unknown_decision_raises_key_error(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee0000eeee0000", title="guard")
        with pytest.raises(KeyError):
            sr.apply_transition("eeee0000eeee0000", "nuke_from_orbit", root=root)

    def test_refuses_to_act_on_card_outside_review_lane(self, tmp_path):
        root = _make_workbench(tmp_path)
        # put the card in approved-for-prep/, not review/
        _write_card(
            root, card_id="eeee1111eeee1111", title="wrong lane",
            lane="approved-for-prep", write_output=False,
        )
        with pytest.raises(FileNotFoundError) as exc:
            sr.apply_transition("eeee1111eeee1111", "approve", root=root)
        assert "not in review/" in str(exc.value)

    def test_refuses_unknown_card_id(self, tmp_path):
        root = _make_workbench(tmp_path)
        with pytest.raises(FileNotFoundError):
            sr.apply_transition("ffffffffffffffff", "approve", root=root)


class TestAuditLog:
    def test_audit_log_emits_applied_event(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="fa11fa11fa11fa11", title="audit me")
        audit = root / "logs" / "second-review-audit.jsonl"
        sr.apply_transition(
            "fa11fa11fa11fa11", "approve",
            root=root, now_iso="2026-05-27", audit_log=audit,
        )
        lines = [
            json.loads(ln) for ln in audit.read_text().splitlines() if ln.strip()
        ]
        assert any(ev["kind"] == "second_review_applied" for ev in lines)
        assert lines[-1]["decision"] == "approve"


# --------------------------------------------------------------------------- #
# Reducer
# --------------------------------------------------------------------------- #


class TestReducer:
    def test_reduce_pending_events_applies_each_event_once(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa9999aaaa9999", title="reducer me")
        log = root / "logs" / "second-review-reducer-events.jsonl"
        sr.record_reducer_event(
            {
                "kind": "avistar_wb_second_review",
                "card_id": "aaaa9999aaaa9999",
                "decision": "approve",
                "user_id": "U123",
                "user_name": "shawn",
                "selected_at": "2026-05-27T05:30:00",
            },
            log_path=log, root=root,
        )
        # first drain applies
        results = sr.reduce_pending_events(root=root, log_path=log)
        assert len(results) == 1
        assert results[0]["ok"] is True
        # second drain is a no-op (idempotent)
        results2 = sr.reduce_pending_events(root=root, log_path=log)
        assert results2 == []

    def test_reducer_ignores_unrelated_event_kinds(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa8888aaaa8888", title="other kind")
        log = root / "logs" / "second-review-reducer-events.jsonl"
        # First-review event in the same log file — must be ignored
        sr.record_reducer_event(
            {
                "kind": "avistar_wb_first_review",
                "card_id": "aaaa8888aaaa8888",
                "decision": "prepare",
            },
            log_path=log, root=root,
        )
        results = sr.reduce_pending_events(root=root, log_path=log)
        assert results == []
        # card still in review lane
        assert wb.find_card_in_lane("aaaa8888aaaa8888", "review", root) is not None


# --------------------------------------------------------------------------- #
# Safety boundaries
# --------------------------------------------------------------------------- #


class TestSafetyBoundaries:
    def test_module_only_http_surface_is_slack_via_urllib(self):
        """The only network egress allowed is Slack chat.postMessage.

        We enforce this by name-checking the module source: it may import
        ``urllib.request`` (used for the Slack POST), but must NOT pull in
        requests, slack_sdk, httpx, github, linear, subprocess, or os.system.
        """
        source = SCRIPT_PATH.read_text()
        # Strip docstrings/comments before checking so prose like
        # "no subprocess shellout" in the module header doesn't trip the test.
        import ast as _ast
        tree = _ast.parse(source)
        code_only_chunks: list[str] = []
        for node in _ast.walk(tree):
            # imports: capture qualified module names
            if isinstance(node, _ast.Import):
                for alias in node.names:
                    code_only_chunks.append(alias.name)
            elif isinstance(node, _ast.ImportFrom):
                code_only_chunks.append(node.module or "")
                for alias in node.names:
                    code_only_chunks.append(alias.name)
            # any Name / Attribute reference in code
            elif isinstance(node, _ast.Attribute):
                code_only_chunks.append(_ast.unparse(node))
            elif isinstance(node, _ast.Name):
                code_only_chunks.append(node.id)
        code_blob = "\n".join(code_only_chunks)
        banned = [
            "requests",
            "slack_sdk",
            "httpx",
            "github3",
            "linear_sdk",
            "subprocess",
            "os.system",
        ]
        for bad in banned:
            assert bad not in code_blob.split(), \
                f"second-review module must not reference {bad!r} in code"
            # also catch attribute accesses like os.system(...)
            assert bad not in [s for s in code_only_chunks if "." in s], \
                f"second-review module must not reference {bad!r} as an attribute"
        # the only urllib usage should be Slack chat.postMessage
        assert "slack.com/api/" in source
        assert source.count("urllib.request.urlopen") == 1

    def test_apply_transition_writes_only_under_workbench_root(self, tmp_path):
        root = _make_workbench(tmp_path)
        before = set(p for p in tmp_path.rglob("*") if p.is_file())
        _write_card(root, card_id="bbbb0000bbbb0000", title="boundary check")
        sr.apply_transition(
            "bbbb0000bbbb0000", "approve",
            root=root, now_iso="2026-05-27",
            audit_log=root / "logs" / "second-review-audit.jsonl",
        )
        after = set(p for p in tmp_path.rglob("*") if p.is_file())
        new_files = after - before
        for p in new_files:
            assert str(p).startswith(str(root)), \
                f"file written outside root: {p}"

    def test_read_output_file_does_not_escape_root_via_dotdot(self, tmp_path):
        root = _make_workbench(tmp_path)
        outside = tmp_path / "secrets.md"
        outside.write_text("super secret")
        # Even an absolute path outside the root must be refused.
        assert sr._read_output_file(root, str(outside)) is None


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


class TestCli:
    def test_scan_subcommand(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli11111cli11111", title="cli scan")
        rc = sr._main(["--root", str(root), "scan"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert len(data) == 1
        assert data[0]["id"] == "cli11111cli11111"
        assert data[0]["output"]  # output link present

    def test_rollup_subcommand_emits_block_kit(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli22222cli22222", title="cli rollup")
        rc = sr._main(["--root", str(root), "rollup"])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["card_ids"] == ["cli22222cli22222"]
        assert any(b.get("type") == "actions" for b in data["blocks"])

    def test_transition_subcommand_approve(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli33333cli33333", title="cli approve")
        rc = sr._main([
            "--root", str(root), "transition",
            "cli33333cli33333", "approve",
            "--reviewer", "shawn",
        ])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["to_lane"] == "approved-to-execute"

    def test_transition_subcommand_cancel_with_reason(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli44444cli44444", title="cli cancel")
        rc = sr._main([
            "--root", str(root), "transition",
            "cli44444cli44444", "cancel",
            "--reason", "no longer relevant",
        ])
        captured = capsys.readouterr()
        assert rc == 0
        data = json.loads(captured.out)
        assert data["to_lane"] == "archived"
        assert data["reason"] == "no longer relevant"

    def test_transition_rejects_unknown_decision_via_argparse(self, tmp_path, capsys):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="cli55555cli55555", title="cli bad")
        with pytest.raises(SystemExit):
            sr._main([
                "--root", str(root), "transition",
                "cli55555cli55555", "nuke_from_orbit",
            ])
