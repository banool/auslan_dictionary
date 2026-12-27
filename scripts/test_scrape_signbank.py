#!/usr/bin/env python3

"""
Runs the entry scrape (incremental_scrape.sh, scrape_signbank.py and
scrape_summary.py) against a small stand-in for Signbank on localhost, and
checks that an incomplete scrape is reported as one.

    uv run python -m unittest test_scrape_signbank -v

The stand-in's pages follow Signbank's own templates
(github.com/stevecassidy/signbank-dictionary, search_result.html and
word.html), and it misbehaves in the ways the real site does: a word listed in
the index but not shown, a page that comes back as something else once, a page
that always does.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

SCRIPTS_DIR = Path(__file__).parent
MEDIA_BASE = (
    "https://object-store.rc.nectar.org.au/v1/"
    "AUTH_92e2f9b70316412697cddc6f3ac0ee4e/staticauslanorgau"
)
PAGE_SIZE = 49  # Signbank's search shows 49 words a page.

NOT_FOUND_BODY = (
    "<html><head><title>Signbank</title></head><body><p>The requested page "
    "was not found on the server.</p></body></html>"
)


def build_dictionary():
    """word -> list of signs. Every letter has two words, s has enough for a
    second index page, and a few words are there to misbehave."""
    words = {}
    for letter in "abcdefghijklmnopqrstuvwxyz":
        for i in range(2):
            words[f"{letter}word {i}"] = 1
    for i in range(55):
        words[f"sign {i:02d}"] = 1
    words["hay fever"] = 3
    words["decide"] = 2
    words["flaky"] = 1
    words["broken"] = 1
    # The index is sorted the way Signbank sorts it.
    return {w: words[w] for w in sorted(words, key=str.lower)}


def sign(word, n):
    seed = sum(ord(c) for c in word) * 10 + n
    return {
        "video_links": [f"{MEDIA_BASE}/mp4video/{seed % 90}/{seed}_1.mp4"],
        "keywords": [f"{word} also", f"{word} too"],
        "definitions": {"As a Noun": [f"A thing called {word}, sign {n}."]},
        "regions": [9],  # Victoria
    }


def expected_data(dictionary, categories):
    return {
        "data": [
            {
                "entry_in_english": word,
                "sub_entries": [sign(word, n) for n in range(1, count + 1)],
                "categories": [c for c, ws in categories.items() if word in ws],
                "entry_type": "WORD",
            }
            for word, count in dictionary.items()
        ]
    }


def index_page(dictionary, letter, page):
    words = [w for w in dictionary if w.lower().startswith(letter.lower())]
    pages = max(1, -(-len(words) // PAGE_SIZE))
    shown = words[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    alphabet = "".join(
        f'<li><a href="/dictionary/search/?query={c}&category="> {c} </a></li>'
        for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    )
    rows = "".join(
        f'<p><a href="/dictionary/words/{quote(w)}-1.html">{w}</a></p>' for w in shown
    )
    nav = ""
    if pages > 1:
        numbers = "".join(
            f"<li><a href='?query={letter}&page={p}'>{p}</a></li>"
            for p in range(1, pages + 1)
        )
        nav = (
            '<nav aria-label="Page navigation"><ul class="pagination">'
            "<li class='disabled'><a href='#'>Results Page:</a></li>"
            f"{numbers}</ul></nav>"
        )
    return (
        "<html><body>"
        '<nav aria-label="Alphabetic navigation"><ul class="pagination">'
        f"{alphabet}</ul></nav>"
        f"<p>{len(words)} full or partial matches found</p>"
        '<div class="table-responsive"><table class="table"><tbody><tr>'
        f'<td valign="top">{rows}</td></tr></tbody></table></div>'
        f"{nav}</body></html>"
    )


def word_page(word, n, total):
    info = sign(word, n)
    matches = "".join(
        f"<button type='button' class='btn btn-primary navbar-btn'>{i}</button>"
        if i == n
        else f"<a type='button' class='btn btn-default navbar-btn' "
        f'href="{word}-{i}.html">{i}</a>'
        for i in range(1, total + 1)
    )
    keywords = ",\n".join([f"<b>{word}</b>"] + info["keywords"])
    definitions = "".join(
        "<div class='panel panel-default definition-panel'>"
        f"<div class='panel-heading'><h3 class='panel-title'>{heading}</h3></div>"
        "<div>"
        + "".join(
            '<div class="row definition-entry"><div class="col-md-12">'
            f'<span class="definition-counter">{i}.</span> {text}</div></div>'
            for i, text in enumerate(texts, 1)
        )
        + "</div></div>"
        for heading, texts in info["definitions"].items()
    )
    return (
        "<html><body>"
        "<a class='btn navbar-btn btn-default' href='/dictionary/gloss/x.html'>"
        "<span class='hidden-xs'>Previous Sign</span></a>"
        "<span class='navbar-text'>Matches for the word "
        f"<em>{word}</em></span><div class='btn-group'>{matches}</div>"
        '<div id="player"><video id="signvideo">'
        f'<source src="{info["video_links"][0]}" type="video/mp4" />'
        "</video></div>"
        f'<div id="keywords">\n<p><strong>Keywords:</strong>\n{keywords}\n</p>\n</div>'
        f"<h2>Sign Definition</h2>{definitions}"
        '<div id="states"><div>'
        '<img src="/static/img/maps/Auslan.png" alt="Region">'
        '<img src="/static/img/maps/Auslan/Victoria-traditional.png" alt="Region">'
        "</div></div></body></html>"
    )


class FakeSignbank(BaseHTTPRequestHandler):
    dictionary = {}
    # Words the index lists but the site does not show: a 404 that the site
    # turns into a redirect to the same address with a slash on the end.
    not_public = set()
    # Paths that answer 200 with the wrong page: path -> how many times more
    # (None for always).
    bad = {}
    # Words the index leaves out although their pages are there.
    unlisted = set()
    # Words whose page answers "not found" this many times more before it
    # comes back.
    not_found_times = {}
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def send_page(self, body, status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        cls = type(self)
        url = urlparse(self.path)
        path = unquote(url.path)
        key = path + ("?" + url.query if url.query else "")

        with cls.lock:
            if key in cls.bad:
                left = cls.bad[key]
                if left is None or left > 0:
                    if left is not None:
                        cls.bad[key] = left - 1
                    return self.send_page(NOT_FOUND_BODY)

        if path == "/dictionary/search/":
            query = parse_qs(url.query)
            letter = query.get("query", [""])[0]
            page = int(query.get("page", ["1"])[0])
            listed = {w: c for w, c in cls.dictionary.items() if w not in cls.unlisted}
            return self.send_page(index_page(listed, letter, page))

        if path.startswith("/dictionary/words/") and path.endswith(".html"):
            word, _, n = path[len("/dictionary/words/") : -len(".html")].rpartition("-")
            total = cls.dictionary.get(word)
            with cls.lock:
                not_found = cls.not_found_times.get(word, 0)
                if not_found:
                    cls.not_found_times[word] = not_found - 1
            if total and word not in cls.not_public and not not_found and n.isdigit():
                return self.send_page(word_page(word, int(n), total))
            self.send_response(302)
            self.send_header("Location", quote(path) + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None

        return self.send_page(NOT_FOUND_BODY)


class ScrapeTest(unittest.TestCase):
    categories = {"Animals": ["aword 0", "hay fever"]}

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSignbank)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.site = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeSignbank.dictionary = build_dictionary()
        FakeSignbank.not_public = set()
        FakeSignbank.bad = {}
        FakeSignbank.unlisted = set()
        FakeSignbank.not_found_times = {}

        # A copy of the scripts beside its own assets/data, so a run leaves
        # nothing in the repo.
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.scripts = self.tmp / "scripts"
        self.scripts.mkdir()
        for path in list(SCRIPTS_DIR.glob("*.py")) + list(SCRIPTS_DIR.glob("*.sh")):
            shutil.copy(path, self.scripts)
        self.data_dir = self.tmp / "assets" / "data"
        self.data_dir.mkdir(parents=True)
        (self.data_dir / "categories.json").write_text(json.dumps(self.categories))
        self.write_existing(expected_data(FakeSignbank.dictionary, self.categories))

        # incremental_scrape.sh waits 30 seconds between attempts at a letter.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "sleep").chmod(0o755)

        self.summary_file = self.tmp / "step_summary.md"
        self.env = {
            **os.environ,
            "UV": "1",
            "PATH": f"{self.bin}:{Path(sys.executable).parent}:{os.environ['PATH']}",
            "SIGNBANK_SITE_ROOT": self.site,
            "SIGNBANK_BAD_PAGE_RETRY_DELAY": "0",
            "GITHUB_STEP_SUMMARY": str(self.summary_file),
        }
        self.env.pop("GITHUB_ACTIONS", None)

    def write_existing(self, data):
        (self.data_dir / "data.json").write_text(json.dumps(data, indent=2))

    def scrape(self):
        """Run the whole a to z scrape the way scrape.sh does."""
        return subprocess.run(
            ["bash", "incremental_scrape.sh"],
            cwd=self.scripts,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def scrape_letter(self, letter):
        """Run scrape_signbank.py for one letter. Returns (result, stats)."""
        stats_file = self.tmp / f"{letter}.stats.json"
        result = subprocess.run(
            [
                sys.executable,
                "scrape_signbank.py",
                "--letters",
                letter,
                "--existing-file",
                str(self.data_dir / "data.json"),
                "--categories-file",
                str(self.data_dir / "categories.json"),
                "--output-file",
                str(self.tmp / f"next_{letter}.json"),
                "--stats-file",
                str(stats_file),
            ],
            cwd=self.scripts,
            env=self.env,
            capture_output=True,
            text=True,
        )
        stats = json.loads(stats_file.read_text()) if stats_file.exists() else None
        return result, stats

    def output(self):
        return json.loads((self.scripts / "all_letters.json").read_text())

    def test_healthy_scrape_reproduces_the_data_exactly(self):
        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Byte for byte: the workflow decides whether there is new data with
        # diff, so a scrape of an unchanged site must write an identical file.
        self.assertEqual(
            (self.scripts / "all_letters.json").read_text(),
            (self.data_dir / "data.json").read_text(),
        )
        words = len(FakeSignbank.dictionary)
        signs = sum(FakeSignbank.dictionary.values())
        self.assertIn("The scrape covered the site.", result.stdout)
        summary = self.summary_file.read_text()
        self.assertIn("| Letters scraped | 26 of 26 |", summary)
        self.assertIn("| Index pages read | 27 |", summary)
        self.assertIn(f"| Words in Signbank's index | {words} |", summary)
        self.assertIn(f"| Entries scraped | {words} ({signs} signs) |", summary)
        self.assertIn("| Word pages that never parsed | 0 |", summary)

    def test_changes_on_the_site_reach_the_output(self):
        # The existing data is missing a word and has an out-of-date one.
        data = expected_data(FakeSignbank.dictionary, self.categories)
        data["data"] = [e for e in data["data"] if e["entry_in_english"] != "zword 1"]
        next(e for e in data["data"] if e["entry_in_english"] == "decide")[
            "sub_entries"
        ].pop()
        self.write_existing(data)

        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        by_word = {e["entry_in_english"]: e for e in self.output()["data"]}
        self.assertIn("zword 1", by_word)
        self.assertEqual(len(by_word["decide"]["sub_entries"]), 2)

    def test_pages_that_come_back_wrong_once_are_fetched_again(self):
        FakeSignbank.bad = {
            "/dictionary/words/flaky-1.html": 1,  # a word's first page
            "/dictionary/words/decide-2.html": 2,  # a later page of a word
            "/dictionary/search/?query=m&page=1": 1,  # an index page
            "/dictionary/search/?query=s&page=2": 2,  # a second index page
        }
        # Out of date in the existing data, so only a real re-read fixes them.
        data = expected_data(FakeSignbank.dictionary, self.categories)
        for entry in data["data"]:
            if entry["entry_in_english"] in ("flaky", "decide"):
                entry["sub_entries"][0]["keywords"] = ["stale"]
        self.write_existing(data)

        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.output(), expected_data(FakeSignbank.dictionary, self.categories)
        )
        summary = self.summary_file.read_text()
        self.assertIn("| Word pages that needed fetching again | 2 |", summary)
        self.assertIn("| Word pages that never parsed | 0 |", summary)

    def test_a_word_signbank_lists_but_does_not_show_is_counted_not_retried(self):
        FakeSignbank.dictionary["respect"] = 1
        FakeSignbank.not_public = {"respect"}
        result, stats = self.scrape_letter("r")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stats["not_public"], ["respect"])
        self.assertEqual(stats["failed"], [])
        self.assertEqual(stats["removed"], [])
        self.assertEqual(stats["recovered_on_retry"], [])
        self.assertEqual(stats["entries_parsed"], 2)
        self.assertNotIn("fetching it again", result.stderr)

    def test_a_page_that_never_parses_keeps_the_old_entry_and_is_reported(self):
        FakeSignbank.bad = {"/dictionary/words/broken-1.html": None}
        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.output(), expected_data(FakeSignbank.dictionary, self.categories)
        )
        self.assertIn(
            "| Word pages that never parsed | 1 |", self.summary_file.read_text()
        )
        self.assertIn("broken-1.html", result.stdout)
        # The page that was at fault is kept for a look.
        saved = self.scripts / "bad_pages" / "word_broken.html"
        self.assertEqual(saved.read_text(), NOT_FOUND_BODY)

    def test_many_pages_that_never_parse_fail_the_scrape(self):
        FakeSignbank.bad = {
            f"/dictionary/words/sign {i:02d}-1.html": None for i in range(21)
        }
        result = self.scrape()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("More than 20 word pages under ['s'] never parsed", result.stderr)
        # The run stops at the letter that failed and says what it left out.
        self.assertIn("All attempts failed for letter s, stopping here.", result.stdout)
        self.assertIn("These letters were not scraped: s t u v w x y z.", result.stdout)
        self.assertIn("The scrape was incomplete", result.stdout)

    def test_an_index_page_that_stays_empty_fails_the_scrape(self):
        FakeSignbank.bad = {"/dictionary/search/?query=s&page=2": None}
        result = self.scrape()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("These letters were not scraped: s t u v w x y z.", result.stdout)
        self.assertIn("listed no words in 4 attempts", result.stderr)

    def test_a_short_index_fails_the_letter(self):
        # Twelve words under s that the index no longer lists: more than could
        # be real removals.
        data = expected_data(FakeSignbank.dictionary, self.categories)
        for i in range(12):
            del FakeSignbank.dictionary[f"sign {i:02d}"]
        self.write_existing(data)
        result, stats = self.scrape_letter("s")
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(stats)
        self.assertIn("12 existing entries are missing", result.stderr)

    def test_entries_signbank_no_longer_has_are_removed(self):
        data = expected_data(FakeSignbank.dictionary, self.categories)
        del FakeSignbank.dictionary["gword 1"]  # no longer listed, page gone
        FakeSignbank.not_public = {"hword 0"}  # still listed, no longer shown
        self.write_existing(data)

        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        kept = [
            e
            for e in data["data"]
            if e["entry_in_english"] not in ("gword 1", "hword 0")
        ]
        self.assertEqual(self.output(), {"data": kept})
        self.assertIn(
            "| Entries removed because Signbank no longer has them | 2 |",
            self.summary_file.read_text(),
        )
        self.assertIn("gword 1, hword 0", result.stdout)

    def test_an_entry_the_index_leaves_out_is_kept_while_its_page_is_there(self):
        FakeSignbank.unlisted = {"gword 1"}
        # Out of date in the existing data: it should be re-read as well as kept.
        data = expected_data(FakeSignbank.dictionary, self.categories)
        next(e for e in data["data"] if e["entry_in_english"] == "gword 1")[
            "sub_entries"
        ][0]["keywords"] = ["stale"]
        self.write_existing(data)

        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.output(), expected_data(FakeSignbank.dictionary, self.categories)
        )
        summary = self.summary_file.read_text()
        self.assertIn(
            "| Entries removed because Signbank no longer has them | 0 |", summary
        )
        self.assertIn("their pages are still there, so kept: gword 1", summary)

    def test_a_word_that_answers_not_found_and_then_comes_back_is_not_removed(self):
        # "Not found" three times running, then the page: one short of the four
        # attempts that removing it takes.
        FakeSignbank.not_found_times = {"hword 0": 3}
        result = self.scrape()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.output(), expected_data(FakeSignbank.dictionary, self.categories)
        )
        summary = self.summary_file.read_text()
        self.assertIn(
            "| Entries removed because Signbank no longer has them | 0 |", summary
        )
        self.assertIn("| Word pages that needed fetching again | 1 |", summary)

    def test_many_entries_gone_at_once_removes_nothing_and_fails(self):
        # Eleven entries under s answer "not found": more than could be real.
        FakeSignbank.not_public = {f"sign {i:02d}" for i in range(11)}
        result = self.scrape()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("More than 10 entries in the data under ['s']", result.stderr)
        self.assertEqual(
            self.output(), expected_data(FakeSignbank.dictionary, self.categories)
        )

    def test_summary_fails_when_most_words_are_not_shown(self):
        stats_dir = self.tmp / "stats"
        stats_dir.mkdir()
        (stats_dir / "a.json").write_text(
            json.dumps(
                {
                    "letters": ["a"],
                    "index_pages": 3,
                    "index_words": 101,
                    "entries_parsed": 0,
                    "sub_entries_parsed": 0,
                    "recovered_on_retry": [],
                    "not_public": [f"a{i}" for i in range(101)],
                    "failed": [],
                    "removed": [],
                    "unlisted_but_shown": [],
                }
            )
        )
        result = subprocess.run(
            [
                sys.executable,
                "scrape_summary.py",
                "--stats-dir",
                str(stats_dir),
                "--letters",
                "a",
            ],
            cwd=self.scripts,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("listed 101 words it then did not show", result.stdout)


if __name__ == "__main__":
    unittest.main()
