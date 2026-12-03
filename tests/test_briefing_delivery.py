from datetime import time
from email.message import EmailMessage
import json
import smtplib
from unittest.mock import MagicMock

import pytest

from scheduler import briefing_delivery, briefing
from scheduler.briefing_delivery import DeliveryConflict, deliver_smtp, should_run
from scripts import daily_briefing_dispatch
from scripts.daily_briefing_dispatch import decision


class Ledger:
    def __init__(self):
        self.record = None
        self.version = None
        self.writes = 0

    def read(self, day):
        assert day == "2026-12-02"
        return self.record, self.version

    def write(self, day, record, previous_sha):
        if previous_sha != self.version:
            raise DeliveryConflict(day)
        self.record = record
        self.writes += 1
        self.version = str(self.writes)
        return self.version


@pytest.fixture
def delivery(monkeypatch):
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.send_message.return_value = {}
    monkeypatch.setattr(briefing_delivery.smtplib, "SMTP_SSL", lambda *args, **kw: smtp)
    message = EmailMessage()
    message["To"] = "first@example.com, second@example.com"
    ledger = Ledger()

    def send():
        return deliver_smtp(message, day="2026-12-02", ledger=ledger, hostname="smtp.example.com",
                            port=465, username="sender", password="test", recipient_key="test-hmac-key")

    return ledger, smtp, send


def test_manual_then_late_schedule_does_not_send_again(delivery):
    ledger, smtp, send = delivery
    assert send() == "accepted"
    assert not should_run(ledger.record)
    assert send() == "accepted"
    smtp.send_message.assert_called_once()


def test_concurrent_sender_is_excluded_before_smtp_data(delivery):
    ledger, smtp, send = delivery

    def rival(*args, **kwargs):
        assert send() == "sending"
        return {}
    smtp.send_message.side_effect = rival
    assert send() == "accepted"
    smtp.send_message.assert_called_once()


def test_compare_and_swap_conflict_never_submits_mail(delivery, monkeypatch):
    ledger, smtp, send = delivery

    def competing_write(day, record, previous_sha):
        ledger.record = {"status": "sending", "recipients": {}}
        ledger.version = "competing"
        raise DeliveryConflict(day)

    monkeypatch.setattr(ledger, "write", competing_write)
    assert send() == "sending"
    smtp.send_message.assert_not_called()


def test_partial_rejection_retries_only_unsent_recipient(delivery):
    ledger, smtp, send = delivery
    smtp.send_message.side_effect = [
        {"second@example.com": (450, b"rejected")},
        {},
    ]
    assert send() == "retryable"
    assert send() == "accepted"
    assert smtp.send_message.call_args.kwargs["to_addrs"] == ["second@example.com"]
    assert "example.com" not in str(ledger.record)


def test_ambiguous_transport_failure_blocks_replay(delivery):
    ledger, smtp, send = delivery
    smtp.send_message.side_effect = smtplib.SMTPServerDisconnected()
    with pytest.raises(smtplib.SMTPServerDisconnected):
        send()
    assert ledger.record["status"] == "sending"
    assert send() == "sending"
    smtp.send_message.assert_called_once()


def test_late_report_includes_late_ingested_target_date():
    query = MagicMock(return_value={"results": []})
    briefing.fetch_briefing_events(query, "db", "2026-12-02", late=True)
    filters = query.call_args.kwargs["filter"]["or"]
    assert filters[0]["and"][1]["created_time"]["before"].startswith("2026-12-03")
    assert filters[1]["date"]["equals"] == "2026-12-02"


def test_dispatch_respects_run_state_and_deadline():
    assert decision(time(4, 53), None, []) == "dispatch"
    assert decision(time(7, 30), None, [{"status": "in_progress"}]) == "wait"
    assert decision(time(7, 30), "retryable", [{"status": "completed"}]) == "dispatch"
    assert decision(time(8, 45), "sending", []) == "reconcile"
    assert decision(time(9, 30), None, []) == "missed"
    assert decision(time(9, 30), "accepted", []) == "done"


def test_scheduler_mints_a_new_repository_scoped_token_for_each_call(tmp_path, monkeypatch):
    config = {"client_id": "Iv1.example", "installation_id": 18}
    (tmp_path / "github-app.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    jwt = MagicMock(return_value="app-jwt")
    monkeypatch.setattr(daily_briefing_dispatch, "app_jwt", jwt)
    post = MagicMock()
    post.return_value.json.side_effect = [{"token": "first"}, {"token": "second"}]
    monkeypatch.setattr(daily_briefing_dispatch.requests, "post", post)

    assert daily_briefing_dispatch.state_token() == "first"
    assert daily_briefing_dispatch.state_token() == "second"
    assert post.call_count == 2
    assert post.call_args.args == ("https://api.github.com/app/installations/18/access_tokens",)
    assert post.call_args.kwargs["json"] == {
        "repositories": ["investment-research"],
        "permissions": {"actions": "write", "contents": "read"},
    }
    jwt.assert_called_with("Iv1.example", tmp_path / "github-app.pem")
