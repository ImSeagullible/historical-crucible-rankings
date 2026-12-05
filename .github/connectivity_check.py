"""Can this machine reach every source the scraper uses, and do the responses look normal?

Run by .github/workflows/connectivity-test.yml (Actions tab -> "Connectivity test" -> Run workflow)
to find out whether the sites treat GitHub's servers like a home connection. Also runs locally:

    python .github/connectivity_check.py

Read-only apart from the raw-page archive the scraper always writes under data/raw/.
Exits non-zero if any check fails, so a failed run shows red in the Actions tab.
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import crucible  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    start = time.time()
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
        traceback.print_exc()
    results.append((name, ok, f"{detail} ({time.time() - start:.1f}s)"))
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}", flush=True)
    time.sleep(crucible.REQUEST_DELAY)


def lodestone_page1():
    page, _ = crucible.http_get(f"{crucible.LODESTONE_URL}?region=na")
    meta, entries = crucible.parse_lodestone_meta(page), crucible.parse_lodestone_entries(page)
    return len(entries) > 0, f"{len(page):,} bytes, {len(entries)} entries, season {meta['season']}, " \
                             f"updated label {meta['updated_raw']!r}"


def lodestone_page2():
    body, headers = crucible.http_get(f"{crucible.LODESTONE_URL}?region=na&page=2",
                                      headers={"X-Requested-With": "XMLHttpRequest"})
    entries = crucible.parse_lodestone_entries(body)
    return len(entries) > 0, f"{len(entries)} entries, x-more={headers.get('x-more')}"


def lodestone_all_regions():
    counts = {}
    for region in ("eu", "jp", "oc"):
        page, _ = crucible.http_get(f"{crucible.LODESTONE_URL}?region={region}")
        counts[region] = len(crucible.parse_lodestone_entries(page))
        time.sleep(crucible.REQUEST_DELAY)
    return all(counts.values()), f"page-1 entries {counts}"


def lodestone_character():
    page, _ = crucible.http_get(crucible.CHARACTER_RANKING_URL.format("25673583"))
    bd = crucible.parse_breakdown(page)
    return bool(bd and bd["boards"]), (f"breakdown score {bd['score']}, {len(bd['boards'])} boards" if bd
                                       else "page fetched but no Crucible breakdown found")


def korea():
    page, _ = crucible.http_get(crucible.KR_URL)
    n = page.count('<li class="crucible_rank_item">')
    return n > 0, f"{len(page):,} bytes, {n} rank entries"


def china():
    body, _ = crucible.http_get(crucible.CN_API + "getBeastTamerSeasonStage",
                                headers={"Referer": crucible.CN_REFERER})
    payload = json.loads(body)
    data = payload.get("data") or {}
    return payload.get("code") == 10000, f"code {payload.get('code')}, stage {data.get('stage')}, season {data.get('season')}"


def china_ranking():
    # Off-season the current ranking is closed; season 1's results are always available.
    body, _ = crucible.http_get(crucible.CN_API + "getBeastTamerRanking?season_id=1",
                                headers={"Referer": crucible.CN_REFERER})
    payload = json.loads(body)
    rows = (payload.get("data") or {}).get("rank") or []
    return payload.get("code") == 10000 and len(rows) > 0, f"code {payload.get('code')}, {len(rows)} rows"


def image(url: str):
    def run():
        data, headers = crucible.http_get(url, binary=True)
        return len(data) > 500, f"{len(data):,} bytes, {headers.get('Content-Type')}"
    return run


def main() -> int:
    print(f"Python {sys.version.split()[0]}, SQLite {crucible.sqlite3.sqlite_version}\n", flush=True)
    check("Lodestone NA ranking, page 1", lodestone_page1)
    check("Lodestone NA ranking, page 2 (XHR)", lodestone_page2)
    check("Lodestone EU/JP/OC ranking", lodestone_all_regions)
    check("Lodestone character standings", lodestone_character)
    check("Korea ranking (ff14.co.kr)", korea)
    check("China season API (sdo.com)", china)
    check("China ranking API (sdo.com)", china_ranking)
    check("Lodestone headshot CDN", image(
        "https://img2.finalfantasyxiv.com/f/0df0c3dfa79cae2ac53eea127f04617f_b937560c841465f7c4bc8eb47ea7948afc0.jpg"))
    check("Korea portrait sprite", image(crucible.KR_ASSET_BASE + "img/char.png"))
    check("China race portrait", image(crucible.CN_FACE_URL.format("6-12-1")))

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed", flush=True)

    summary = Path(__import__("os").environ.get("GITHUB_STEP_SUMMARY", ""))
    if summary.name:  # nice table on the workflow run page
        lines = ["| Check | Result | Detail |", "|---|---|---|"]
        lines += [f"| {n} | {'✅' if ok else '❌'} | {d.replace('|', '/')} |" for n, ok, d in results]
        summary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
