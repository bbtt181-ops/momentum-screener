"""Offline tests: REJECT stocks stay out of the alert email. Fake SMTP, nothing is sent."""

import email
import sys
from email.header import decode_header, make_header
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import notify  # noqa: E402

STATS = {"total": 3, "scored": 3, "skipped": 0}


def _ready(ticker, grade, distance):
    return {"ticker": ticker, "ok": True, "status": "READY", "grade": grade, "setup_score": 65.0,
            "price": 100.0, "ideal_entry": 99.0, "distance_to_entry_pct": distance,
            "stop": 95.0, "stop_pct": 4.0, "resistance": 98.9}


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def sendmail(self, sender, to, raw): sent.append(email.message_from_string(raw))

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify.imagegen, "generate_image_bytes", lambda *a, **k: None)
    return sent


def _send(watchlist, stats=STATS):
    return notify.send_grade_alert_email("a@example.com", "x", "b@example.com", [], scan_stats=stats,
                                         watchlist_results=watchlist)


def _subject(msg):
    return str(make_header(decode_header(msg["Subject"])))


def _bodies(msg):
    parts = [p.get_payload(decode=True).decode("utf-8") for p in msg.walk() if p.get_content_maintype() == "text"]
    assert len(parts) == 2
    return parts


def test_reject_left_out_of_subject_and_both_bodies(outbox):
    _send([_ready("RJCT", "REJECT", 0.05), _ready("GOOD", "C", -0.01)])
    assert _subject(outbox[0]) == "📋 Momentum Screener: 1 READY setup(s) to watch"
    for body in _bodies(outbox[0]):
        assert "GOOD" in body and "RJCT" not in body


def test_non_reject_still_triggers_reached_entry(outbox):
    _send([_ready("RJCT", "REJECT", 0.05), _ready("GOOD", "C", 0.01)])
    assert _subject(outbox[0]) == "🔔 Momentum Screener: 1 READY setup(s) reached entry!"


def test_only_rejects_daily_run_sends_no_setups_summary(outbox):
    assert _send([_ready("RJCT", "REJECT", 0.05)])[0]
    assert "no A+/A setups today" in _subject(outbox[0])


def test_only_rejects_dashboard_run_sends_nothing(outbox):
    assert _send([_ready("RJCT", "REJECT", 0.05)], stats=None) == (False, "Nothing to send.")
    assert outbox == []
