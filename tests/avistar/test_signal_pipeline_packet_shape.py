from __future__ import annotations

import importlib.util
import json
from argparse import Namespace
from pathlib import Path

SCRIPT = Path("/root/.hermes/scripts/avistar_signal_pipeline.py")
spec = importlib.util.spec_from_file_location("avistar_signal_pipeline", SCRIPT)
assert spec and spec.loader
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)


def msg(ts: str, text: str, *, user_name: str = "Ivan", is_penny: bool = False, thread_ts: str | None = None, link: str | None = None):
    return {
        "ts": ts,
        "time": pipeline.iso_from_ts(ts),
        "thread_ts": thread_ts or ts,
        "user_name": user_name,
        "text": text,
        "link": link or f"https://avistarai.slack.com/archives/C08SB0T5R6Y/p{ts.replace('.', '')}",
        "is_penny": is_penny,
        "is_bot": False,
        "reactions": [],
        "attachments": [],
        "files": [],
    }


def packetize_one(messages):
    packets = pipeline.packetize_messages("C08SB0T5R6Y", "events", messages)
    assert packets
    return packets[0]


def test_cis_thread_is_suppressed_when_penny_handled_it_in_nearby_context():
    root = msg("1779812466.657849", "@Aziz Sorisho https://www.cisecurity.org/event-calendar/isac-annual-summit")
    penny = msg(
        "1779812520.000000",
        "Added this CIS event to the events note; page reference attached.",
        user_name="Penny",
        is_penny=True,
    )

    packet = packetize_one([root, penny])

    assert packet["schema_version"] == "avistar.signal_packet.v1"
    assert packet["source_object_key"] == "slack_thread:C08SB0T5R6Y:1779812466.657849"
    assert packet["source"]["source_object_key"] == packet["source_object_key"]
    assert packet["status"]["penny_already_handled"] is True
    assert packet["status"]["penny_handled_links"] == [penny["link"]]
    assert packet["status"]["already_handled_reason"] == "penny_handled_nearby_context"


def test_duplicate_linear_issue_links_share_one_source_object_key(tmp_path: Path):
    run_dir = tmp_path / "raw"
    run_dir.mkdir()
    first = {
        "capture_run_id": "test",
        "channel_id": "C08S0BTU5FG",
        "channel_name": "02-engineering",
        "messages": [msg("1779820000.000001", "Trial entitlement gap https://linear.app/avistar/issue/AVI-181/trial-entitlements")],
    }
    second = {
        "capture_run_id": "test",
        "channel_id": "C098VJEV1KP",
        "channel_name": "00-engineering-ideas",
        "messages": [msg("1779820100.000001", "Same ticket again <https://linear.app/avistar/issue/AVI-181/trial-entitlements|AVI-181>")],
    }
    (run_dir / "first.json").write_text(json.dumps(first))
    (run_dir / "second.json").write_text(json.dumps(second))

    out = tmp_path / "packets.jsonl"
    packets = pipeline.packetize(Namespace(raw_dir=str(run_dir), since_days=36500, output=str(out)))

    assert len(packets) == 2
    assert {p["source_object_key"] for p in packets} == {"linear_issue:AVI-181"}
    assert all(p["source_type"] == "linear_issue" for p in packets)


def test_github_pr_urls_are_canonicalised_to_repository_and_number():
    messages = [
        msg(
            "1779831495.540119",
            "Please review https://github.com/AvistarAI/astrolayb/pull/100 and ping Andrew if it sits.",
        )
    ]

    packet = packetize_one(messages)

    assert packet["source_type"] == "github_pr"
    assert packet["source_object_key"] == "github_pr:AvistarAI/astrolayb#100"
    assert packet["source"]["source_type"] == "github_pr"
    assert packet["source"]["source_object_key"] == "github_pr:AvistarAI/astrolayb#100"
