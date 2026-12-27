#!/usr/bin/env python3

"""
This script scrapes the Auslan Signbank website and builds up JSON
with this format:

{
    "word": [
        {
            video_links: ["link1", "link2"],
            keywords: ["keyword1", "keyword2"],
            regions: ["northern", "qld", "nsw", "act"],
            definitions: {
                "heading1": [
                    "subdefintion1",
                    "subdefinition2",
                ],
                "heading2": [
                    "subdefintion1",
                    "subdefinition2",
                ],
            },
        ],
    },
}

Note: For a single entry, there can be multiple sub entries. This means
the entry will have multiple sub entries that each might have multiple
videos, their own definitions, and so on.
"""

import argparse
import asyncio
import json
import os
import re
import string
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

from bs4 import BeautifulSoup

from common import LOG, get_pages_html, strip_media_base
from scrape_categories import describe_bad_response

# The address Signbank serves from. http://www.auslan.org.au, which this used
# until December 2026, redirects here, so every page cost an extra request or
# two. SIGNBANK_SITE_ROOT points the scraper at a local stand-in for the site
# (test_scrape_signbank.py); nothing else sets it.
SITE_ROOT = os.environ.get("SIGNBANK_SITE_ROOT", "https://auslan.org.au")
LETTER_PAGE_TEMPLATE = SITE_ROOT + "/dictionary/search/?query={letter}&page={page}"

WORDS_PAGE_BASE = SITE_ROOT + "/dictionary/words/"

# Signbank now and then answers 200 with a page that is not the one asked for
# (between 1 and 11 of about 12,350 word pages a week in late 2026, different
# pages each week). Such a page is fetched again, this many times in all, with
# a pause of BAD_PAGE_RETRY_DELAY seconds times the attempt number in between.
BAD_PAGE_ATTEMPTS = 4
BAD_PAGE_RETRY_DELAY = float(os.environ.get("SIGNBANK_BAD_PAGE_RETRY_DELAY", "5"))

# An entry in the existing data that Signbank no longer has is removed (see
# main). More than this many under one letter means something else is wrong (an
# index that came back short, a site answering "not found" for pages it has),
# not that Signbank dropped that many words: its index did not change by one
# word between October and December 2026. The letter fails, and
# incremental_scrape.sh tries it again.
MAX_GONE_PER_LETTER = 10

# More word pages than this under one letter that never parse means the site is
# serving bad pages or its layout changed. The letter fails at once, since each
# such page costs four fetches and half a minute of waiting.
MAX_FAILED_PER_LETTER = 20


# IMPORTANT:
# Keep this in sync with lib/types.dart, the indexes must line up.
class Region(IntEnum):
    EVERYWHERE = 0
    SOUTHERN = 1
    NORTHERN = 2
    WA = 3
    NT = 4
    SA = 5
    QLD = 6
    NSW = 7
    ACT = 8
    VIC = 9
    TAS = 10

    @classmethod
    def regions_from_link(cls, link):
        d = {
            "/img/maps/Auslan/AustraliaWide-traditional": [e.value for e in cls],
            "/img/maps/Auslan/SouthernDialect-traditional": [
                cls.SOUTHERN,
                cls.WA,
                cls.NT,
                cls.SA,
                cls.VIC,
                cls.TAS,
            ],
            "/img/maps/Auslan/NorthernDialect-traditional": [
                cls.NORTHERN,
                cls.QLD,
                cls.NSW,
                cls.ACT,
            ],
            "/img/maps/Auslan/WesternAustralia-traditional": [cls.WA],
            "/img/maps/Auslan/NorthernTerritory-traditional": [cls.NT],
            "/img/maps/Auslan/SouthAustralia-traditional": [cls.SA],
            "/img/maps/Auslan/Queensland-traditional": [cls.QLD],
            "/img/maps/Auslan/NewSouthWales-traditional": [cls.NSW, cls.ACT],
            "/img/maps/Auslan/Victoria-traditional": [cls.VIC],
            "/img/maps/Auslan/Tasmania-traditional": [cls.TAS],
        }
        updated = {}
        for k, v in d.items():
            updated[k] = v
            updated["/static" + k] = v
        regions = None
        for link_substring in updated.keys():
            if link_substring in link:
                return d[link_substring]
        return regions


@dataclass
class Entry:
    entry_in_english: str
    sub_entries: List["SubEntry"]
    categories: List[str]
    entry_type: str = "WORD"  # They're all words for now.

    # We return the dict inside another dict keyed by entry_in_english. Later on we'll
    # collapse this into a list of dicts but for now this helps when we're starting
    # with existing data.
    def get_dict(self):
        sub_entries = [sw.get_dict() for sw in self.sub_entries]
        return {
            self.entry_in_english: {
                "entry_in_english": self.entry_in_english,
                "sub_entries": sub_entries,
                "categories": self.categories,
                "entry_type": self.entry_type,
            },
        }


@dataclass
class SubEntry:
    video_links: List[str]
    keywords: List[str]
    definitions: Dict[str, List[str]]
    regions: List[str]

    def get_dict(self):
        return {
            "video_links": self.video_links,
            "keywords": self.keywords,
            "definitions": self.definitions,
            "regions": self.regions,
        }


async def get_word_page_urls(executor, letters=None) -> Tuple[List[str], int]:
    """
    Returns the URLs of the word pages Signbank's index lists for these
    letters, and how many index pages they came from.

    This scrapes the site pretty much like this:

    words_urls = []
    for letter:
        for results_page in letter:
            for word_url in results_page:
                words_urls.append(word_url)
    """

    letters = letters or string.ascii_lowercase

    # Get the HTML for the first page of each letter.
    first_letter_pages_urls = [
        LETTER_PAGE_TEMPLATE.format(letter=letter, page=1) for letter in letters
    ]
    first_letter_pages_html = await get_index_pages(executor, first_letter_pages_urls)
    for html in first_letter_pages_html:
        if urlparse(html.url).netloc != urlparse(SITE_ROOT).netloc:
            LOG.warning(
                f"Signbank redirected {SITE_ROOT} to {urlparse(html.url).netloc}. "
                f"Every page costs an extra request until SITE_ROOT is changed "
                f"to match."
            )
            break

    # Count how many pages there are for each letter.
    letters_to_num_pages = {}
    for idx, html in enumerate(first_letter_pages_html):
        letter = letters[idx]

        soup = BeautifulSoup(html.text, "html.parser")
        pages_list = soup.find_all("ul")[-1]
        last_pages_button = pages_list.find_all("li")[-1]
        try:
            num_pages = int(last_pages_button.text)
        except ValueError:
            LOG.debug(f"Only one page for letter {letter}")
            num_pages = 1

        letters_to_num_pages[letter] = num_pages

    # Get the URLs for all of the letter pages.
    other_letter_pages_urls = []
    for letter in letters:
        num_pages = letters_to_num_pages[letter]
        for page in range(2, num_pages + 1):
            url = LETTER_PAGE_TEMPLATE.format(letter=letter, page=page)
            other_letter_pages_urls.append(url)

    # Get the HTML for all of the letter pages.
    letter_pages_html = first_letter_pages_html
    other_letter_pages_html = await get_index_pages(executor, other_letter_pages_urls)
    letter_pages_html += other_letter_pages_html

    # Get the word URLs from all the letter pages' HTML.
    word_page_urls = []
    for html in letter_pages_html:
        word_page_urls += word_urls_on_index_page(html)

    return word_page_urls, len(letter_pages_html)


def word_urls_on_index_page(html) -> List[str]:
    soup = BeautifulSoup(html.text, "html.parser")
    url_suffixes = [
        u["href"]
        for u in soup.find_all("a", href=True)
        if "dictionary/words/" in u["href"]
    ]
    return [SITE_ROOT + u for u in url_suffixes]


async def get_index_pages(executor, urls: List[str]) -> list:
    """
    Fetch search results pages, fetching again any that list no words. We only
    ask for a letter's first page and the pages its own page count names, so
    every one of them should list at least one word; one that does not is a bad
    response, and taking it as it comes would leave a page of words (49 of
    them) unvisited without a word in the log. Raises if a page stays empty.
    """
    pages = await get_pages_html(executor, urls)
    for idx, url in enumerate(urls):
        for attempt in range(1, BAD_PAGE_ATTEMPTS + 1):
            if word_urls_on_index_page(pages[idx]):
                break
            if attempt == BAD_PAGE_ATTEMPTS:
                query = re.search(r"query=(.*)&page=(\d+)", url)
                slug = f"index_{query.group(1)}_page_{query.group(2)}" if query else url
                raise RuntimeError(
                    f"Index page {url} listed no words in {attempt} attempts. "
                    + describe_bad_response(pages[idx], slug)
                )
            LOG.warning(
                f"Index page {url} listed no words (attempt {attempt}), "
                f"fetching it again"
            )
            await asyncio.sleep(BAD_PAGE_RETRY_DELAY * attempt)
            pages[idx] = (await get_pages_html(executor, [url]))[0]
    return pages


def word_from_url(url: str) -> Optional[str]:
    """The word a word page URL is for, e.g. "hay fever" for
    .../dictionary/words/hay%20fever-1.html. This is the word's
    entry_in_english: it held for all 8,681 entries in December 2026."""
    match = re.search(r"/dictionary/words/(.*)-\d+\.html/?$", url)
    return unquote(match.group(1)) if match else None


def is_not_public(html) -> bool:
    """
    Whether this response is Signbank declining to show a word it lists.

    Its search lists every keyword that has a published sign, but the word page
    leaves out signs that are variants of another sign and, for visitors who
    are not signed in, signs tagged crude. A keyword with nothing left answers
    404, which the site turns into a redirect to the same address with a slash
    on the end and a "page not found" body sent with a 200. There is nothing to
    scrape there and asking again does not change it (the same 29 words every
    week in late 2026).
    """
    return html.url.endswith(".html/")


def parse_definition(definition_div_html) -> Dict[str, List[str]]:
    """
    Given one definition div, return the heading of the div, e.g. "As Verb",
    and return a list of dict of heading -> a list of definitions under that heading.
    """
    heading = definition_div_html.find("h3").text

    definitions = []
    for span in definition_div_html.find_all("span"):
        if not span.next_sibling:
            continue
        definition = span.next_sibling.lstrip().rstrip()
        definitions.append(definition)

    return {heading: definitions}


class BadWordPage(Exception):
    """A response that does not parse as a word page. Carries the response, so
    the body that was at fault (the word's first page or one of its later
    ones) can be saved for a look."""

    def __init__(self, response, cause: Exception):
        super().__init__(f"{cause!r} on {response.url}")
        self.response = response


def parse_subpage_or_raise(html, word_str) -> "SubEntry":
    try:
        return parse_subpage(html, word_str)
    except Exception as e:
        raise BadWordPage(html, e) from e


async def parse_information(executor, html) -> Entry:
    soup = BeautifulSoup(html.text, "html.parser")

    # Get the word
    try:
        word = soup.find_all("em")[0].string
    except IndexError as e:
        raise BadWordPage(html, e) from e

    # Get the SubWord for this first page
    first_subword = parse_subpage_or_raise(html, word)
    sub_entries = [first_subword]

    # Get links to the subpages
    subpages_tags = soup.find_all("a", {"class": "btn btn-default navbar-btn"})
    subpages_urls = [WORDS_PAGE_BASE + t["href"] for t in subpages_tags]

    # Fetch their HTML
    # TODO: This part is synchronous and slow, surface this and gather it later.
    if subpages_urls:
        sub_entries_html = await get_pages_html(executor, subpages_urls)
    else:
        sub_entries_html = []

    # Pull subwords information from them
    additional_subwords = [
        parse_subpage_or_raise(html, word) for html in sub_entries_html
    ]
    sub_entries += additional_subwords

    return Entry(
        entry_in_english=word,
        sub_entries=sub_entries,
        categories=[],  # We fill this in later.
    )


def parse_subpage(html, word_str) -> SubEntry:
    soup = BeautifulSoup(html.text, "html.parser")

    # Get the keywords
    keywords_div = soup.find("div", {"id": "keywords"})
    keywords_lines = [line.lstrip() for line in keywords_div.text.split("\n")]
    keywords = [keyword.rstrip(",") for keyword in keywords_lines if keyword]
    keywords.remove("Keywords:")
    keywords.remove(word_str)

    # Get the video links
    video_links = [t["src"] for t in soup.find_all("source")]

    # Get the definitions
    definition_divs_html = soup.find_all("div", {"class": "definition-panel"})
    definitions = {}
    for definition_div_html in definition_divs_html:
        definitions.update(parse_definition(definition_div_html))

    # Get the regions image.
    regions_img_tags = soup.find_all("img", {"alt": "Region"})

    try:
        regions_img_link = [
            t["src"] for t in regions_img_tags if "Auslan/" in t["src"]
        ][0]
        try:
            # Derive the regions based on the image.
            regions = Region.regions_from_link(regions_img_link)
            if not regions:
                raise KeyError()
        except KeyError:
            # This implies a new img src.
            LOG.warning(f"Encountered unexpected regions image URL: {regions_img_link}")
            regions = []
    except IndexError:
        # This implies that there is no regions img (which is pretty common), or an issue with the scraper.
        LOG.debug(f"Failed to get regions information for {html.url}")
        regions = []

    return SubEntry(
        video_links=video_links,
        keywords=keywords,
        definitions=definitions,
        regions=regions,
    )


async def scrape_word(executor, url, html, in_data: bool):
    """
    Parse a word's page, fetching it again when it comes back wrong.

    Returns (outcome, entry, attempts, error). The outcome is "parsed" (entry
    is set), "not_public" (Signbank answers "not found" for this word, see
    is_not_public) or "failed" (the page never parsed).

    A word that is not in the existing data and is not shown is not asked for
    again: nothing of ours rides on it, and it is the same list every week. A
    word that is in the data is: "not_public" for it means the entry gets
    removed, so it takes every attempt agreeing.
    """
    always_not_public = True
    for attempt in range(1, BAD_PAGE_ATTEMPTS + 1):
        try:
            return "parsed", await parse_information(executor, html), attempt, None
        except Exception as e:
            error = e
        not_public = is_not_public(html)
        always_not_public = always_not_public and not_public
        if not_public and not in_data:
            return "not_public", None, attempt, error
        if attempt == BAD_PAGE_ATTEMPTS:
            break
        LOG.warning(
            f"{url} came back "
            + ('as "not found"' if not_public else f"wrong ({error})")
            + f" on attempt {attempt}, fetching it again"
        )
        await asyncio.sleep(BAD_PAGE_RETRY_DELAY * attempt)
        html = (await get_pages_html(executor, [url]))[0]
    return ("not_public" if always_not_public else "failed"), None, attempt, error


def get_existing_data(filename):
    with open(filename, "r") as f:
        existing_data = json.loads(f.read())
    return existing_data


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("-d", "--debug", action="store_true")
    urls_args = parser.add_mutually_exclusive_group()
    urls_args.add_argument("--urls", nargs="*", help="Specific URLs to look at")
    urls_args.add_argument(
        "--urls-file", help="File containing specific URLs to look at"
    )
    parser.add_argument("--letters", nargs="*", help="Fetch only these letters")
    # This should come from running scrape_categories.py
    parser.add_argument("--categories-file", required=True)
    output_args = parser.add_mutually_exclusive_group(required=True)
    output_args.add_argument("--output-file")
    output_args.add_argument("--stdout", action="store_true")
    parser.add_argument("--existing-file", help="Start with this file as the base")
    parser.add_argument(
        "--stats-file",
        help="Write counts of what was scraped, and what could not be, to this "
        "file as JSON (read by scrape_summary.py)",
    )
    parser.add_argument("--num-workers", type=int, default=8)
    return parser.parse_args()


async def main():
    args = parse_args()

    if args.debug:
        LOG.setLevel("DEBUG")
    else:
        LOG.setLevel("INFO")

    # Load up category data.
    category_data = get_existing_data(args.categories_file)
    word_to_categories = {}
    for category, words in category_data.items():
        for word in words:
            if word not in word_to_categories:
                word_to_categories[word] = []
            word_to_categories[word].append(category)

    # Load up data from the existing file if given. We turn the data inside "data" into
    # a dict where the key is entry_in_english. The upside of this approach is we fail
    # to fetch some data it's okay, we're just building on top of the existing data. The
    # downside is that nothing leaves the data by not being seen, so entries Signbank
    # no longer has are found and removed further down.
    if args.existing_file:
        existing_data = get_existing_data(args.existing_file)
        word_to_info = {d["entry_in_english"]: d for d in existing_data["data"]}
    else:
        word_to_info = {}

    if args.existing_file == args.output_file and args.existing_file is not None:
        raise RuntimeError("--existing-file and --output-file cannot be the same file")

    executor = ThreadPoolExecutor(max_workers=args.num_workers)

    # Get the URLs for all the word pages.
    index_pages = None
    if args.urls:
        urls = args.urls
    elif args.urls_file:
        with open(args.urls_file, "r") as f:
            urls = f.read().splitlines()
    else:
        urls, index_pages = await get_word_page_urls(executor, letters=args.letters)

    # Get the HTML for each of the word pages.
    word_pages_html = await get_pages_html(executor, urls)

    # Parse the information in each of the pages. Whatever cannot be parsed
    # keeps the entry it has in the existing data, so each kind is counted: a
    # run in which most pages failed would otherwise report "no new data".
    words_in_data = set(word_to_info)
    entries_parsed = 0
    sub_entries_parsed = 0
    recovered = []
    not_public = []
    failed = []
    removed = []
    unlisted_but_shown = []

    def record(word_name, url, outcome, word, attempts, error):
        """Count one word's outcome. Returns whether it parsed."""
        nonlocal entries_parsed, sub_entries_parsed
        if outcome == "parsed":
            if attempts > 1:
                recovered.append(url)
            entries_parsed += 1
            sub_entries_parsed += len(word.sub_entries)
            word_to_info.update(word.get_dict())
            return True
        if outcome == "not_public":
            if word_name in words_in_data:
                removed.append(word_name)
                if len(removed) > MAX_GONE_PER_LETTER:
                    raise RuntimeError(
                        f"More than {MAX_GONE_PER_LETTER} entries in the data "
                        f"under {args.letters} are no longer on Signbank "
                        f"({removed}). That many at once is not Signbank "
                        f"dropping words; nothing is removed."
                    )
            else:
                LOG.debug(f"Signbank lists {url} but does not show it")
                not_public.append(word_name or url)
            return False
        diagnostics = ""
        if isinstance(error, BadWordPage):
            diagnostics = " " + describe_bad_response(
                error.response, f"word_{word_from_url(error.response.url)}"
            )
        LOG.warning(
            f"Failed to parse information for {url} in {attempts} attempts: "
            f"{error}.{diagnostics}"
        )
        failed.append({"url": url, "error": str(error)})
        if len(failed) > MAX_FAILED_PER_LETTER:
            raise RuntimeError(
                f"More than {MAX_FAILED_PER_LETTER} word pages under "
                f"{args.letters} never parsed. Either Signbank is serving bad "
                f"pages or its page layout changed; see bad_pages/."
            )
        return False

    for url, html in zip(urls, word_pages_html):
        word_name = word_from_url(url)
        outcome, word, attempts, error = await scrape_word(
            executor, url, html, in_data=word_name in words_in_data
        )
        record(word_name, url, outcome, word, attempts, error)

    # Entries in the existing data that Signbank's index no longer lists. Each
    # one's page is asked for directly, so that an index that came back short
    # cannot remove anything: an entry goes only when the word's own page says
    # "not found" as well, on every attempt.
    missing_from_index = []
    if index_pages is not None and args.existing_file:
        letters = tuple(
            letter.lower() for letter in args.letters or string.ascii_lowercase
        )
        in_index = {word_from_url(url) for url in urls}
        missing_from_index = sorted(
            d["entry_in_english"]
            for d in existing_data["data"]
            if d["entry_in_english"].lower().startswith(letters)
            and d["entry_in_english"] not in in_index
        )
        if len(missing_from_index) > MAX_GONE_PER_LETTER:
            raise RuntimeError(
                f"{len(missing_from_index)} existing entries are missing from "
                f"Signbank's index for {args.letters}, more than the "
                f"{MAX_GONE_PER_LETTER} that could be real removals. The index "
                f"most likely came back short."
            )
        for word_name in missing_from_index:
            url = WORDS_PAGE_BASE + quote(word_name) + "-1.html"
            html = (await get_pages_html(executor, [url]))[0]
            outcome, word, attempts, error = await scrape_word(
                executor, url, html, in_data=True
            )
            if record(word_name, url, outcome, word, attempts, error):
                unlisted_but_shown.append(word_name)

    # Take out what Signbank no longer has: words it has dropped, and words it
    # still lists but has stopped showing the public (made a variant of another
    # sign, or tagged crude). They leave the data file and so show up as
    # removals in the data-update pull request.
    for word_name in removed:
        del word_to_info[word_name]

    stats = {
        "letters": args.letters,
        "index_pages": index_pages,
        "index_words": len(urls),
        "entries_parsed": entries_parsed,
        "sub_entries_parsed": sub_entries_parsed,
        "recovered_on_retry": recovered,
        "not_public": sorted(not_public),
        "failed": failed,
        "removed": sorted(removed),
        "unlisted_but_shown": unlisted_but_shown,
    }
    LOG.info(
        f"Scraped {entries_parsed} of {len(urls)} listed words"
        + (f" over {index_pages} index pages" if index_pages is not None else "")
        + f": {len(not_public)} not shown by Signbank, {len(failed)} failed, "
        f"{len(recovered)} needed a second fetch, {len(removed)} removed"
    )
    if removed:
        LOG.warning(f"Removed because Signbank no longer has them: {sorted(removed)}")
    if unlisted_but_shown:
        LOG.warning(
            f"Not in Signbank's index but their pages are still there, so "
            f"kept: {unlisted_but_shown}"
        )

    # Attach category data.
    for word, info in word_to_info.items():
        categories = word_to_categories.get(word, [])
        info["categories"] = categories

    # Fail loudly if any video is served from an unexpected base. The app
    # ships AUSLAN_MEDIA_BASE_URL and stores only the path after it (see
    # make_data_v2.py + lib/main.dart), so a video from a new host would
    # silently break playback. data.json itself keeps the full URLs (old app
    # builds read it); this is purely a guardrail.
    for word, info in word_to_info.items():
        for sub_entry in info["sub_entries"]:
            for url in sub_entry["video_links"]:
                strip_media_base(url)  # Raises on an unexpected base.

    # Flatten the data, structure inside "data".
    out = {"data": list(word_to_info.values())}

    # Build and output the JSON.
    json_output = json.dumps(out, indent=2)
    if args.stdout:
        print(json_output)
    else:
        with open(args.output_file, "w") as f:
            f.write(json_output)

    if args.stats_file:
        with open(args.stats_file, "w") as f:
            json.dump(stats, f, indent=2)


def main_wrapper():
    asyncio.run(main())


if __name__ == "__main__":
    main_wrapper()
