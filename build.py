"""Build the Historical Crucible Rankings site into docs/ (served by GitHub Pages).

Every view the page needs is answered ahead of time from data/crucible.db and written as a small data
script, so docs/ needs no server: open docs/index.html directly, or publish it with GitHub Pages.

    python build.py    # build docs/ from data/crucible.db, then open docs/index.html
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import crucible

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "docs"
API = SITE / "api"

# Player histories and breakdowns are grouped into shards so the site isn't thousands of tiny files.
# The viewer finds a key's shard with the same FNV-1a hash (see shardOf() in viewer.html).
PLAYER_SHARDS = 128
BREAKDOWN_SHARDS = 32


def fnv1a(text: str) -> int:
    h = 0x811C9DC5
    for b in text.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h


def write_json(path: Path, data) -> None:
    """Write data as a small script rather than a .json file.

    Browsers refuse fetch() for pages opened straight from disk (file://), but they do run <script> tags.
    So docs/api/overview.json is written as docs/api/overview.js, which registers the data under the key
    "api/overview"; the viewer's getJSON() loads it with a script tag. Works from disk and from any host.
    """
    key = path.relative_to(SITE).with_suffix("").as_posix()
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    path = path.with_suffix(".js")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"(window.__crucible=window.__crucible||{{}})[{json.dumps(key)}]={body};\n", encoding="utf-8")


def copy_tree(src: Path, dst: Path) -> int:
    """Copy new or changed files only (headshots never change, so rebuilds stay quick)."""
    n = 0
    for f in src.rglob("*"):
        if f.is_dir() or f.suffix == ".part":
            continue
        target = dst / f.relative_to(src)
        if not target.exists() or target.stat().st_size != f.stat().st_size or target.stat().st_mtime < f.stat().st_mtime:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
            n += 1
    return n


def search_index(conn) -> list[dict]:
    """Every player once per region, best rank first: the same columns /api/search returns."""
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
           GROUP BY s.region, e.player_key
           ORDER BY best_rank, best_score DESC, s.region, e.player_key"""
    ).fetchall()
    return [dict(r) for r in rows]


def build() -> int:
    conn = crucible.connect()
    # When the data last actually changed (not when we built), so a rebuild with nothing new produces
    # byte-identical files and the update script has nothing to commit.
    data_updated_at = conn.execute(
        """SELECT MAX(t) FROM (SELECT MAX(fetched_at) AS t FROM snapshots
                              UNION ALL SELECT MAX(fetched_at) FROM breakdowns)""").fetchone()[0]
    if API.exists():
        shutil.rmtree(API)  # snapshots can be replaced or removed, so never leave stale files behind

    overview = crucible.q_overview(conn)
    overview["data_updated_at"] = data_updated_at
    overview["shards"] = {"players": PLAYER_SHARDS, "breakdowns": BREAKDOWN_SHARDS}
    write_json(API / "overview.json", overview)

    for snap in overview["snapshots"]:
        write_json(API / "snapshots" / f"{snap['id']}.json", crucible.q_snapshot(conn, snap["id"]))
    seasons_with_finals = {s["season"] for s in overview["snapshots"] if s["kind"] == "final"}
    for season in seasons_with_finals:
        write_json(API / "final" / f"{season}.json", crucible.q_final_all(conn, season))

    index = search_index(conn)
    write_json(API / "search.json", index)

    shards: dict[int, dict] = {}
    for key in sorted({p["player_key"] for p in index}):  # sorted: set order changes run to run
        shards.setdefault(fnv1a(key) % PLAYER_SHARDS, {})[key] = crucible.q_player(conn, key)["history"]
    # Write every shard, even empty ones, so a file that fails to load in the browser is always an error
    # (and never mistaken for "this player has no data").
    for n in range(PLAYER_SHARDS):
        write_json(API / "players" / f"{n}.json", shards.get(n, {}))

    ids = [r[0] for r in conn.execute(
        "SELECT lodestone_id FROM breakdowns UNION SELECT lodestone_id FROM breakdown_misses ORDER BY 1")]
    bd_shards: dict[int, dict] = {}
    for lid in ids:
        bd_shards.setdefault(fnv1a(lid) % BREAKDOWN_SHARDS, {})[lid] = {
            "breakdowns": crucible.q_breakdowns(conn, lid), "miss": crucible.q_breakdown_miss(conn, lid)}
    for n in range(BREAKDOWN_SHARDS):
        write_json(API / "breakdowns" / f"{n}.json", bd_shards.get(n, {}))
    conn.close()

    copied = copy_tree(ROOT / "assets", SITE / "assets")
    copied += copy_tree(crucible.AVATAR_DIR, SITE / "avatars")
    kr_icons = crucible.AVATAR_DIR / "kr" / "icons.json"
    if kr_icons.exists():  # the KR portrait map is data too, so it also needs the script form
        write_json(SITE / "avatars" / "kr" / "icons.json", json.loads(kr_icons.read_text(encoding="utf-8")))
    shutil.copy2(ROOT / "viewer.html", SITE / "index.html")
    (SITE / ".nojekyll").touch()  # GitHub Pages: serve files as-is

    size = sum(f.stat().st_size for f in SITE.rglob("*") if f.is_file())
    print(f"Built {SITE} (data as of {data_updated_at}): {len(overview['snapshots'])} snapshots, {len(index)} players "
          f"in {len(shards)} shards, {len(ids)} breakdown records, {copied} files copied, "
          f"{size / 1e6:.1f} MB total")
    return 0


if __name__ == "__main__":
    sys.exit(build())
