#!/usr/bin/env python3
# Copyright (C) 2026 Kjetil Rohde Jakobsen
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only GTD queue, bucket, stats, and stuck-project reader for org-mcp.

Parses org agenda files directly on disk (no Emacs call required for reads):
  inbox.org, agenda.org, notes.org, someday.org, projects/*.org, daily/*.org

Never writes org files. All mutations go through org-mcp's serialized Emacs tools.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import time
from pathlib import Path

OPEN = ("NEXT", "TODO", "WAITING", "SOMEDAY")
ALL_KW = OPEN + ("DONE", "CANCELLED")

HEAD_RE = re.compile(
    r"^(\*+)\s+(?:(%s)\s+)?(?:\[#([A-Z])\]\s+)?(.*?)(?:\s+(:[\w@#%%:]+:))?\s*$" % "|".join(ALL_KW)
)
PLAN_RE = {k: re.compile(k + r":\s*<(\d{4}-\d{2}-\d{2})([^>]*)>") for k in ("SCHEDULED", "DEADLINE")}
CLOSED_RE = re.compile(r"CLOSED:\s*\[(\d{4}-\d{2}-\d{2})(?:\s+[A-Za-z]{2,3})?(?:\s+(\d{2}:\d{2}))?[^\]]*\]")
HEADING_START = re.compile(r"^\*+\s")
PROP_RE = re.compile(r"^\s*:([A-Za-z_]+):\s*(.*?)\s*$")
DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
STATE_LOG_RE = re.compile(r'- State "(\w+)"\s+from "?\w*"?\s+\[(\d{4}-\d{2}-\d{2})(?:\s+[A-Za-z]{2,3})?(?:\s+(\d{2}:\d{2}))?')
PR_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
FILETAGS_RE = re.compile(r"^#\+filetags:\s*(.*)$", re.I | re.M)
HANDOFF_RE = re.compile(r"^\s*Handoff:\s*(.+)$", re.M)
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

BUCKETS = {
    "deadline": (1, "Deadline overdue or within 7 days"),
    "stale": (2, "Scheduled in the past, still open"),
    "waiting": (3, "Waiting for someone, over 7 days"),
    "decide": (4, "Waiting on a decision from you"),
    "inbox": (5, "Inbox, not yet clarified"),
    "next": (6, "NEXT action, no date"),
    "todo": (7, "TODO in a project, no date"),
    "backlog": (8, "Engineering backlog item"),
    "someday": (9, "Someday / maybe"),
    "handoff": (10, "Handed off to a repo backlog"),
    "future": (11, "Scheduled for later (deferred)"),
    "done": (12, "Done (unarchived)"),
}

MODE_BUCKETS = {
    "triage": {"deadline", "stale", "waiting", "decide", "inbox", "next", "todo"},
    "today": {"deadline", "stale", "decide", "next", "waiting"},
    "inbox": {"inbox", "decide"},
    "stale": {"stale"},
    "deadlines": {"deadline"},
    "waiting": {"waiting"},
    "decide": {"decide"},
    "next": {"next"},
    "backlog": {"backlog"},
    "someday": {"someday"},
    "handoff": {"handoff"},
    # `all` also hides deferred TODO/NEXT items (see select()); `future` lists them
    "all": set(BUCKETS),
    "future": set(BUCKETS),
    "project": set(BUCKETS) - {"future"},
}

# Deferred items follow Emacs's own org-agenda settings, so the acp-mobile
# board hides what C-c a t hides: org-agenda-todo-ignore-scheduled,
# org-agenda-todo-ignore-deadlines and org-deadline-warning-days, read live
# via emacsclient. Defaults = what Emacs.org sets. GTD_AGENDA_IGNORE=
# "<sched> <deadlines> <warn-days>" overrides (tests).
AGENDA_DEFAULT = ("future", "far", 14)
AGENDA_TTL = 300  # seconds; the HTTP server is long-running
_AGENDA_EVAL = ('(format "%S %S %S" org-agenda-todo-ignore-scheduled '
                'org-agenda-todo-ignore-deadlines org-deadline-warning-days)')
_agenda_cache: tuple[float, tuple] | None = None


def _parse_ignore(text: str) -> tuple | None:
    parts = text.strip().strip('"').split()
    if len(parts) != 3:
        return None
    vals: list = []
    for p in parts:
        try:
            vals.append(int(p))
        except ValueError:
            vals.append(p.lstrip("'"))
    return tuple(vals) if isinstance(vals[2], int) else None


def agenda_ignore() -> tuple:
    """(ignore-scheduled, ignore-deadlines, deadline-warning-days) as Emacs has them."""
    global _agenda_cache
    override = os.environ.get("GTD_AGENDA_IGNORE")
    if override is not None:
        return _parse_ignore(override) or AGENDA_DEFAULT
    now = time.monotonic()
    if _agenda_cache and now - _agenda_cache[0] < AGENDA_TTL:
        return _agenda_cache[1]
    try:
        res = subprocess.run(["emacsclient", "--eval", _AGENDA_EVAL],
                             capture_output=True, text=True, timeout=5)
        got = _parse_ignore(res.stdout) if res.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        got = None
    _agenda_cache = (now, got or AGENDA_DEFAULT)
    return _agenda_cache[1]


def _ignored_ahead(d: dt.date | None, rule, warn: int, today: dt.date) -> bool:
    """True if org's ignore RULE hides date D because it lies ahead. Only the
    'later' side is mirrored; past/near rules never hide anything here."""
    if d is None:
        return False
    days = (d - today).days
    if rule == "far":
        return days > warn
    if isinstance(rule, int):
        return rule > 0 and days >= rule
    if rule in ("future", "all", "t"):
        return days > 0
    return False  # nil, past, near


def deferred(sched: dt.date | None, dead: dt.date | None, today: dt.date) -> bool:
    """Hidden until relevant, the way C-c a t hides it. Scheduled-in-the-future
    is always deferred (the behaviour before the Emacs settings existed), so an
    Emacs without them never makes the board show more."""
    if sched and sched > today:
        return True
    s_rule, d_rule, warn = agenda_ignore()
    return _ignored_ahead(sched, s_rule, warn, today) or _ignored_ahead(dead, d_rule, warn, today)


def default_notes_dir() -> Path:
    return Path(os.environ.get("GTD_NOTES") or os.environ.get("ORG_MCP_NOTES_DIR") or (Path.home() / "Notes"))


def default_cards_dir() -> Path:
    return Path(os.environ.get("GTD_CARDS_DIR") or (Path.home() / ".local/state/gtd/cards"))


def parse_date(s: str | None) -> dt.date | None:
    if not s:
        return None
    try:
        return dt.date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def agenda_files(notes: Path) -> list[Path]:
    files = [notes / f for f in ("inbox.org", "agenda.org", "notes.org", "someday.org")]
    if (notes / "projects").is_dir():
        files += sorted((notes / "projects").glob("*.org"))
    if (notes / "daily").is_dir():
        files += sorted((notes / "daily").glob("*.org"))
    return [f for f in files if f.is_file()]


def bucket_of(it: dict, sched: dt.date | None, dead: dt.date | None, today: dt.date) -> str:
    tags, st = it["tags"], it["state"]
    if st == "DONE":
        return "done"
    if it.get("handoff") and st == "SOMEDAY":
        return "handoff"
    if dead and dead <= today + dt.timedelta(days=7):
        return "deadline"
    if st == "SOMEDAY":
        return "someday"
    if sched and sched < today:
        return "stale"
    if it.get("deferred"):
        return "future"
    if st == "WAITING":
        since = parse_date(it["state_since"]) or parse_date(it["created"])
        return "waiting" if (since is None or (today - since).days > 7) else "future"
    if "@decide" in tags:
        return "decide"
    if "backlog" in tags:
        return "backlog"
    if it["rel"] == "inbox.org" or "inbox" in it["own_tags"]:
        return "inbox"
    if st == "NEXT":
        return "next"
    return "todo"


def sort_key(it: dict, sched: dt.date | None, dead: dt.date | None) -> tuple:
    b = BUCKETS[it["bucket"]][0]
    if it["bucket"] == "deadline" and dead is not None:
        return (b, dead.toordinal())
    if it["bucket"] == "stale" and sched is not None:
        return (b, sched.toordinal())
    age = it["age_days"]
    return (b, -(age if age is not None else -1))


def build_item(
    notes: Path,
    path: Path,
    lineno: int,
    kw: str,
    prio: str | None,
    title: str,
    tags: list[str],
    inh_tags: list[str],
    parent_path: list[str],
    body_lines: list[str],
    today: dt.date,
) -> dict:
    props: dict[str, str] = {}
    sched = dead = repeat = None
    closed: dt.date | None = None
    closed_at: str | None = None
    text_lines: list[str] = []
    logbook: list[str] = []
    in_drawer: str | None = None
    for ln in body_lines:
        s = ln.strip()
        cm = CLOSED_RE.search(ln)
        if cm:
            cd = parse_date(cm.group(1))
            if cd:
                closed = cd
                closed_at = f"{cm.group(1)} {cm.group(2)}" if cm.group(2) else cm.group(1)
        for k, rx in PLAN_RE.items():
            pm = rx.search(ln)
            if pm:
                d = parse_date(pm.group(1))
                rep = re.search(r"[.+]?\+\d+[dwmy]", pm.group(2))
                if k == "SCHEDULED":
                    sched = d
                else:
                    dead = d
                if rep:
                    repeat = rep.group(0)
        if s in (":PROPERTIES:", ":LOGBOOK:"):
            in_drawer = s
            continue
        if s == ":END:" and in_drawer:
            in_drawer = None
            continue
        if in_drawer == ":PROPERTIES:":
            pm = PROP_RE.match(ln)
            if pm:
                props[pm.group(1).upper()] = pm.group(2)
            continue
        if in_drawer == ":LOGBOOK:":
            logbook.append(s)
            continue
        if s.startswith(("SCHEDULED:", "DEADLINE:", "CLOSED:")):
            continue
        text_lines.append(ln)

    body = "\n".join(text_lines).strip()
    all_tags = sorted(set(tags + inh_tags))
    created = None
    for k in ("CREATED", "ACTIVATED"):
        if k in props:
            dm = DATE_RE.search(props[k])
            if dm:
                created = parse_date(dm.group(1))
                break
    if created is None:
        dates = [d for d in (parse_date(x) for x in DATE_RE.findall(body)) if d and d <= today]
        created = min(dates) if dates else None

    state_since = None
    for ln in logbook:
        lm = STATE_LOG_RE.search(ln)
        if lm and lm.group(1) == kw:
            d = parse_date(lm.group(2))
            if d and (state_since is None or d > state_since):
                state_since = d
            if kw == "DONE" and closed is None and d:
                ts = f"{lm.group(2)} {lm.group(3)}" if lm.group(3) else lm.group(2)
                if closed_at is None or ts > closed_at:
                    closed = d
                    closed_at = ts

    rel = str(path.relative_to(notes))
    hm = HANDOFF_RE.search(body)
    waiting_days = None
    if kw == "WAITING":
        w_ref = state_since or created
        waiting_days = max(0, (today - w_ref).days) if w_ref else None

    item = {
        "key": props.get("ID") or f"{rel}::{title.strip()}",
        "id": props.get("ID"),
        "file": str(path),
        "rel": rel,
        "line": lineno,
        "state": kw,
        "priority": prio,
        "title": title.strip(),
        "tags": all_tags,
        "own_tags": tags,
        "outline": parent_path,
        "scheduled": sched.isoformat() if sched else None,
        "deadline": dead.isoformat() if dead else None,
        "closed": closed.isoformat() if closed else None,
        "closed_at": closed_at,
        "repeat": repeat,
        "created": created.isoformat() if created else None,
        "age_days": (today - created).days if created else None,
        "state_since": state_since.isoformat() if state_since else None,
        "waiting_days": waiting_days,
        "prs": sorted({f"{r}#{p}" for r, p in PR_RE.findall(body)}),
        "body": body,
        "body_chars": len(body),
        "handoff": hm.group(1).strip() if hm else None,
        # scheduled ahead or a far deadline: hidden from C-c a t until relevant
        "deferred": kw != "DONE" and not (sched and sched <= today) and deferred(sched, dead, today),
    }
    item["bucket"] = bucket_of(item, sched, dead, today)
    item["bucket_label"] = BUCKETS[item["bucket"]][1]
    item["sort"] = sort_key(item, sched, dead)
    return item


def parse_file(
    notes: Path,
    path: Path,
    today: dt.date,
    *,
    states: tuple[str, ...] = OPEN,
) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    filetags: list[str] = []
    for ln in lines[:40]:
        m = FILETAGS_RE.match(ln)
        if m:
            filetags = [t for t in re.split(r"[:\s]+", m.group(1)) if t]
    stack: list[tuple[int, str, list[str], bool]] = []
    out: list[dict] = []
    i, n = 0, len(lines)
    while i < n:
        m = HEAD_RE.match(lines[i])
        if not m:
            i += 1
            continue
        level = len(m.group(1))
        kw, prio, title, tagstr = m.group(2), m.group(3), m.group(4), m.group(5)
        tags = [t for t in (tagstr or "").split(":") if t]
        while stack and stack[-1][0] >= level:
            stack.pop()
        archived = (
            "ARCHIVE" in tags
            or (level == 1 and title.strip() == "Archive")
            or any(s[3] for s in stack)
        )
        parent_path = [s[1] for s in stack]
        inherited = [t for s in stack for t in s[2] if t != "project"]
        stack.append((level, title, tags, archived))
        j = i + 1
        while j < n and not HEADING_START.match(lines[j]):
            j += 1
        body_lines = lines[i + 1 : j]
        if kw in states and not archived:
            out.append(
                build_item(
                    notes, path, i + 1, kw, prio, title, tags,
                    sorted(set(filetags + inherited)), parent_path, body_lines, today,
                )
            )
        i = j if j > i else i + 1
    return out


def collect(notes: Path, today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    items: list[dict] = []
    for f in agenda_files(notes):
        items.extend(parse_file(notes, f, today))
    items.sort(key=lambda x: x["sort"])
    return items


def collect_done(notes: Path, today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    items: list[dict] = []
    for f in agenda_files(notes):
        items.extend(parse_file(notes, f, today, states=("DONE",)))
    items.sort(key=lambda x: (x.get("closed_at") or "", x["rel"], x["line"]), reverse=True)
    return items


def select(items: list[dict], mode: str, flt: str | None = None) -> list[dict]:
    if mode not in MODE_BUCKETS:
        raise ValueError(f"unknown mode {mode!r}; use one of: {', '.join(MODE_BUCKETS)}")
    out = [i for i in items if i["bucket"] in MODE_BUCKETS[mode]]
    if mode == "all":
        # like C-c a t: deferred TODO/NEXT wait for their date; WAITING and
        # SOMEDAY stay complete, like the Waiting For and Someday views
        out = [i for i in out if not (i.get("deferred") and i["state"] in ("TODO", "NEXT"))]
    elif mode == "future":
        out = [i for i in out if i.get("deferred")]
    if mode == "inbox":
        out = [i for i in out if i["rel"] == "inbox.org" or "inbox" in i["own_tags"]]
    if flt:
        f = flt.lower().lstrip(":@")
        out = [
            i for i in out
            if f in [t.lower().lstrip("@") for t in i["tags"]]
            or f == Path(i["rel"]).stem.lower()
            or f in i["title"].lower()
        ]
    elif mode == "project":
        raise ValueError("mode 'project' requires filter")
    return out


def counts(items: list[dict]) -> dict[str, int]:
    c: dict[str, int] = {}
    for i in items:
        c[i["bucket"]] = c.get(i["bucket"], 0) + 1
    return {b: c[b] for b in sorted(c, key=lambda b: BUCKETS[b][0])}


def _load_ai_card(cards_dir: Path | None, item_id: str | None) -> dict | None:
    if not cards_dir or not item_id or not UUID_RE.match(item_id):
        return None
    p = cards_dir / f"{item_id}.json"
    if not p.is_file() or p.is_symlink():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("options"), list):
            return data
    except (OSError, ValueError):
        return None
    return None


def detail(item: dict, body_max: int = 2500, cards_dir: Path | None = None) -> dict:
    d = {k: v for k, v in item.items() if k != "sort"}
    if body_max > 0 and len(d["body"]) > body_max:
        d["body"] = (
            d["body"][:body_max]
            + f"\n…[{len(item['body']) - body_max} more chars; read {item['rel']}:{item['line']}]"
        )
    card = _load_ai_card(cards_dir, d.get("id"))
    if card is not None:
        d["ai_card"] = card
    return d


def stuck_projects(notes: Path, today: dt.date | None = None, body_max: int = 600) -> list[dict]:
    today = today or dt.date.today()
    proj_dir = notes / "projects"
    if not proj_dir.is_dir():
        return []
    res: list[dict] = []
    for f in sorted(proj_dir.glob("*.org")):
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ft = FILETAGS_RE.search("\n".join(txt.splitlines()[:40]))
        ftags = ft.group(1) if ft else ""
        if ":hold:" in ftags or not re.search(r"^\*+ .*:project:", txt, re.M):
            continue
        its = parse_file(notes, f, today)
        if not any(i["state"] == "NEXT" for i in its):
            rel = str(f.relative_to(notes))
            res.append({
                "file": str(f),
                "rel": rel,
                "name": f.stem,
                "open": len(its),
                "todo_titles": [i["title"] for i in its[:5]],
                "items": [detail(i, body_max=body_max) for i in its if i["state"] == "TODO"][:10],
            })
    return res


def sync_age_seconds(notes: Path) -> int | None:
    for rel in (".git/FETCH_HEAD", ".git/HEAD"):
        p = notes / rel
        try:
            if p.exists():
                return max(0, int(time.time() - p.stat().st_mtime))
        except OSError:
            continue
    return None


def queue_payload(
    notes: Path | None = None,
    *,
    mode: str = "all",
    flt: str | None = None,
    body_max: int = 2500,
    today: dt.date | None = None,
    cards_dir: Path | None = None,
) -> dict:
    notes = notes or default_notes_dir()
    cards_dir = cards_dir if cards_dir is not None else default_cards_dir()
    today = today or dt.date.today()
    all_items = collect(notes, today)
    done_items = collect_done(notes, today)
    sel = select(all_items, mode, flt)
    stuck = stuck_projects(notes, today)
    return {
        "mode": mode,
        "today": today.isoformat(),
        "count": len(sel),
        "open_total": len(all_items),
        "done_count": len(done_items),
        "by_bucket": counts(all_items),
        "missing_id": sum(1 for i in all_items if not i["id"]),
        "sync_age_seconds": sync_age_seconds(notes),
        "items": [detail(i, body_max=body_max, cards_dir=cards_dir) for i in sel],
        "done_items": [detail(i, body_max=body_max) for i in done_items],
        "stuck_projects": stuck,
    }


def stats_payload(notes: Path | None = None, *, today: dt.date | None = None) -> dict:
    notes = notes or default_notes_dir()
    today = today or dt.date.today()
    items = collect(notes, today)
    done_items = collect_done(notes, today)
    by_file: dict[str, int] = {}
    for i in items:
        by_file[i["rel"]] = by_file.get(i["rel"], 0) + 1
    c = counts(items)
    stuck = stuck_projects(notes, today)
    return {
        "today": today.isoformat(),
        "open_total": len(items),
        "done_count": len(done_items),
        "by_bucket": c,
        "by_bucket_label": {BUCKETS[b][1]: n for b, n in c.items()},
        "by_file": dict(sorted(by_file.items(), key=lambda kv: -kv[1])),
        "missing_id": sum(1 for i in items if not i["id"]),
        "triage_queue": len(select(items, "triage")),
        "stuck_count": len(stuck),
        "sync_age_seconds": sync_age_seconds(notes),
    }
