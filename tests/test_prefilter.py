import pytest

from applykaro.prefilter import content_hash, find_emails, find_urls, job_signal, looks_like_job, normalize

REAL_POSTS = [
    """🚀 We're Hiring | Razorpay

Role: Backend Engineer (SDE-1)
Experience: 1-3 yrs
Location: Bengaluru (Hybrid)
Skills: Java, Spring Boot, Kafka, MySQL
CTC: 18-25 LPA

Interested candidates share your resume at careers@razorpay.com
Subject: SDE1 Backend - <Your Name>""",
    """Pine Labs is hiring Software Engineer - Payouts
Exp: 0-2 years | Noida / Bangalore
Apply: https://pinelabs.darwinbox.in/ms/candidate/careers/a6f1c2""",
    """Off Campus Drive 2025/2026 batch freshers
Company: Zepto
Role: SDE Intern (6 months), stipend 1L/month
Apply link 👉 https://forms.gle/AbCdEf123""",
    """Hi all, my team at PhonePe has an opening for a Golang developer, 2+ yrs.
DM me your CV or mail priya.sharma@phonepe.com for a referral""",
    """Walk-in drive for Python Developer | Hyderabad | 2-4 Yrs exp | Saturday 15th Nov
Venue: Hitech City. Carry your resume.""",
]

NOT_JOBS = [
    "Good morning everyone 🌞🙏",
    "😂😂😂 when the PR gets merged on Friday evening",
    "Join our telegram channel for daily updates: https://t.me/techjobsindia 🔥🔥",
    """🔥 Full Stack Developer Course 🔥 New batch starting Monday! Live classes + 100% placement assistance.
Become a developer in 6 months. Enroll now, limited seats, 40% off: https://learnwithxyz.com/fsd""",
    "",
    "   ",
    "Thanks for sharing!",
]


@pytest.mark.parametrize("text", REAL_POSTS)
def test_real_hiring_posts_look_like_jobs(text):
    assert looks_like_job(text)


@pytest.mark.parametrize("text", NOT_JOBS)
def test_noise_does_not_look_like_job(text):
    assert not looks_like_job(text)


def test_course_ad_with_real_apply_email_is_kept():
    # an edtech company hiring (with an email) is still a job, even if the post mentions courses
    text = ("Hiring Backend Developer at Scaler, 1-3 yrs, Bangalore. Our live classes platform serves 1M learners, "
            "100% placement assistance team. Send resume to talent@scaler.com")
    assert looks_like_job(text)


def test_job_signal_counts_distinct_keywords():
    assert job_signal("hiring hiring hiring") == 1
    assert job_signal("Hiring backend engineer, 2 yrs exp, CTC 20 LPA") >= 5


def test_find_emails_ignores_images_noreply_and_dedupes():
    text = """Send CV to HR@Acme.co.in or hr@acme.co.in.
    <img src="logo@2x.png"> banner@3x.webp icon@2x.svg
    From: jobalerts-noreply@linkedin.com, do-not-reply@naukri.com, someone@example.com
    Also: priya_k+jobs@startup.io."""
    assert find_emails(text) == ["hr@acme.co.in", "priya_k+jobs@startup.io"]


def test_find_emails_multiple_and_order():
    text = "Backend: be-hiring@cred.club | Frontend: fe.hiring@cred.club | general careers@cred.club"
    assert find_emails(text) == ["be-hiring@cred.club", "fe.hiring@cred.club", "careers@cred.club"]


def test_find_urls_strips_trailing_punctuation():
    text = "Apply: https://jobs.lever.co/acme/123. Also see (https://acme.com/careers), and https://acme.com/jd!"
    assert find_urls(text) == ["https://jobs.lever.co/acme/123", "https://acme.com/careers", "https://acme.com/jd"]


def test_content_hash_collapses_emoji_url_whitespace_variants():
    a = "🚀 Hiring SDE-1 at Razorpay!\nExp 1-3 yrs\nMail careers@razorpay.com\nhttps://t.me/jobsgroup1"
    b = "Hiring SDE-1 at Razorpay! 🔥🔥\n\n  Exp 1-3 yrs  \nMail careers@razorpay.com.\nhttps://bit.ly/xyz"
    assert content_hash(a) == content_hash(b)


def test_content_hash_ignores_forwarding_footer_and_handles():
    body = "Hiring Golang developer at Juspay, 2-4 yrs, Bangalore. Mail jobs@juspay.in"
    a = body + "\n\nJoin our telegram channel for more jobs @freshersjobsadda"
    b = body + "\nFollow @techuprise on Instagram and join the WhatsApp group"
    assert content_hash(a) == content_hash(b)


def test_content_hash_distinguishes_different_jobs():
    assert content_hash("Hiring SDE-1 at Razorpay, mail careers@razorpay.com") != \
        content_hash("Hiring SDE-2 at Razorpay, mail careers@razorpay.com")


def test_normalize_keeps_non_latin_text():
    # Hindi-only posts used to normalize to "" and all collapse into one hash
    a = "भर्ती: बैकएंड डेवलपर, बेंगलुरु"
    b = "भर्ती: फ्रंटएंड डेवलपर, पुणे"
    assert normalize(a) and content_hash(a) != content_hash(b)


def test_normalize_keeps_emails_and_dotted_words():
    n = normalize("Skills: Node.js, Next.js. Mail HR@Acme.co.in.")
    assert "node.js" in n and "hr@acme.co.in" in n and not n.endswith(".")


def test_very_long_post_hash_is_stable_and_bounded():
    long = "Hiring backend engineer. " * 2000
    assert content_hash(long) == content_hash(long + " extra tail that is beyond the hashed prefix")
    assert looks_like_job(long)


def test_one_line_posts_mentioning_whatsapp_are_not_blanked_into_one_hash():
    a = "Hiring Java dev 2 yrs Pune, share CV on WhatsApp 98765 43210"
    b = "Hiring React dev 1 yr Chennai, share CV on WhatsApp 91234 56789"
    assert normalize(a) and content_hash(a) != content_hash(b)
