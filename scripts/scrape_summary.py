#!/usr/bin/env python3

"""
Adds up what scrape_signbank.py recorded for each letter (--stats-file), prints
whether the scrape covered the site, and exits non-zero if it did not.

The scrape builds on the existing data: a letter that could not be scraped, a
results page that came back short or a word page that did not parse all leave
the old entries as they were. Any of those gives a run that says "no new data"
and looks exactly like a week in which Signbank changed nothing, which is the
usual week. This is what tells the two apart.

In GitHub Actions the same summary goes on the run's page.
"""

import argparse
import json
import os
import string
import sys
from pathlib import Path

# Limits on what a healthy scrape leaves unscraped. From seven weekly runs,
# 11 Oct to 20 Dec 2026: Signbank listed the same 29 words it does not show
# every week, between 1 and 11 word pages a week came back bad once (those are
# now fetched again, so few should be left), and every entry in the data was in
# the index.

# Word pages that still did not parse after being fetched again.
MAX_FAILED_PAGES = 20
# Words Signbank lists but does not show. A jump means word pages have stopped
# answering at the addresses the index gives, not that 100 signs were hidden.
MAX_NOT_PUBLIC = 100
# Entries taken out of the data because Signbank no longer has them. A few in a
# week is Signbank editing its dictionary; many means something is answering
# "not found" for words that are there, and the output is not to be trusted.
MAX_REMOVED = 25


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stats-dir", required=True, type=Path)
    parser.add_argument(
        "--letters",
        nargs="*",
        default=list(string.ascii_lowercase),
        help="The letters this scrape was meant to cover (default: a to z)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    totals = {
        "index_pages": 0,
        "index_words": 0,
        "entries_parsed": 0,
        "sub_entries_parsed": 0,
    }
    recovered = []
    not_public = []
    failed = []
    removed = []
    unlisted_but_shown = []
    letters_missing = []

    for letter in args.letters:
        path = args.stats_dir / f"{letter}.json"
        if not path.exists():
            letters_missing.append(letter)
            continue
        stats = json.loads(path.read_text())
        for key in totals:
            totals[key] += stats[key] or 0
        recovered += stats["recovered_on_retry"]
        not_public += stats["not_public"]
        failed += stats["failed"]
        removed += stats["removed"]
        unlisted_but_shown += stats["unlisted_but_shown"]

    problems = []
    if letters_missing:
        problems.append(
            f"These letters were not scraped: {' '.join(letters_missing)}. Their "
            f"entries are the old ones."
        )
    if len(failed) > MAX_FAILED_PAGES:
        problems.append(
            f"{len(failed)} word pages did not parse even after being fetched "
            f"again (limit {MAX_FAILED_PAGES}). Either the site is serving bad "
            f"pages or its page layout changed; the saved pages are in bad_pages/."
        )
    if len(not_public) > MAX_NOT_PUBLIC:
        problems.append(
            f"Signbank listed {len(not_public)} words it then did not show "
            f"(limit {MAX_NOT_PUBLIC}; it was 29 every week in late 2026). Word "
            f"pages have probably stopped answering at the addresses the index gives."
        )
    if len(removed) > MAX_REMOVED:
        problems.append(
            f"{len(removed)} entries were removed because Signbank no longer "
            f"has them (limit {MAX_REMOVED}). That many in one week is more "
            f"likely the site misbehaving than real removals."
        )

    rows = [
        (
            "Letters scraped",
            f"{len(args.letters) - len(letters_missing)} of {len(args.letters)}",
        ),
        ("Index pages read", f"{totals['index_pages']:,}"),
        ("Words in Signbank's index", f"{totals['index_words']:,}"),
        (
            "Entries scraped",
            f"{totals['entries_parsed']:,} ({totals['sub_entries_parsed']:,} signs)",
        ),
        ("Listed by Signbank but not shown to the public", f"{len(not_public):,}"),
        ("Word pages that needed fetching again", f"{len(recovered):,}"),
        ("Word pages that never parsed", f"{len(failed):,}"),
        ("Entries removed because Signbank no longer has them", f"{len(removed):,}"),
    ]
    notes = []
    if removed:
        notes.append(
            "Removed because Signbank no longer has them (check these in the "
            "data-update pull request): " + ", ".join(removed[:40])
        )
    if failed:
        notes.append(
            "Never parsed, so these entries are the old ones this week: "
            + ", ".join(f["url"].rsplit("/", 1)[-1] for f in failed[:40])
        )
    if unlisted_but_shown:
        notes.append(
            "No longer in Signbank's index although their pages are still "
            "there, so kept: " + ", ".join(unlisted_but_shown[:40])
        )

    print()
    print("Scrape summary")
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        print(f"  {label:<{width}}  {value}")
    for note in notes:
        print(f"  {note}")
    for problem in problems:
        print(f"  PROBLEM: {problem}")
    if not problems:
        print("  The scrape covered the site.")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        verdict = (
            "**The scrape did not cover the site.**"
            if problems
            else "The scrape covered the site."
        )
        lines = ["## Scrape summary", "", verdict, "", "| | |", "|---|---|"]
        lines += [f"| {label} | {value} |" for label, value in rows]
        lines += [""] + [f"- {text}" for text in problems + notes] + [""]
        with open(summary_path, "a") as f:
            f.write("\n".join(lines))
    if os.environ.get("GITHUB_ACTIONS"):
        for problem in problems:
            print(f"::error title=Scrape incomplete::{problem}")
        for note in notes:
            print(f"::warning title=Scrape::{note}")
    # For the data-update pull request's description.
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a") as f:
            f.write(f"removed={', '.join(removed)}\n")

    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
