# Historical Crucible Rankings

A daily history of the FFXIV Crucible of the Unbroken (Beastmaster) leaderboards for every region: NA, EU, JP, OC, KR and CN. It keeps each day's rankings, each season's final standings, player headshots and Lodestone score breakdowns, and shows them in a static site.

The site is in `docs/`, which GitHub Pages serves. It needs no server; you can also open `docs/index.html` straight from disk.

## Updating

`update.py` does the whole update in one go. It scrapes the leaderboards, headshots and score breakdowns into `data/`, rebuilds `docs/`, and then commits and pushes `docs/`, but only if something changed:

```powershell
python update.py              # the full update
python update.py --no-push    # commit locally, don't push
python update.py --no-scrape  # rebuild and publish what's already in data/
```

GitHub Actions runs it on a schedule (`.github/workflows/update.yml`): hourly from 08:17 to 14:17 UTC (3:17 to 9:17 AM US Eastern), plus 02:17 and 20:17 UTC. Korea posts its new ranking around 06:00 UTC, but the Lodestone and China post somewhere between about 08:40 and 14:00 UTC, so most runs fall in that window. GitHub often starts scheduled runs late or skips them, so there are several chances each day. To run it on demand, go to Actions → Update rankings → Run workflow.

`install_task.ps1` is the older alternative of running it from a Windows PC every 4 hours. Don't use it together with the Actions workflow, because both would push.

**When something fails:**
- One region failing (maintenance, a site down, a page missing partway through) doesn't stop the others. That region is logged, everything else is built and pushed, and the next run tries it again. Each site shows a ranking for about 24 hours, so there are several chances to catch every day.
- Runs with nothing new commit nothing. The page shows when the data last actually changed.
- If the push fails (for example, no network), the commit stays local and goes up with the next successful push. GitHub changes such as README edits are pulled in before each push.

The individual steps can also be run separately: `python crucible.py scrape`, then `python build.py`.

## Layout

| Path | Contents |
|---|---|
| `crucible.py` | Scraper. Fetches the leaderboards, season state, headshots and Lodestone breakdowns into `data/` |
| `build.py` | Exports `data/crucible.db` into the site's data files under `docs/` |
| `update.py` | Scrape, build, commit and push: what the scheduled task runs |
| `install_task.ps1` | Installs or removes the scheduled task |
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

- **Data sources:** NA/EU/JP/OC come from the Lodestone (top 300, with character IDs). KR comes from ff14.co.kr. CN comes from the ff14act.web.sdo.com API. Only Lodestone characters have score breakdowns, and only when the player's standings page is public. About 6% are. Public players are captured with each new ranking. Hidden players are re-checked every 2 days, so someone who makes their standings public shows up within about 2 days.
- **Seasons:** each region's final standings are saved once when a season ends. When a new season starts, scores carried over from the previous season are ignored.
- **Database backups:** the `data` release holds `crucible.db` (the latest, which every run reads and replaces) plus dated copies, `crucible-YYYY-MM-DD.db`, one per day. The latest copy from each day is kept for 30 days, and the copy from the 1st of each month is kept indefinitely. To roll back, download the dated copy you want, delete `crucible.db` from the release, and upload the old file renamed to `crucible.db`. The next run builds from it. Any days after that copy are lost unless the sites still show them.
- **`data/` stays local.** The database and headshot originals live on the machine that runs the scraper. Only `docs/` needs to be pushed.
- **`crucible.py serve`** belongs to the original live-server version and doesn't work with this page. Open `docs/index.html` instead.
- **Game art:** the UI art and headshots belong to Square Enix. See the FINAL FANTASY XIV Materials Usage License before publishing.
