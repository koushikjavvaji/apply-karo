"""Referral kits, auto-send guardrails, the /clip page, digest shared links and the LinkedIn post-link filter."""
import json

import pytest
from conftest import fetchall, fetchone, insert_email, insert_job
from fastapi.testclient import TestClient

from applykaro import actions, config, db, drafter, extract, llm, mailer, profile as profile_mod
from applykaro.web import app

PROFILE = {
    "name": "Koushik Javvaji", "headline": "Backend engineer, payouts", "total_experience_years": 1,
    "core_skills": ["Java", "Spring WebFlux", "Redis"], "domains": ["fintech"],
    "proof_points": [{"point": "IMPS payout platform for 3,000+ merchants", "tags": ["payments"]}],
}


@pytest.fixture
def profile():
    config.PROFILE_FILE.write_text(json.dumps(PROFILE))
    return PROFILE


def kit_llm(system, prompt, schema, model):
    assert "referral" in system.lower()
    return {"poster_name": "", "connect_note": "Hi, I'm Koushik. " + "x" * 400,  # too long on purpose
            "referral_dm": "Hi <first name>, would you refer me?", "cover_note": "I want this role because ...",
            "search_titles": ["Software Engineer", "Engineering Manager"]}


# ------------------------------------------------------------------ referral kit

def test_outreach_kit_is_stored_and_note_capped(monkeypatch, profile):
    monkeypatch.setattr(llm, "FAKE", kit_llm)
    jid = insert_job(company="PhonePe", apply_method="link", apply_emails=[], apply_links=["https://example.com/job"])
    kit = drafter.draft_outreach(jid)
    assert len(kit["connect_note"]) <= 300
    assert kit["people"][0]["url"].startswith("https://www.linkedin.com/search/results/people/?keywords=PhonePe%20")
    stored = db.job_dict(db.connect().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
    assert stored["outreach"]["referral_dm"].startswith("Hi <first name>")


def test_shortlist_drafts_emails_for_email_jobs_and_kits_for_link_jobs(monkeypatch, profile):
    calls = []

    def fake(system, prompt, schema, model):
        if "referral" in system.lower():
            calls.append("kit")
            return kit_llm(system, prompt, schema, model)
        calls.append("email")
        return {"subject": "SDE-1 | Koushik", "body": "Hi team,\n\nResume attached.\n\nThanks,\nKoushik",
                "angle": "domain_match", "to": "careers@razorpay.com"}
    monkeypatch.setattr(llm, "FAKE", fake)
    insert_job(fit_score=90)  # email job
    insert_job(fit_score=85, company="PhonePe", apply_method="link", apply_emails=[], apply_links=["https://x.com/j"])
    insert_job(fit_score=40, company="Low", apply_method="link", apply_emails=[], apply_links=["https://x.com/k"])
    res = drafter.shortlist_and_draft(log=lambda *_: None)
    assert res == {"shortlisted": 2, "drafted": 1, "referral_kits": 1}
    assert sorted(calls) == ["email", "kit"]


def test_outreach_endpoint(monkeypatch, profile):
    monkeypatch.setattr(llm, "FAKE", kit_llm)
    jid = insert_job(apply_method="link", apply_emails=[], apply_links=["https://example.com/job"])
    c = TestClient(app, base_url="http://127.0.0.1:8765", headers={"X-Requested-With": "applykaro"})
    r = c.post(f"/api/jobs/{jid}/outreach", json={})
    assert r.status_code == 200 and r.json()["connect_note"]
    assert c.get(f"/api/jobs/{jid}").json()["job"]["outreach"]["cover_note"]
    assert c.post("/api/jobs/99999/outreach", json={}).status_code == 404
    assert c.post(f"/api/jobs/{jid}/outreach", json={"model": "gpt-9"}).status_code == 400


# ------------------------------------------------------------------ auto-send

@pytest.fixture
def sent(monkeypatch, gmail, resume):
    out = []
    monkeypatch.setattr(mailer, "send", lambda to, s, b, attachment=None, in_reply_to=None: (out.append((to, attachment)), "<m@x>")[1])
    return out


def enable(**kw):
    s = config.load_settings()
    s["auto_send"] = {"enabled": True, "min_fit": 80, "max_per_day": 5, **kw}
    config.save_settings(s)


def test_auto_send_off_by_default(sent):
    jid = insert_job(status="drafted", fit_score=95)
    insert_email(jid)
    assert config.load_settings()["auto_send"]["enabled"] is False
    assert actions.auto_send(log=lambda *_: None) == {"enabled": False}
    assert sent == []


def test_auto_send_guardrails(sent):
    enable(max_per_day=2)
    good = insert_job(status="drafted", fit_score=95, company="Juspay")
    insert_email(good, to_addr="talent@juspay.in")
    low = insert_job(status="drafted", fit_score=70, company="LowFit")
    insert_email(low, to_addr="hr@lowfit.in")
    risky = insert_job(status="drafted", fit_score=92, company="Shady", red_flags=["asks a registration fee"])
    insert_email(risky, to_addr="hr@shady.in")
    # already applied to Razorpay by hand -> a second Razorpay job is not auto-sent
    old = insert_job(status="applied", company="Razorpay Software Pvt Ltd")
    insert_email(old, status="sent", sent_days_ago=3)
    dup_co = insert_job(status="drafted", fit_score=93, company="Razorpay Software Pvt Ltd", role="SDE-2")
    insert_email(dup_co, to_addr="jobs@razorpay.com")
    res = actions.auto_send(log=lambda *_: None)
    assert [to for to, _ in sent] == ["talent@juspay.in"]
    assert sent[0][1] is not None and sent[0][1].name == "resume.pdf"
    assert res["sent"] == 1 and any("red flag" in s for s in res["skipped"]) and any("already applied" in s for s in res["skipped"])
    assert fetchone("SELECT auto FROM emails WHERE to_addr='talent@juspay.in'")["auto"] == 1
    assert fetchone("SELECT status FROM jobs WHERE id=?", good)["status"] == "applied"


def test_auto_send_daily_budget_and_no_followups(sent):
    enable(max_per_day=1)
    for i in range(3):
        j = insert_job(status="drafted", fit_score=90 + i, company=f"Co{i}")
        insert_email(j, to_addr=f"hr@co{i}.in")
    f = insert_job(status="applied", fit_score=99, company="Fu")
    insert_email(f, kind="followup", to_addr="hr@fu.in", message_id="<orig@x>")
    actions.auto_send(log=lambda *_: None)
    actions.auto_send(log=lambda *_: None)  # second run the same day: budget used up
    assert [to for to, _ in sent] == ["hr@co2.in"]


def test_auto_send_settings_validation():
    c = TestClient(app, base_url="http://127.0.0.1:8765", headers={"X-Requested-With": "applykaro"})
    r = c.post("/api/settings", json={"auto_send": {"enabled": True, "min_fit": 10, "max_per_day": 999}})
    assert r.status_code == 400
    r = c.post("/api/settings", json={"auto_send": {"enabled": True, "min_fit": 85, "max_per_day": 3}})
    assert r.status_code == 200
    assert config.load_settings()["auto_send"] == {"enabled": True, "min_fit": 85, "max_per_day": 3}
    s = json.loads(config.SETTINGS_FILE.read_text())
    s["auto_send"] = {"enabled": "yes"}  # hand-edited junk must not switch it on
    config.SETTINGS_FILE.write_text(json.dumps(s))
    assert config.load_settings()["auto_send"]["enabled"] is False


# ------------------------------------------------------------------ clip page

def test_clip_page_served_without_csrf_header_but_api_still_protected():
    bare = TestClient(app, base_url="http://127.0.0.1:8765")
    r = bare.get("/clip")
    assert r.status_code == 200 and "Send to Apply Karo" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert bare.post("/api/paste", json={"text": "x" * 50}).status_code == 403


# ------------------------------------------------------------------ extraction fixes

def test_linkedin_post_links_kept_feed_junk_dropped():
    assert not extract.JUNK_URL.search("https://www.linkedin.com/feed/update/urn:li:activity:7527041017896755200")
    assert extract.JUNK_URL.search("https://www.linkedin.com/feed/")
    assert extract.JUNK_URL.search("https://www.linkedin.com/comm/feed/?trk=eml")


def test_digest_prompt_has_shared_link_rule():
    assert "shared link/email" in extract.SYSTEM


def test_migration_adds_columns_to_old_db(tmp_path, monkeypatch):
    import sqlite3
    old = tmp_path / "old.db"
    con = sqlite3.connect(old)
    con.executescript(db.SCHEMA)  # the original schema: new columns only arrive via MIGRATIONS
    assert "outreach" not in {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    con.close()
    monkeypatch.setattr(config, "DB_FILE", old)
    db.init()
    con = sqlite3.connect(old)
    assert "outreach" in {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    assert "auto" in {r[1] for r in con.execute("PRAGMA table_info(emails)")}


# ------------------------------------------------------------------ Today queue (top-up, not stack)

def test_today_queue_tops_up_and_never_exceeds_n(monkeypatch, profile):
    monkeypatch.setattr(llm, "FAKE", kit_llm)
    s = config.load_settings(); s["daily_top_n"] = 3; config.save_settings(s)
    for i in range(5):
        insert_job(fit_score=70 + i, company=f"C{i}", apply_method="link", apply_emails=[], apply_links=["https://x.com/j"])
    assert drafter.shortlist_and_draft(log=lambda *_: None)["shortlisted"] == 3
    # second run the same day: queue already full, nothing new is better by 5+ -> nothing added
    assert drafter.shortlist_and_draft(log=lambda *_: None)["shortlisted"] == 0
    assert len(fetchall("SELECT id FROM jobs WHERE status IN ('shortlisted','drafted')")) == 3
    # applying to one frees a slot
    top = fetchone("SELECT id FROM jobs WHERE status='shortlisted' ORDER BY fit_score DESC")
    actions.set_status(top["id"], "applied")
    assert drafter.shortlist_and_draft(log=lambda *_: None)["shortlisted"] == 1
    assert len(fetchall("SELECT id FROM jobs WHERE status IN ('shortlisted','drafted')")) == 3


def test_clearly_better_new_job_bumps_weakest(monkeypatch, profile):
    monkeypatch.setattr(llm, "FAKE", kit_llm)
    s = config.load_settings(); s["daily_top_n"] = 2; config.save_settings(s)
    a = insert_job(fit_score=60, status="shortlisted", company="A", apply_method="link", apply_emails=[], apply_links=["https://x.com/a"])
    insert_job(fit_score=80, status="shortlisted", company="B", apply_method="link", apply_emails=[], apply_links=["https://x.com/b"])
    insert_job(fit_score=62, company="Meh", apply_method="link", apply_emails=[], apply_links=["https://x.com/m"])  # not +5 better
    star = insert_job(fit_score=92, company="Star", apply_method="link", apply_emails=[], apply_links=["https://x.com/s"])
    drafter.shortlist_and_draft(log=lambda *_: None)
    assert fetchone("SELECT status FROM jobs WHERE id=?", star)["status"] == "shortlisted"
    assert fetchone("SELECT status FROM jobs WHERE id=?", a)["status"] == "new"
    assert len(fetchall("SELECT id FROM jobs WHERE status='shortlisted'")) == 2


# ------------------------------------------------------------------ fact guard (found in live testing)

def test_fact_guard_flags_invented_link_and_wrong_years():
    src = ("Experience: 1.0 years. IMPS payout platform for 3,000+ merchants at 280ms p99. "
           "Portfolio https://koushikjavvaji.vercel.app GitHub github.com/koushikjavvaji")
    bad = drafter.unsupported_facts(
        "SDE-1 Backend | 1.5 yrs payouts. See my case study https://koushikjavvaji.vercel.app/payout-case-study "
        "and https://koushikjavvaji.vercel.app. 3,000+ merchants, 280ms p99, 1 year.", src)
    assert "link koushikjavvaji.vercel.app/payout-case-study" in bad and "number 1.5" in bad
    assert not any(b.endswith("koushikjavvaji.vercel.app") or b in ("number 3000", "number 280", "number 1") for b in bad)


def test_ask_checked_retries_then_strips(monkeypatch, profile):
    outs = iter([
        {"body": "Hi. I published a case study at https://fake.dev/x. I have 9 years. Thanks."},
        {"body": "Hi. Still 9 years of Java. My IMPS work is relevant. Thanks."},
    ])
    prompts = []
    monkeypatch.setattr(llm, "FAKE", lambda s, p, sc, m: prompts.append(p) or next(outs))
    out = drafter.ask_checked("sys", "PROMPT", {"type": "object"}, "sonnet", ["body"], "IMPS payouts, 1 year")
    assert "IMPORTANT" in prompts[1] and "fake.dev/x" in prompts[1]   # corrective retry names the bad facts
    assert "9 years" not in out["body"] and "IMPS work is relevant" in out["body"]  # leftover bad sentence removed


def test_followup_signoff_uses_full_name():
    from applykaro.drafter import _followup_body
    prof = {"name": "Javvaji Venkata Koushik"}
    for raw in ["Following up on the SDE-1 role. Could we talk this week?\n\nThanks,\nJavvaji",
                "Following up on the SDE-1 role. Could we talk this week?\n\nBest regards,\nKoushik\n+91-7816061119",
                "Following up on the SDE-1 role. Could we talk this week?"]:
        out = _followup_body(raw, prof)
        assert out == "Following up on the SDE-1 role. Could we talk this week?\n\nThanks,\nJavvaji Venkata Koushik", out
    # a sentence that merely contains 'thanks' mid-body is kept
    assert _followup_body("Hi Paywise team, I remain interested.\n\nThanks,\nJ", prof) == \
        "Hi Paywise team,\n\nI remain interested.\n\nThanks,\nJavvaji Venkata Koushik"
    assert _followup_body("Hi Paywise team,\n\nI remain interested.", prof).startswith("Hi Paywise team,\n\nI remain")
    keep = "Thanks for considering my application for SDE-1. Could we talk this week?"
    assert _followup_body(keep, prof).startswith(keep)


def test_header_unfolding():
    from applykaro.mailer import _dec
    assert _dec("Re: SDE-1 Backend | 3,000+ merchants | Javvaji\r\n Venkata Koushik") == \
        "Re: SDE-1 Backend | 3,000+ merchants | Javvaji Venkata Koushik"
    assert _dec("=?utf-8?q?Hiring_now?=\r\n =?utf-8?q?_at_Acme?=") == "Hiring now at Acme"


def test_redraft_skips_addresses_already_applied(monkeypatch, profile):
    from conftest import insert_email, insert_job
    from applykaro import db
    jid = insert_job(apply_emails=db.jl(["old@acme.in", "new@acme.in"]))
    insert_email(jid, to_addr="old@acme.in", status="sent", sent_days_ago=1)
    monkeypatch.setattr(llm, "FAKE", lambda s, p, sc, m: {"to": "old@acme.in", "subject": "Backend - K",
                                                          "body": "Hi Acme team, applying for the Backend role. Thanks."})
    d = drafter.draft_for_job(jid)
    assert d["to"] == "new@acme.in"
    # a single-address job drafted again still gets its address (the send guard explains the refusal)
    jid2 = insert_job(apply_emails=db.jl(["only@acme.in"]))
    insert_email(jid2, to_addr="only@acme.in", status="sent", sent_days_ago=1)
    assert drafter.draft_for_job(jid2)["to"] == "only@acme.in"
