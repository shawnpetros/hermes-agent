"""Tests for Slack intermediate-message channel gating."""

from types import SimpleNamespace

from gateway.config import Platform
from gateway.run import _slack_allows_intermediate_messages


def _source(chat_id: str):
    return SimpleNamespace(platform=Platform.SLACK, chat_id=chat_id)


def test_slack_intermediate_messages_default_to_shawn_test_only(monkeypatch):
    monkeypatch.delenv("HERMES_SLACK_VERBOSE_CHANNELS", raising=False)

    assert _slack_allows_intermediate_messages(_source("C0ANR4FUW3W")) is True
    assert _slack_allows_intermediate_messages(_source("C08UVDGA9C4")) is False


def test_slack_intermediate_messages_allowlist_is_configurable(monkeypatch):
    monkeypatch.setenv("HERMES_SLACK_VERBOSE_CHANNELS", "COTHER,C08UVDGA9C4")

    assert _slack_allows_intermediate_messages(_source("C08UVDGA9C4")) is True
    assert _slack_allows_intermediate_messages(_source("C0ANR4FUW3W")) is False


def test_non_slack_platforms_are_not_affected(monkeypatch):
    monkeypatch.delenv("HERMES_SLACK_VERBOSE_CHANNELS", raising=False)
    source = SimpleNamespace(platform=Platform.TELEGRAM, chat_id="whatever")

    assert _slack_allows_intermediate_messages(source) is True
