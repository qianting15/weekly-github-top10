import sys
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from build_weekly import (  # noqa: E402
    Candidate,
    Project,
    collect_eligible,
    consider_candidates,
    issue_date_for,
    parse_trending,
    publication_issue_date,
    render_report,
    render_svg,
    replace_block,
    trending_sources,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def shanghai(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).replace(tzinfo=SHANGHAI)


class FakeResponse:
    def __init__(self, payload=None, text="", status_code=200):
        self._payload = payload
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError(f"HTTP {self.status_code}")
            error.response = self
            raise error

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, pages: dict[str, str], repos: dict[str, dict], repos_status: int = 200):
        self.pages = pages
        self.repos = repos
        self.repos_status = repos_status
        self.requested: list[str] = []

    def get(self, url, timeout=30):
        self.requested.append(url)
        if url in self.pages:
            return FakeResponse(text=self.pages[url])
        prefix = "https://api.github.com/repos/"
        if url.startswith(prefix):
            if self.repos_status != 200:
                return FakeResponse(status_code=self.repos_status)
            name = url[len(prefix) :]
            if name not in self.repos:
                return FakeResponse(status_code=404)
            return FakeResponse(payload=self.repos[name])
        return FakeResponse(status_code=404)


def trending_html(rows: list[tuple[str, int]]) -> str:
    articles = []
    for full_name, stars in rows:
        articles.append(
            "<article class='Box-row'>"
            f"<h2><a href='/{full_name}'>{full_name}</a></h2>"
            f"<p>{full_name} description</p>"
            f"<span>{stars} stars this week</span>"
            "</article>"
        )
    return "\n".join(articles)


def repo_metadata(full_name: str, license_id: str | None = "MIT") -> dict:
    return {
        "private": False,
        "archived": False,
        "fork": False,
        "description": f"{full_name} description",
        "html_url": f"https://github.com/{full_name}",
        "language": "Python",
        "stargazers_count": 10,
        "license": None if license_id is None else {"spdx_id": license_id},
    }


class WeeklyDigestTests(unittest.TestCase):
    def test_trending_rows_keep_order_and_weekly_star_values(self):
        page = """
        <article class="Box-row"><h2><a href="/first/repo">first/repo</a></h2>
          <p>First project</p><span>1,234 stars this week</span></article>
        <article class="Box-row"><h2><a href="/second/tool">second/tool</a></h2>
          <p>Second project</p><span>87 stars this week</span></article>
        <article class="Box-row"><h2><a href="/first/repo">duplicate</a></h2>
          <span>999 stars this week</span></article>
        """
        rows = parse_trending(page)
        self.assertEqual([r.full_name for r in rows], ["first/repo", "second/tool"])
        self.assertEqual([r.weekly_stars for r in rows], [1234, 87])

    def test_svg_is_valid_xml_and_escapes_names(self):
        item = Project("a/repo&tool", "https://github.com/a/repo", "A", "甲", "Python", "MIT", 12, 50)
        svg = render_svg([item], "2026-09-27")
        ET.fromstring(svg)
        self.assertIn("repo&amp;tool", svg)

    def test_readme_block_replacement_keeps_markers(self):
        before = "header\n<!-- ARCHIVE_START -->\nold\n<!-- ARCHIVE_END -->\nfooter"
        after = replace_block(before, "ARCHIVE", "- [2026-09-27](reports/2026-09-27.md)")
        self.assertIn("<!-- ARCHIVE_START -->", after)
        self.assertIn("<!-- ARCHIVE_END -->", after)
        self.assertNotIn("old", after)
        self.assertTrue(after.endswith("footer"))

    def test_issue_date_snaps_delayed_runs_back_to_sunday(self):
        self.assertEqual(issue_date_for(shanghai("2026-12-20T20:00:00")).isoformat(), "2026-12-20")
        self.assertEqual(issue_date_for(shanghai("2026-12-21T00:45:00")).isoformat(), "2026-12-20")
        self.assertEqual(issue_date_for(shanghai("2026-12-26T23:59:00")).isoformat(), "2026-12-20")
        self.assertEqual(issue_date_for(shanghai("2026-12-27T00:00:00")).isoformat(), "2026-12-27")

    def test_delayed_schedule_may_publish_sunday_issue_after_midnight(self):
        monday = shanghai("2026-12-21T00:45:00")
        self.assertEqual(
            publication_issue_date(monday, dry_run=False, event_name="schedule").isoformat(),
            "2026-12-20",
        )

    def test_manual_publication_stays_limited_to_sunday(self):
        monday = shanghai("2026-12-21T00:45:00")
        with self.assertRaisesRegex(RuntimeError, "Publication is limited to Sunday"):
            publication_issue_date(monday, dry_run=False, event_name="workflow_dispatch")

    def test_dry_run_is_allowed_on_monday_and_uses_sunday_issue_date(self):
        monday = shanghai("2026-12-21T00:45:00")
        self.assertEqual(
            publication_issue_date(monday, dry_run=True, event_name="push").isoformat(),
            "2026-12-20",
        )

    def test_report_title_uses_sunday_issue_date_when_capture_is_monday(self):
        item = Project("a/repo", "https://github.com/a/repo", "A", "甲", "Python", "MIT", 12, 50)
        captured = shanghai("2026-12-21T00:45:00")
        report = render_report([item], [], captured, "2026-12-20")
        self.assertIn("2026-12-20", report.splitlines()[0])
        self.assertIn("Captured:** 2026-12-21 00:45 Asia/Shanghai", report)
        self.assertIn("../assets/2026-12-20-top10.svg", report)

    def test_fallback_language_trending_fills_licensed_repositories(self):
        main_rows = [(f"owner/repo{i}", 100 - i) for i in range(1, 9)]
        main_rows.extend([("mksglu/context-mode", 50), ("cursor/plugins", 40)])
        fallback_rows = [("python/one", 30), ("python/two", 20), ("owner/repo1", 99)]
        pages = {
            "https://github.com/trending?since=weekly": trending_html(main_rows),
            "https://github.com/trending/python?since=weekly": trending_html(fallback_rows),
        }
        repos = {name: repo_metadata(name) for name, _ in main_rows[:8]}
        repos["mksglu/context-mode"] = repo_metadata("mksglu/context-mode", None)
        repos["cursor/plugins"] = repo_metadata("cursor/plugins", "NOASSERTION")
        repos["python/one"] = repo_metadata("python/one")
        repos["python/two"] = repo_metadata("python/two")
        session = FakeSession(pages, repos)

        selected, skipped, _ = collect_eligible(session)

        self.assertEqual(
            [item[0].full_name for item in selected],
            [f"owner/repo{i}" for i in range(1, 9)] + ["python/one", "python/two"],
        )
        self.assertEqual(
            skipped,
            [
                "mksglu/context-mode: no recognized open-source license",
                "cursor/plugins: no recognized open-source license",
            ],
        )
        self.assertIn("https://github.com/trending/python?since=weekly", session.requested)
        self.assertEqual(session.requested.count("https://api.github.com/repos/owner/repo1"), 1)

    def test_consider_candidates_stops_after_ten_eligible_repositories(self):
        candidates = [Candidate(f"owner/repo{i}", "Demo", 10) for i in range(1, 13)]
        repos = {candidate.full_name: repo_metadata(candidate.full_name) for candidate in candidates}
        session = FakeSession({}, repos)
        selected: list = []
        skipped: list[str] = []
        consider_candidates(session, candidates, selected, skipped, set(), set())
        self.assertEqual(len(selected), 10)
        self.assertEqual(skipped, [])

    def test_trending_sources_start_with_overall_weekly_list(self):
        sources = trending_sources()
        self.assertEqual(sources[0], "https://github.com/trending?since=weekly")
        self.assertIn("https://github.com/trending/python?since=weekly", sources)
        self.assertIn("https://github.com/trending/c%2B%2B?since=weekly", sources)

    def test_overall_trending_is_enough_without_language_fallback(self):
        main_rows = [(f"owner/repo{i}", 100 - i) for i in range(1, 12)]
        pages = {"https://github.com/trending?since=weekly": trending_html(main_rows)}
        repos = {name: repo_metadata(name) for name, _ in main_rows}
        session = FakeSession(pages, repos)

        selected, skipped, _ = collect_eligible(session)

        self.assertEqual([item[0].full_name for item in selected], [f"owner/repo{i}" for i in range(1, 11)])
        self.assertEqual(skipped, [])
        self.assertEqual(session.requested[0], "https://github.com/trending?since=weekly")
        self.assertFalse(
            any(
                url.startswith("https://github.com/trending/") and url != "https://github.com/trending?since=weekly"
                for url in session.requested
            )
        )

    def test_rate_limited_metadata_does_not_skip_to_fallback_repositories(self):
        pages = {
            "https://github.com/trending?since=weekly": trending_html([("owner/repo1", 10)]),
        }
        session = FakeSession(pages, {}, repos_status=403)
        with self.assertRaisesRegex(RuntimeError, "rate limit or authentication failed"):
            collect_eligible(session)


if __name__ == "__main__":
    unittest.main()
