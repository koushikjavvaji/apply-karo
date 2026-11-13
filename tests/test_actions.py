import smtplib
import threading
import time

import pytest
from conftest import fetchone, insert_email, insert_job

from applykaro import actions, mailer


@pytest.fixture
def sends(monkeypatch):
    calls = []

    def fake_send(to_addr, subject, body, attachment=None, in_reply_to=None):
        calls.append({"to": to_addr, "subject": subject, "body": body, "attachment": attachment, "in_reply_to": in_reply_to})
        return f"<sent-{len(calls)}@gmail.com>"
    monkeypatch.setattr(mailer, "send", fake_send)
    return calls


def test_send_application_attaches_resume_and_marks_applied(sends, resume):
    jid = insert_job(status="drafted")
    eid = insert_email(jid)
    res = actions.send_email(eid)
    assert res == {"ok": True, "message_id": "<sent-1@gmail.com>", "attached": "resume.pdf"}
    assert sends[0]["attachment"] == resume and sends[0]["in_reply_to"] is None
    e = fetchone("SELECT * FROM emails WHERE id=?", eid)
    assert e["status"] == "sent" and e["message_id"] == "<sent-1@gmail.com>" and e["sent_at"] and e["error"] is None
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "applied"


def test_send_uses_edited_fields_and_normalizes_recipient(sends, resume):
    jid = insert_job()
    eid = insert_email(jid)
    actions.send_email(eid, subject="  New subject\n", body="  New body  ", to_addr="Razorpay HR <HR@Razorpay.com>")
    assert sends[0]["to"] == "hr@razorpay.com" and sends[0]["subject"] == "New subject" and sends[0]["body"] == "New body"
    e = fetchone("SELECT to_addr, subject, body FROM emails WHERE id=?", eid)
    assert e == {"to_addr": "hr@razorpay.com", "subject": "New subject", "body": "New body"}


def test_refuses_double_send_same_email(sends, resume):
    eid = insert_email(insert_job())
    actions.send_email(eid)
    with pytest.raises(ValueError, match="already sent"):
        actions.send_email(eid)
    assert len(sends) == 1


def test_refuses_second_application_to_same_address_for_same_job(sends, resume):
    jid = insert_job()
    actions.send_email(insert_email(jid, to_addr="careers@razorpay.com"))
    dup = insert_email(jid, to_addr="Careers@Razorpay.com")
    with pytest.raises(ValueError, match="already applied"):
        actions.send_email(dup)
    assert len(sends) == 1
    # a different address for the same job is fine
    actions.send_email(insert_email(jid, to_addr="cto@razorpay.com"))
    assert len(sends) == 2


def test_same_address_different_job_is_allowed(sends, resume):
    actions.send_email(insert_email(insert_job()))
    actions.send_email(insert_email(insert_job(role="SDE-2")))
    assert len(sends) == 2


@pytest.mark.parametrize("to", ["", "   ", "not-an-email", "hr@company", None])
def test_refuses_without_valid_recipient(sends, resume, to):
    eid = insert_email(insert_job(), to_addr=to)
    with pytest.raises(ValueError, match="recipient"):
        actions.send_email(eid)
    assert sends == []


def test_refuses_empty_body(sends, resume):
    eid = insert_email(insert_job())
    with pytest.raises(ValueError, match="body"):
        actions.send_email(eid, body="   ")


def test_refuses_application_without_resume(sends):
    eid = insert_email(insert_job())
    with pytest.raises(ValueError, match="resume"):
        actions.send_email(eid)
    assert sends == [] and fetchone("SELECT status FROM emails WHERE id=?", eid)["status"] == "draft"


def test_refuses_discarded_draft(sends, resume):
    eid = insert_email(insert_job(), status="discarded")
    with pytest.raises(ValueError, match="discarded"):
        actions.send_email(eid)


def test_missing_email():
    with pytest.raises(ValueError, match="not found"):
        actions.send_email(999)


def test_daily_cap(sends, resume, monkeypatch):
    monkeypatch.setattr(actions, "DAILY_SEND_CAP", 2)
    jid = insert_job()
    for i in range(2):
        actions.send_email(insert_email(jid, to_addr=f"hr{i}@acme.in"))
    eid = insert_email(jid, to_addr="hr9@acme.in")
    with pytest.raises(ValueError, match="daily cap"):
        actions.send_email(eid)
    assert len(sends) == 2 and fetchone("SELECT status FROM emails WHERE id=?", eid)["status"] == "draft"
    assert actions.sent_today() == 2


def test_sends_from_previous_days_do_not_count_toward_cap(sends, resume):
    insert_email(insert_job(), status="sent", sent_days_ago=2)
    assert actions.sent_today() == 0


def test_smtp_failure_keeps_draft_and_records_error(monkeypatch, resume):
    def boom(*a, **kw):
        raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
    monkeypatch.setattr(mailer, "send", boom)
    jid = insert_job(status="drafted")
    eid = insert_email(jid)
    with pytest.raises(smtplib.SMTPAuthenticationError):
        actions.send_email(eid)
    e = fetchone("SELECT status, error, sent_at FROM emails WHERE id=?", eid)
    assert e["status"] == "draft" and "Password not accepted" in e["error"] and e["sent_at"] is None
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "drafted"
    assert actions.sent_today() == 0


def test_retry_after_failure_succeeds(monkeypatch, sends, resume):
    eid = insert_email(insert_job())
    real = mailer.send
    monkeypatch.setattr(mailer, "send", lambda *a, **k: (_ for _ in ()).throw(OSError("network down")))
    with pytest.raises(OSError):
        actions.send_email(eid)
    monkeypatch.setattr(mailer, "send", real)
    actions.send_email(eid)
    assert fetchone("SELECT status, error FROM emails WHERE id=?", eid) == {"status": "sent", "error": None}


def test_followup_threads_and_has_no_attachment(sends, resume):
    jid = insert_job(status="applied")
    insert_email(jid, status="sent", message_id="<orig@gmail.com>", sent_days_ago=6)
    fid = insert_email(jid, kind="followup", subject="Re: SDE-1 Backend", body="Following up...", message_id="<orig@gmail.com>")
    res = actions.send_email(fid)
    assert res["attached"] is None
    assert sends[0]["in_reply_to"] == "<orig@gmail.com>" and sends[0]["attachment"] is None
    assert fetchone("SELECT message_id FROM emails WHERE id=?", fid)["message_id"] == "<sent-1@gmail.com>"


def test_followup_blocked_when_they_already_replied(sends):
    jid = insert_job(status="replied")
    eid = insert_email(jid, status="sent", message_id="<orig@gmail.com>", sent_days_ago=6)
    with __import__("applykaro").db.tx() as c:
        c.execute("INSERT INTO replies(email_id, job_id, from_addr, classification, imap_uid) VALUES(?,?,?,?,?)",
                  (eid, jid, "hr@razorpay.com", "other", "inbox:1"))
    fid = insert_email(jid, kind="followup", message_id="<orig@gmail.com>")
    with pytest.raises(ValueError, match="already replied"):
        actions.send_email(fid)


def test_does_not_downgrade_interview_status(sends, resume):
    jid = insert_job(status="interview")
    actions.send_email(insert_email(jid, to_addr="cto@razorpay.com"))
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "interview"


def test_concurrent_double_click_sends_once(monkeypatch, resume):
    calls = []

    def slow_send(*a, **kw):
        calls.append(1)
        time.sleep(0.2)
        return "<x@gmail.com>"
    monkeypatch.setattr(mailer, "send", slow_send)
    eid = insert_email(insert_job())
    errors = []

    def click():
        try:
            actions.send_email(eid)
        except ValueError as e:
            errors.append(str(e))
    threads = [threading.Thread(target=click) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(errors) == 2


def test_set_status_validates_and_discards_drafts():
    jid = insert_job()
    eid = insert_email(jid)
    with pytest.raises(ValueError):
        actions.set_status(jid, "hired!!")
    actions.set_status(jid, "ignored")
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "ignored"
    assert fetchone("SELECT status FROM emails WHERE id=?", eid)["status"] == "discarded"


def test_update_draft_only_touches_drafts_and_partial_update_keeps_recipient():
    jid = insert_job()
    eid = insert_email(jid)
    actions.update_draft(eid, "New subj", " New body ", None)
    e = fetchone("SELECT * FROM emails WHERE id=?", eid)
    assert e["subject"] == "New subj" and e["body"] == "New body" and e["to_addr"] == "careers@razorpay.com"
    sent = insert_email(jid, status="sent")
    actions.update_draft(sent, "hacked", "hacked", "x@y.com")
    assert fetchone("SELECT subject FROM emails WHERE id=?", sent)["subject"] != "hacked"


def test_discard_draft():
    eid = insert_email(insert_job())
    actions.discard_draft(eid)
    assert fetchone("SELECT status FROM emails WHERE id=?", eid)["status"] == "discarded"


@pytest.mark.parametrize("raw,expected", [
    ("HR <HR@Acme.in>; mailto:jobs@acme.in?subject=SDE", "hr@acme.in, jobs@acme.in"),
    ("a@x.com b@y.co.in a@x.com", "a@x.com, b@y.co.in"),
    ("Careers@Razorpay.com.", "careers@razorpay.com"),
])
def test_normalize_recipients(raw, expected):
    assert actions.normalize_recipients(raw) == expected
