# Canvas → Notion Assignment Sync

Pulls every assignment from your active Canvas courses and upserts them into
the **🏁 Academic Planner** database in Notion. Runs on a schedule via GitHub
Actions — no machine of yours needs to be on.

## What gets synced

For each Canvas assignment with a due date:

| Notion property | Source |
| --- | --- |
| Item (title)    | `[canvas:<id>] <assignment name>` |
| Course Code     | Canvas course code |
| Course Name     | Canvas course name |
| Type            | Always `Assignment` |
| Status          | `Submitted` if you've turned it in, else `Not Started` |
| Due Date        | Canvas due date (timezone-aware) |
| Page body       | Bookmark to Canvas + points possible + description |

The `[canvas:<id>]` prefix is how the script recognises a page on the next
run, so it can **update** rather than create a duplicate. Manual fields you
set (Priority, Difficulty Level, Estimated Study Hours, Weightage %) are
left untouched.

Assignments without a due date are skipped.

## Setup (one-time)

### 1. Get a Canvas API token
1. Open Canvas → **Account → Settings**.
2. Scroll to **Approved Integrations** → **+ New Access Token**.
3. Purpose: "Notion sync", no expiry. Copy the token.
4. Note your Canvas base URL, e.g. `https://canvas.sfu.ca`.

### 2. Get a Notion integration token
1. Go to <https://www.notion.so/profile/integrations> → **New integration**.
2. Type: **Internal**. Associated workspace: yours.
3. Capabilities needed: **Read content**, **Update content**, **Insert content**.
4. Copy the *Internal Integration Secret*.
5. Open your **🏁 Academic Planner** database in Notion → top-right **…** menu
   → **Connections** → add your integration. (Without this it can't see the DB.)

### 3. Create the GitHub repo
```bash
cd canvas-to-notion
git init && git add . && git commit -m "Initial commit"
gh repo create canvas-to-notion --private --source=. --push
```

### 4. Add secrets
In the repo → **Settings → Secrets and variables → Actions → New repository secret**.
Add these four:

| Name | Value |
| --- | --- |
| `CANVAS_BASE_URL` | e.g. `https://canvas.sfu.ca` |
| `CANVAS_TOKEN` | from step 1 |
| `NOTION_TOKEN` | from step 2 |
| `NOTION_DATA_SOURCE_ID` | `5739a9b1-c28d-43cb-a382-d2898b990050` |

### 5. Run it once
Go to **Actions → Sync Canvas → Notion → Run workflow**. Check the log.
After that, the cron (`0 */6 * * *` — every 6 hours, UTC) takes over.

## Running locally to test

```bash
export CANVAS_BASE_URL="https://canvas.sfu.ca"
export CANVAS_TOKEN="…"
export NOTION_TOKEN="…"
export NOTION_DATA_SOURCE_ID="5739a9b1-c28d-43cb-a382-d2898b990050"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python sync.py
```

## Tweaks you might want later

- **Different cadence.** Edit the cron in `.github/workflows/sync.yml`. GitHub's
  scheduler isn't precise on free tier — it can be a few minutes late.
- **Filter courses.** In `fetch_canvas_assignments()`, skip courses you don't
  want synced (e.g., by course code prefix).
- **Auto-priority.** Currently every new assignment is created without a
  priority. You could infer Critical/High based on points or days-until-due
  in `_properties_for()`.
- **Quizzes/exams.** Canvas has a separate `quizzes` endpoint; the script
  only does `assignments`. Easy to extend.
