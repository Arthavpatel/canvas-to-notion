
from __future__ import annotations

import html
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Iterable

import requests

CANVAS_BASE_URL = os.environ["CANVAS_BASE_URL"].rstrip("/")
CANVAS_TOKEN = os.environ["CANVAS_TOKEN"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATA_SOURCE_ID = os.environ.get(
    "NOTION_DATA_SOURCE_ID", "5739a9b1-c28d-43cb-a382-d2898b990050"
)

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"

CANVAS_HEADERS = {"Authorization": f"Bearer {CANVAS_TOKEN}"}
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": NOTION_VERSION,
    "Content-Type": "application/json",
}


@dataclass
class CanvasAssignment:
    id: int
    name: str
    course_code: str
    course_name: str
    due_at: str | None
    description_text: str
    points_possible: float | None
    submitted: bool
    html_url: str


def _canvas_get_paginated(path, params=None):
    url = f"{CANVAS_BASE_URL}/api/v1/{path.lstrip('/')}"
    params = {**(params or {}), "per_page": 100}
    out = []
    while url:
        r = requests.get(url, headers=CANVAS_HEADERS, params=params, timeout=30)
        r.raise_for_status()
        out.extend(r.json())
        url = _next_link(r.headers.get("Link", ""))
        params = None
    return out


def _next_link(link_header):
    for part in link_header.split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def _strip_html(s):
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p>", "\n\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def fetch_canvas_assignments():
    print("Fetching active Canvas courses...")
    courses = _canvas_get_paginated(
        "courses",
        {"enrollment_state": "active", "include[]": "term"},
    )
    results = []
    for c in courses:
        cid = c["id"]
        name = c.get("name", "")
        code = c.get("course_code", "")
        print(f"  - {code} - {name}")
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
    print(f"Collected {len(results)} assignments across {len(courses)} courses.")
    return results


CANVAS_TAG_RE = re.compile(r"\[canvas:(\d+)\]")


def _notion_request(method, path, **kwargs):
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


def load_existing_notion_pages():
    print("Scanning Notion database for previously-synced pages...")
    out = {}
    payload = {"page_size": 100}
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
    print(f"Found {len(out)} existing Canvas-linked pages.")
    return out


def _status_for(a):
    return "Submitted" if a.submitted else "Not Started"


def _properties_for(a):
    title = f"[canvas:{a.id}] {a.name}"
    props = {
        "Item": {"title": [{"text": {"content": title[:200]}}]},
        "Course Code": {"rich_text": [{"text": {"content": a.course_code}}]},
        "Course Name": {"rich_text": [{"text": {"content": a.course_name}}]},
        "Type": {"select": {"name": "Assignment"}},
        "Status": {"status": {"name": _status_for(a)}},
    }
    if a.due_at:
        props["Due Date"] = {"date": {"start": a.due_at}}
    return props


def _children_for(a):
    children = []
    if a.html_url:
        children.append({
            "object": "block",
            "type": "bookmark",
            "bookmark": {"url": a.html_url},
        })
    if a.points_possible is not None:
        children.append({
            "object": "block",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"text": {"content": f"Points possible: {a.points_possible}"}}]
            },
        })
    if a.description_text:
        for chunk in _chunks(a.description_text, 1900):
            children.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"text": {"content": chunk}}]},
            })
    return children


def _chunks(s, n):
    for i in range(0, len(s), n):
        yield s[i : i + n]


def create_notion_page(a):
    body = {
        "parent": {"type": "data_source_id", "data_source_id": NOTION_DATA_SOURCE_ID},
        "properties": _properties_for(a),
        "children": _children_for(a),
    }
    _notion_request("POST", "/pages", json=body)


def update_notion_page(page_id, a):
    props = _properties_for(a)
    safe_props = {
        k: props[k]
        for k in ("Item", "Course Code", "Course Name", "Status", "Due Date")
        if k in props
    }
    _notion_request("PATCH", f"/pages/{page_id}", json={"properties": safe_props})


def main():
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
            print(f"  ~ {a.course_code}: {a.name}")
        else:
            create_notion_page(a)
            created += 1
            print(f"  + {a.course_code}: {a.name}")

    print(f"\nDone. created={created}  updated={updated}  skipped_no_due={skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
