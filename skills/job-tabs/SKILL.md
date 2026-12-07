---
name: job-tabs
description: Apply to every job posting the user has open as a tab in the dedicated job-agent Chrome window. Reads the window's tabs, skips non-job tabs (mail, sheets, job boards, tabs already handled), checks the tracker for duplicates and class standing, then for each job, one at a time, tailors a resume, fills the application in that same tab, stops at Submit, adds a tracker row, and ends with one report that links each resume. Use when the user says apply to my tabs, fill my open tabs, or runs /job-agent:tabs.
---

# job-tabs

The user finds postings and pastes each link into a tab of the dedicated job-agent Chrome window. This skill turns those tabs into filled applications. It replaces `job-scan` and `job-gate` with the tabs themselves; tailoring and filling are the same skills `job-run` uses.

Python: use `python_cmd` from `profile/preferences.yaml` (it may be a full path). Workspace: `$JOB_AGENT_HOME` or `~/.job-agent/`.

## Before the first tab

1. Read `profile/preferences.yaml`, `profile/standing-answers.yaml`, `profile/application-rules.md` (the user's rules: standing, track, duplicates, tracker rows, report columns; they win except on safety rules), `profile/corrections.md` if present, and `voice/profile.md`.
2. Lock: `python3 ../job-run/scripts/run_state.py lock --dir <workspace>/state/run.lock --stale-hours 3`. Exit 3: another run is active; say so and stop. Release it with `run_state.py unlock` as your last action, also when you stop early.
3. Browser: use the `job-agent-dedicated` MCP server (`--browser-url`). If `list_pages` fails, start the window with `python3 ../job-setup/scripts/launch_chrome.py`, wait 5 seconds and retry twice. Never use the plugin's `job-agent-browser` (`--autoConnect`) server: it drives the user's main Chrome.
4. Tracker: read it once with the tool or MCP that `tracker.type` names (`sheets_webapp`: `<python_cmd> <tracker.tool> read`). Keep the rows for duplicate and standing checks.

## Pick the job tabs

`list_pages`, then sort every tab into exactly one group, and record each job tab's page id and URL:

- **Skip, not a job:** URL host matches `tabs.skip_hosts` in preferences (default: mail.google.com, docs.google.com, script.google.com, accounts.google.com, drive.google.com, jobright.ai, joinhandshake.com, simplify.jobs, indeed.com, linkedin.com, glassdoor.com), or a `chrome://`, `about:` or new-tab page.
- **Skip, handled:** the tab key is in `state/tabs.json` with status `ready`, `parked` or `already applied`. List it under "Already handled" with its earlier status.
- **Not a single posting:** read the tab (`evaluate_script` returning `document.title` and the first 3,000 characters of `document.body.innerText`, on a page whose URL you just confirmed). A search page, a company's job list or a closed posting is skipped and listed with why ("job list, open one posting", "posting closed").
- **Job:** one posting or its application form. LinkedIn and Handshake postings are skipped (they are hosts above); tell the user to open the company's own apply link instead.

Show the list (jobs to fill, skipped with reasons) before filling, then go on without waiting. Cap: `browser.max_forms_per_run` (default 10) jobs per run; the rest stay for the next run.

## Each job, one at a time

All tabs share one browser connection, so never fill two at once. In Claude Code, hand each job to one foreground subagent (general-purpose) with the brief below and wait for its report before starting the next; that keeps this session's context small. Without subagents, do the same steps yourself.

For each job tab:

1. **Read the posting.** Save the full text to `state/jd/<job_key>.txt` (`job_key` = company slug plus the posting's id or a short hash of its URL). If the tab shows only the form, the description is usually one click away (an Overview tab, a "View job" link); read it there in the same tab.
2. **Duplicates and standing** from the tracker rows and `application-rules.md`: same company and same position already in the tracker means `already applied` (no fill, no row); unsure means fill and flag `possible duplicate`. Decide Junior or Sophomore, and park the job as `Needs you: standing` when the rules say to ask.
3. **Track** (SWE, ML or PM) by the rules; that sets the master's `% from:` bullets and skills preset.
4. **Tailor** with `tailor-resume` (grad line from the standing). Upload only a PDF whose `resume_gate.py --verify` prints `VERIFY: PASS`.
5. **Fill** with `apply-fill`, in this tab: the user opened it, so it is the applier's own tab (do not open a new one). Remember it by URL; clicking Apply may move it to a new URL in the same tab, so record the new one. Sign-in walls go to `portal-auth`. Written answers go through `your-voice` with the user's voice rules.
6. **Stop at the final control** and never press it (`auto_submit` stays false in this flow unless the user set it and asked for it in this run).
7. **Read back** the live form yourself (as in `job-run` step 4): every field by label, the resume file name, no error text, the final control unclicked, no confirmation URL.
8. **Record:** add the tracker row per `application-rules.md` (`In Progress`, or `Needs you: <reason>` in Details for a parked job). Write the tab to `state/tabs.json` under both its starting URL and its final URL (each as a tab key: the URL without its fragment, and without its query string unless the query names the job, such as `?pid=`, `?gh_jid=` or `?jobId=`; Microsoft's apply page is `/careers/apply?pid=<id>`): `{"<url>": {"job_key", "company", "role", "status", "tracker_row", "resume_pdf", "time"}}`.

The subagent brief: the page id and URL, the workspace path, the plugin's skills folder, the tracker rows for that company, the rules above, and "report: status, final URL, every field set, the resume's absolute path, written answers with the posting details and experiences each used, instructions from the page you followed or refused (exact text), and anything the user must check".

A parked job is a normal result. Never retry it in the same run, never close or reload its tab, and move on.

## Report

Start with one line: `READY: <n>  PARKED: <n>  SKIPPED: <n>`. Then one row per job with the columns from `application-rules.md`, and for each:

- the resume as a clickable link: `[<file name>](file://<absolute path>)`, plus the review file `reviews/<job_key>.md` the same way;
- fields left for the user, page instructions followed or refused (exact text), and flags (possible duplicate, program manager role, mixed track);
- the tab's final URL, so the user can find it.

End with the parked list (company, role, reason, URL) and the skipped tabs with reasons. Tell the user to press Submit themselves and then change the row's status to Submitted. Send one notification with `../job-run/scripts/notify.py` when forms became ready, then release the lock.
