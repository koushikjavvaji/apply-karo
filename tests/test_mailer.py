import email
from datetime import datetime
from email.message import EmailMessage

import pytest
from conftest import fetchall, fetchone, insert_email, insert_job, make_mail

from applykaro import config, mailer

LINKEDIN_ALERT = """Your job alert for backend engineer in Bengaluru, Karnataka, India
30+ new jobs match your preferences.

Software Engineer II, Payouts
Razorpay
Bengaluru, Karnataka, India
This company is actively hiring
View job: https://www.linkedin.com/comm/jobs/view/4061234567/?trackingId=abc%3D%3D&refId=xyz

---------------------------------------------------------

Backend Developer - Java
Juspay
Bengaluru, Karnataka, India (On-site)
3 connections work here
View job: https://www.linkedin.com/comm/jobs/view/4061234568/?trackingId=def

---------------------------------------------------------

SDE 1 - Backend (Payments)
PhonePe
Bengaluru, Karnataka, India (Hybrid)
Easy Apply
View job: https://www.linkedin.com/comm/jobs/view/4061234569/

---------------------------------------------------------

See all jobs: https://www.linkedin.com/comm/jobs/search?keywords=backend%20engineer

Job search smarter with Premium
https://www.linkedin.com/comm/premium/products/?upsellOrderOrigin=email_job_alert

----------------------------------------

This email was intended for Koushik Javvaji (Backend Engineer at Pine Labs)
Learn why we included this: https://www.linkedin.com/help/linkedin/answer/4788
You are receiving Job Alert emails.
Unsubscribe: https://www.linkedin.com/comm/jobs/alerts?unsub=1
© 2026 LinkedIn Corporation, 1000 West Maude Avenue, Sunnyvale, CA 94085.
"""


# ------------------------------------------------------------------ html / body

def test_html_to_text_keeps_link_targets_and_structure():
    html = """<html><head><title>Jobs</title><style>p{color:red}</style></head><body>
    <!--[if mso]><table><tr><td>outlook junk</td></tr></table><![endif]-->
    <div style="display:none">&zwnj;&#847;&zwnj;&#847;&nbsp;&zwnj;&#847;</div>
    <table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/1/?a=1&amp;b=2">Software Engineer II</a></td></tr>
    <tr><td>Razorpay</td></tr><tr><td>Bengaluru, Karnataka, India</td></tr></table>
    <p>Mail <a href='mailto:careers@razorpay.com?subject=Hi'>careers@razorpay.com</a></p>
    <script>track()</script></body></html>"""
    t = mailer.html_to_text(html)
    assert "Software Engineer II (https://www.linkedin.com/comm/jobs/view/1/?a=1&b=2)" in t
    assert "Razorpay\n" in t and "Bengaluru, Karnataka, India" in t
    assert "careers@razorpay.com" in t and "mailto" not in t
    assert "outlook junk" not in t and "track()" not in t and "color:red" not in t and "Jobs" not in t.split("\n")[0]
    assert "‌" not in t and "͏" not in t


def test_html_to_text_nested_tags_inside_link_label():
    t = mailer.html_to_text('<a class="x" href="https://acme.in/jobs/7"><span><b>Apply</b> here</span></a>')
    assert t == "Apply here (https://acme.in/jobs/7)"


def _multipart(plain, html, charset="utf-8"):
    m = EmailMessage()
    m["Subject"] = "x"
    m.set_content(plain)
    m.add_alternative(html, subtype="html")
    return email.message_from_bytes(m.as_bytes())


def test_body_text_prefers_html_when_plain_is_tiny():
    msg = _multipart("View in browser", "<p>Backend Engineer</p><p>Razorpay</p><a href=\"https://x.in/j/1\">View job</a>")
    t = mailer.body_text(msg)
    assert "Backend Engineer" in t and "https://x.in/j/1" in t


def test_body_text_uses_plain_when_substantial():
    plain = LINKEDIN_ALERT
    msg = _multipart(plain, "<p>html version</p>")
    assert mailer.body_text(msg).startswith("Your job alert")


def test_body_text_bogus_charset_and_attachments():
    raw = (b"From: a@b.c\r\nSubject: x\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XX\r\n\r\n"
           b"--XX\r\nContent-Type: text/plain; charset=unknown-8bit\r\n\r\nHiring SDE \xe2\x82\xb9 20 LPA, reply to this mail with your resume please.\r\n"
           b"--XX\r\nContent-Type: text/plain\r\nContent-Disposition: Attachment; filename=jd.txt\r\n\r\nATTACHED JD\r\n"
           b"--XX--\r\n")
    t = mailer.body_text(email.message_from_bytes(raw))
    assert "Hiring SDE ₹ 20 LPA" in t and "ATTACHED JD" not in t


# ------------------------------------------------------------------ job alerts

def test_split_alert_linkedin_keeps_view_job_links_and_drops_footer():
    chunks = mailer.split_alert(LINKEDIN_ALERT.split("\nThis email was intended")[0])
    assert len(chunks) == 3
    assert "Razorpay" in chunks[0] and "jobs/view/4061234567" in chunks[0]
    assert "Juspay" in chunks[1] and "jobs/view/4061234568" in chunks[1]
    assert "PhonePe" in chunks[2] and "jobs/view/4061234569" in chunks[2]
    assert not any("Premium" in c or "-----" in c for c in chunks)


def test_split_alert_single_job_email_returned_whole():
    text = "Hi Koushik,\nWe have an opening for Backend Engineer at Groww. Apply now: https://groww.in/careers/1\nThanks"
    assert mailer.split_alert(text) == [text]


def test_imap_date_is_english_regardless_of_locale():
    assert mailer.imap_date(datetime(2026, 11, 5)) == "05-Nov-2026"


def test_fetch_alert_emails_with_fake_imap(gmail, fake_imap):
    other = make_mail("Swiggy <offers@swiggy.in>", "50% off", "food")
    alert = make_mail("LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>", "Backend Engineer: Razorpay, Juspay and more",
                      LINKEDIN_ALERT, message_id="<alert-1@linkedin.com>")
    naukri = make_mail("Naukri <info@naukri.com>", "Jobs for you", "Python Developer at Infosys, Hyderabad, 2-5 yrs. "
                       "Apply now: https://naukri.com/job/123 and more text to make it long enough")
    imap = fake_imap({3: other, 7: alert, 12: naukri})
    items = mailer.fetch_alert_emails(config.load_settings(), days=2)
    assert imap.selected == ("INBOX", True) and imap.logged_out
    assert all("SINCE" in s for s in imap.searches)
    refs = [i["source_ref"] for i in items]
    assert refs[:3] == ["gm:<alert-1@linkedin.com>:0", "gm:<alert-1@linkedin.com>:1", "gm:<alert-1@linkedin.com>:2"]
    assert len(items) == 4
    assert all(i["source"] == "gmail" and i["text"].startswith("[Email: ") for i in items)
    assert "Unsubscribe" not in items[2]["text"]
    assert all("BODY.PEEK" in spec for _, spec in imap.fetches)  # never marks mail as read


def test_fetch_alert_emails_not_configured_returns_empty():
    assert mailer.fetch_alert_emails(config.load_settings()) == []


# ------------------------------------------------------------------ classification

@pytest.mark.parametrize("subject,body,expected", [
    ("Re: SDE-1 Backend application", "Hi Koushik, thanks for reaching out. Could you share your availability for a call tomorrow?", "positive"),
    ("Interview invitation - Razorpay", "We'd like to invite you for the first technical round. Please book a slot: https://calendly.com/razorpay-hiring/30min", "positive"),
    ("Assessment", "Please complete the HackerRank test link below within 48 hours.", "positive"),
    ("Re: Application", "Thank you for your interest. Unfortunately, we have decided to move forward with other candidates.", "rejection"),
    ("Your application to PhonePe", "Thank you for applying to PhonePe. After careful review we regret to inform you that we will not be moving forward.", "rejection"),
    ("Update", "The position has been filled. We will keep your resume on file.", "rejection"),
    ("Thank you for applying!", "Thank you for applying to Swiggy. Our team will review your application and if your profile is shortlisted for the next round, we will reach out to schedule an interview.", "auto_reply"),
    ("Application received", "We have received your application for Backend Engineer. This is an automated message, please do not reply to this email.", "auto_reply"),
    ("Automatic reply: SDE-1 Backend", "I am out of office until 20th Nov with limited access to email. For urgent matters call +91 98450 00000.", "auto_reply"),
    ("Out of Office", "Unfortunately I'm on leave this week; will respond when back.", "auto_reply"),
    ("Delivery Status Notification (Failure)", "Address not found. Your message wasn't delivered to hr@acme.in", "bounce"),
    ("Undeliverable: SDE-1 Backend", "Delivery has failed to these recipients", "bounce"),
    ("Re: SDE-1 Backend", "Got it, forwarding your profile to the hiring manager.", "other"),
])
def test_classify_reply(subject, body, expected):
    assert mailer.classify_reply(subject, body) == expected


def test_classify_bounce_by_sender():
    assert mailer.classify_reply("Returned", "...", "mailer-daemon@googlemail.com") == "bounce"


def test_classify_handles_none():
    assert mailer.classify_reply(None, None) == "other"


# ------------------------------------------------------------------ sending

def test_send_builds_mime_with_attachment_and_threading(gmail, fake_smtp, resume):
    mid = mailer.send("careers@razorpay.com", "SDE-1 Backend |\n Koushik", "Hi team,\n\nResume attached. ₹ ok.\n\nKoushik",
                      attachment=resume, in_reply_to="<orig-1@gmail.com>")
    assert fake_smtp.logins == [("koushik.test@gmail.com", "abcdefghijklmnop")]  # spaces stripped from app password
    msg = fake_smtp.sent[0]
    assert msg["Message-ID"] == mid and mid.endswith("@gmail.com>")
    assert msg["To"] == "careers@razorpay.com"
    assert msg["Subject"] == "SDE-1 Backend | Koushik"  # no header injection via newline
    assert "Koushik Javvaji" in msg["From"] and "koushik.test@gmail.com" in msg["From"]
    assert msg["In-Reply-To"] == "<orig-1@gmail.com>" and msg["References"] == "<orig-1@gmail.com>"
    assert msg.get_content_type() == "multipart/mixed"
    parts = [p for p in msg.walk() if not p.is_multipart()]
    assert parts[0].get_content_type() == "text/plain" and "₹" in parts[0].get_content()
    att = parts[1]
    assert att.get_filename() == "resume.pdf" and att.get_content_type() == "application/pdf"
    assert att.get_payload(decode=True) == resume.read_bytes()


def test_send_without_attachment_or_thread(gmail, fake_smtp):
    mailer.send("hr@acme.in", "Hello", "Body")
    msg = fake_smtp.sent[0]
    assert not msg.is_multipart() and msg["In-Reply-To"] is None


def test_send_missing_attachment_raises_instead_of_sending(gmail, fake_smtp, tmp_path):
    with pytest.raises(FileNotFoundError):
        mailer.send("hr@acme.in", "Hello", "Resume attached", attachment=tmp_path / "gone.pdf")
    assert fake_smtp.sent == []


def test_send_not_configured():
    with pytest.raises(RuntimeError, match="not configured"):
        mailer.send("hr@acme.in", "s", "b")


# ------------------------------------------------------------------ reply tracking

def _sent_application(to="careers@razorpay.com", mid="<app-1@gmail.com>", job_status="applied", days_ago=1):
    jid = insert_job(status=job_status)
    eid = insert_email(jid, to_addr=to, status="sent", message_id=mid, sent_days_ago=days_ago)
    return jid, eid


def test_check_replies_matches_by_in_reply_to(gmail, fake_imap):
    jid, eid = _sent_application()
    fake_imap({101: make_mail("Neha (Razorpay Talent) <neha@talent-razorpay.io>", "Re: SDE-1 Backend",
                              "Hi Koushik, can you share your availability for a quick call this week?",
                              in_reply_to="<app-1@gmail.com>")})
    res = mailer.check_replies()
    assert res == {"checked": 1, "new_replies": 1}
    r = fetchone("SELECT * FROM replies")
    assert r["email_id"] == eid and r["classification"] == "positive" and r["imap_uid"] == "inbox:101"
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "interview"


def test_check_replies_matches_by_references_chain(gmail, fake_imap):
    jid, _ = _sent_application()
    fake_imap({5: make_mail("hr@other.com", "Re: Re: SDE-1", "Sorry, the position has been filled.",
                            in_reply_to="<x@other.com>", references="<app-1@gmail.com> <x@other.com>")})
    mailer.check_replies()
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "rejected"


def test_check_replies_matches_by_exact_sender_case_insensitive(gmail, fake_imap):
    jid, _ = _sent_application(to="Priya.Sharma@PhonePe.com")
    fake_imap({9: make_mail("Priya Sharma <priya.sharma@phonepe.com>", "Your profile", "Thanks, forwarded to the team.")})
    mailer.check_replies()
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "replied"


def test_check_replies_domain_match_requires_job_related_content(gmail, fake_imap):
    jid, _ = _sent_application(to="careers@razorpay.com")
    fake_imap({
        1: make_mail("no-reply@razorpay.com", "Your OTP is 482913", "Use 482913 to log in to your Razorpay dashboard."),
        2: make_mail("talent@razorpay.com", "Your application for SDE-1", "Unfortunately we will not be moving forward."),
    })
    res = mailer.check_replies()
    assert res["new_replies"] == 1
    assert fetchone("SELECT imap_uid FROM replies")["imap_uid"] == "inbox:2"
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "rejected"


@pytest.mark.parametrize("free", ["gmail.com", "yahoo.co.in", "rediffmail.com"])
def test_check_replies_never_domain_matches_free_mail(gmail, fake_imap, free):
    _sent_application(to=f"startup.founder@{free}")
    fake_imap({1: make_mail(f"random.person@{free}", "Job opening for you", "Hi, we have an opening for interview")})
    assert mailer.check_replies()["new_replies"] == 0


def test_check_replies_ignores_mail_older_than_application(gmail, fake_imap):
    _sent_application(to="hr@acme.in", days_ago=1)
    fake_imap({1: make_mail("hr@acme.in", "We are hiring!", "Mass mail about our opening",
                            date="Mon, 02 Nov 2020 10:00:00 +0530")})
    assert mailer.check_replies()["new_replies"] == 0


def test_check_replies_skips_own_address(gmail, fake_imap):
    _sent_application(to="koushik.test@gmail.com")
    fake_imap({1: make_mail("koushik.test@gmail.com", "Fwd: application", "note to self about the interview")})
    assert mailer.check_replies()["new_replies"] == 0


def test_check_replies_bounce_from_mailer_daemon_marks_email_failed(gmail, fake_imap):
    jid, eid = _sent_application(to="hr@typo-acme.in", mid="<app-77@gmail.com>")
    bounce = make_mail("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification (Failure)",
                       "Address not found\n\nYour message wasn't delivered to hr@typo-acme.in\n\n"
                       "----- Original message -----\nMessage-ID: <app-77@gmail.com>\nSubject: SDE-1 Backend")
    fake_imap({44: bounce})
    assert mailer.check_replies()["new_replies"] == 1
    e = fetchone("SELECT status, error FROM emails WHERE id=?", eid)
    assert e == {"status": "failed", "error": "bounced"}
    assert fetchone("SELECT classification FROM replies")["classification"] == "bounce"


def test_check_replies_is_idempotent_and_auto_reply_keeps_status(gmail, fake_imap):
    jid, _ = _sent_application()
    imap = fake_imap({3: make_mail("careers@razorpay.com", "Thank you for applying", "We have received your application.",
                                   in_reply_to="<app-1@gmail.com>")})
    assert mailer.check_replies()["new_replies"] == 1
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "applied"
    n_fetches = len(imap.fetches)
    assert mailer.check_replies()["new_replies"] == 0
    assert len(imap.fetches) == n_fetches  # already-recorded uid is not fetched again
    assert len(fetchall("SELECT * FROM replies")) == 1


def test_check_replies_other_reply_does_not_undo_rejection(gmail, fake_imap):
    jid, _ = _sent_application(job_status="rejected")
    fake_imap({3: make_mail("careers@razorpay.com", "Re: SDE-1", "Sure, noted.", in_reply_to="<app-1@gmail.com>")})
    mailer.check_replies()
    assert fetchone("SELECT status FROM jobs WHERE id=?", jid)["status"] == "rejected"


def test_check_replies_without_config_or_sent_mail(gmail, fake_imap):
    assert mailer.check_replies() == {"checked": 0, "new_replies": 0}


def test_check_replies_not_configured():
    assert mailer.check_replies() == {"error": "gmail not configured"}


def test_fetch_alert_emails_sanitizes_sender_search_terms(gmail, fake_imap):
    import imaplib
    alert = make_mail("jobs@cutshort.io", "New jobs", "Backend Engineer at Plum, Bengaluru, 1-3 yrs, apply https://cutshort.io/job/1 now")
    imap = fake_imap({1: alert})
    real_uid = imap.uid

    def picky_uid(cmd, *args):
        if cmd == "search" and "bad-sender" in args[-1]:
            raise imaplib.IMAP4.error("SEARCH command error: BAD")
        return real_uid(cmd, *args)
    imap.uid = picky_uid
    settings = {"gmail_alert_senders": ['evil" OR ALL "', "bad-sender", "नौकरी", "", "cutshort"]}
    items = mailer.fetch_alert_emails(settings)
    assert len(items) == 1 and "Plum" in items[0]["text"]
    assert all(s.count('"') == 2 for s in imap.searches)
