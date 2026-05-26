"""
Canvas → Notion Assignment Sync

Fetches all assignments (with due dates) from your active Canvas courses and
upserts them into the 🏁 Academic Planner database in Notion.

- Idempotent: re-running won't create duplicates. We match on a Canvas
  assignment ID stored in the page title prefix `[canvas:<id>]`.
- If a page already exists, only Status/Due Date/Course fields are refreshed
  (your manual edits to Priority, Difficulty, Hours, etc. are preserved).
"""

from __future__ import annotations

import html
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

import requests

# --------------------------------------------------------------------------- #
#  Config (from environment variables — set as GitHub Actions secrets)         #
# --------------------------------------------------------------------------- #

CANVAS_BASE_URL = os.environ["CANVAS_BASE_URL"].rstrip("/")  # e.g. https://canvas.sfu.ca
CANVAS_TOKEN = os.environ["CANVAS_TOKEN"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATA_SOURCE_ID = os.environ.get(
    "NOTION_DATA_SOURCE_ID", "5739a9b1-c28d-43cb-a382-d2898b990050"
)

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

CANVAS_HEADERS = {"Authorization": f"Bearer {CANVAS_TOKEN}"}
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": NOTION_VERSION,
    "Content-Type": "application/json",
}

# --------------------------------------------------------------------------- #
#  Canvas                                                                      #
# --------------------------------------------------------------------------- #

@dataclass
class CanvasAssignment:
    id: int
    name: str
    course_code: str
    course_name: str
    due_at: str | None        # ISO-8601 with timezone, or None
    description_text: str     # plaintext, stripped of HTML
    points_possible: float | None
    submitted: bool
    html_url: str


def _canvas_get_paginated(path: str, params: dict | None = None) -> list[dict]:
    """Walk Canvas API pagination using the Link header."""
    url = f"{CANVAS_BASE_URL}/api/v1/{path.lstrip('/')}"
    params = {**(params or {}), "per_page": 100}
    out: list[dict] = []
    while url:
        r = requests.get(url, headers=CANVAS_HEADERS, params=params, timeout=30)
        r.raise_for_status()
        out.extend(r.json())
        # subsequent pages: Canvas returns a full URL in the Link header
        url = _next_link(r.headers.get("Link", ""))
        params = None
    return out


def _next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def _strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p>", "\n\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def fetch_canvas_assignments() -> list[CanvasAssignment]:
    print("→ Fetching active Canvas courses…")
    courses = _canvas_get_paginated(
        "courses",
        {"enrollment_state": "active", "include[]": "term"},
    )

    results: list[CanvasAssignment] = []
    for c in courses:
        cid = c["id"]
        name = c.get("name", "")
        code = c.get("course_code", "")
        print(f"  · {code} — {name}")
        assignments = _canvas_get_paginated(
            f"courses/{cid}/assignments",
            {"include[]": "submission", "order_by": "due_at"},
        )
        for a in assignments:
            submission = a.get("submission") or {}
            results.append(
                CanvasAssignment(
                    id=a["id"],
                    name=a.get("name", "Untitled"),
                    course_code=code,
                    course_name=name,
                    due_at=a.get("due_at"),
                    description_text=_strip_html(a.get("description")),
                    points_possible=a.get("points_possible"),
                    submitted=bool(submission.get("submitted_at")),
                    html_url=a.get("html_url", ""),
                )
            )
    print(f"→ Collected {len(results)} assignments across {len(courses)} courses.")
    return results

# --------------------------------------------------------------------------- #
#  Notion                                                                      #
# --------------------------------------------------------------------------- #

CANVAS_TAG_RE = re.compile(r"\[canvas:(\d+)\]")


def _notion_request(method: str, path: str, **kwargs) -> dict:
    for attempt in range(5):
        r = requests.request(
            method, f"{NOTION_API}{path}", headers=NOTION_HEADERS, timeout=30, **kwargs
        )
        if r.status_code == 429:
            wait = int(r.headers.get("Retry-After", "1"))
            print(f"  rate-limited, sleeping {wait}s")
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Notion {method} {path} failed after retries")


def load_existing_notion_pages() -> dict[int, str]:
    """Return {canvas_id: notion_page_id} for every page already synced."""
    print("→ Scanning Notion database for previously-synced pages…")
    out: dict[int, str] = {}
    payload: dict = {"page_size": 100}
    while True:
        data = _notion_request(
            "POST", f"/data_sources/{NOTION_DATA_SOURCE_ID}/query", json=payload
        )
        for page in data["results"]:
            title_prop = next(
                (p for p in page["properties"].values() if p["type"] == "title"),
                None,
            )
            if not title_prop:
                continue
            title_text = "".join(t["plain_text"] for t in title_prop["title"])
            m = CANVAS_TAG_RE.search(title_text)
            if m:
                out[int(m.group(1))] = page["id"]
        if not data.get("has_more"):
            break
        payload["start_cursor"] = data["next_cursor"]
    print(f"→ Found {len(out)} existing Canvas-linked pages.")
    return out


def _status_for(a: CanvasAssignment) -> str:
    if a.submitted:
        return "Submitted"
    if a.due_at and datetime.fromisoformat(a.due_at.replace("Z", "+00:00")) < datetime.now().astimezone():
        return "Not Started"  # overdue and unsubmitted — leave for you to triage
    return "Not Started"


def _properties_for(a: CanvasAssignment) -> dict:
    title = f"[canvas:{a.id}] {a.name}"
    props: dict = {
        "Item": {"title": [{"text": {"content": title[:200]}}]},
        "Course Code": {"rich_text": [{"text": {"content": a.course_code}}]},
        "Course Name": {"rich_text": [{"text": {"content": a.course_name}}]},
        "Type": {"select": {"name": "Assignment"}},
        "Status": {"status": {"name": _status_for(a)}},
    }
    if a.due_at:
        props["Due Date"] = {"date": {"start": a.due_at}}
    if a.points_possible is not None:
        # Store points as Weightage % only if it looks like a percentage (<= 100)
        # Otherwise stash in Estimated Study Hours? No — leave Weightage blank
        # and let user fill course-relative weights manually.
        pass
    return props


def _children_for(a: CanvasAssignment) -> list[dict]:
    children: list[dict] = [
        {
            "object": "block",
            "type": "bookmark",
            "bookmark": {"url": a.html_url} if a.html_url else None,
        }
    ] if a.html_url else []

    if a.points_possible is not None:
        children.append({
            "object": "block",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"text": {"content": f"Points possible: {a.points_possible}"}}]
            },
        })

    if a.description_text:
        # Notion limits a single rich_text to 2000 chars — chunk it.
        for chunk in _chunks(a.description_text, 1900):
            children.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"text": {"content": chunk}}]},
            })

    return children


def _chunks(s: str, n: int) -> Iterable[str]:
    for i in range(0, len(s), n):
        yield s[i : i + n]


def create_notion_page(a: CanvasAssignment) -> None:
    body = {
        "parent": {"data_source_id": NOTION_DATA_SOURCE_ID},
        "properties": _properties_for(a),
        "children": _children_for(a),
    }
    _notion_request("POST", "/pages", json=body)


def update_notion_page(page_id: str, a: CanvasAssignment) -> None:
    # Only refresh the volatile fields so we don't clobber manual edits.
    props = _properties_for(a)
    safe_props = {
        k: props[k]
        for k in ("Item", "Course Code", "Course Name", "Status", "Due Date")
        if k in props
    }
    _notion_request("PATCH", f"/pages/{page_id}", json={"properties": safe_props})

# --------------------------------------------------------------------------- #
#  Main                                                                        #
# --------------------------------------------------------------------------- #

def main() -> int:
    assignments = fetch_canvas_assignments()
    existing = load_existing_notion_pages()

    created = updated = skipped = 0
    for a in assignments:
        if not a.due_at:
            skipped += 1
            continue
        if a.id in existing:
            update_notion_page(existing[a.id], a)
            updated += 1
            print(f"  ↻ {a.course_code}: {a.name}")
        else:
            create_notion_page(a)
            created += 1
            print(f"  + {a.course_code}: {a.name}")

    print(f"\n✔ Done. created={created}  updated={updated}  skipped_no_due={skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
