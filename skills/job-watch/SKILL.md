---
name: job-watch
description: Find fresh, less-crowded internships straight from companies' own job feeds. Polls the public job-board APIs of about a thousand companies (Greenhouse, Lever, Ashby, SmartRecruiters), plus Kadoa's open quant-jobs data and Getro-powered VC portfolio boards (Lerer Hippeau, Primary, Greycroft, Tech:NYC), keeps internships that fit the user's tracks, terms and locations, ranks them NYC-first, freshest-first and off-the-big-lists-first, remembers what it already showed, and hands chosen jobs to job-tabs by opening them as tabs. Never applies. Use when the user says find new internships, watch for jobs, what's new, or runs /job-agent:watch.
---

# job-watch

The big GitHub lists and job boards show a posting hours or days after the company publishes it, and to everyone at once. This skill goes to the source: the job boards companies post on. A Python script does all fetching and filtering (no model tokens); you read only its short ranked report, help the user pick, and open the picks as tabs for `job-tabs`.

Python: use `python_cmd` from `profile/preferences.yaml` (it may be a full path). Workspace: `$JOB_AGENT_HOME` or `~/.job-agent/`. Script: `scripts/job_watch.py` in this skill's folder.

## Settings

The optional `watch:` block of `profile/preferences.yaml` (defaults in brackets):

- `tracks` [swe, ml, pm]: add `quant` for quant research and trading roles. Quant developer roles count as SWE.
- `terms` [the user's `target_terms`, else Summer 2027]: titles naming another year or season are dropped.
- `max_age_days` [21]: postings published earlier are dropped. Unknown dates are kept.
- `top` [25]: rows in each report.
- `sources` [simplify, vanshb03, kadoa, getro]: `simplify` and `vanshb03` build the watch list and the "crowded" set; `kadoa` and `getro` are extra feeds.
- `getro_boards` and `getro_queries`: VC portfolio boards and the searches run on each (Getro serves the first 20 results per search).
- `extra_companies`: job URLs of companies to always watch. `exclude_companies`: names to drop.

## Steps

1. **Tracker rows.** Write the user's tracker rows to a JSON file so the script can skip roles already applied to and learn companies from their links. With `tracker.type: sheets_webapp`: `<python_cmd> <tracker.tool> read > <workspace>/state/tracker-rows.txt`. Otherwise write a JSON list of `{"company", "position", "link"}` objects. Pass it as `--applied`.
2. **Sync** when `state/watch/companies.json` is missing, older than 7 days, or the user asks: `<python_cmd> scripts/job_watch.py sync --applied <rows>`. It reads the SimplifyJobs and vanshb03 data files (about 20,000 listings) and the Getro boards, keeps every company whose postings live on a supported board, and saves which jobs are on the big lists. About a minute.
3. **Poll:** `<python_cmd> scripts/job_watch.py poll --applied <rows>`. It checks every watched board and feed (about 80,000 postings in under two minutes), filters, ranks, and writes `state/watch/latest.md`, `new-<run>.md` and `new-<run>.json`. Only postings it has never shown count as new. The first poll is a baseline and shows everything that matches.
4. **Review the report with the user.** Show the top rows as the script ranked them. The score adds location (NYC 30, NYC area 22, remote 20, Boston 14, SF/Chicago 12, other big cities 10), freshness (up to 20, losing 1.5 a day), and niche (15 when the role is not on the big lists, plus 5 for VC-portfolio and early-program finds). Point out flags:
   - `generic engineering title`: the title says only "Engineering" (nuclear, satellite, project roles slip in). Check before opening.
   - `underclass/early program?`: a sophomore, explore or fellowship program. Standing rules in `application-rules.md` decide whether it fits.
   - `applied here before`: the company is in the tracker. The standing for that company comes from the tracker.
   - `mixed SWE/ML`, `program manager`, `co-op`, `remote, country unclear`.
   - A `?` age means the source gave no date.
   Then recommend a short list by the user's rules (track, standing, location) and ask which to open. Never decide for the user which jobs to apply to.
5. **Open the picks** in the dedicated job-agent Chrome window (the `job-agent-dedicated` MCP, `new_page`), one tab per job, at the link the report gives. Then `job_watch.py mark --key <url or key> --status opened` for each, and `--status skipped` for ones the user rejects, so they never come back. Tell the user to run `/job-agent:tabs`, which fills the open tabs and stops at Submit.
6. `job_watch.py show` lists earlier unhandled matches, best first. `job_watch.py add --url <job link>` watches one more company.

## Running it on a schedule

Polling needs no Claude session and no tokens, so it can run every few hours on its own. With `--notify` it sends one notification through `../job-run/scripts/notify.py` when new matches appear (notifications must be set up in `state/notify.json`). On macOS, a launchd job or a cron line such as:

```
0 */3 * * * <python_cmd> <plugin>/skills/job-watch/scripts/job_watch.py poll --quiet --notify --applied ~/.job-agent/state/tracker-rows.txt
```

Offer it; set it up only when the user asks. The user then opens `state/watch/latest.md` or runs `/job-agent:watch` to review.

## Rules

- Read only public, documented job-board endpoints (Greenhouse Job Board API, Lever Postings API, Ashby public posting API, SmartRecruiters Posting API), open data files (Kadoa's MIT-licensed jobs file, the GitHub lists' data files) and public pages (Getro boards' first page of search results), at a polite rate. No logins, no private APIs, no LinkedIn.
- Workday, iCIMS and other systems without a public documented feed are not polled; their jobs appear only through Kadoa, Getro or the big lists.
- This skill never applies, never fills a form and never adds tracker rows. Filling is `job-tabs`; tracking happens there.
- Location, term and track filters are keyword rules on titles and locations. They miss some and admit some; the user's review in step 4 is the real filter.
