# Historical Crucible Rankings

A daily history of the FFXIV Crucible of the Unbroken (Beastmaster) leaderboards for every region: NA, EU, JP, OC, KR and CN. It keeps each day's rankings, each season's final standings, player headshots and Lodestone score breakdowns, and shows them in a static site.

The site is in `docs/`, which GitHub Pages serves. It needs no server; you can also open `docs/index.html` straight from disk.

## Daily update

```powershell
python crucible.py scrape     # leaderboards, then headshots, then score breakdowns, into data/
python build.py               # data/ -> docs/
```

Then commit and push `docs/`. Running the scrape more than once a day is harmless: an unchanged ranking is logged as `unchanged`. One region failing doesn't stop the others, and the next run picks up anything missed.

## Layout

| Path | Contents |
|---|---|
| `crucible.py` | Scraper. Fetches the leaderboards, season state, headshots and Lodestone breakdowns into `data/` |
| `build.py` | Exports `data/crucible.db` into the site's data files under `docs/` |
| `viewer.html` | The page. `build.py` copies it to `docs/index.html` |
| `assets/ui/` | Beastmaster UI art from the BST reference project |
| `data/` | Scraper state: database, headshots, raw page archive and log. Kept local; see `.gitignore` |
| `docs/` | The published site |

### What's in docs/

| Path | Contents |
|---|---|
| `index.html` | The viewer, with relative paths so it works under the `/historical-crucible-rankings/` Pages address |
| `api/overview.js` | Seasons, snapshot list, build time and shard counts |
| `api/snapshots/<id>.js` | One ranking (daily or final), with movement and score change already compared to the previous snapshot |
| `api/final/<season>.js` | The All-regions combined final standings |
| `api/search.js` | Every player once per region, searched in the browser |
| `api/players/<n>.js` | Player histories in 128 shards |
| `api/breakdowns/<n>.js` | Lodestone score breakdowns and hidden-profile notes in 32 shards |
| `assets/`, `avatars/` | UI art and captured headshots |

Player and breakdown files are grouped into shards by an FNV-1a hash of the key. That avoids thousands of tiny files. The viewer computes the same hash to find the right shard (`shardOf()` in `viewer.html`, `fnv1a()` in `build.py`). If you change either one, change both.

The data files are `.js`, not `.json`, because browsers block `fetch()` for pages opened from disk (`file://`) but still run `<script>` tags. Each file is one line, `(window.__crucible=…)["api/overview"]={…JSON…};`. The viewer's `getJSON()` adds a script tag for the file and reads the data out of `window.__crucible`.

## Notes

- **Data sources:** NA/EU/JP/OC come from the Lodestone (top 300, with character IDs). KR comes from ff14.co.kr. CN comes from the ff14act.web.sdo.com API. Only Lodestone characters have score breakdowns, and only when the player's standings page is public. About 6% are.
- **Seasons:** each region's final standings are saved once when a season ends. When a new season starts, scores carried over from the previous season are ignored.
- **`data/` stays local.** The database and headshot originals live on the machine that runs the scraper. Only `docs/` needs to be pushed.
- **`crucible.py serve`** belongs to the original live-server version and doesn't work with this page. Open `docs/index.html` instead.
- **Game art:** the UI art and headshots belong to Square Enix. See the FINAL FANTASY XIV Materials Usage License before publishing.
