import pytest
from conftest import fetchall, fetchone, insert_email, insert_job
from fastapi.testclient import TestClient

from applykaro import config, mailer, pipeline
from applykaro.web import app


def make_client() -> TestClient:
    # the dashboard only answers on localhost and requires its CSRF header on /api/
    return TestClient(app, base_url="http://127.0.0.1:8765", headers={"X-Requested-With": "applykaro"})


@pytest.fixture
def client(monkeypatch):
    runs = []
    monkeypatch.setattr(pipeline, "run_in_background", lambda **kw: runs.append(kw) or True)
    c = make_client()
    c.runs = runs
    return c


@pytest.fixture
def sends(monkeypatch):
    calls = []
    monkeypatch.setattr(mailer, "send", lambda to, subj, body, attachment=None, in_reply_to=None:
                        calls.append((to, subj, attachment)) or "<web-1@gmail.com>")
    return calls


def test_index_serves_dashboard(client):
    r = client.get("/")
    assert r.status_code == 200 and "<html" in r.text.lower()


def test_overview_counts(client):
    jid = insert_job(status="shortlisted")
    insert_email(jid)
    insert_email(insert_job(status="applied"), status="sent", sent_days_ago=0)
    r = client.get("/api/overview").json()
    assert r["counts"] == {"shortlisted": 1, "applied": 1}
    assert r["drafts"] == 1 and r["sent"] == 1 and r["sent_today"] == 1 and r["daily_cap"] == 40
    assert r["reply_rate"] == 0.0 and r["running"] is False


def test_overview_empty_db(client):
    r = client.get("/api/overview").json()
    assert r["counts"] == {} and r["reply_rate"] is None and r["last_run"] is None


@pytest.mark.parametrize("view,expected", [
    ("today", {"shortlisted", "drafted"}), ("new", {"new"}), ("applied", {"applied"}),
    ("pipeline", {"interview", "rejected"}), ("ignored", {"ignored"}),
    ("all", {"new", "shortlisted", "drafted", "applied", "interview", "rejected"}),
])
def test_jobs_views(client, view, expected):
    for st in ("new", "shortlisted", "drafted", "applied", "interview", "rejected", "ignored"):
        insert_job(status=st, company=f"Co-{st}")
    rows = client.get(f"/api/jobs?view={view}").json()
    assert {r["status"] for r in rows} == expected
    assert all(isinstance(r["skills"], list) for r in rows)


def test_jobs_search_and_order(client):
    insert_job(status="shortlisted", company="Razorpay", fit_score=70)
    insert_job(status="shortlisted", company="PhonePe", fit_score=90, skills=["Golang"])
    rows = client.get("/api/jobs?view=today").json()
    assert [r["company"] for r in rows] == ["PhonePe", "Razorpay"]
    rows = client.get("/api/jobs", params={"view": "all", "q": "golang"}).json()
    assert [r["company"] for r in rows] == ["PhonePe"]
    rows = client.get("/api/jobs", params={"view": "all", "q": "'; DROP TABLE jobs; --"}).json()
    assert rows == [] and fetchone("SELECT COUNT(*) n FROM jobs")["n"] == 2


def test_job_detail_and_404(client):
    jid = insert_job()
    insert_email(jid)
    insert_email(jid, status="discarded")
    d = client.get(f"/api/jobs/{jid}").json()
    assert d["job"]["id"] == jid and d["raw"]["text"] and len(d["emails"]) == 1 and d["replies"] == []
    assert client.get("/api/jobs/99999").status_code == 404


def test_drafts_list(client):
    jid = insert_job(company="Juspay")
    insert_email(jid)
    insert_email(jid, kind="followup", subject="Re: x")
    insert_email(jid, status="sent")
    rows = client.get("/api/drafts").json()
    assert [r["kind"] for r in rows] == ["followup", "application"] and rows[0]["company"] == "Juspay"


def test_settings_get_and_post(client):
    d = client.get("/api/settings").json()
    assert d["settings"]["daily_top_n"] == 10 and d["profile"] is None
    assert {c["name"] for c in d["doctor"]} >= {"Resume", "Gmail", "Jobs in DB"}
    assert "whatsapp" in d["sources"]
    r = client.post("/api/settings", json={"daily_top_n": 5, "preferred_locations": ["Pune", "Remote"],
                                           "followup_after_days": 4})
    assert r.status_code == 200 and r.json()["ok"] is True
    s = config.load_settings()
    assert s["daily_top_n"] == 5 and s["preferred_locations"] == ["Pune", "Remote"] and s["followup_after_days"] == 4
    # resume_file is not user-settable from the browser (path traversal); must not change
    client.post("/api/settings", json={"resume_file": "../../etc/passwd"})
    assert config.load_settings()["resume_file"] == "resume.pdf"


def test_paste_ingests_and_starts_pipeline(client):
    text = """Hiring Backend Engineer at Razorpay, 1-3 yrs, Bengaluru. Mail careers@razorpay.com with resume.
---
Referral available at my company, ping me"""
    r = client.post("/api/paste", json={"text": text, "label": "LinkedIn feed"})
    body = r.json()
    assert r.status_code == 200 and body["items"] == 2
    rows = fetchall("SELECT status, source, channel FROM raw_posts ORDER BY id")
    # pasted posts are never dropped by the keyword pre-filter
    assert [x["status"] for x in rows] == ["new", "new"] and {x["source"] for x in rows} == {"manual"}
    assert rows[0]["channel"] == "LinkedIn feed"
    assert len(client.runs) == 1 and client.runs[0]["sources"] == [] and client.runs[0]["draft"] is True


def test_paste_too_short_is_400(client):
    r = client.post("/api/paste", json={"text": "hi"})
    assert r.status_code == 400 and "paste" in r.json()["error"]


def test_paste_with_real_background_pipeline_and_fake_llm(monkeypatch):
    """End to end: paste -> background run (fake LLM, no network sources) -> job in DB."""
    from applykaro import llm

    def fake(system, prompt, schema, model):
        if "posts" in schema.get("properties", {}):
            return {"posts": [{"idx": 0, "kind": "job", "jobs": [{
                "company": "Groww", "role": "Backend Engineer", "location": "Bengaluru", "work_mode": "onsite",
                "exp_min": 1, "exp_max": 3, "salary": "", "skills": ["Go"], "apply_emails": ["hr@groww.in"], "apply_links": [],
                "deadline": "", "summary": "Investing platform", "batch_or_freshers": False, "email_subject_hint": "",
                "special_instructions": ""}]}]}
        raise AssertionError("no other LLM stage should run without a profile")
    monkeypatch.setattr(llm, "FAKE", fake)
    c = make_client()
    r = c.post("/api/paste", json={"text": "Groww hiring Backend Engineer, 1-3 yrs, Bengaluru, mail hr@groww.in"})
    assert r.status_code == 200
    import time
    for _ in range(100):
        if not pipeline.STATE["running"] and fetchone("SELECT COUNT(*) n FROM runs")["n"]:
            break
        time.sleep(0.05)
    job = fetchone("SELECT company, apply_method FROM jobs")
    assert job == {"company": "Groww", "apply_method": "email"}


def test_job_status_endpoint(client):
    jid = insert_job()
    assert client.post(f"/api/jobs/{jid}/status", json={"status": "ignored"}).json() == {"ok": True}
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "ignored"
    r = client.post(f"/api/jobs/{jid}/status", json={"status": "hacked"})
    assert r.status_code == 400


def test_email_update_send_discard(client, sends, resume):
    jid = insert_job(status="drafted")
    eid = insert_email(jid)
    r = client.post(f"/api/emails/{eid}", json={"subject": "Edited", "body": "Edited body", "to_addr": "cto@razorpay.com"})
    assert r.json() == {"ok": True}
    e = fetchone("SELECT subject, body, to_addr FROM emails WHERE id=?", eid)
    assert e == {"subject": "Edited", "body": "Edited body", "to_addr": "cto@razorpay.com"}
    r = client.post(f"/api/emails/{eid}/send", json={})
    assert r.status_code == 200 and r.json()["message_id"] == "<web-1@gmail.com>" and r.json()["attached"] == "resume.pdf"
    assert sends[0][0] == "cto@razorpay.com"
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "applied"
    # second click -> 400, no second send
    r = client.post(f"/api/emails/{eid}/send", json={})
    assert r.status_code == 400 and len(sends) == 1
    other = insert_email(jid, to_addr="x@razorpay.com")
    assert client.post(f"/api/emails/{other}/discard").json() == {"ok": True}
    assert fetchone("SELECT status FROM emails WHERE id=?", other)["status"] == "discarded"


def test_email_send_smtp_error_is_502(client, monkeypatch, resume):
    def boom(*a, **k):
        raise OSError("Network is unreachable")
    monkeypatch.setattr(mailer, "send", boom)
    eid = insert_email(insert_job())
    r = client.post(f"/api/emails/{eid}/send", json={})
    assert r.status_code == 502 and "unreachable" in r.text
    assert fetchone("SELECT status FROM emails WHERE id=?", eid)["status"] == "draft"


def test_email_send_bad_recipient_is_400(client, sends, resume):
    eid = insert_email(insert_job())
    r = client.post(f"/api/emails/{eid}/send", json={"to_addr": "hr at razorpay"})
    assert r.status_code == 400 and sends == []


def test_api_rejects_requests_without_localhost_host_or_csrf_header():
    assert TestClient(app).get("/api/overview").status_code == 421  # Host: testserver
    bare = TestClient(app, base_url="http://127.0.0.1:8765")
    assert bare.get("/api/overview").status_code == 403
