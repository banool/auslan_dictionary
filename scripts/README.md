# Scripts

Scripts for scraping data from Auslan Signbank.

## Prerequisites

Install [uv](https://github.com/astral-sh/uv) for Python dependency management.

## Quick Start

### Automated Scraping (GitHub Actions)

The scrape runs automatically as the **Scrape Signbank** workflow
(`.github/workflows/scrape-signbank.yaml`): weekly (Sundays 04:00 UTC) and on
manual dispatch. It runs `scrape.sh` + `move_data.sh` and opens/updates a single
rolling data-update PR (branch `automated/update-signbank-data`, label
`data_update`) whenever the scraped data differs from what's committed.

To trigger a run by hand: **Actions → Scrape Signbank → Run workflow**, or
`gh workflow run scrape-signbank.yaml`.

Each run's page carries a **Scrape summary**: how many index pages and words Signbank listed, how many entries were scraped, and what could not be (see "Did the scrape cover the site?" below). A run in which the walk was incomplete fails instead of reporting "no new data".

The workflow's first job, "Signbank is up", asks auslan.org.au for its home page. If the site is down that job fails within a few minutes and the scrape is skipped. That is an outage on their side and there is nothing to fix here: the next weekly run tries again, and the app does not use the site at run time.

> This previously ran as a weekly CronJob on the home k8s cluster
> (`server-platform`, now disabled) via `create_data_update_pr.sh`. That script
> is kept below for reference / local use, but the workflow no longer calls it —
> `create-pull-request` handles the branch/commit/PR instead of the old git
> dance.

For automated scraping on a server that creates a PR automatically (legacy):

```bash
cd /var/www/auslan/scripts
uv run bash create_data_update_pr.sh
```

This will:
1. Create a new branch with a timestamp (e.g., `update_data_20240115_143022`).
2. Scrape all data.
3. Create a PR if there are changes.

### Local Scraping (Manual)

For running locally with manual PR creation:

```bash
cd scripts

# Step 1: Run the full scrape (includes the dead-media filter phase)
uv run ./scrape.sh |& tee ~/run-out.log

# Step 2: Review the output
# Check all_letters.json looks correct
# Optionally diff against current data:
diff all_letters.json ../assets/data/data.json | head -100

# Step 3: Move data into place (updates latest_version)
uv run ./move_data.sh

# Step 4: Review and commit
git diff
git add -A
git commit -m "Update signbank data"

# Step 5: Create PR
git checkout -b banool/update-data-$(date +%Y%m%d)
git push -u origin HEAD
gh pr create --fill
```

## Scraping Options

### Full Scrape

```bash
uv run ./scrape.sh
```

This scrapes categories first, then entries letter by letter, then removes
videos that 404 on the media host (see `filter_dead_media.py` below).

### Resume an Interrupted Scrape

The scraper automatically saves progress after each letter. If interrupted, or stopped at a letter that failed, just run it again:

```bash
uv run ./incremental_scrape.sh
```

It will skip already-completed letters and resume from where it left off.

### Force a Fresh Start

To ignore existing progress and start fresh:

```bash
uv run ./incremental_scrape.sh --fresh
```

### Start from a Specific Letter

To start (or resume) from a specific letter:

```bash
uv run ./incremental_scrape.sh --from d
```

## Individual Scripts

### scrape_categories.py

Scrapes category data from the site:

```bash
uv run python scrape_categories.py -d --output-file ../assets/data/categories.json
```

### scrape_signbank.py

Scrapes entry data. Usually called via `incremental_scrape.sh`, but can be run directly:

```bash
# Scrape specific letters
uv run python scrape_signbank.py -d \
    --letters a b c \
    --categories-file ../assets/data/categories.json \
    --existing-file ../assets/data/data.json \
    --output-file output.json

# Scrape specific URLs
uv run python scrape_signbank.py -d \
    --urls 'https://auslan.org.au/dictionary/words/hello-1.html' \
    --categories-file ../assets/data/categories.json \
    --output-file output.json
```

### scrape_summary.py

Adds up the per-letter counts that `scrape_signbank.py --stats-file` writes into `scrape_stats/`, prints the summary, and exits non-zero if the scrape was incomplete. `incremental_scrape.sh` runs it at the end.

### test_scrape_signbank.py

Runs the whole a to z scrape against a stand-in for Signbank on localhost, built from Signbank's own page templates, and checks that pages which come back wrong are fetched again and that an incomplete scrape fails. It needs no network and takes about a minute. CI runs it when anything under `scripts/` changes.

```bash
uv run python -m unittest test_scrape_signbank -v
```

### filter_dead_media.py

Removes videos that 404 on the media host from a scraped data file, pruning sub_entries/entries left empty. Run automatically as the final phase of `scrape.sh`, but works standalone on any v1-shaped file. A URL is only removed after `--dead-attempts` (default 5) authentic Swift 404s across rounds spaced `--recheck-delay` seconds apart; anything that never resolves to alive-or-dead fails the run rather than guessing. Writes full per-attempt evidence to `media_filter_report/report.json`.

```bash
# Clean the committed data in a standalone pass, extra-patient re-checks.
uv run python filter_dead_media.py --input ../assets/data/data.json \
    --output all_letters.json --recheck-delay 300
```

Exit codes: `0` cleaned output written; `2` too many dead URLs (`--max-dead-fraction`, output not written — protects against a host-side event gutting the dictionary); `3` some URLs never resolved (output not written).

### verify_removed_media.py

Independently confirms (different code path, request shape, and pacing — deliberately so) that every URL the filter removed authentically 404s. Diffs the pre-/post-filter files itself, fails (exit 1) on any removal that answers alive or can't be confirmed, and spot-checks a sample of kept URLs. CI runs it before the data-update PR can open.

```bash
uv run python verify_removed_media.py \
    --before all_letters_prefilter.json --after all_letters.json
```

### archive_orphaned_media.py

Lists R2 mirror objects that `data-v2.json` no longer references and, with `--archive`, moves them to the `archive/` prefix (server-side copy + delete — nothing is ever hard-deleted, and moving an object back undoes a mistake). Manual housekeeping, not in CI. Needs the R2 env vars from `secrets.env`, like `sync_media_to_r2.py`.

```bash
uv run python archive_orphaned_media.py            # list only
uv run python archive_orphaned_media.py --archive  # list + move
```

### move_data.sh

Moves scraped data into place and updates `latest_version`:

```bash
uv run ./move_data.sh
```

### backup_videos.py

Downloads every sign video referenced by `assets/data/data.json` into a local directory tree, for an offline backup that doubles as a drop-in mirror. `--dest` is required.

```bash
# Back up everything (long-running: ~5.5k unique files, several GB).
uv run python backup_videos.py --dest /path/to/backup

# Quick test against the first 20 unique videos.
uv run python backup_videos.py --dest /tmp/auslan_test --limit 20

# Re-check sizes of already-downloaded files and repair any mismatches.
uv run python backup_videos.py --dest /path/to/backup --verify
```

Key behaviours:

- **Idempotent.** Re-running only fetches what's missing; existing files are skipped (use `--verify` to also re-check sizes via a HEAD request and repair mismatches). Downloads land in a `.part` file that is atomically renamed on completion, so an interrupted run never leaves a complete-looking partial behind.
- **Faithful layout.** Files are stored under `<dest>/<url-path>`, preserving the exact names and directory structure from the source (e.g. `<dest>/v1/AUTH_.../staticauslanorgau/mp4video/11/11450.mp4`). Each file's mtime is set from the server's `Last-Modified` header.
- **Resilient.** The source object store is slow and flaky, so each request retries with exponential backoff (12 tries, capped at 120s) and honours `Retry-After` on `429`/`503` responses. A `404` is recorded as `missing` and the run continues.
- **Manifest.** Writes `<dest>/backup_manifest.json` summarising every URL (`ok`/`skipped`/`missing`/`failed`) plus totals.

To operate it as a mirror, point a static file server at `<dest>` and replace `https://object-store.rc.nectar.org.au` with your mirror's host in the video URLs (the path after the host is unchanged). If `--dest` points inside the repo, add it to `.gitignore` so the multi-GB blob is never committed.

## Did the scrape cover the site?

The scrape starts from the committed data and replaces each entry it manages to read, so anything it cannot read keeps its old entry (only a word Signbank itself answers "not found" for is taken out, see below). An incomplete scrape therefore looks the same as a week in which Signbank changed nothing, which is most weeks: the data did not change between June and December 2026. The summary at the end of `incremental_scrape.sh` is what tells them apart. It counts:

- **Letters scraped.** The run stops and fails at the first letter that fails three attempts. Running `incremental_scrape.sh` again carries on from that letter.
- **Index pages read and words in Signbank's index.** An index page that lists no words is fetched again, and the letter fails if it stays empty.
- **Entries scraped.**
- **Listed by Signbank but not shown to the public.** Signbank's search lists some keywords whose word page it then declines to show (see below). It was the same 29 words every week in late 2026. These are not errors. The run fails above 100, which would mean word pages have stopped answering at the addresses the index gives.
- **Word pages that needed fetching again.** Signbank now and then answers 200 with something other than the page asked for (1 to 11 of about 12,350 pages a week in late 2026, different pages each week). Such a page is fetched up to four times.
- **Word pages that never parsed.** The entry keeps its old data and the page's body is saved in `bad_pages/` (uploaded with the run as the `scrape-diagnostics` artifact). More than 20 under one letter fails that letter at once, and more than 20 in all fails the run.
- **Entries removed because Signbank no longer has them.** See the next section.

## When an entry is removed

An entry leaves the data when Signbank no longer has the word: either it has dropped it, or it still lists it but has stopped showing it to the public (the sign was made a variant of another, or tagged crude). The removal shows up in the weekly data-update pull request, which names the words in its description, so nothing goes without being looked at.

The scrape removes an entry only when the word's own page answers "not found" on four fetches in a row. An index that leaves a word out is not enough: the word's page is then asked for directly, and if it is still there the entry is kept and the summary says so. A page that comes back as anything else (an error, the wrong page) never removes anything. More than 10 removals under one letter fails the letter with nothing removed, and more than 25 in all fails the run, because that many at once is the site misbehaving and not Signbank editing its dictionary.

In the app, saved videos of a removed word stay in people's lists but are hidden while the word is not in the data, and show again if it comes back.

## How Signbank works

Signbank is open source, and reading it answers most questions about odd scraper behaviour faster than probing the site: [signbank-dictionary](https://github.com/stevecassidy/signbank-dictionary) (the dictionary's views and templates), [signbank-video](https://github.com/stevecassidy/signbank-video) (the video player) and [signbank-modular](https://github.com/stevecassidy/signbank-modular) (the site that ties them together). The public repositories were last changed in January 2022, so check anything that matters against the live pages. What the scraper relies on, from `dictionary/views.py` and the templates:

- **The address.** The site is served from `https://auslan.org.au`; `www.` and plain `http` redirect to it, which costs a request each time, so the scripts use the address directly and warn if they are redirected to another host.
- **The index.** `/dictionary/search/?query=a&page=1` lists keywords that start with the query, case ignored, 49 to a page, and only those with at least one published sign. Each links to `/dictionary/words/<keyword>-1.html`.
- **Word pages.** `/dictionary/words/<keyword>-<n>.html` is the nth sign for a keyword. The buttons at the top right link to the keyword's other signs, which is how sub-entries are found.
- **Words that are listed but not shown.** The word page leaves out signs that are variants of another sign and, for visitors who are not signed in, signs tagged as crude. A keyword with nothing left answers 404. The site turns that into a redirect to the same address with a `/` on the end, which serves a "page not found" body with a 200. That trailing slash is how the scraper recognises them.
- **Variants.** A sign's variants are shown on its page as thumbnails, each with its own video, and each opens `/dictionary/variant/<idgloss>.html` with that variant's own keywords, definitions and regions. The scraper takes every video on the page, so the videos after a sub-entry's first are its variants and its definitions signed in Auslan (in December 2026 about 2,200 and 1,300 of them); it does not read the variants' own pages, so a variant's regions are not recorded.
- **Regions.** A sign has one map image per region it is used in, named `<Dialect>.png` or `<Dialect>-traditional.png`. The scraper reads only the first image and only knows the `-traditional` names, so a sign with several regions gets the first one only, and about 15 signs whose first map is a plain one get no regions (the "unexpected regions image" warnings).

## Progress Files

The scraper creates several files to track progress:

- `scrape_state.txt` - List of completed letters
- `scrape_progress.json` - Current accumulated data
- `scrape_stats/` - One file per completed letter with what was and was not scraped
- `all_letters.json` - Final output (copy of progress when complete)

These can be safely deleted to start fresh, or will be automatically managed by `--fresh`.

## Troubleshooting

### The run failed at "Signbank is up"

auslan.org.au did not answer. Check it from a browser; if it is down there too, wait for the next weekly run or start one by hand once it is back.

### The run failed with "The scrape was incomplete"

The summary on the run's page says which limit was passed, and the `scrape-diagnostics` artifact holds the per-letter counts and any saved bad pages. Many pages that never parsed with the site otherwise up usually means the page layout changed: compare a saved page with what `parse_information` and `parse_subpage` look for.

### Scrape keeps failing on a specific letter

The run stops at that letter. Its last lines say why: an index page that stayed empty, too many pages that never parsed, or too many entries that Signbank suddenly answers "not found" for.

Try running just that letter with more debug output:

```bash
uv run python scrape_signbank.py -d \
    --letters x \
    --categories-file ../assets/data/categories.json \
    --existing-file scrape_progress.json \
    --output-file test.json
```

### Video URLs are returning errors

Some video URLs on the site are broken (Signbank lists videos whose objects are gone from the media host). `scrape.sh` filters these out automatically in its final phase; see `filter_dead_media.py` above. Expect the same ~1-2% of URLs to be re-removed every scrape for as long as Signbank keeps listing them.

### Rate limiting

The scraper includes basic rate limiting. If you're getting many failures, try reducing concurrency by editing `--num-workers` in the Python scripts (default is 8).

## Updating Just Categories

To update category data without re-scraping all entries:

```bash
# Scrape fresh categories
uv run python scrape_categories.py -d --output-file ../assets/data/categories.json

# Re-apply categories to existing data (pass a dummy URL)
uv run python scrape_signbank.py -d \
    --existing-file ../assets/data/data.json \
    --categories-file ../assets/data/categories.json \
    --urls 'https://auslan.org.au/dictionary/words/age-1.html' \
    --output-file /tmp/data.json

cp /tmp/data.json ../assets/data/data.json
```
