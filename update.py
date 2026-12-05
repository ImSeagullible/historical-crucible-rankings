"""Scrape, rebuild the site, and publish it: the one command the scheduled task runs.

    python update.py              # scrape all regions, build docs/, commit + push if anything changed
    python update.py --no-push    # same, but stop after the local commit
    python update.py --no-scrape  # just rebuild and publish what's already in data/

Each step carries on past failures in an earlier one: a region that failed to scrape is logged and
the rest are still built and published, and the next scheduled run picks up whatever was missed.
A failed push leaves the commit in place locally; it goes out with the next successful push.
Everything is logged to data/scrape.log.

Exit codes: 0 all good; 1 some scraping failed (routine, the next run retries); 2 the build or the
publish failed (needs a look). The GitHub workflow only fails the run, and so emails, on 2.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from datetime import datetime, timezone

import build
import crucible

log = logging.getLogger("crucible.update")
EXIT_SCRAPE_PROBLEMS, EXIT_BROKEN = 1, 2


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=crucible.ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
    return result


def publish(push: bool) -> bool:
    """Commit docs/ if it changed, then bring the branch up to date with GitHub and push."""
    git("add", "-A", "docs")
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        log.info("Publish: docs/ unchanged, nothing to commit")
    else:
        files = len(git("diff", "--cached", "--name-only").stdout.split())
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        git("commit", "-q", "-m", f"Update rankings data ({stamp})", "--", "docs")
        log.info("Publish: committed %d changed files", files)

    if not push:
        log.info("Publish: --no-push, leaving commits local")
        return True
    try:
        # Pick up anything committed on GitHub (README edits, Pages settings) before pushing.
        git("pull", "-q", "--rebase", "--autostash", "origin", "main")
        ahead = git("rev-list", "--count", "origin/main..HEAD").stdout.strip()
        if ahead == "0":
            log.info("Publish: GitHub already up to date")
            return True
        git("push", "-q", "origin", "HEAD:main")
        log.info("Publish: pushed %s commit(s) to GitHub", ahead)
        return True
    except RuntimeError as e:
        if any((crucible.ROOT / ".git" / d).exists() for d in ("rebase-merge", "rebase-apply")):
            git("rebase", "--abort", check=False)  # never leave the repo stuck mid-rebase
        log.error("Publish: %s (commit kept locally; the next run will retry)", e)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape, rebuild and publish the Crucible rankings site")
    ap.add_argument("--no-push", action="store_true", help="commit locally but don't push to GitHub")
    ap.add_argument("--no-scrape", action="store_true", help="skip scraping; rebuild and publish only")
    args = ap.parse_args()

    crucible.DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(crucible.LOG_PATH, encoding="utf-8")]
    if sys.stdout is not None:  # pythonw (scheduled task) has no console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    log.info("=== Update started%s ===", " (no scrape)" if args.no_scrape else "")
    status = 0
    if not args.no_scrape:
        regions = list(crucible.REGIONS)
        for step in (lambda: crucible.cmd_scrape(regions), lambda: crucible.cmd_avatars(regions),
                     lambda: crucible.cmd_breakdowns(regions)):
            try:
                status |= step()
            except Exception:
                log.exception("Update: step failed, continuing")
                status = 1
    try:
        build.build()
    except Exception:
        log.exception("Update: build failed; not publishing")
        return EXIT_BROKEN
    if not publish(push=not args.no_push):
        status = EXIT_BROKEN
    log.info("=== Update finished (%s) ===", "with problems, see above" if status else "ok")
    return status


if __name__ == "__main__":
    sys.exit(main())
