"""Tests for the Signal Workbench v1 executor ("do-er") module.

Mirrors the import pattern used by ``test_workbench_first_review.py``,
``test_workbench_prepare.py``, and ``test_workbench_second_review.py``:
the script ships under ``/root/.hermes/scripts/`` rather than inside the
repo, so we load it by file path.

The executor module is the Phase 7 worker that picks up cards from
``cards/approved-to-execute/`` and performs the safe internal execution.
The tests exercise:

- classification (which work_types are wiki_write vs refused)
- the wiki_write happy path (file copy, publication stamp, audit trail,
  lane move to done/, optional dest override)
- safety boundaries (source-channel refusal, external-system refusal,
  missing output refusal, not-approved refusal, unsafe wiki_dest)
- the optional internal-ack Slack post (dry-run only — no live calls)
- ``execute_all`` drain and audit-log JSONL shape
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from textwrap import dedent
from typing import Optional

import pytest

SCRIPT_PATH = Path("/root/.hermes/scripts/avistar_workbench_executor.py")
REVIEW_PATH = Path("/root/.hermes/scripts/avistar_workbench_review.py")
if not SCRIPT_PATH.exists() or not REVIEW_PATH.exists():
    pytest.skip(
        f"{SCRIPT_PATH} or {REVIEW_PATH} not present",
        allow_module_level=True,
    )

# Load the review module first so the executor's sibling-import succeeds
# regardless of test order.
_review_spec = importlib.util.spec_from_file_location(
    "avistar_workbench_review", REVIEW_PATH
)
assert _review_spec and _review_spec.loader
_review_mod = importlib.util.module_from_spec(_review_spec)
sys.modules["avistar_workbench_review"] = _review_mod
_review_spec.loader.exec_module(_review_mod)
wb = _review_mod

_spec = importlib.util.spec_from_file_location(
    "avistar_workbench_executor", SCRIPT_PATH
)
assert _spec and _spec.loader
ex = importlib.util.module_from_spec(_spec)
sys.modules["avistar_workbench_executor"] = ex
_spec.loader.exec_module(ex)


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


def _make_wiki(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    (wiki / "inbox" / "signal-workbench" / "published").mkdir(
        parents=True, exist_ok=True
    )
    (wiki / "competitive-intel").mkdir(parents=True, exist_ok=True)
    return wiki


_CARD_TEMPLATE = dedent(
    """\
    ---
    type: avistar_work_card
    id: {id}
    title: "{title}"
    status: approved-to-execute
    work_type: {work_type}
    category: gtm
    risk: low
    confidence: medium
    created: "2026-05-27"
    updated: "2026-05-27"
    source_object_key: "https://avistarai.slack.com/archives/C123/p1779860001"
    source_type: slack_thread
    sources:
      - https://avistarai.slack.com/archives/C123/p1779860001
    output: outputs/{id}-{slug}.md
    approval:
      first: approved_for_preparation
      execution: {execution}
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

    Business rationale for the card.

    ## Proposed work

    Draft an internal note covering the key points.

    ## Handoff prompt

    Read the source and prepare the deliverable.

    ## Output

    See linked draft under outputs/.

    ## Review notes

    Empty.

    ## Audit trail

    - 2026-05-27: Created by classifier.
    - 2026-05-27: First-review approved for preparation.
    - 2026-05-27: draft output prepared at outputs/{id}-{slug}.md
    - 2026-05-27: second-review=approve by shawn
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

    Business rationale.

    ## Sources

    - https://avistarai.slack.com/archives/C123/p1779860001

    ## Draft

    This is the prepared, reviewer-approved draft content.

    ## Audit trail

    - 2026-05-27: Draft scaffold written by avistar_workbench_prepare.
    """
)


def _write_card(
    root: Path,
    *,
    card_id: str,
    title: str = "Wiki card",
    work_type: str = "internal_synthesis",
    execution: str = "approved",
    lane: str = "approved-to-execute",
    write_output: bool = True,
    extra_frontmatter: Optional[str] = None,
    extra_approval: Optional[str] = None,
) -> Path:
    slug = title.lower().replace(" ", "-")
    card_text = _CARD_TEMPLATE.format(
        id=card_id, title=title, work_type=work_type,
        execution=execution, slug=slug,
    )
    if lane != "approved-to-execute":
        card_text = card_text.replace(
            "status: approved-to-execute", f"status: {lane}"
        )
    if extra_approval:
        # Insert additional fields under the ``approval:`` block, after the
        # ``execution:`` line.
        marker = f"  execution: {execution}\n"
        assert marker in card_text, card_text
        card_text = card_text.replace(
            marker, marker + "  " + extra_approval.strip() + "\n", 1
        )
    if extra_frontmatter:
        # Find the second occurrence of ``---\n`` (the closing frontmatter
        # boundary) and inject extra fields just before it.
        first = card_text.find("---\n")
        assert first == 0, card_text
        close = card_text.find("---\n", first + 4)
        assert close > 0, card_text
        card_text = (
            card_text[:close]
            + extra_frontmatter.rstrip("\n") + "\n"
            + card_text[close:]
        )
    card_path = root / "cards" / lane / f"{card_id}-{slug}.md"
    card_path.write_text(card_text, encoding="utf-8")
    if write_output:
        out_path = root / "outputs" / f"{card_id}-{slug}.md"
        out_path.write_text(
            _OUTPUT_TEMPLATE.format(id=card_id, title=title),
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
        shutil.rmtree(root / "cards" / "approved-to-execute")
        assert ex.scan_executable_cards(root) == []

    def test_scan_returns_only_execute_lane_cards(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="aaaa1111aaaa1111", title="alpha")
        _write_card(root, card_id="aaaa2222aaaa2222", title="beta")
        _write_card(
            root, card_id="aaaa3333aaaa3333", title="other lane",
            lane="review", write_output=False,
        )
        cards = ex.scan_executable_cards(root)
        ids = [c["frontmatter"]["id"] for c in cards]
        assert ids == ["aaaa1111aaaa1111", "aaaa2222aaaa2222"]


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


class TestClassify:
    def test_classify_internal_synthesis_is_wiki_write(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb1111bbbb1111", work_type="internal_synthesis")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "bbbb1111bbbb1111-wiki-card.md")
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_WIKI_WRITE
        assert dec["surface"] == "wiki"

    @pytest.mark.parametrize("wt", sorted(ex.WIKI_WRITE_WORK_TYPES))
    def test_classify_all_wiki_write_work_types(self, tmp_path, wt):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id=f"cc{wt[:14]:<14}".replace(" ", "x").ljust(16, "1"),
                    work_type=wt, title="wt-test")
        # Find whichever card we just wrote
        card_path = next((root / "cards" / "approved-to-execute").glob("*.md"))
        card = wb.read_card(card_path)
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_WIKI_WRITE, (wt, dec)

    def test_classify_slack_reply_refused_without_optin(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb2222bbbb2222", work_type="slack_reply")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "bbbb2222bbbb2222-wiki-card.md")
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_REFUSE_SOURCE_CHANNEL
        assert "source_channel" in dec["reason"]

    def test_classify_slack_reply_with_optin_still_refused_in_v1(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(
            root, card_id="bbbb3333bbbb3333",
            work_type="slack_reply",
            extra_approval="source_channel: approved",
        )
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "bbbb3333bbbb3333-wiki-card.md")
        dec = ex.classify_action(card)
        # v1 has no poster wired up even with the opt-in.
        assert dec["action"] == ex.ACTION_REFUSE_SOURCE_CHANNEL
        assert "v1 executor has no source-channel poster" in dec["reason"]

    def test_classify_linear_ticket_refused(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb4444bbbb4444", work_type="linear_ticket")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "bbbb4444bbbb4444-wiki-card.md")
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_REFUSE_EXTERNAL_SYSTEM
        assert dec["surface"] == "linear"

    def test_classify_unknown_work_type_refused(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb5555bbbb5555", work_type="other")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "bbbb5555bbbb5555-wiki-card.md")
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_REFUSE_UNSUPPORTED

    def test_classify_refuses_when_execution_not_approved(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="bbbb6666bbbb6666",
                    execution="required")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "bbbb6666bbbb6666-wiki-card.md")
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_REFUSE_NOT_APPROVED
        assert "approval.execution" in dec["reason"]

    def test_classify_wiki_write_missing_output_is_refused(self, tmp_path):
        root = _make_workbench(tmp_path)
        # Build a card with empty output frontmatter.
        slug = "wiki-card"
        text = _CARD_TEMPLATE.format(
            id="bbbb7777bbbb7777", title="Wiki card",
            work_type="internal_synthesis", execution="approved",
            slug=slug,
        )
        text = text.replace(
            "output: outputs/bbbb7777bbbb7777-wiki-card.md",
            "output: null",
        )
        path = root / "cards" / "approved-to-execute" / f"bbbb7777bbbb7777-{slug}.md"
        path.write_text(text, encoding="utf-8")
        card = wb.read_card(path)
        dec = ex.classify_action(card)
        assert dec["action"] == ex.ACTION_REFUSE_MISSING_OUTPUT


# --------------------------------------------------------------------------- #
# Wiki write — happy path + safety
# --------------------------------------------------------------------------- #


class TestWikiWrite:
    def test_perform_wiki_write_copies_to_published_subdir(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(root, card_id="cccc1111cccc1111", title="Published card")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "cccc1111cccc1111-published-card.md")
        result = ex.perform_wiki_write(
            card, root=root, wiki_root=wiki, now_iso="2026-05-28"
        )
        assert result["ok"]
        assert result["wiki_rel"] == (
            "inbox/signal-workbench/published/"
            "cccc1111cccc1111-published-card.md"
        )
        written = Path(result["wiki_path"]).read_text(encoding="utf-8")
        # frontmatter intact
        assert written.startswith("---\n")
        assert "card_id: cccc1111cccc1111" in written
        # publication stamp inserted after frontmatter
        assert "_Published from signal-workbench card" in written
        # Draft body still present
        assert "## Draft" in written
        assert "reviewer-approved draft content" in written

    def test_perform_wiki_write_honors_wiki_dest_override(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="cccc2222cccc2222", title="competitive note",
            extra_frontmatter="wiki_dest: competitive-intel",
        )
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "cccc2222cccc2222-competitive-note.md")
        result = ex.perform_wiki_write(
            card, root=root, wiki_root=wiki, now_iso="2026-05-28"
        )
        assert result["wiki_rel"] == (
            "competitive-intel/cccc2222cccc2222-competitive-note.md"
        )
        assert Path(result["wiki_path"]).exists()

    def test_perform_wiki_write_refuses_unsafe_wiki_dest(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="cccc3333cccc3333", title="bad dest",
            extra_frontmatter='wiki_dest: "../../etc"',
        )
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "cccc3333cccc3333-bad-dest.md")
        with pytest.raises(ValueError, match="safe relative path"):
            ex.perform_wiki_write(card, root=root, wiki_root=wiki)

    def test_perform_wiki_write_refuses_absolute_wiki_dest(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="cccc4444cccc4444", title="abs dest",
            extra_frontmatter='wiki_dest: "/etc/passwd"',
        )
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "cccc4444cccc4444-abs-dest.md")
        with pytest.raises(ValueError):
            ex.perform_wiki_write(card, root=root, wiki_root=wiki)

    def test_perform_wiki_write_refuses_existing_destination(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(root, card_id="cccc5555cccc5555", title="dup")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "cccc5555cccc5555-dup.md")
        # Pre-create the destination
        dest = (wiki / "inbox" / "signal-workbench" / "published"
                / "cccc5555cccc5555-dup.md")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("preexisting", encoding="utf-8")
        with pytest.raises(FileExistsError):
            ex.perform_wiki_write(card, root=root, wiki_root=wiki)
        # overwrite=True wins
        result = ex.perform_wiki_write(
            card, root=root, wiki_root=wiki, overwrite=True
        )
        assert result["ok"]

    def test_perform_wiki_write_refuses_when_output_file_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="cccc6666cccc6666",
            title="no output", write_output=False,
        )
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "cccc6666cccc6666-no-output.md")
        with pytest.raises(FileNotFoundError, match="prepared output missing"):
            ex.perform_wiki_write(card, root=root, wiki_root=wiki)


# --------------------------------------------------------------------------- #
# execute_card — end-to-end lane transitions
# --------------------------------------------------------------------------- #


class TestExecuteCard:
    def test_execute_card_happy_path_moves_to_done(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(root, card_id="dddd1111dddd1111", title="happy")
        res = ex.execute_card(
            "dddd1111dddd1111",
            root=root, wiki_root=wiki, worker="penny-coder",
            now_iso="2026-05-28",
            audit_log=root / "logs" / "executor-audit.jsonl",
        )
        assert res["ok"]
        assert res["action"] == ex.ACTION_WIKI_WRITE
        assert res["to_lane"] == "done"
        # Card landed in cards/done/, not in approved-to-execute/
        assert (root / "cards" / "done"
                / "dddd1111dddd1111-happy.md").exists()
        assert not (root / "cards" / "approved-to-execute"
                    / "dddd1111dddd1111-happy.md").exists()
        # Wiki file written
        wiki_file = Path(res["wiki_path"])
        assert wiki_file.exists()
        assert wiki_file.read_text(encoding="utf-8").startswith("---\n")
        # Audit bullet on the card
        moved_card = wb.read_card(root / "cards" / "done"
                                  / "dddd1111dddd1111-happy.md")
        assert "executor wiki_write" in moved_card["body"]
        assert "by penny-coder" in moved_card["body"]
        # execution.completed_at stamped
        fm = moved_card["frontmatter"]
        assert fm["execution"]["completed_at"] == "2026-05-28"
        assert fm["execution"]["surface"] == "wiki"
        assert fm["execution"]["wiki_path"].startswith(
            "inbox/signal-workbench/published/"
        )
        # Audit log JSONL
        log_path = root / "logs" / "executor-audit.jsonl"
        assert log_path.exists()
        entries = [json.loads(line) for line in
                   log_path.read_text(encoding="utf-8").splitlines() if line]
        assert any(e.get("kind") == "executor_completed" for e in entries)

    def test_execute_card_blocks_slack_reply(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="dddd2222dddd2222",
            work_type="slack_reply",
        )
        res = ex.execute_card(
            "dddd2222dddd2222", root=root, wiki_root=wiki,
            now_iso="2026-05-28",
        )
        assert not res["ok"]
        assert res["action"] == ex.ACTION_REFUSE_SOURCE_CHANNEL
        assert res["to_lane"] == "blocked"
        assert (root / "cards" / "blocked"
                / "dddd2222dddd2222-wiki-card.md").exists()
        moved = wb.read_card(root / "cards" / "blocked"
                             / "dddd2222dddd2222-wiki-card.md")
        assert moved["frontmatter"]["status"] == "blocked"
        assert moved["frontmatter"]["suppression"]["reason"]

    def test_execute_card_blocks_linear_ticket(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="dddd3333dddd3333",
            work_type="linear_ticket",
        )
        res = ex.execute_card(
            "dddd3333dddd3333", root=root, wiki_root=wiki,
        )
        assert not res["ok"]
        assert res["action"] == ex.ACTION_REFUSE_EXTERNAL_SYSTEM

    def test_execute_card_blocks_when_execution_not_approved(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        # Card sits in approved-to-execute/ but frontmatter says required.
        _write_card(
            root, card_id="dddd4444dddd4444",
            execution="required",
        )
        res = ex.execute_card(
            "dddd4444dddd4444", root=root, wiki_root=wiki,
        )
        assert not res["ok"]
        assert res["action"] == ex.ACTION_REFUSE_NOT_APPROVED

    def test_execute_card_blocks_when_output_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="dddd5555dddd5555",
            title="no output", write_output=False,
        )
        res = ex.execute_card(
            "dddd5555dddd5555", root=root, wiki_root=wiki,
        )
        # The card frontmatter still LINKS an output (the prepare worker
        # wrote it before the file was deleted), so the classifier passes;
        # the failure surfaces from perform_wiki_write.
        assert not res["ok"]
        assert res["action"] == "error_wiki_write"
        assert res["to_lane"] == "blocked"
        assert "prepared output missing" in res["reason"]

    def test_execute_card_raises_when_not_in_lane(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(
            root, card_id="dddd6666dddd6666",
            lane="review", write_output=False,
        )
        with pytest.raises(FileNotFoundError, match="not in approved-to-execute"):
            ex.execute_card("dddd6666dddd6666", root=root, wiki_root=wiki)

    def test_execute_card_raises_when_card_missing(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        with pytest.raises(FileNotFoundError):
            ex.execute_card("ffffffffffffffff", root=root, wiki_root=wiki)


# --------------------------------------------------------------------------- #
# Internal ack (dry-run only — no live Slack)
# --------------------------------------------------------------------------- #


class TestInternalAck:
    def test_post_internal_ack_dry_run_builds_payload(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee1111eeee1111", title="ack card")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "eeee1111eeee1111-ack-card.md")
        result = {"wiki_rel": "inbox/signal-workbench/published/x.md"}
        ack = ex.post_internal_ack(
            card, result, channel="C999", dry_run=True
        )
        assert ack["ok"]
        assert ack["dry_run"]
        assert ack["payload"]["channel"] == "C999"
        assert "eeee1111eeee1111" in ack["payload"]["text"]
        assert "wiki/inbox/signal-workbench/published/x.md" in ack["payload"]["text"]

    def test_post_internal_ack_skips_when_no_channel(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AVISTAR_WORKBENCH_ACK_CHANNEL", raising=False)
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee2222eeee2222", title="no chan")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "eeee2222eeee2222-no-chan.md")
        ack = ex.post_internal_ack(card, {"wiki_rel": "x.md"})
        assert not ack["ok"]
        assert "AVISTAR_WORKBENCH_ACK_CHANNEL" in ack["skipped"]

    def test_post_internal_ack_uses_env_channel(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AVISTAR_WORKBENCH_ACK_CHANNEL", "CENV12345")
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="eeee3333eeee3333", title="env chan")
        card = wb.read_card(root / "cards" / "approved-to-execute"
                            / "eeee3333eeee3333-env-chan.md")
        ack = ex.post_internal_ack(
            card, {"wiki_rel": "x.md"}, dry_run=True
        )
        assert ack["ok"]
        assert ack["payload"]["channel"] == "CENV12345"

    def test_execute_card_with_ack_dry_run_records_ack(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(root, card_id="eeee4444eeee4444", title="with ack")
        res = ex.execute_card(
            "eeee4444eeee4444",
            root=root, wiki_root=wiki,
            ack=True, ack_channel="C-ACK-TEST", ack_dry_run=True,
        )
        assert res["ok"]
        assert res["ack"] is not None
        assert res["ack"]["dry_run"]
        assert res["ack"]["payload"]["channel"] == "C-ACK-TEST"


# --------------------------------------------------------------------------- #
# execute_all and operator block
# --------------------------------------------------------------------------- #


class TestExecuteAll:
    def test_execute_all_processes_in_id_order(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        _write_card(root, card_id="ffff2222ffff2222", title="second")
        _write_card(root, card_id="ffff1111ffff1111", title="first")
        _write_card(root, card_id="ffff3333ffff3333", title="third skack",
                    work_type="slack_reply")
        results = ex.execute_all(root=root, wiki_root=wiki)
        ids = [r["card_id"] for r in results]
        assert ids == ["ffff1111ffff1111", "ffff2222ffff2222", "ffff3333ffff3333"]
        # First two land in done/, third is blocked.
        assert results[0]["to_lane"] == "done"
        assert results[1]["to_lane"] == "done"
        assert results[2]["to_lane"] == "blocked"
        assert results[2]["action"] == ex.ACTION_REFUSE_SOURCE_CHANNEL

    def test_execute_all_empty_lane(self, tmp_path):
        root = _make_workbench(tmp_path)
        wiki = _make_wiki(tmp_path)
        assert ex.execute_all(root=root, wiki_root=wiki) == []


class TestOperatorBlock:
    def test_block_card_moves_to_blocked(self, tmp_path):
        root = _make_workbench(tmp_path)
        _write_card(root, card_id="9999111199991111", title="op block")
        res = ex.block_card(
            "9999111199991111", root=root,
            reason="manual hold by Shawn",
        )
        assert res["to_lane"] == "blocked"
        assert res["action"] == "operator_block"
        moved = wb.read_card(root / "cards" / "blocked"
                             / "9999111199991111-op-block.md")
        assert moved["frontmatter"]["suppression"]["reason"] == "manual hold by Shawn"

    def test_block_card_raises_when_not_in_lane(self, tmp_path):
        root = _make_workbench(tmp_path)
        with pytest.raises(FileNotFoundError):
            ex.block_card("aaaaaaaaaaaaaaaa", root=root,
                          reason="x")
