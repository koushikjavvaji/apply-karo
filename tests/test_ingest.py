from conftest import fetchall, fetchone, insert_job

from applykaro import extract, llm

POST = """🚀 We're Hiring | Razorpay
Role: Backend Engineer (SDE-1) | Exp: 1-3 yrs | Bengaluru
Share resume at careers@razorpay.com"""


def item(text, ref, source="telegram"):
    return {"source": source, "source_ref": ref, "channel": "Jobs", "posted_at": "2026-11-12T09:00:00", "url": "", "text": text}


def test_ingest_new_dup_and_skip():
    res = extract.ingest([
        item(POST, "tg:1:1"),
        item(POST.replace("🚀", "🔥🔥") + "\n\nJoin @jobsadda for more", "tg:2:9"),  # forwarded copy
        item("Good morning everyone, have a great day ahead 🙏🙏🙏🙏🙏", "tg:1:2"),
    ])
    assert res == {"new": 1, "dup": 1, "skipped": 1}
    statuses = {r["source_ref"]: r["status"] for r in fetchall("SELECT source_ref, status FROM raw_posts")}
    assert statuses == {"tg:1:1": "new", "tg:2:9": "dup", "tg:1:2": "skipped"}


def test_ingest_same_source_ref_is_ignored():
    extract.ingest([item(POST, "tg:1:1")])
    assert extract.ingest([item(POST + " edited", "tg:1:1")]) == {"new": 0, "dup": 0, "skipped": 0}
    assert fetchone("SELECT COUNT(*) n FROM raw_posts")["n"] == 1


def test_repost_increments_seen_count_of_extracted_job():
    extract.ingest([item(POST, "tg:1:1")])
    raw_id = fetchone("SELECT id FROM raw_posts")["id"]
    jid = insert_job(raw_id=raw_id)
    extract.ingest([item(POST, "wa:abc", source="whatsapp")])
    extract.ingest([item(POST + "\nhttps://t.me/other", "tg:3:3")])
    assert fetchone("SELECT seen_count FROM jobs WHERE id=?", jid)["seen_count"] == 3


def test_extract_pending_with_fake_llm_creates_job():
    extract.ingest([item(POST, "tg:1:1")])

    def fake(system, prompt, schema, model):
        assert "careers@razorpay.com" in prompt
        return {"posts": [{"idx": 0, "kind": "job", "jobs": [{
            "company": "Razorpay", "role": "Backend Engineer (SDE-1)", "location": "Bengaluru", "work_mode": "onsite",
            "exp_min": 1, "exp_max": 3, "salary": "", "skills": ["Java"], "apply_emails": ["Careers@Razorpay.com", "made-up@razorpay.com"],
            "apply_links": [], "deadline": "", "summary": "Payments", "batch_or_freshers": False,
            "email_subject_hint": "", "special_instructions": ""}]}]}
    llm.FAKE = fake
    res = extract.extract_pending(log=lambda *_: None)
    assert res["jobs"] == 1
    job = fetchone("SELECT * FROM jobs")
    # hallucinated email dropped, real one kept (lowercased)
    assert job["apply_emails"] == '["careers@razorpay.com"]'
    assert job["apply_method"] == "email"
    assert fetchone("SELECT status FROM raw_posts")["status"] == "extracted"


def test_extract_past_deadline_keeps_posts_queued_instead_of_erroring():
    # cloud: a backlog bigger than the time budget must not time out the whole run unsaved or park posts as errors
    import time
    extract.ingest([item(POST, "tg:1:1")])

    def fake(system, prompt, schema, model):
        raise AssertionError("no AI call may start once the deadline has passed")
    llm.FAKE = fake
    res = extract.extract_pending(log=lambda *_: None, deadline=time.time() - 1)
    assert res["deferred"] == 1 and res["errors"] == 0
    assert fetchone("SELECT status FROM raw_posts")["status"] == "new"
