import pytest
from conftest import fetchall, insert_email, insert_job

from applykaro import config, db, drafter, llm


@pytest.fixture
def fake_llm():
    prompts = []

    def fake(system, prompt, schema, model):
        prompts.append(prompt)
        return {"body": "Hi team,\n\nFollowing up on my SDE-1 application; I also shipped X since.\n\nKoushik"}
    llm.FAKE = fake
    return prompts


def _applied(days_ago, job_status="applied", mid="<orig@gmail.com>", subject="SDE-1 Backend | Koushik"):
    jid = insert_job(status=job_status)
    eid = insert_email(jid, status="sent", message_id=mid, sent_days_ago=days_ago, subject=subject)
    return jid, eid


def _followups():
    return fetchall("SELECT * FROM emails WHERE kind='followup' ORDER BY id")


def test_followup_due_after_n_days(fake_llm):
    jid, _ = _applied(6)
    assert drafter.draft_followups(log=lambda *_: None) == {"followups": 1}
    f = _followups()[0]
    assert f["status"] == "draft" and f["job_id"] == jid and f["to_addr"] == "careers@razorpay.com"
    assert f["subject"] == "Re: SDE-1 Backend | Koushik"
    assert f["message_id"] == "<orig@gmail.com>"  # used as In-Reply-To when sent
    assert "SDE-1 Backend" in fake_llm[0]


def test_not_due_before_n_days(fake_llm):
    _applied(3)
    assert drafter.draft_followups(log=lambda *_: None) == {"followups": 0}
    assert fake_llm == []


def test_respects_followup_after_days_setting(fake_llm):
    s = config.load_settings()
    s["followup_after_days"] = 2
    config.save_settings(s)
    _applied(3)
    assert drafter.draft_followups(log=lambda *_: None)["followups"] == 1


def test_no_followup_when_human_replied(fake_llm):
    jid, eid = _applied(7)
    with db.tx() as c:
        c.execute("INSERT INTO replies(email_id, job_id, classification, imap_uid) VALUES(?,?,?,?)", (eid, jid, "other", "inbox:9"))
    assert drafter.draft_followups(log=lambda *_: None)["followups"] == 0


def test_auto_reply_does_not_block_followup(fake_llm):
    jid, eid = _applied(7)
    with db.tx() as c:
        c.execute("INSERT INTO replies(email_id, job_id, classification, imap_uid) VALUES(?,?,?,?)", (eid, jid, "auto_reply", "inbox:9"))
    assert drafter.draft_followups(log=lambda *_: None)["followups"] == 1


def test_no_duplicate_drafts_on_rerun(fake_llm):
    _applied(6)
    drafter.draft_followups(log=lambda *_: None)
    drafter.draft_followups(log=lambda *_: None)
    assert len(_followups()) == 1


def test_respects_max_followups(fake_llm):
    jid, _ = _applied(20)
    insert_email(jid, kind="followup", status="sent", sent_days_ago=10, subject="Re: SDE-1")
    assert drafter.draft_followups(log=lambda *_: None)["followups"] == 0  # max_followups defaults to 1


def test_only_for_applied_jobs(fake_llm):
    _applied(6, job_status="interview")
    _applied(6, job_status="rejected")
    assert drafter.draft_followups(log=lambda *_: None)["followups"] == 0


def test_llm_failure_is_logged_not_raised():
    _applied(6)

    def broken(*a):
        raise RuntimeError("claude CLI timed out")
    llm.FAKE = broken
    logs = []
    assert drafter.draft_followups(log=logs.append) == {"followups": 0}
    assert any("timed out" in x for x in logs)


def test_one_followup_per_job_even_when_applied_to_two_addresses(fake_llm):
    jid = insert_job(status="applied")
    insert_email(jid, to_addr="careers@razorpay.com", status="sent", message_id="<a@gmail.com>", sent_days_ago=6)
    insert_email(jid, to_addr="cto@razorpay.com", status="sent", message_id="<b@gmail.com>", sent_days_ago=6)
    drafter.draft_followups(log=lambda *_: None)
    assert len(_followups()) == 1
