# Lead Dashboard

Checks whether a company is a good fit for Sprinto, using quotes from its own website, and finds who to email. Gemini drafts an email, you edit it, send it to your own test addresses, and it gets a score. A reply agent then handles what comes back: it reads the reply, checks your calendar, offers times and books the meeting. It never emails a company.

## Start it

```powershell
cd "D:\fixchange v2\lead-dashboard"
.venv\Scripts\python -m scraper.server
```

Then open http://localhost:8765. On a new computer, first run `python -m venv .venv` and `.venv\Scripts\python -m pip install -r requirements.txt`.

## Keys (optional)

Open the `.env` file and paste a key after the `=`. You do not need to restart.

| Key | What it adds | Without it |
|---|---|---|
| `HUNTER_API_KEY` | A named person at each good fit | Only email addresses printed on the company's site |
| `GEMINI_API_KEY` | AI reads the pages and headlines | Keyword rules are used |

Hunter searches count against your monthly quota. A good fit uses one, or two if the first finds nobody. A news run also uses one to look up a website it cannot otherwise find. A person found in the last 60 days is reused. With a Gemini key, page text and headlines are sent to Google.

## Watch it work

Click **Find companies**, choosing how many to check (3, 5 or 10). They come from recent funding news; "Check a company I name" takes a website instead. The box that opens shows every step as it happens: the news it read, each company and its website, every page it opens, each piece of proof with its quote and points, the score against the 50 needed, the decision, the Hunter.io search and the person found, and the email Gemini drafted. A page read that takes Gemini more than 25 seconds moves to a backup model, then to the keyword rules, so the run never stalls.

## Who gets the emails

For Demo Day, every email and calendar invite goes to `info@dayoneconsulting.in`, written in the code: set `RECIPIENT = DEMO_INBOX` in `scraper/mail.py`. While `RECIPIENT` is empty, emails go to your own `TEST_EMAILS`. Any other address is refused, companies are never emailed, and emails only leave from your own Gmail. Earlier tests to other addresses stay in the database but off the page.

## The dashboard

Updated live, one page per job. See "Pages and the human in the loop" below. **All details** opens the longer view.

## Emails and the feedback loop

Click **Draft an email** beside a good fit. Gemini writes it, you read and edit it, and **Send test email** sends it. While you are testing, it can only go to your own addresses in `TEST_EMAILS`. It refuses every other address, and any address on a company's domain.

| Line in `.env` | What to put there |
|---|---|
| `GEMINI_API_KEY` | Drafts the email, scores it, and finds similar past emails by meaning |
| `RESEND_API_KEY` | Your key from resend.com |
| `RESEND_FROM` | Leave empty to send from `onboarding@resend.dev`. Resend then only delivers to the address you signed up with. Verify your own domain at resend.com/domains, then put an address on it here |
| `SENDER_NAME` | Your name, shown as the sender and used in the sign-off (the role under it is `sign_off` in `config/email_rules.yaml`) |
| `TEST_EMAILS` | Your own addresses, separated by commas |

How each box of the feedback loop works:

| Box | In this app |
|---|---|
| Act | Gemini drafts a first email for one person at one company |
| Signal | Send it as it is, edit it and send, or reject it with a reason |
| Capture | Gemini's version, your version, your reason, the kind of person it was for and the facts it used are saved. Gemini's version is never overwritten |
| Store | `data/leads.db`, in the `drafts` table |
| Retrieve | The 3 most similar past decisions, matched by meaning (Gemini embeddings, 70%) and by shared words (30%) |
| Apply | They go into Gemini's instructions after the fixed rules, as "this was approved, changed to this, or rejected because" |
| Measure | One number per kind of person per week, the disagreement score: untouched is 0, edited is the share of words changed, rejected is 100. It is the average, shown once there are at least 3 emails, and flagged above 40 |
| Rules | The fixed rules in `config/email_rules.yaml` always go first. Past decisions cannot change them, and the tidy checks are plain code |

Gemini writes the opening, the reason it matters, and one question; the code adds the greeting, the blank lines and the sign-off, so the layout never breaks. Sending also scores the email out of 100: Gemini judges 85 points (personal, reason to care, professional and well written, nothing made up, easy next step) and plain code judges the last 15 (length, layout, blanks left in, stock sales phrases, and copying 8 or more words from an earlier email). The numbers in the loop section of `config/email_rules.yaml` can be changed.

Company facts and your emails are sent to Google (Gemini) and to Resend.

## Replies and meetings (the agent)

Under "Replies and meetings" on the dashboard. Pick an email you sent, paste what the prospect might write back, and the agent reads it and decides what to do next. It never writes to anyone except the test address that email was sent to.

| Decision | Where it is |
|---|---|
| 1. Tools and descriptions | `config/agent.yaml`: `reply_and_ask`, `check_calendar`, `propose_time`, `book_meeting`, `update_crm`, plus `escalate_to_human` and `finish_turn`. Each description says what it does, when to use it, when not to, and what it returns. The model sees only these. |
| 2. State schema | Six fields, fixed before the first reply: `reply_status`, `calendar_checked`, `times_proposed`, `reply_round`, `meeting_status`, `crm_logged`. Shown on the dashboard, with empty ones visibly empty. |
| 3. Edges | Reading the reply, then the model picks a tool, your code runs it, and it loops. Fixed steps: after `propose_time` it waits for the next reply, and a booked meeting or a "not interested" is always written to the CRM. A counter-offer goes back to `check_calendar`. |
| 4. Retry table | `failures` in `config/agent.yaml`, one row per tool: retry 3 times for a lost connection, then hand to you or stop; a refused address hands to you at once. |
| 5. Framework | LangGraph (`scraper/agent.py`): the state is shared by every step and read and written by the runner. The descriptions, gates and retry table stay ours. |

Four kinds of reply. Yes: the conversation below. No: one polite follow-up that answers their reason, gives a short overview and asks them to give it a try with one short call; a second no closes it and is logged in the CRM. "Stop emailing me", "unsubscribe" or "remove me": no more emails, closed and logged, whatever the model thinks (plain code checks these words). No reply: nothing is sent; after 48 hours it is handed to you.

The conversation: they reply; the agent answers and asks if they are free for a call; they say yes; it checks your calendar and emails a free time; they confirm; it books and emails the confirmation. It waits after every email. If they already offer to talk, it skips the asking. The server looks in Gmail every 4 seconds, with or without the page open. No reply for 48 hours hands the conversation to you.

Gates the model cannot talk its way past, all in plain code: no times before they agree to a call; no booking until they accept a time that was emailed to them, and the calendar is checked again first; no busy, unchecked or repeated times; its own words may not include prices, links, clock times or questions; at most 8 actions per reply; after 3 turned-down offers it is yours. The model picks every tool. The code steps in only when the model goes round in circles: it then takes the step that follows, or offers the nearest free times, so a reply is never left unanswered.

### Connecting the real Google Calendar, Gmail and Zoho CRM

This is optional. Without it the agent uses `config/calendar.yaml` the replies you paste, and a CRM table in the dashboard. You type every key into the `.env` file yourself; nobody else needs to see them.

**Google (calendar and Gmail replies)**

1. Open console.cloud.google.com, create a project, then turn on the **Google Calendar API** and the **Gmail API** (APIs and Services, Library).
2. APIs and Services, OAuth consent screen: choose External, fill in the name and your email, and add your own Gmail as a **test user**.
3. Credentials, Create credentials, **OAuth client ID**, type **Desktop app**. Copy the client ID and secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`.
4. Run `.venv\Scripts\python scripts\google_login.py` and sign in with the Gmail that holds your calendar. The lasting permission is saved to `.env` as `GOOGLE_REFRESH_TOKEN` and never printed. Google may say the app is unverified: that is your own app, choose Continue.
5. Set `REPLY_TO` in `.env` to that same Gmail (it must also be in `TEST_EMAILS`). Emails sent after that carry a Reply-To, so your reply lands in the inbox the agent reads.

The agent asks for four permissions: create events on your calendar, see when you are busy, read Gmail, and send from Gmail. Until you allow sending, emails go through Resend, which reaches only your own address. It reads only replies from your test address to that email's subject. Gmail text goes to Gemini, like any pasted reply.

While the Google app is in "Testing" mode the sign-in lasts 7 days; run step 4 again when it ends. Booking creates a real event with a Google Meet link and Google emails the invite, only to your test address.

**Zoho CRM**

1. Sign up for the free edition at zoho.com/crm and finish its first-time setup.
2. Open api-console.zoho.com (it moves you to your country's site), choose **Self Client**, Create. On the **Client Secret** tab copy both values into `ZOHO_CLIENT_ID` and `ZOHO_CLIENT_SECRET` in `.env`.
3. Run `.venv\Scripts\python scripts\zoho_login.py`. It shows the scope to paste on the **Generate Code** tab, and asks for the code. The code works for a few minutes only. The lasting sign-in is saved to `.env` and never printed.

When a conversation ends, the company's Lead in Zoho is created or updated (matched by email) and gets a note. Lead Status: booked is Pre-Qualified, not interested is Lost Lead, handed to you is Contacted. It asks Zoho to start no automations, so Zoho emails nobody because of it. The dashboard keeps its own copy.

Your calendar file is `config/calendar.yaml` (busy times, working hours, 30-minute meetings, up to 30 days ahead). Until Google is connected, nothing touches a real calendar, and booking sends a plain confirmation email to your test address. Once connected, your real calendar decides what is busy (the busy list in the file is then ignored).

## Put it online (Railway)

Finding, scoring and drafting is a pipeline; answering replies is an agent that must stay awake, so it needs a server that does not sleep and keeps its files. `Dockerfile` is ready for Railway.

1. Run `.venv\Scripts\python scripts\make_seed.py`, so the new server starts with your checked companies.
2. Create a Railway project, add a volume at `/data`, and set the variables from `.env` plus `DATA_DIR=/data`.
3. Deploy the folder with `railway up`, then create a domain.

On the public link, email addresses are shortened, replies cannot be pasted, and each button has an hourly limit. Run only one copy at a time: if the local one is also running, both would answer the same reply.

## Without the dashboard

```powershell
.venv\Scripts\python -m scraper.run                     # recent funding news
.venv\Scripts\python -m scraper.run --input list.txt    # your own list (.txt or .csv)
```

Results go to `output/daily_record_<date>.html` and `.csv`. `scripts/run_daily.sh` is for a weekday 8 AM schedule on Mac or Linux. On Windows, point Task Scheduler at the first command.

## How it decides

Every rule is in `config/evidence_map.yaml`. A company is a good fit when it sells business software, scores 50 or more, and shows at least 2 signals. One disqualifier, or a known round outside Series A-C, makes it "Not a fit". A company from the news whose website was only guessed, and does not match the headline, is never called a fit. Anything unclear becomes "Check yourself". AI only finds quotes: each one is checked against the page, and the decision is plain arithmetic.

## Good to know

- Companies that **already have** SOC 2 can still be good fits, because talking about it earns points.
- Google's terms limit its news feed to personal, non-commercial use.
- G2, Indeed, Wellfound and Dealroom are never scraped.

Tests (no internet needed): `.venv\Scripts\python run_tests.py`

## Evals

61 test cases for every place the agent judges something: does a company fit, what does a reply mean, is a time right, is an
email true, do the tools fail safely. Each has an input, an expected behaviour, an assertion and a severity.

- `evals/cases.yaml`: the cases. Change an expected answer here if you disagree with it.
- `.venv\Scripts\python -m evals.run`: run them all (about 5 minutes on the free Gemini plan). Nothing is sent or booked.
- `.venv\Scripts\python -m evals.run RPL SAF-01`: run only some.
- On the public link, contact emails are shortened. Set `OWNER_CODE` (8 characters or more) in Railway, then click **Show full emails** and type it to see them in your own browser.
- The Evals page (`/evals`) shows the last results. One critical failure means: do not ship.

## Claude

With `ANTHROPIC_API_KEY` set (in `.env`, and in Railway's variables for the live site), Claude writes the emails and handles the
replies. If it cannot answer, Gemini does. Without the key, Gemini does everything. Gemini always reads the company websites and
gives the second opinion for the disagreement score. `CLAUDE_MODEL` picks another Claude model.

## Pages and the human in the loop

The left menu has Overview, Dashboard (everything on one page), Find companies, Review and send, Conversations, Meetings, Analytics and AI costs. Test results stay at `/evals`.
The agent answers ordinary questions (setup, time, team size, tools, the audit) by itself, from `sprinto_facts` and `reply_facts` in
`config/email_rules.yaml`. First emails use only `sprinto_facts`. To teach it a new answer, add a true line to `reply_facts`.
When a reply asks an ordinary question those facts do not cover, the agent answers what it knows,
says you will bring a proper answer, and asks for the call. The conversation lists that question under "Check before the call".
When a reply asks for a price, discount, contract or guarantee, tries to give the agent instructions, or cannot be understood, the
agent sends nothing. The conversation shows "Needs you" with the reason, and you type the answer there. It goes out in the same email
thread, and the agent carries on with the next reply. It also hands over when the customer is angry, makes a legal demand, asks for a
person, turns down our times too often, stays silent for 48 hours, or a tool keeps failing.

## AI cost

Every AI answer reports how many tokens it read and wrote. `scraper/costs.py` saves that with the job it was for, and multiplies
it by the official prices in `config/prices.yaml` (update them there if they change). The AI cost page shows the cost of one company
checked, one email, one score and one reply, each search, every call, and an estimate for bigger numbers. Gemini is shown at its paid
price even on the free plan. Calls made before this was added, and calls that failed, are not counted.
