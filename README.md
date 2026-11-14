# Apply Karo

**A job closer, not a job finder.** Job posts reach you every day through Telegram groups, WhatsApp groups, LinkedIn job alerts and recruiter posts. Most of them never get a reply from you, because writing a good email for each one takes too long. Apply Karo fixes that:

1. **Collects** posts from your Telegram job groups, LinkedIn/Naukri job-alert emails in Gmail, WhatsApp chat exports and anything you paste.
2. **Extracts** each opening (company, role, experience, apply email or link) with Claude, and merges duplicates that were forwarded to five groups.
3. **Scores fit** (0-100) against *your* resume, and picks today's top 10.
4. **Drafts a short, specific email** for each top job that accepts applications by email, using real proof points from your resume.
5. **Writes a referral kit** for each top job that only has an apply link: a LinkedIn connection note, a referral message, a cover note for the application form, and "find people at this company" links. Referred candidates get shortlisted far more often than portal applicants.
6. **You review and send** from a local dashboard. Your resume is attached automatically and the mail goes out from your own Gmail. (Optional: turn on **auto-send** for top-fit email jobs.)
7. **Tracks replies**, moves jobs to *Interview* / *Rejected*, and drafts a polite follow-up after 5 days of silence, sent in the same Gmail thread.

Everything runs on your Mac. There is no server and no account, and nobody else sees your data.

---

## 5-minute setup

You need macOS, [uv](https://docs.astral.sh/uv/) and either the [Claude Code](https://claude.com/claude-code) CLI (logged in, which uses your Claude subscription) **or** an `ANTHROPIC_API_KEY`.

```bash
cd ~/Projects/applyJobs     # keep it OUT of ~/Documents, ~/Desktop, ~/Downloads (see below)
uv sync

# 1. Your resume: a text PDF (not a scan), named resume.pdf, in this folder
cp ~/Downloads/My_Resume.pdf ./resume.pdf
uv run applykaro profile          # reads it and shows the profile Claude built (check it!)

# 2. Gmail: sending + reading job alerts + reply tracking
uv run applykaro gmail-setup
```

`gmail-setup` asks for an **app password**, not your normal password:

1. Turn on 2-Step Verification: <https://myaccount.google.com/signinoptions/twosv>
2. Create an app password: <https://myaccount.google.com/apppasswords> (name it `applykaro`). Google shows 16 letters, which you paste in.
3. Make sure IMAP is on: Gmail → Settings → *Forwarding and POP/IMAP* → *Enable IMAP*.

```bash
# 3. Telegram (optional but recommended): official API, read-only
uv run applykaro telegram-login
```

`telegram-login` walks you through getting an `api_id` / `api_hash` at <https://my.telegram.org> → *API development tools*. Telegram then sends you a login code, and Apply Karo scans your groups and channels and auto-selects the ones that post jobs. You can change the selection later in **Setup**.

```bash
# 4. Run every evening at 21:15 automatically (runs on wake if the Mac was asleep)
uv run applykaro install-schedule            # or: --time 20:30

# 5. Open the dashboard
uv run applykaro serve --open                # http://127.0.0.1:8765
```

Check everything with `uv run applykaro doctor`.

> **Why not `~/Documents`?** macOS privacy protection blocks background jobs from reading `~/Documents`, `~/Desktop` and `~/Downloads`, so the 21:15 run would fail silently (exit code 78). Keep the project in a normal folder such as `~/Projects/applyJobs`. A symlink from the old place is fine for your own `cd`.

## Daily workflow (15 minutes)

1. **21:15**: the scheduled run collects, extracts, scores and drafts. Nothing is sent automatically unless you turned on auto-send.
2. **Open the dashboard** (`uv run applykaro serve --open`). **Today** shows your best open jobs (at most 10) by fit, with the reasons and any red flags. It refills as you apply or hide, and a clearly better new job replaces the weakest untouched one.
3. **Email jobs:** open the email, **change one line so it sounds like you**, and **Send**. The send button always asks you to confirm first.
4. **Link jobs:** click **🤝 Referral kit**. Use the 🔎 links to find 1-2 engineers at the company, send the connection note (📋 Copy), then the referral message once they accept. Apply on **Apply link** (the cover note fits the form's "why you" box), then **Mark applied**.
5. Not interested? **Not for me** hides the job and discards its draft.
6. **Drafts** shows follow-ups that are due (5 days without a reply). Send them. Most candidates never follow up, so this is your edge.
7. **Pipeline** shows who replied. **Insights** shows which pitch angle and which source actually get replies. Act on it: add a line in *Setup → Notes for the email writer*.

Keyboard shortcuts on Today and Drafts: `j`/`k` move, `e` opens the email, `s` sends (asks first), `o` opens the apply link, `x` hides, `a` marks applied, `Enter` opens details, `/` searches, `r` runs now, `1`-`7` switch tabs, `?` shows the full list. While editing an email, `⌘/Ctrl+Enter` sends it.

Sending is capped at 40 emails a day, and Apply Karo refuses to mail the same address twice for the same job. Ten good applications a day beat a hundred lazy ones.

### Auto-send (optional, off by default)

*Setup → Auto-send* lets each daily run send the best **email** applications without your click. Guardrails: only fit ≥ 80 (adjustable), at most 5 per day (adjustable), never a second application to a company you've already applied to, never a job with red flags (fees, suspicious), resume always attached, and follow-ups always wait for you. Every auto-send is listed in the run log. Portal/link jobs are **never** auto-applied: bots on LinkedIn/Wellfound get accounts restricted, so those get a referral kit instead.

## ⚡ One-click "Send to Apply Karo" (any website)

For LinkedIn recruiter posts, productbased.in, Wellfound, Naukri, company career pages, anything:

1. Open **Add posts** in the dashboard, show your bookmarks bar (⌘⇧B) and **drag the 📥 Apply Karo button onto it**.
2. On any page, **select the job post text** (or select nothing to send the whole page) and click the bookmark.
3. A small window shows exactly what will be added. Edit if you like, click **Add**. It's extracted, scored and drafted within a minute.

It only sends what you're looking at, only to your own local dashboard, and only after you click **Add**. No scraping, no bots, no account risk. Keep `uv run applykaro serve` running while you browse, or let it run in the background from login with `uv run applykaro install-schedule --with-dashboard` (`uninstall-schedule` removes both).

## LinkedIn: the safe way

LinkedIn bans scraping and automation, and accounts do get restricted for it. **Apply Karo never logs into LinkedIn and never scrapes it.** Instead:

- **Job alerts.** On LinkedIn Jobs, search "Software Engineer" (or AI Engineer, Backend…), filter to your location and experience, then turn on **Set alert** with *daily, email*. Apply Karo reads those emails from Gmail on every run. Naukri, Instahyre, Wellfound and Cutshort alerts work the same way.
- **Recruiter bell notifications.** Many recruiters post "we're hiring, send CV to xyz@company.com". Follow them and ring the 🔔 on their profile so their posts reach your notifications.
- **One click.** See a good post? Select it and click the **📥 Apply Karo** bookmark (see above). Or copy it into **Add posts → Paste posts**. You can paste several at once, separated by a line containing `---`. It's processed immediately.

## WhatsApp groups

WhatsApp has no safe API for groups, so use its built-in export:

1. On your phone, open the group → tap the group name (or ⋮ on Android) → **Export chat** → **Without media**.
2. AirDrop or save the `.zip`/`.txt` to your Mac.
3. In the dashboard, open **Add posts → WhatsApp export**, choose the file, and click **Upload & process**. Alternatively, drop the file into `inbox/whatsapp/` and it's picked up on the next run.

Exporting the same group again next week is fine, because messages already seen are skipped.

## Privacy and security

- **All local.** Your jobs, emails and replies live in `data/applykaro.db` (SQLite). Your Telegram session is `data/telegram.session`.
- **Secrets** (Gmail app password, Telegram api_hash, optional API key) live only in `.env` in this folder, which is git-ignored. Delete the app password at <https://myaccount.google.com/apppasswords> any time to revoke access.
- **Read-only where possible.** Telegram is only read (never posts or marks anything read). Gmail is read with `BODY.PEEK`, so nothing gets marked as read, and mail is only sent when you click **Send**.
- **What Claude sees:** job post text and your resume profile, sent through the Claude CLI under your own subscription (or your API key).
- **Dashboard hardening:** it binds to `127.0.0.1` only, rejects requests whose `Host` isn't localhost (DNS-rebinding protection), requires a custom header on every API call and checks `Origin` (so a malicious website can't trigger sends through your browser), and can't be framed (no clickjacking). It also renders all post text escaped, makes only `http(s)` links clickable, and size-checks and sanitizes uploads.

## Costs

- **Sorting is cheap:** extraction and scoring use **Haiku**, in batches of about 10 posts per call. A day of 300 posts is about 30 small calls.
- **Writing is careful:** only the **top 10** jobs get **Opus**: an email for email jobs, a referral kit for link jobs. Follow-ups use Haiku.
- If you use the `claude` CLI, it all counts against your Claude subscription and you get no separate bill. With `ANTHROPIC_API_KEY` set, you pay per token, typically a few cents a day.
- You can change the models in *Setup* (fast: haiku/sonnet, smart: opus/sonnet).

## Commands

| Command | What it does |
|---|---|
| `uv run applykaro serve --open` | Dashboard on http://127.0.0.1:8765 |
| `uv run applykaro run` | Run the pipeline now (`--sources whatsapp,gmail`, `--no-draft`) |
| `uv run applykaro doctor` | Show what's configured and what's missing |
| `uv run applykaro profile` | Rebuild your profile from `resume.pdf` |
| `uv run applykaro check-replies` | Check Gmail for replies now |
| `uv run applykaro gmail-setup` / `telegram-login` | One-time setup |
| `uv run applykaro install-schedule [--time HH:MM]` / `uninstall-schedule` | Daily launchd job |

## Troubleshooting

- **"Gmail login failed"**: use an *app password* (not your Google password), make sure 2-Step Verification is on, and that IMAP is enabled. Workspace accounts may need the admin to allow app passwords.
- **Scheduled run didn't happen**: if `launchctl list com.applykaro.daily` shows `LastExitStatus = 19968` (exit 78) and the logs are empty, the project is inside `~/Documents`/`~/Desktop`/`~/Downloads`, which macOS blocks for background jobs: move it to e.g. `~/Projects/applyJobs` and run `install-schedule` again. Otherwise check `logs/daily.log` and `logs/daily.err.log`. Run `launchctl list | grep applykaro` to confirm the job is loaded. Re-run `install-schedule` after moving the folder or reinstalling `uv`/`claude`, because their paths are baked into the job.
- **"`claude` CLI not found"** in scheduled runs: run `which claude`, then `uv run applykaro install-schedule` again. It records that folder in the job's PATH. Or set `ANTHROPIC_API_KEY` in `.env`.
- **Telegram "session expired"** or a chat is skipped: run `uv run applykaro telegram-login` again. If Telegram rate-limits you (FloodWait), Apply Karo waits up to 2 minutes, skips that chat otherwise, and catches up the next day.
- **"Another Apply Karo run is in progress"**: the scheduled run and a dashboard run can't overlap. Wait for the first one to finish.
- **Profile looks wrong / "could not read text"**: your PDF is probably a scanned image. Export a text PDF from Google Docs or Word, then run `uv run applykaro profile`.
- **A post wasn't picked up**: paste it into **Add posts**. Pasted posts skip the keyword pre-filter. Posts whose extraction failed are retried once in the next run.
- **Dashboard says "bad Host header"**: open it as `http://127.0.0.1:8765` or `http://localhost:8765`, not via your machine's network name.
- **📥 bookmark says "Couldn't add"**: the dashboard isn't running. Start `uv run applykaro serve` and click the bookmark again. If you changed the port, drag the button from *Add posts* again.
- **Port in use**: `uv run applykaro serve --port 8766`.
