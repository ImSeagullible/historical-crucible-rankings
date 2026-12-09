"""FFXIV Crucible (Beastmaster) ranking tracker.

Scrapes the daily Crucible leaderboards for every region and stores them in a
SQLite database for historical viewing.

    python crucible.py scrape            # fetch all regions (safe to run repeatedly)
    python crucible.py scrape na kr      # fetch specific regions
    python crucible.py serve             # browse history at http://localhost:8765
    python crucible.py export na out.csv # dump a region's full history to CSV

Standard library only, plus Pillow (optional) to tell re-rendered Lodestone portraits apart from real
appearance changes; without it any byte difference counts as a new look.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import html
import json
import logging
import mimetypes
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "crucible.db"
RAW_DIR = DATA_DIR / "raw"
LOG_PATH = DATA_DIR / "scrape.log"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
REQUEST_DELAY = 1.5  # seconds between requests to the same site
KST = timezone(timedelta(hours=9))

LODESTONE_URL = "https://na.finalfantasyxiv.com/lodestone/ranking/crucible/"
KR_URL = "https://www.ff14.co.kr/ranking/crucible"
CN_API = "https://ff14act.web.sdo.com/api/beastTamer/"
CN_REFERER = "https://actff1.web.sdo.com/"

REGIONS = {
    "na": "North America",
    "eu": "Europe",
    "jp": "Japan",
    "oc": "Oceania",
    "kr": "Korea",
    "cn": "China",
}

log = logging.getLogger("crucible")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def http_get(url: str, headers: dict | None = None, retries: int = 3, binary: bool = False):
    """Return (body_text, response_headers). Retries on transient failures."""
    hdrs = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8"}
    hdrs.update(headers or {})
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                if binary:
                    return body, resp.headers
                charset = resp.headers.get_content_charset() or "utf-8"
                return body.decode(charset, errors="replace"), resp.headers
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:  # not found / forbidden won't change on retry
                raise
            last_err = e
            log.warning("GET %s failed (attempt %d/%d): %s", url, attempt, retries, e)
            time.sleep(5 * attempt)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
            log.warning("GET %s failed (attempt %d/%d): %s", url, attempt, retries, e)
            time.sleep(5 * attempt)
    raise RuntimeError(f"GET {url} failed after {retries} attempts: {last_err}")


def archive_raw(region: str, name: str, text: str, fetched: datetime) -> None:
    """Keep the raw response so data can be re-parsed if the parser ever breaks."""
    folder = RAW_DIR / fetched.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = fetched.strftime("%H%M%S")
    with gzip.open(folder / f"{region}-{stamp}-{name}.gz", "wt", encoding="utf-8") as f:
        f.write(text)


def _text(fragment: str | None) -> str:
    if fragment is None:
        return ""
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def _epoch_to_iso(epoch) -> str | None:
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _local_to_iso(text: str, fmt: str, tz: timezone) -> str | None:
    try:
        return datetime.strptime(text.strip(), fmt).replace(tzinfo=tz).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, AttributeError):
        return None


def _parse_iso(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


PACIFIC = {"PST": timezone(timedelta(hours=-8)), "PDT": timezone(timedelta(hours=-7))}
CST = timezone(timedelta(hours=8))


def _parse_lodestone_period(text: str) -> list[str | None]:
    """'From Sunday, October 25, 2026 at 10:00 p.m. (PDT) / to Monday, ...' -> [start, end] UTC ISO."""
    out = []
    for date, hh, mm, ampm, tz in re.findall(
        r"([A-Z][a-z]+ \d{1,2}, \d{4}) at (\d{1,2}):(\d{2}) ([ap])\.m\. \((P[SD]T)\)", text
    ):
        hour = int(hh) % 12 + (12 if ampm == "p" else 0)
        out.append(_local_to_iso(f"{date} {hour:02d}:{mm}", "%B %d, %Y %H:%M", PACIFIC[tz]))
    return (out + [None, None])[:2]


def _phase(snap: dict, fetched: datetime) -> str:
    """'final' once the season shown on the page has ended, otherwise 'live'."""
    end = _parse_iso(snap.get("season_end"))
    return "final" if end and fetched >= end else "live"


# --------------------------------------------------------------------------- #
# Lodestone (NA / EU / JP / OC)
# --------------------------------------------------------------------------- #

LS_ENTRY_RE = re.compile(
    r'<li class="[^"]*" data-href="/lodestone/character/(\d+)/">(.*?)</li>', re.S
)


def parse_lodestone_entries(page: str) -> list[dict]:
    entries = []
    for char_id, body in LS_ENTRY_RE.findall(page):
        rank = re.search(r'<p class="order">\s*(\d+)', body)
        move = re.search(r'<div class="prev_order">\s*<p class="rank_(up|down|in)">\s*(\d*)', body)
        avatar = re.search(r'<div class="icon">\s*<img src="([^"]+)"', body)
        name = re.search(r'<div class="name">\s*<p>(.*?)</p>', body, re.S)
        world = re.search(r'<span class="world">(.*?)</span>', body, re.S)
        score = re.search(r'<div class="points">\s*<p>\s*(\d+)', body)
        when = re.search(r"ldst_strftime\((\d+)", body)

        change, is_new = None, False
        if move:
            kind, num = move.groups()
            if kind == "in":
                is_new = True
            elif num:
                change = int(num) if kind == "up" else -int(num)
        elif rank:
            change = 0

        world_txt = _text(world.group(1)) if world else ""
        dc = ""
        m = re.match(r"(.*?)\s*\[(.*?)\]\s*$", world_txt)
        if m:
            world_txt, dc = m.group(1), m.group(2)

        entries.append({
            "rank": int(rank.group(1)) if rank else None,
            "rank_change": change,
            "is_new": is_new,
            "name": _text(name.group(1)) if name else "",
            "world": world_txt,
            "datacenter": dc,
            "lodestone_id": char_id,
            "score": int(score.group(1)) if score else None,
            "score_time": _epoch_to_iso(when.group(1)) if when else None,
            "avatar": avatar.group(1) if avatar else None,
            "player_key": f"ls:{char_id}",
        })
    return entries


def parse_lodestone_meta(page: str) -> dict:
    updated = re.search(r'<p class="summarytime">(.*?)</p>', page, re.S)
    updated_raw = _text(updated.group(1)) if updated else ""
    date = None
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", updated_raw)
    if m:
        date = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    season = re.search(r'crucible__header__season--num">\s*\D*?(\d+)', page, re.S)
    period = re.search(r'crucible__header__season--period">(.*?)</div>', page, re.S)
    period_txt = re.sub(r"\s+", " ", _text((period.group(1) if period else "").replace("<br />", " / ")))
    start, end = _parse_lodestone_period(period_txt)
    # Between seasons the page shows "Season N Final Ranking" plus the next season's start time.
    next_start = re.search(r"next season is scheduled to begin.*?ldst_strftime\((\d+)", page, re.S)
    final_headline = re.search(r'class="crucible__headline[^"]*">[^<]*Final', page)
    meta = {
        "ranking_date": date,
        "updated_raw": updated_raw,
        "season": int(season.group(1)) if season else None,
        "season_period": period_txt,
        "season_start": start,
        "season_end": end,
        "force_final": bool(final_headline or next_start),
    }
    if next_start and meta["season"]:
        meta["next_season"] = meta["season"] + 1
        meta["next_season_start"] = _epoch_to_iso(next_start.group(1))
    return meta


def scrape_lodestone(region: str, fetched: datetime) -> dict:
    url = f"{LODESTONE_URL}?region={region}"
    page, _ = http_get(url)
    archive_raw(region, "p1", page, fetched)
    meta = parse_lodestone_meta(page)
    entries = parse_lodestone_entries(page)
    more = re.search(r'data-next-page="(\d+)"', page) is not None

    page_no = 2
    while more and page_no <= 20:
        time.sleep(REQUEST_DELAY)
        body, headers = http_get(
            f"{url}&page={page_no}", headers={"X-Requested-With": "XMLHttpRequest"}
        )
        archive_raw(region, f"p{page_no}", body, fetched)
        chunk = parse_lodestone_entries(body)
        if not chunk:
            # The previous page promised more (maintenance mid-run, a hiccup...). Saving what we have would
            # publish a short leaderboard, so fail the region instead and let the next run pick it up whole.
            raise RuntimeError(f"page {page_no} came back empty after page {page_no - 1} said more entries follow")
        entries.extend(chunk)
        more = (headers.get("x-more") or "").lower() == "true"
        page_no += 1

    return {**meta, "entries": entries}


# --------------------------------------------------------------------------- #
# Korea
# --------------------------------------------------------------------------- #

def scrape_kr(fetched: datetime) -> dict:
    page, _ = http_get(KR_URL)
    archive_raw("kr", "p1", page, fetched)

    updated = re.search(r'crucible_separator">\s*<strong>(.*?)</strong>', page, re.S)
    updated_raw = _text(updated.group(1)) if updated else ""
    m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})", updated_raw)
    date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None
    season = re.search(r'crucible_season_num">\s*\D*?(\d+)', page)
    period = re.search(r'crucible_season_period">(.*?)</span>', page, re.S)

    entries = []
    for body in re.findall(r'<li class="crucible_rank_item">(.*?)</li>', page, re.S):
        rank = re.search(r'crucible_rank_num">\s*(\d+)', body)
        move = re.search(r'crucible_rank_move">\s*<span class="([^"]*)">([^<]*)</span>', body)
        icon = re.search(r'crucible_rank_char">.*?<span class="([^"]*)"', body, re.S)
        name = re.search(r'crucible_rank_name">\s*<strong>(.*?)</strong>', body, re.S)
        world = re.search(r'crucible_rank_name">.*?<span class="world">(.*?)</span>', body, re.S)
        score = re.search(r'crucible_rank_score">\s*<strong>\s*(\d+)', body)
        when = re.search(r'crucible_rank_score">.*?<span>(.*?)</span>', body, re.S)

        change, is_new = (0 if rank else None), False
        if move:
            kind, num = move.group(1), move.group(2).strip()
            digits = re.sub(r"\D", "", num)
            if kind in ("up", "down") and digits:
                change = int(digits) if kind == "up" else -int(digits)
            elif kind not in ("up", "down", "same", ""):
                is_new, change = True, None

        score_time = None
        if when:
            try:
                score_time = (
                    datetime.strptime(_text(when.group(1)), "%Y/%m/%d %H:%M")
                    .replace(tzinfo=KST).astimezone(timezone.utc).isoformat(timespec="seconds")
                )
            except ValueError:
                pass

        name_txt = _text(name.group(1)) if name else ""
        world_txt = _text(world.group(1)) if world else ""
        entries.append({
            "rank": int(rank.group(1)) if rank else None,
            "rank_change": change,
            "is_new": is_new,
            "name": name_txt,
            "world": world_txt,
            "datacenter": "",
            "lodestone_id": None,
            "score": int(score.group(1)) if score else None,
            "score_time": score_time,
            "avatar": (icon.group(1) or None) if icon else None,
            "player_key": f"kr:{name_txt}@{world_txt}",
        })

    period_txt = _text(period.group(1)) if period else ""
    bounds = re.findall(r"\d{4}/\d{1,2}/\d{1,2} \d{1,2}:\d{2}", period_txt)
    start = _local_to_iso(bounds[0], "%Y/%m/%d %H:%M", KST) if len(bounds) > 0 else None
    end = _local_to_iso(bounds[1], "%Y/%m/%d %H:%M", KST) if len(bounds) > 1 else None
    return {
        "ranking_date": date,
        "updated_raw": updated_raw,
        "season": int(season.group(1)) if season else None,
        "season_period": period_txt,
        "season_start": start,
        "season_end": end,
        "entries": entries,
    }


# --------------------------------------------------------------------------- #
# China
# --------------------------------------------------------------------------- #

def _cn_api(endpoint: str, fetched: datetime, params: dict | None = None):
    url = CN_API + endpoint + (f"?{urllib.parse.urlencode(params)}" if params else "")
    body, _ = http_get(url, headers={"Referer": CN_REFERER, "Origin": CN_REFERER.rstrip("/")})
    archive_raw("cn", endpoint + "".join(f"-{k}{v}" for k, v in (params or {}).items()), body, fetched)
    payload = json.loads(body)
    if payload.get("code") != 10000:
        raise RuntimeError(f"CN API {endpoint} returned {payload.get('code')}: {payload.get('msg')}")
    return payload.get("data") or {}


def _cn_time(text: str | None) -> str | None:
    return _local_to_iso(text, "%Y-%m-%d %H:%M:%S", CST) if text else None


def scrape_cn(fetched: datetime) -> dict:
    # stage: 0 = before season, 1 = ongoing, 2 = ended
    stage = _cn_api("getBeastTamerSeasonStage", fetched)
    time.sleep(REQUEST_DELAY)
    meta = {}
    if stage.get("stage") == 1:
        data = _cn_api("getBeastTamerCurrentRanking", fetched)
        start, end = _cn_time(stage.get("start_date")), _cn_time(stage.get("finalized_at"))
        meta = {"season": stage.get("season"), "season_period": stage.get("description") or "",
                "season_start": start, "season_end": end if end and start and end > start else None}
    else:
        # Off-season: the site shows the most recently finished season's results.
        seasons = _cn_api("getBeastTamerSeasonList", fetched) or []
        time.sleep(REQUEST_DELAY)
        cur = stage.get("season") or 0
        done = [s for s in seasons if s.get("season", 0) < cur or (stage.get("stage") == 2 and s.get("season") == cur)]
        if not done:
            raise RuntimeError(f"CN is off-season (stage {stage.get('stage')}) and no finished season is listed")
        last = max(done, key=lambda s: s["season"])
        data = _cn_api("getBeastTamerRanking", fetched, {"season_id": last["id"]})
        meta = {"season": last["season"], "season_period": last.get("name") or "",
                "season_start": _cn_time(last.get("start_date")), "season_end": _cn_time(last.get("finalized_at")),
                "force_final": True}
        if stage.get("stage") == 0 and cur > last["season"]:
            meta["next_season"] = cur
            meta["next_season_start"] = _cn_time(stage.get("start_date"))

    entries = []
    for row in data.get("rank") or []:
        name = row.get("character_name", "")
        world = row.get("group_name", "")  # CN: group = world, area = data center
        dc = row.get("area_name", "")
        entries.append({
            "rank": row.get("rank"),
            "rank_change": None,  # CN API does not expose movement
            "is_new": False,
            "name": name,
            "world": world,
            "datacenter": dc,
            "lodestone_id": None,
            "score": row.get("data32_1"),
            "score_time": _epoch_to_iso(row.get("data32_2")),
            "avatar": f"{row.get('race')}-{row.get('tribe')}-{row.get('gender')}",
            "player_key": f"cn:{name}@{world}",
        })

    return {
        "ranking_date": data.get("date"),
        "updated_raw": data.get("date") or "",
        **meta,
        "entries": entries,
    }


def scrape_region(region: str, fetched: datetime) -> dict:
    if region == "kr":
        return scrape_kr(fetched)
    if region == "cn":
        return scrape_cn(fetched)
    return scrape_lodestone(region, fetched)


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id            INTEGER PRIMARY KEY,
    region        TEXT NOT NULL,
    ranking_date  TEXT NOT NULL,      -- date the site says the ranking was calculated
    updated_raw   TEXT,               -- the site's own "updated" label
    season        INTEGER,
    season_period TEXT,
    fetched_at    TEXT NOT NULL,      -- UTC ISO time of our fetch
    entry_count   INTEGER NOT NULL,
    content_hash  TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'daily',  -- 'daily' ranking or a season's 'final' standings
    UNIQUE (region, ranking_date, kind)
);
CREATE TABLE IF NOT EXISTS entries (
    snapshot_id   INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    rank          INTEGER,
    rank_change   INTEGER,            -- +N moved up, -N moved down, NULL unknown/new
    is_new        INTEGER NOT NULL DEFAULT 0,
    player_key    TEXT NOT NULL,      -- ls:<lodestone id> | kr:<name>@<world> | cn:<name>@<world>
    name          TEXT,
    world         TEXT,
    datacenter    TEXT,
    lodestone_id  TEXT,
    score         INTEGER,
    score_time    TEXT,               -- UTC ISO time the score was recorded
    avatar        TEXT
);
CREATE INDEX IF NOT EXISTS idx_entries_snapshot ON entries(snapshot_id, rank);
CREATE INDEX IF NOT EXISTS idx_entries_player ON entries(player_key);
CREATE INDEX IF NOT EXISTS idx_entries_name ON entries(name);
CREATE TABLE IF NOT EXISTS breakdowns (     -- a character's Lodestone Crucible standings page
    id             INTEGER PRIMARY KEY,
    lodestone_id   TEXT NOT NULL,
    fetched_at     TEXT NOT NULL,     -- first time this exact breakdown was seen
    last_checked   TEXT NOT NULL,     -- last time the page still showed it
    season         INTEGER,           -- season the board scores belong to
    current_season TEXT,
    current_rank   TEXT,
    score          INTEGER,           -- score shown on the character page
    ranking_score  INTEGER,           -- leaderboard score that triggered the fetch
    boards         TEXT NOT NULL,     -- JSON [{board, latest, previous, oldest, total}]
    past_results   TEXT,              -- JSON [{season, rank, score}]
    content_hash   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_breakdowns_char ON breakdowns(lodestone_id, fetched_at);
CREATE TABLE IF NOT EXISTS breakdown_misses (
    lodestone_id   TEXT PRIMARY KEY,
    ranking_score  INTEGER,
    checked_at     TEXT,
    reason         TEXT
);
CREATE TABLE IF NOT EXISTS breakdown_links (  -- which capture was taken for which ranking snapshot
    snapshot_id    INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    lodestone_id   TEXT NOT NULL,
    breakdown_id   INTEGER NOT NULL REFERENCES breakdowns(id),
    PRIMARY KEY (snapshot_id, lodestone_id)
);
CREATE TABLE IF NOT EXISTS avatar_versions (  -- Lodestone faces: same URL path, picture replaced in place
    name           TEXT NOT NULL,     -- the face's file name (stable for a character)
    version        INTEGER NOT NULL,
    sha            TEXT,              -- content hash of the stored file
    look           TEXT,              -- perceptual hash: re-renders of the same look hash (nearly) the same
    file           TEXT NOT NULL,     -- under data/avatars: ls/<name> for v1, ls/<stem>-v<n>.jpg after
    stamp          TEXT,              -- the URL's ?number when this version was last confirmed
    first_seen     TEXT NOT NULL,
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS seasons (
    season        INTEGER PRIMARY KEY,
    start_utc     TEXT,
    end_utc       TEXT
);
"""


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(snapshots)")]
    if "kind" not in cols:  # pre-seasons database: rebuild snapshots with the new unique key
        new_table = re.search(r"CREATE TABLE IF NOT EXISTS snapshots (\(.*?\n\));", SCHEMA, re.S).group(1)
        conn.executescript(f"""
            BEGIN;
            CREATE TABLE snapshots_new {new_table};
            INSERT INTO snapshots_new ({', '.join(cols)}) SELECT {', '.join(cols)} FROM snapshots;
            DROP TABLE snapshots;
            ALTER TABLE snapshots_new RENAME TO snapshots;
            COMMIT;
        """)
    if "avatar_file" not in {r["name"] for r in conn.execute("PRAGMA table_info(entries)")}:
        conn.execute("ALTER TABLE entries ADD COLUMN avatar_file TEXT")  # NULL: show ls/<name> (version 1)
        conn.commit()
    if "reason" not in {r["name"] for r in conn.execute("PRAGMA table_info(breakdown_misses)")}:
        conn.execute("ALTER TABLE breakdown_misses ADD COLUMN reason TEXT")
        conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def record_season(conn, season, start, end) -> None:
    if not season:
        return
    with conn:
        conn.execute(
            """INSERT INTO seasons (season, start_utc, end_utc) VALUES (?,?,?)
               ON CONFLICT(season) DO UPDATE SET start_utc = COALESCE(excluded.start_utc, start_utc),
                                                 end_utc = COALESCE(excluded.end_utc, end_utc)""",
            (season, start, end),
        )
        conn.execute("UPDATE seasons SET end_utc = NULL WHERE season=? AND end_utc <= start_utc", (season,))


def save_snapshot(conn: sqlite3.Connection, region: str, snap: dict, fetched: datetime) -> str:
    # Sites occasionally publish a bogus end date (CN listed Season 2 as ending 2026-02-19).
    if snap.get("season_start") and snap.get("season_end") and snap["season_end"] <= snap["season_start"]:
        snap["season_end"] = None
    record_season(conn, snap.get("season"), snap.get("season_start"), snap.get("season_end"))
    record_season(conn, snap.get("next_season"), snap.get("next_season_start"), None)

    season = snap.get("season")
    if season is None:  # fall back to whichever known season has started
        row = conn.execute(
            "SELECT season FROM seasons WHERE start_utc <= ? ORDER BY season DESC LIMIT 1",
            (fetched.isoformat(),),
        ).fetchone()
        season = row["season"] if row else None
    known = conn.execute("SELECT * FROM seasons WHERE season=?", (season,)).fetchone()
    season_start = snap.get("season_start") or (known["start_utc"] if known else None)
    season_end = snap.get("season_end") or (known["end_utc"] if known else None)

    kind = "final" if snap.get("force_final") or _phase({"season_end": season_end}, fetched) == "final" else "daily"
    entries = snap["entries"]
    if kind == "daily" and season_start:
        # A new season can still be showing last season's scores; only count scores set this season.
        entries = [e for e in entries if not e["score_time"] or e["score_time"] >= season_start]
    if not entries:
        if snap["entries"]:
            return f"no Season {season} scores yet (page still shows {len(snap['entries'])} older entries)"
        if kind == "daily" and season_start and fetched < _parse_iso(season_start) + timedelta(days=2):
            return f"no Season {season} rankings published yet"
        raise RuntimeError("no entries parsed (page layout may have changed)")

    if kind == "final":
        end = _parse_iso(season_end)
        ranking_date = (end + timedelta(minutes=1)).strftime("%Y-%m-%d") if end else (
            snap.get("ranking_date") or fetched.strftime("%Y-%m-%d"))
    else:
        ranking_date = snap.get("ranking_date") or fetched.strftime("%Y-%m-%d")
    label = f"Season {season} {'final' if kind == 'final' else ranking_date}"
    content_hash = hashlib.sha256(
        json.dumps([(e["rank"], e["player_key"], e["score"]) for e in entries]).encode()
    ).hexdigest()

    if kind == "final":
        existing = conn.execute(
            "SELECT id, content_hash FROM snapshots WHERE region=? AND season=? AND kind='final'",
            (region, season),
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT id, content_hash FROM snapshots WHERE region=? AND ranking_date=? AND kind='daily'",
            (region, ranking_date),
        ).fetchone()
    if existing and existing["content_hash"] == content_hash:
        return f"unchanged ({label})"

    with conn:
        if existing:
            conn.execute("DELETE FROM snapshots WHERE id=?", (existing["id"],))
        cur = conn.execute(
            """INSERT INTO snapshots (region, ranking_date, updated_raw, season, season_period,
                                      fetched_at, entry_count, content_hash, kind)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (region, ranking_date, snap.get("updated_raw"), season,
             snap.get("season_period"), fetched.isoformat(timespec="seconds"),
             len(entries), content_hash, kind),
        )
        conn.executemany(
            """INSERT INTO entries (snapshot_id, rank, rank_change, is_new, player_key, name, world,
                                    datacenter, lodestone_id, score, score_time, avatar)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(cur.lastrowid, e["rank"], e["rank_change"], int(e["is_new"]), e["player_key"],
              e["name"], e["world"], e["datacenter"], e["lodestone_id"], e["score"],
              e["score_time"], e["avatar"]) for e in entries],
        )
    verb = "replaced" if existing else "saved"
    dropped = len(snap["entries"]) - len(entries)
    return f"{verb} {len(entries)} entries ({label})" + (f", ignored {dropped} pre-season scores" if dropped else "")


def cmd_scrape(regions: list[str]) -> int:
    conn = connect()
    fetched = datetime.now(timezone.utc)
    failures = 0
    for region in regions:
        try:
            snap = scrape_region(region, fetched)
            result = save_snapshot(conn, region, snap, fetched)
            log.info("%s: %s", region.upper(), result)
        except Exception as e:
            failures += 1
            log.exception("%s: FAILED - %s", region.upper(), e)
        time.sleep(REQUEST_DELAY)
    conn.close()
    return 1 if failures else 0


# --------------------------------------------------------------------------- #
# Per-character score breakdowns (Lodestone regions only)
# --------------------------------------------------------------------------- #

LODESTONE_REGIONS = ("na", "eu", "jp", "oc")
CHARACTER_RANKING_URL = "https://na.finalfantasyxiv.com/lodestone/character/{}/ranking/"
HIDDEN_RECHECK = timedelta(days=2)  # a player who makes their standings public is picked up within ~2 days


def parse_breakdown(page: str) -> dict | None:
    """Pull the Crucible block out of a character's /ranking/ page."""
    start = page.find('href="/lodestone/ranking/crucible/" class="rankings__logo"')
    if start < 0:
        return None
    end = page.find('<div class="rankings__banner">', start)
    block = page[start:end if end > 0 else None]

    boards = []
    table = re.search(r'<div class="rankings__table">.*?<tbody>(.*?)</tbody>', block, re.S)
    for row in re.findall(r"<tr>(.*?)</tr>", table.group(1) if table else "", re.S):
        cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) >= 5:
            nums = [int(c) if c.isdigit() else None for c in cells[1:5]]
            boards.append({"board": cells[0], "latest": nums[0], "previous": nums[1], "oldest": nums[2], "total": nums[3]})
    score = re.search(r'<div class="rankings__score">\s*<p>[^<]*<span>\s*(\d+)', block)
    if not boards and not score:
        return None

    result = {}
    for dt, dd in re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", block, re.S):
        result[_text(dt).rstrip(": ").lower()] = _text(dd)
    period = re.search(r'rankings__update--list">\s*<li>\s*Season\s*(\d+)', block)
    past = [
        {"season": int(s), "rank": _text(r), "score": int(sc) if sc.isdigit() else None}
        for s, r, sc in re.findall(
            r'<p class="num">\s*Season\s*(\d+)\s*</p>\s*<p class="rank">(.*?)</p>\s*<p class="score">\s*(\d*)', block, re.S)
    ]
    return {
        "season": int(period.group(1)) if period else None,
        "current_season": None if result.get("current season") in (None, "", "--") else result["current season"],
        "current_rank": None if result.get("current rank") in (None, "", "--") else result["current rank"],
        "score": int(score.group(1)) if score else None,
        "boards": boards,
        "past_results": past,
    }


def store_breakdown(conn, lodestone_id: str, bd: dict, ranking_score, fetched: datetime) -> tuple[str, int]:
    """Save a breakdown (or confirm the latest identical one). Returns (status, breakdown id)."""
    content_hash = hashlib.sha256(json.dumps([bd["season"], bd["score"], bd["boards"]]).encode()).hexdigest()
    latest = conn.execute(
        "SELECT id, content_hash FROM breakdowns WHERE lodestone_id=? ORDER BY fetched_at DESC LIMIT 1",
        (lodestone_id,),
    ).fetchone()
    now = fetched.isoformat(timespec="seconds")
    with conn:
        if latest and latest["content_hash"] == content_hash:
            conn.execute("UPDATE breakdowns SET last_checked=?, ranking_score=COALESCE(?, ranking_score) WHERE id=?",
                         (now, ranking_score, latest["id"]))
            return "unchanged", latest["id"]
        cur = conn.execute(
            """INSERT INTO breakdowns (lodestone_id, fetched_at, last_checked, season, current_season, current_rank,
                                       score, ranking_score, boards, past_results, content_hash)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (lodestone_id, now, now, bd["season"], bd["current_season"], bd["current_rank"], bd["score"],
             ranking_score, json.dumps(bd["boards"]), json.dumps(bd["past_results"]), content_hash),
        )
    return "saved", cur.lastrowid


def fetch_breakdown(conn, lodestone_id: str, ranking_score=None) -> tuple[str, int | None]:
    """Fetch a character's standings page now. Returns (status, breakdown id or None)."""
    fetched = datetime.now(timezone.utc)
    try:
        page, _ = http_get(CHARACTER_RANKING_URL.format(lodestone_id))
        bd, reason = parse_breakdown(page), "no crucible data on profile"
    except urllib.error.HTTPError as e:
        if e.code not in (403, 404):
            raise
        bd, reason = None, "standings not public"  # the player has hidden their rankings
    if not bd:
        with conn:  # remember we looked, so hidden/empty profiles aren't retried until their score changes
            conn.execute(
                "INSERT INTO breakdown_misses (lodestone_id, ranking_score, checked_at, reason) VALUES (?,?,?,?) "
                "ON CONFLICT(lodestone_id) DO UPDATE SET ranking_score=excluded.ranking_score, "
                "checked_at=excluded.checked_at, reason=excluded.reason",
                (lodestone_id, ranking_score, fetched.isoformat(timespec="seconds"), reason))
        return reason, None
    with conn:
        conn.execute("DELETE FROM breakdown_misses WHERE lodestone_id=?", (lodestone_id,))
    return store_breakdown(conn, lodestone_id, bd, ranking_score, fetched)


def link_breakdown(conn, snapshot_id: int, lodestone_id: str, breakdown_id: int, entry_score) -> None:
    """Record which capture belongs to a snapshot. A capture whose score matches the leaderboard wins;
    otherwise the earliest capture (closest to the ranking calculation) is kept."""
    cur = conn.execute(
        """SELECT b.score FROM breakdown_links l JOIN breakdowns b ON b.id = l.breakdown_id
           WHERE l.snapshot_id=? AND l.lodestone_id=?""", (snapshot_id, lodestone_id)).fetchone()
    new_score = conn.execute("SELECT score FROM breakdowns WHERE id=?", (breakdown_id,)).fetchone()["score"]
    if cur and (cur["score"] == entry_score or new_score != entry_score):
        return
    with conn:
        conn.execute("INSERT OR REPLACE INTO breakdown_links (snapshot_id, lodestone_id, breakdown_id) VALUES (?,?,?)",
                     (snapshot_id, lodestone_id, breakdown_id))


def breakdown_queue(conn, regions) -> list[sqlite3.Row]:
    """Characters in each region's newest snapshot that don't have a matching capture for that snapshot yet.
    Public profiles are therefore fetched for every new daily ranking; hidden ones are re-checked at most
    once per HIDDEN_RECHECK (most scores move daily, and almost all hidden profiles stay hidden)."""
    if not regions:
        return []
    marks = ",".join("?" * len(regions))
    return conn.execute(
        f"""WITH latest AS (
                SELECT s.id, s.region FROM snapshots s
                WHERE s.region IN ({marks}) AND s.id = (
                    SELECT id FROM snapshots x WHERE x.region = s.region
                    ORDER BY x.season DESC, x.ranking_date DESC, x.kind = 'final' DESC LIMIT 1))
            SELECT e.lodestone_id, e.score, e.rank, e.name, latest.region, latest.id AS snapshot_id,
                   EXISTS (SELECT 1 FROM breakdown_links l WHERE l.snapshot_id = latest.id
                             AND l.lodestone_id = e.lodestone_id) AS has_link
            FROM entries e JOIN latest ON latest.id = e.snapshot_id
            WHERE e.lodestone_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM breakdown_links l JOIN breakdowns b ON b.id = l.breakdown_id
                                WHERE l.snapshot_id = latest.id AND l.lodestone_id = e.lodestone_id
                                  AND b.score = e.score)
              AND NOT EXISTS (SELECT 1 FROM breakdown_misses m WHERE m.lodestone_id = e.lodestone_id
                                AND (m.ranking_score = e.score OR m.checked_at > ?))
            ORDER BY e.rank, latest.region""",
        [*regions, (datetime.now(timezone.utc) - HIDDEN_RECHECK).isoformat(timespec="seconds")],
    ).fetchall()


def cmd_breakdowns(regions, limit: int | None = None) -> int:
    conn = connect()
    queue = breakdown_queue(conn, [r for r in regions if r in LODESTONE_REGIONS])
    if limit:
        queue = queue[:limit]
    log.info("Breakdowns: %d characters to fetch", len(queue))
    counts, failures = {}, 0
    for i, row in enumerate(queue, 1):
        try:
            result, bd_id = fetch_breakdown(conn, row["lodestone_id"], row["score"])
            if bd_id:
                link_breakdown(conn, row["snapshot_id"], row["lodestone_id"], bd_id, row["score"])
            counts[result] = counts.get(result, 0) + 1
        except Exception as e:
            failures += 1
            log.warning("Breakdown %s (%s #%s) failed: %s", row["lodestone_id"], row["region"], row["rank"], e)
            if failures >= 10 and failures > i // 2:
                log.error("Breakdowns: too many failures, stopping early")
                break
        if i % 100 == 0:
            log.info("Breakdowns: %d/%d done", i, len(queue))
        time.sleep(REQUEST_DELAY)
    log.info("Breakdowns: finished %s, %d failed", counts or "nothing", failures)
    conn.close()
    return 1 if failures else 0


def q_breakdown_miss(conn, lodestone_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM breakdown_misses WHERE lodestone_id=?", (lodestone_id,)).fetchone()
    return dict(row) if row else None


def q_breakdowns(conn, lodestone_id: str) -> list[dict]:
    """Every capture for a character, each with the snapshots it was captured for (empty = manual refresh)."""
    rows = conn.execute(
        "SELECT * FROM breakdowns WHERE lodestone_id=? ORDER BY fetched_at DESC", (lodestone_id,)
    ).fetchall()
    links = {}
    for l in conn.execute(
        """SELECT l.breakdown_id, s.id AS snapshot_id, s.region, s.season, s.kind, s.ranking_date
           FROM breakdown_links l JOIN snapshots s ON s.id = l.snapshot_id
           WHERE l.lodestone_id=? ORDER BY s.ranking_date DESC""", (lodestone_id,)):
        links.setdefault(l["breakdown_id"], []).append(dict(l))
    out = []
    for r in rows:
        d = dict(r)
        d["boards"] = json.loads(d["boards"] or "[]")
        d["past_results"] = json.loads(d["past_results"] or "[]")
        d["snapshots"] = links.get(d["id"], [])
        d.pop("content_hash", None)
        out.append(d)
    return out


# --------------------------------------------------------------------------- #
# Headshots (stored locally so old looks survive the player changing appearance)
# --------------------------------------------------------------------------- #

AVATAR_DIR = DATA_DIR / "avatars"
CN_FACE_URL = "https://static.web.sdo.com/jijiamobile/pic/ff14/deathrank0509/{}.jpg"
KR_ASSET_BASE = "https://image.ff14.co.kr/ranking/cruciblerankings/"
AVATAR_DELAY = 0.25  # image CDNs, not the Lodestone itself


def avatar_source(region: str, avatar: str | None) -> tuple[str, Path] | None:
    """(remote url, local file) for an entry's avatar. KR uses a shared sprite instead (see kr_sprite)."""
    if not avatar:
        return None
    if avatar.startswith("http"):  # Lodestone face: the path is stable, only the ?timestamp changes daily
        name = Path(urllib.parse.urlparse(avatar).path).name
        return (avatar, AVATAR_DIR / "ls" / name) if re.fullmatch(r"[\w.-]+\.(jpg|png)", name) else None
    if region == "cn" and re.fullmatch(r"\d+-\d+-\d+", avatar):
        return CN_FACE_URL.format(avatar), AVATAR_DIR / "cn" / f"{avatar}.jpg"
    return None


def _save_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def kr_sprite() -> str:
    """Download KR's portrait sprite and the class -> offset map from its stylesheet (once)."""
    folder = AVATAR_DIR / "kr"
    if (folder / "icons.json").exists() and (folder / "char.png").exists():
        return "present"
    css, _ = http_get(KR_ASSET_BASE + "css/style.css")
    size = re.search(r"\[class\^=char_ico\]\{[^}]*background-size:(\d+)px (\d+)px", css)
    icons = {name: [int(x), int(y)] for name, x, y in
             re.findall(r"\.(char_ico\d+_\d+)\{background-position:(-?\d+)(?:px)? (-?\d+)(?:px)?\}", css)}
    if not icons:
        raise RuntimeError("KR stylesheet has no char_ico rules")
    for name in ("char.png", "no_char.png"):
        _save_bytes(folder / name, http_get(KR_ASSET_BASE + "img/" + name, binary=True)[0])
    (folder / "icons.json").write_text(json.dumps({
        "size": [int(size.group(1)), int(size.group(2))] if size else [256, 512], "icons": icons}), encoding="utf-8")
    return f"saved sprite with {len(icons)} portraits"


def cmd_avatars(regions) -> int:
    conn = connect()
    marks = ",".join("?" * len(regions))
    rows = conn.execute(
        f"""SELECT DISTINCT s.region, e.avatar FROM entries e JOIN snapshots s ON s.id = e.snapshot_id
            WHERE s.region IN ({marks}) AND e.avatar IS NOT NULL""", list(regions)).fetchall()
    conn.close()
    todo = {}
    for r in rows:
        src = avatar_source(r["region"], r["avatar"])
        if src and not src[1].exists():
            todo.setdefault(src[1], src[0])
    failures = 0
    if "kr" in regions:
        try:
            log.info("Avatars: KR %s", kr_sprite())
        except Exception as e:
            failures += 1
            log.warning("Avatars: KR sprite failed: %s", e)
    log.info("Avatars: %d headshots to download", len(todo))
    for i, (path, url) in enumerate(todo.items(), 1):
        try:
            data, _ = http_get(url, binary=True)
            _save_bytes(path, data)
        except Exception as e:
            failures += 1
            log.warning("Avatar %s failed: %s", url, e)
        if i % 200 == 0:
            log.info("Avatars: %d/%d done", i, len(todo))
        time.sleep(AVATAR_DELAY)
    failures += refresh_lodestone_faces([r for r in regions if r in ("na", "eu", "jp", "oc")])
    log.info("Avatars: finished, %d failed", failures)
    return 1 if failures else 0


LOOK_THRESHOLD = 12  # of 256 bits; measured: re-renders of an unchanged look differ by 0-11, real changes 20+


def look_hash(data: bytes) -> str | None:
    """Perceptual hash (16x16 difference hash) so a re-rendered but identical portrait isn't a new look.

    Needs Pillow; without it returns None and only byte-identical images count as the same look.
    """
    try:
        import io
        from PIL import Image
    except ImportError:
        return None
    im = Image.open(io.BytesIO(data)).convert("L").resize((17, 16), Image.LANCZOS)
    px, bits = im.tobytes(), 0
    for y in range(16):
        for x in range(16):
            bits = (bits << 1) | (px[y * 17 + x] > px[y * 17 + x + 1])
    return f"{bits:064x}"


def same_look(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and bin(int(a, 16) ^ int(b, 16)).count("1") <= LOOK_THRESHOLD


def refresh_lodestone_faces(regions) -> int:
    """Catch appearance changes for characters on each region's newest ranking.

    A Lodestone face keeps its URL path when the character's look changes (race change, new
    glamour...); only the ?number after it moves. When that number differs from the last download,
    fetch the picture again, and if it visibly changed keep it as a new version next to the old one
    (the Lodestone also re-renders unchanged portraits; those are recognised by look_hash and skipped).
    Each entry of the newest ranking records which version it showed, so older rankings keep the
    look the player had at the time. At most one download per character per new ranking.
    """
    if not regions:
        return 0
    conn = connect()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    marks = ",".join("?" * len(regions))
    rows = conn.execute(
        f"""SELECT e.rowid AS rid, e.avatar FROM entries e
            WHERE e.avatar LIKE 'http%' AND e.snapshot_id IN (
                SELECT s.id FROM snapshots s WHERE s.region IN ({marks}) AND s.id = (
                    SELECT id FROM snapshots x WHERE x.region = s.region
                    ORDER BY x.season DESC, x.ranking_date DESC, x.kind = 'final' DESC LIMIT 1))""",
        list(regions)).fetchall()
    by_face: dict[str, dict] = {}
    for r in rows:
        url = urllib.parse.urlparse(r["avatar"])
        name = Path(url.path).name
        if re.fullmatch(r"[\w.-]+\.(jpg|png)", name):
            by_face.setdefault(name, {"url": r["avatar"], "stamp": url.query, "rids": []})["rids"].append(r["rid"])

    downloads = changed = failures = 0
    for name, face in by_face.items():
        cur = conn.execute("SELECT * FROM avatar_versions WHERE name=? ORDER BY version DESC LIMIT 1",
                           (name,)).fetchone()
        old_file = AVATAR_DIR / "ls" / name
        if cur is None and old_file.exists():  # an image from before versioning: call it version 1
            old = old_file.read_bytes()
            with conn:
                conn.execute("INSERT INTO avatar_versions (name, version, sha, look, file, stamp, first_seen) "
                             "VALUES (?,1,?,?,?,NULL,?)",
                             (name, hashlib.sha256(old).hexdigest(), look_hash(old), f"ls/{name}", now))
            cur = conn.execute("SELECT * FROM avatar_versions WHERE name=? AND version=1", (name,)).fetchone()
        if cur is None or cur["stamp"] != face["stamp"]:
            try:
                data, _ = http_get(face["url"], binary=True)
            except Exception as e:
                failures += 1
                log.warning("Avatar %s failed: %s", face["url"], e)
                continue
            downloads += 1
            sha, look = hashlib.sha256(data).hexdigest(), look_hash(data)
            with conn:
                if cur is not None and (cur["sha"] == sha or same_look(cur["look"], look)):
                    # same picture (or a re-render of it): just remember we've seen this number
                    conn.execute("UPDATE avatar_versions SET stamp=? WHERE name=? AND version=?",
                                 (face["stamp"], name, cur["version"]))
                else:
                    version = 1 if cur is None else cur["version"] + 1
                    file = f"ls/{name}" if version == 1 else f"ls/{Path(name).stem}-v{version}{Path(name).suffix}"
                    _save_bytes(AVATAR_DIR / file, data)
                    conn.execute("INSERT INTO avatar_versions (name, version, sha, look, file, stamp, first_seen) "
                                 "VALUES (?,?,?,?,?,?,?)", (name, version, sha, look, file, face["stamp"], now))
                    changed += version > 1
            cur = conn.execute("SELECT * FROM avatar_versions WHERE name=? ORDER BY version DESC LIMIT 1",
                               (name,)).fetchone()
            time.sleep(AVATAR_DELAY)
        with conn:
            conn.executemany("UPDATE entries SET avatar_file=? WHERE rowid=? AND avatar_file IS NOT ?",
                             [(cur["file"], rid, cur["file"]) for rid in face["rids"]])
    conn.close()
    log.info("Avatars: checked %d Lodestone faces for appearance changes, %d re-downloaded, %d new looks",
             len(by_face), downloads, changed)
    return failures


# --------------------------------------------------------------------------- #
# Queries (shared by the web viewer and CSV export)
# --------------------------------------------------------------------------- #

def q_overview(conn) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    seasons = {r["season"]: dict(r) for r in conn.execute("SELECT * FROM seasons")}
    snaps = [dict(r) for r in conn.execute(
        "SELECT id, region, season, kind, ranking_date, updated_raw, season_period, entry_count, fetched_at "
        "FROM snapshots ORDER BY ranking_date DESC")]
    for s in snaps:
        seasons.setdefault(s["season"], {"season": s["season"], "start_utc": None, "end_utc": None})
    for s in seasons.values():
        if s["end_utc"] and now >= s["end_utc"]:
            s["status"] = "final"
        elif s["start_utc"] and now < s["start_utc"]:
            s["status"] = "upcoming"
        else:
            s["status"] = "live"
    return {
        "regions": [{"region": r, "label": l} for r, l in REGIONS.items()],
        "seasons": sorted(seasons.values(), key=lambda s: s["season"] or 0, reverse=True),
        "snapshots": snaps,
    }


def _entries_vs_prev(conn, snap) -> tuple[bool, list[dict]]:
    """Entries of a snapshot joined to the previous snapshot of the same region and season."""
    prev = conn.execute(
        """SELECT id FROM snapshots WHERE region=? AND season IS ? AND id != ?
             AND (ranking_date < ? OR (ranking_date = ? AND kind = 'daily' AND ? = 'final'))
           ORDER BY ranking_date DESC, kind = 'final' LIMIT 1""",
        (snap["region"], snap["season"], snap["id"], snap["ranking_date"], snap["ranking_date"], snap["kind"]),
    ).fetchone()
    rows = conn.execute(
        """SELECT e.*, p.score AS prev_score, p.rank AS prev_rank
           FROM entries e
           LEFT JOIN entries p ON p.snapshot_id = ? AND p.player_key = e.player_key
           WHERE e.snapshot_id = ? ORDER BY e.rank""",
        (prev["id"] if prev else -1, snap["id"]),
    ).fetchall()
    return prev is not None, [dict(r) for r in rows]


def q_snapshot(conn, snap_id: int) -> dict:
    snap = conn.execute("SELECT * FROM snapshots WHERE id=?", (snap_id,)).fetchone()
    if not snap:
        return {"snapshot": None, "entries": []}
    has_prev, entries = _entries_vs_prev(conn, snap)
    return {"snapshot": dict(snap), "has_prev": has_prev, "entries": entries}


def q_final_all(conn, season: int) -> dict:
    """Every region's final standings for a season merged into one list, ranked by score."""
    snaps = conn.execute(
        "SELECT * FROM snapshots WHERE season=? AND kind='final' ORDER BY region", (season,)
    ).fetchall()
    merged = []
    for snap in snaps:
        _, entries = _entries_vs_prev(conn, snap)
        merged.extend({**e, "region": snap["region"], "region_rank": e["rank"]} for e in entries)
    merged.sort(key=lambda e: (-(e["score"] or 0), e["region"], e["region_rank"] or 0))
    for i, e in enumerate(merged):
        e["rank"] = i + 1 if i == 0 or e["score"] != merged[i - 1]["score"] else merged[i - 1]["rank"]
    return {"season": season, "regions": [s["region"] for s in snaps], "entries": merged}


def q_search(conn, term: str) -> list[dict]:
    rows = conn.execute(
        """SELECT s.region, e.player_key, e.name, e.world, e.datacenter,
                  (SELECT e2.avatar FROM entries e2 JOIN snapshots s2 ON s2.id = e2.snapshot_id
                    WHERE e2.player_key = e.player_key ORDER BY s2.ranking_date DESC, s2.id DESC LIMIT 1) AS avatar,
                  (SELECT e2.avatar_file FROM entries e2 JOIN snapshots s2 ON s2.id = e2.snapshot_id
                    WHERE e2.player_key = e.player_key ORDER BY s2.ranking_date DESC, s2.id DESC LIMIT 1) AS avatar_file,
                  MIN(e.rank) AS best_rank, MAX(e.score) AS best_score,
                  SUM(s.kind = 'daily') AS days, MAX(s.ranking_date) AS last_seen,
                  GROUP_CONCAT(DISTINCT s.season) AS seasons
           FROM entries e JOIN snapshots s ON s.id = e.snapshot_id
           WHERE e.name LIKE ? GROUP BY s.region, e.player_key
           ORDER BY best_rank LIMIT 100""",
        (f"%{term}%",),
    ).fetchall()
    return [dict(r) for r in rows]


def q_player(conn, key: str) -> dict:
    rows = conn.execute(
        """SELECT s.id AS snapshot_id, s.region, s.ranking_date, s.season, s.kind, e.rank, e.score, e.score_time,
                  e.name, e.world, e.datacenter, e.lodestone_id, e.avatar, e.avatar_file
           FROM entries e JOIN snapshots s ON s.id = e.snapshot_id
           WHERE e.player_key = ? ORDER BY s.ranking_date, s.kind = 'final'""",
        (key,),
    ).fetchall()
    return {"player_key": key, "history": [dict(r) for r in rows]}


def cmd_export(region: str, out_path: str) -> int:
    conn = connect()
    rows = conn.execute(
        """SELECT s.season, s.kind, s.ranking_date, e.rank, e.rank_change, e.is_new, e.name, e.world,
                  e.datacenter, e.lodestone_id, e.score, e.score_time, e.player_key
           FROM entries e JOIN snapshots s ON s.id = e.snapshot_id
           WHERE s.region = ? ORDER BY s.season, s.ranking_date, s.kind = 'final', e.rank""",
        (region,),
    ).fetchall()
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(rows[0].keys() if rows else ["ranking_date"])
        w.writerows(tuple(r) for r in rows)
    print(f"Wrote {len(rows)} rows to {out_path}")
    return 0


# --------------------------------------------------------------------------- #
# Web viewer
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, body: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, base: Path, rel: str):
        path = (base / rel).resolve()
        if base.resolve() not in path.parents or not path.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path != "/api/breakdowns/refresh" or not qs.get("id", "").isdigit():
            return self._send(404, b"not found", "text/plain")
        conn = connect()
        try:
            status, _ = fetch_breakdown(conn, qs["id"])
        except Exception as e:
            status = f"failed: {e}"
        try:
            data = {"status": status, "breakdowns": q_breakdowns(conn, qs["id"])}
        finally:
            conn.close()
        self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path in ("/", "/index.html"):
            return self._send(200, (ROOT / "viewer.html").read_bytes(), "text/html; charset=utf-8")
        for prefix, base in (("/assets/", ROOT / "assets"), ("/avatars/", AVATAR_DIR)):
            if url.path.startswith(prefix):
                return self._send_file(base, urllib.parse.unquote(url.path[len(prefix):]))
        conn = connect()
        try:
            if url.path == "/api/overview":
                data = q_overview(conn)
            elif url.path == "/api/snapshot" and qs.get("id", "").isdigit():
                data = q_snapshot(conn, int(qs["id"]))
            elif url.path == "/api/final" and qs.get("season", "").isdigit():
                data = q_final_all(conn, int(qs["season"]))
            elif url.path == "/api/search":
                data = q_search(conn, qs.get("q", "").strip()) if qs.get("q", "").strip() else []
            elif url.path == "/api/breakdowns" and qs.get("id", "").isdigit():
                data = {"breakdowns": q_breakdowns(conn, qs["id"]), "miss": q_breakdown_miss(conn, qs["id"])}
            elif url.path == "/api/player" and qs.get("key"):
                data = q_player(conn, qs["key"])
            else:
                return self._send(404, b"not found", "text/plain")
        finally:
            conn.close()
        self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")


def cmd_serve(port: int) -> int:
    connect().close()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Crucible history viewer running at http://localhost:{port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# --------------------------------------------------------------------------- #

def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
    if sys.stdout is not None:  # pythonw has no console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="FFXIV Crucible ranking tracker")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("scrape", help="fetch current rankings")
    p.add_argument("regions", nargs="*", metavar="REGION",
                   help=f"any of {', '.join(REGIONS)} (default: all)")
    p.add_argument("--no-breakdowns", action="store_true", help="skip per-character score breakdowns")
    p = sub.add_parser("avatars", help="download headshots that aren't stored locally yet")
    p.add_argument("regions", nargs="*", metavar="REGION", help=f"any of {', '.join(REGIONS)} (default: all)")
    p = sub.add_parser("breakdowns", help="fetch Lodestone score breakdowns for ranked characters")
    p.add_argument("regions", nargs="*", metavar="REGION", help="any of na, eu, jp, oc (default: all four)")
    p.add_argument("--limit", type=int, help="fetch at most this many characters")
    p = sub.add_parser("serve", help="run the local history viewer")
    p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("export", help="export a region's history to CSV")
    p.add_argument("region", choices=list(REGIONS))
    p.add_argument("out")
    args = ap.parse_args()

    if args.cmd == "scrape":
        bad = [r for r in args.regions if r not in REGIONS]
        if bad:
            ap.error(f"unknown region(s): {', '.join(bad)}")
        regions = args.regions or list(REGIONS)
        status = cmd_scrape(regions)
        status |= cmd_avatars(regions)
        if not args.no_breakdowns and any(r in LODESTONE_REGIONS for r in regions):
            status |= cmd_breakdowns(regions)
        return status
    if args.cmd == "avatars":
        bad = [r for r in args.regions if r not in REGIONS]
        if bad:
            ap.error(f"unknown region(s): {', '.join(bad)}")
        return cmd_avatars(args.regions or list(REGIONS))
    if args.cmd == "breakdowns":
        bad = [r for r in args.regions if r not in LODESTONE_REGIONS]
        if bad:
            ap.error(f"breakdowns are only available for {', '.join(LODESTONE_REGIONS)}")
        return cmd_breakdowns(args.regions or list(LODESTONE_REGIONS), args.limit)
    if args.cmd == "serve":
        return cmd_serve(args.port)
    return cmd_export(args.region, args.out)


if __name__ == "__main__":
    sys.exit(main())
