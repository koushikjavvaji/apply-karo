import zipfile

from applykaro import config
from applykaro.extract import ingest
from applykaro.sources import whatsapp
from applykaro.sources.whatsapp import from_paste, parse_export

NNBSP = " "  # Android 13+ puts a narrow no-break space before am/pm
LRM = "‎"

ANDROID = f"""12/11/26, 9:01 am - Messages and calls are end-to-end encrypted. No one outside of this chat, not even WhatsApp, can read or listen to them. Tap to learn more.
12/11/26, 9:02 am - Rahul joined using this group's invite link
12/11/26, 9:15 am - Priya HR: 🚀 Hiring Backend Engineer at Razorpay
Exp: 1-3 yrs | Bengaluru
Mail resume to careers@razorpay.com
12/11/26, 9:20{NNBSP}pm - +91 98765 43210: <Media omitted>
12/11/26, 9:21{NNBSP}pm - Amit: Good morning all 🙏
13/11/26, 10:05 am - Amit left
13/11/26, 10:30 am - Sneha: Zepto is hiring SDE-1 (0-2 yrs), apply https://zepto.darwinbox.in/jobs/123
"""


def test_android_basic_multiline_and_system_lines():
    out = parse_export(ANDROID, "Jobs BLR")
    texts = [o["text"] for o in out]
    assert texts[0].startswith("🚀 Hiring Backend Engineer at Razorpay")
    assert "careers@razorpay.com" in texts[0] and "Exp: 1-3 yrs" in texts[0]  # continuation lines kept
    assert not any("end-to-end" in t or "joined" in t or "Media omitted" in t for t in texts)
    assert "Good morning all 🙏" in texts
    assert texts[-1].startswith("Zepto is hiring")
    assert all(o["source"] == "whatsapp" and o["channel"] == "Jobs BLR" for o in out)
    assert out[0]["posted_at"] == "2026-11-12T09:15:00"
    assert out[-1]["posted_at"] == "2026-11-13T10:30:00"


def test_android_pm_with_narrow_nbsp_and_24h():
    text = (f"12/11/26, 9:15{NNBSP}pm - Priya: Hiring Java developer, 2 yrs, Pune, mail hr@acme.in\n"
            "12/11/26, 21:16 - Priya: Hiring Golang developer, 3 yrs, Remote, mail hr@acme.in\n")
    out = parse_export(text, "g")
    assert [o["posted_at"] for o in out] == ["2026-11-12T21:15:00", "2026-11-12T21:16:00"]


def test_ios_format_with_lrm_and_seconds():
    text = (f"{LRM}[12/11/26, 9:15:32 PM] Jobs Group: {LRM}Messages and calls are end-to-end encrypted.\n"
            f"[12/11/26, 9:16:01 PM] Jobs Group: {LRM}Rahul added Priya\n"
            f"[12/11/26, 9:17:45 PM] Priya: Hiring SDE-2 at CRED\nExp 3-5 yrs\nmail jobs@cred.club\n"
            f"[12/11/26, 9:18:00 PM] Priya: {LRM}image omitted\n")
    out = parse_export(text, "Jobs Group")
    assert len(out) == 1
    assert out[0]["text"] == "Hiring SDE-2 at CRED\nExp 3-5 yrs\nmail jobs@cred.club"
    assert out[0]["posted_at"] == "2026-11-12T21:17:45"


def test_locale_variants_dots_am_pm_and_dash_dates():
    text = ("12.11.26, 21:15 - Ravi: Hiring frontend engineer React 2 yrs, mail a@b.in\n"
            "12/11/2026, 9:15 a.m. - Ravi: Hiring backend engineer Java 2 yrs, mail a@b.in\n"
            "12-11-26, 9:15 p. m. - Ravi: Hiring data engineer Spark 2 yrs, mail a@b.in\n")
    out = parse_export(text, "g")
    assert [o["posted_at"] for o in out] == ["2026-11-12T21:15:00", "2026-11-12T09:15:00", "2026-11-12T21:15:00"]


def test_us_month_first_export_is_detected_for_the_whole_file():
    # 11/13/26 can only be month-first, so 11/12/26 in the same file is Nov 12 (not 11 Dec)
    text = ("11/12/26, 9:15 PM - A: Hiring SDE at Swiggy, 1-3 yrs, mail x@swiggy.in\n"
            "11/13/26, 9:15 PM - A: Hiring SDE at Zomato, 1-3 yrs, mail y@zomato.com\n")
    out = parse_export(text, "g")
    assert [o["posted_at"][:10] for o in out] == ["2026-11-12", "2026-11-13"]


def test_indian_day_first_default():
    out = parse_export("05/11/26, 10:00 am - A: Hiring SDE at Swiggy, 1-3 yrs, mail x@swiggy.in\n", "g")
    assert out[0]["posted_at"][:10] == "2026-11-05"


def test_bom_and_bidi_marks_around_phone_number_sender():
    text = "﻿12/11/26, 9:15 am - ‪+91 98765 43210‬: Hiring Python developer, 2 yrs, mail hr@x.in\n"
    out = parse_export(text, "g")
    assert len(out) == 1 and out[0]["text"].startswith("Hiring Python developer")


def test_message_with_empty_first_line_is_kept():
    text = "12/11/26, 9:15 am - Priya:\nHiring Backend Engineer at Groww\n1-3 yrs, mail hr@groww.in\n"
    out = parse_export(text, "g")
    assert len(out) == 1 and out[0]["text"].startswith("Hiring Backend Engineer at Groww")


def test_short_job_post_with_word_added_is_not_dropped_as_system_noise():
    text = "12/11/26, 9:15 am - Priya: New roles added: SDE-1 backend, 1-2 yrs exp, mail hr@meesho.com\n"
    assert len(parse_export(text, "g")) == 1


def test_edited_marker_and_deleted_message_removed():
    text = ("12/11/26, 9:15 am - A: Hiring SDE-1 at Meesho, 0-2 yrs, mail hr@meesho.com <This message was edited>\n"
            "12/11/26, 9:16 am - B: This message was deleted\n")
    out = parse_export(text, "g")
    assert len(out) == 1 and "edited" not in out[0]["text"]


def test_subject_change_with_colon_is_system_line():
    text = '12/11/26, 9:15 am - Rahul changed the subject from "Jobs" to "Jobs: BLR"\n'
    assert parse_export(text, "g") == []


def test_reimport_is_idempotent():
    a = parse_export(ANDROID, "Jobs BLR")
    b = parse_export(ANDROID, "Jobs BLR")
    assert [x["source_ref"] for x in a] == [x["source_ref"] for x in b]
    assert len({x["source_ref"] for x in a}) == len(a)
    r1 = ingest(a)
    r2 = ingest(b)
    assert r1["new"] >= 2
    assert r2 == {"new": 0, "dup": 0, "skipped": 0}


def test_longer_reexport_keeps_old_refs_even_if_date_order_becomes_known():
    first = "11/12/26, 9:15 PM - A: Hiring SDE at Swiggy, 1-3 yrs, mail x@swiggy.in\n"
    later = first + "11/13/26, 9:15 PM - A: Hiring SDE at Zomato, 1-3 yrs, mail y@zomato.com\n"
    assert parse_export(first, "g")[0]["source_ref"] == parse_export(later, "g")[0]["source_ref"]


def test_fetch_reads_txt_and_zip_exports(tmp_path):
    (config.WHATSAPP_DIR / "WhatsApp Chat with Jobs BLR.txt").write_text(ANDROID, encoding="utf-8")
    zpath = config.WHATSAPP_DIR / "WhatsApp Chat - Referral Hub.zip"
    ios = "[12/11/26, 9:17:45 PM] Priya: Hiring SDE-2 at CRED, 3-5 yrs, mail jobs@cred.club\n"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("_chat.txt", "﻿" + ios)
        z.writestr("__MACOSX/._chat.txt", "garbage")
        z.writestr("00000012-PHOTO-2026-11-12.jpg", b"\xff\xd8")
    items = whatsapp.fetch()
    channels = {i["channel"] for i in items}
    assert channels == {"Jobs BLR", "Referral Hub"}
    assert any("CRED" in i["text"] for i in items)


def test_redownloaded_file_maps_to_same_chat():
    from pathlib import Path
    assert whatsapp._chat_name(Path("WhatsApp Chat with Jobs BLR (1).txt")) == "Jobs BLR"
    assert whatsapp._chat_name(Path("WhatsApp Chat - Jobs BLR.zip")) == "Jobs BLR"


def test_fetch_survives_corrupt_zip(capsys):
    (config.WHATSAPP_DIR / "broken.zip").write_bytes(b"not a zip")
    assert whatsapp.fetch() == []
    assert "could not read broken.zip" in capsys.readouterr().out


def test_from_paste_with_separators():
    text = """Hiring Backend Engineer at Razorpay, 1-3 yrs, Bengaluru. Mail careers@razorpay.com with your resume.
---
Pine Labs hiring SDE-1 Payouts, 0-2 years, Noida. Apply https://pinelabs.darwinbox.in/jobs/42 today please.
   -----
Zepto SDE Intern, 2026 batch, stipend 1L/month. Apply https://forms.gle/AbCdEf123 before Friday."""
    items = from_paste(text, "pasted")
    assert len(items) == 3
    assert all(i["source"] == "manual" and i["source_ref"].startswith("mn:") for i in items)
    assert items[1]["text"].startswith("Pine Labs")


def test_from_paste_single_post_and_decorative_divider_not_split():
    text = """🚀 HIRING 🚀
-----
Company: Groww | Role: Backend Engineer | Exp: 1-3 yrs | Location: Bengaluru
Send resume: hr@groww.in"""
    items = from_paste(text)
    assert len(items) == 1
    assert "HIRING" in items[0]["text"] and "hr@groww.in" in items[0]["text"]


def test_from_paste_whatsapp_snippet_is_marked_manual():
    items = from_paste("12/11/26, 9:15 am - Priya: Hiring SDE at Groww, 1-3 yrs, mail hr@groww.in", "my paste")
    assert len(items) == 1 and items[0]["source"] == "manual" and items[0]["channel"] == "my paste"


def test_from_paste_same_text_twice_is_not_reingested():
    text = "Hiring SDE-1 at Swiggy, 1-3 yrs, Bengaluru, mail tech-hiring@swiggy.in. Java/Go."
    assert ingest(from_paste(text))["new"] == 1
    assert ingest(from_paste(text)) == {"new": 0, "dup": 0, "skipped": 0}


def test_from_paste_separator_at_start_and_end():
    text = "---\nHiring SDE-1 at Swiggy, 1-3 yrs, Bengaluru, mail tech-hiring@swiggy.in. Java/Go.\n---\n"
    items = from_paste(text)
    assert len(items) == 1 and not items[0]["text"].startswith("-")


def test_very_long_multiline_message_and_emoji_only_message():
    long_body = "\n".join(f"{i}. Hiring role {i} at Company{i}, 1-3 yrs, mail hr{i}@company{i}.in" for i in range(300))
    text = f"12/11/26, 9:15 am - Admin: 🔥 Mega job digest 🔥\n{long_body}\n12/11/26, 9:16 am - Amit: 👍👍\n"
    out = parse_export(text, "g")
    assert len(out) == 2 and out[0]["text"].count("\n") == 300 and out[1]["text"] == "👍👍"
