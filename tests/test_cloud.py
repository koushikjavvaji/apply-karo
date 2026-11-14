"""Cloud (Vercel) mode: login, cron auth, DB-backed files/lock/run state, AI Gateway fallback."""
import json

import pytest
from conftest import fetchone
from fastapi.testclient import TestClient

from applykaro import config, db, llm, pipeline, profile as profile_mod
from applykaro.web import app


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setattr(config, "CLOUD", True)
    monkeypatch.setenv("APP_PASSWORD", "s3cret-pw")
    monkeypatch.setenv("CRON_SECRET", "cron-123")
    db._file_cache.clear()
    with db.tx() as c:
        c.execute("DELETE FROM files")
    yield
    db._file_cache.clear()


def client(**kw):
    return TestClient(app, base_url="https://applykaro.vercel.app", follow_redirects=False, **kw)


def login(c):
    r = c.post("/login", data={"password": "s3cret-pw", "next": "/"})
    assert r.status_code == 303
    return r


def test_pages_and_api_require_login(cloud):
    c = client()
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert c.get("/api/overview", headers={"X-Requested-With": "applykaro"}).status_code == 401
    assert c.get("/clip").status_code == 303
    assert c.get("/login").status_code == 200


def test_login_wrong_and_right(cloud, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    c = client()
    assert c.post("/login", data={"password": "nope"}).status_code == 401
    r = login(c)
    assert "ak_session" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"]
    assert c.get("/").status_code == 200
    assert c.get("/api/overview", headers={"X-Requested-With": "applykaro"}).json()["cloud"] is True


def test_csrf_and_origin_still_enforced_when_logged_in(cloud):
    c = client()
    login(c)
    assert c.get("/api/overview").status_code == 403  # no X-Requested-With
    h = {"X-Requested-With": "applykaro", "Origin": "https://evil.example"}
    assert c.post("/api/settings", json={"daily_top_n": 3}, headers=h).status_code == 403
    h["Origin"] = "https://applykaro.vercel.app"
    assert c.post("/api/settings", json={"daily_top_n": 3}, headers=h).status_code == 200


def test_forged_or_expired_session_rejected(cloud):
    c = client(cookies={"ak_session": "9999999999.deadbeef"})
    assert c.get("/api/overview", headers={"X-Requested-With": "applykaro"}).status_code == 401
    from applykaro import web
    expired = "1000." + __import__("hmac").new(web._session_key(), b"1000", "sha256").hexdigest()
    c = client(cookies={"ak_session": expired})
    assert c.get("/api/overview", headers={"X-Requested-With": "applykaro"}).status_code == 401


def test_login_next_cannot_redirect_offsite(cloud):
    c = client()
    r = c.post("/login", data={"password": "s3cret-pw", "next": "//evil.example/x"})
    assert r.headers["location"] == "/"


def test_cron_requires_secret_and_runs(cloud, monkeypatch):
    c = client()
    assert c.get("/api/cron/daily").status_code == 401
    assert c.get("/api/cron/daily", headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.setattr(pipeline, "run_daily", lambda **kw: {"collect": {}})
    r = c.get("/api/cron/daily", headers={"Authorization": "Bearer cron-123"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_settings_profile_resume_live_in_db(cloud):
    s = config.load_settings()
    s["daily_top_n"] = 4
    config.save_settings(s)
    assert fetchone("SELECT name FROM files WHERE name='data/settings.json'")
    db._file_cache.clear()
    assert config.load_settings()["daily_top_n"] == 4
    profile_mod.save_profile({"name": "K", "headline": "x"})
    assert profile_mod.load_profile()["name"] == "K"
    assert profile_mod.resume_path() is None
    p = profile_mod.save_resume(b"%PDF-1.4 fake")
    assert p and p.read_bytes() == b"%PDF-1.4 fake"


def test_db_lock_one_run_at_a_time_and_stale_takeover(cloud):
    a, b = pipeline._DbLock(), pipeline._DbLock()
    assert a.acquire() and not b.acquire() and pipeline._DbLock.held()
    with db.tx() as c:  # simulate a function killed mid-run 10 minutes ago
        c.execute("UPDATE kv SET v=datetime('now','-10 minutes') WHERE k='run_lock'")
    assert b.acquire()
    b.release()
    assert not pipeline._DbLock.held()


def test_run_state_is_shared_through_db(cloud):
    pipeline.STATE["running"] = True
    pipeline.STATE["log"] = []
    pipeline._log("hello from another instance")
    state = json.loads(db.kv_get("run_state"))
    assert state["log"][-1].endswith("hello from another instance")
    pipeline.STATE["running"] = False


def test_gateway_falls_back_to_haiku_when_model_unavailable(cloud, monkeypatch):
    monkeypatch.setattr(llm, "FAKE", None)
    calls = []

    def fake_gateway(system, prompt, schema, model, timeout):
        calls.append(model)
        if model != "haiku":
            raise llm.LLMModelUnavailable("AI Gateway 403: model not in free tier")
        return {"ok": True}
    monkeypatch.setattr(llm, "_ask_gateway", fake_gateway)
    monkeypatch.setattr(llm, "_fatal", {"until": 0.0, "msg": ""})
    assert llm.backend() == "gateway"
    out = llm.ask_json("s", "p", {"type": "object", "required": ["ok"]}, model="sonnet")
    assert out == {"ok": True} and calls == ["sonnet", "haiku"]


def test_gateway_out_of_credit_trips_breaker(cloud, monkeypatch):
    monkeypatch.setattr(llm, "FAKE", None)
    monkeypatch.setattr(llm, "_fatal", {"until": 0.0, "msg": ""})
    monkeypatch.setattr(llm, "_ask_gateway", lambda *a: (_ for _ in ()).throw(llm.LLMModelUnavailable("402 no credit")))
    with pytest.raises(llm.LLMFatal):
        llm.ask_json("s", "p", {"type": "object"}, model="haiku")
    assert pipeline.llm_blocked()


def test_card_required_message_is_clear_and_not_retried_on_haiku(cloud, monkeypatch):
    monkeypatch.setattr(llm, "FAKE", None)
    monkeypatch.setattr(llm, "_fatal", {"until": 0.0, "msg": ""})
    calls = []

    def gw(system, prompt, schema, model, timeout):
        calls.append(model)
        raise llm.LLMModelUnavailable("AI Gateway 403: {'type': 'customer_verification_required'}")
    monkeypatch.setattr(llm, "_ask_gateway", gw)
    with pytest.raises(llm.LLMFatal, match="card on file"):
        llm.ask_json("s", "p", {"type": "object"}, model="sonnet")
    assert calls == ["sonnet"]  # no pointless Haiku retry: the account itself is blocked


def test_free_backend_selected_in_cloud_with_groq_key(cloud, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    assert llm.backend() == "free" and llm.free_mode()
    monkeypatch.delenv("GROQ_API_KEY")
    assert llm.backend() == "gateway"


def test_free_backend_parses_json_and_falls_back_to_gemini(cloud, monkeypatch):
    import httpx
    monkeypatch.setattr(llm, "FAKE", None)
    monkeypatch.setattr(llm, "_fatal", {"until": 0.0, "msg": ""})
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    monkeypatch.setenv("GEMINI_API_KEY", "gm_test")
    seen = []

    def fake_post(url, json=None, timeout=None, headers=None):
        seen.append((url.split("/")[2], json["model"], json["response_format"]["type"]))
        if "groq" in url:
            return httpx.Response(429, text="rate limit", request=httpx.Request("POST", url))
        body = {"choices": [{"message": {"content": '```json\n{"ok": true}\n```'}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake_post)
    out = llm.ask_json("sys", "p", {"type": "object", "required": ["ok"]}, model="sonnet")
    assert out == {"ok": True}
    # writing tier: Groq qwen -> (rate limited) Groq gpt-oss-120b -> (rate limited) Gemini, no sleeping in between
    assert [x[:2] for x in seen] == [("api.groq.com", "qwen/qwen3.8-27b"), ("api.groq.com", "openai/gpt-oss-120b"),
                                     ("generativelanguage.googleapis.com", "gemini-flash-latest")]


def test_retry_after_parsed_from_groq_message():
    assert llm._retry_after("Please try again in 13.192499999s. Need more tokens?", {}) == pytest.approx(13.19, 0.01)
    assert llm._retry_after("try again in 1m2.5s", {}) == pytest.approx(62.5)
    assert llm._retry_after("nope", {"retry-after": "7"}) == 7.0


def test_rate_limited_posts_stay_new_not_failed(cloud, monkeypatch):
    from applykaro import extract
    from conftest import insert_raw
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    rid = insert_raw("We're hiring backend engineers at Acme, 0-2 yrs, mail jobs@acme.in, Bangalore", status="new")
    def limited(*a, **k):
        raise llm.LLMRateLimited("groq 429: Rate limit reached ... try again in 3s")
    monkeypatch.setattr(llm, "FAKE", limited)
    res = extract.extract_pending(log=lambda *_: None)
    assert res["deferred"] == 1 and res["errors"] == 0
    assert fetchone("SELECT status FROM raw_posts WHERE id=?", rid)["status"] == "new"


def test_free_mode_is_sequential_small_batches_and_lazy_kits(cloud, monkeypatch):
    from applykaro import drafter, extract
    from conftest import insert_job
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    rows = [{"text": "x" * 2000} for _ in range(9)]
    assert all(len(b) <= 5 and sum(len(r["text"]) for r in b) <= 7000 for b in extract._batches(rows))
    profile_mod.save_profile({"name": "K", "headline": "h", "total_experience_years": 1, "core_skills": [],
                              "domains": [], "proof_points": []})
    calls = []
    monkeypatch.setattr(llm, "FAKE", lambda s, p, sc, m: calls.append(1) or {
        "subject": "S", "body": "Hi\n\nThanks,\nK", "angle": "other", "to": "a@b.in"})
    for i in range(5):
        insert_job(fit_score=90 - i, company=f"E{i}", apply_emails=[f"hr@e{i}.in"])
        insert_job(fit_score=80 - i, company=f"L{i}", apply_method="link", apply_emails=[], apply_links=["https://x.com/j"])
    res = drafter.shortlist_and_draft(log=lambda *_: None)
    assert res["drafted"] == 3 and res["referral_kits"] == 0 and len(calls) == 3


def test_login_page_csp_allows_its_own_form(cloud):
    """Regression (found by browser testing the live site): the global CSP had form-action 'none', which made
    browsers silently refuse to submit the login form."""
    c = client()
    for r in (c.get("/login"), c.post("/login", data={"password": "x"})):
        csp = r.headers["content-security-policy"]
        assert "form-action 'self'" in csp and "form-action 'none'" not in csp
    login(c)
    assert "form-action 'none'" in c.get("/").headers["content-security-policy"]  # dashboard stays locked down
