import datetime as dt
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import daily_calendar as daily


def page(id_, title, created_time):
    return {"id": id_, "title": title, "created_time": created_time}


def node(text, kind="numbered_list_item", children=None):
    return {"type": kind, "text": text, "children": children or []}


DEC31 = page("dec31", "12/31", "2026-12-30T18:00:00Z")
JAN1 = page("jan1", "1/1", "2026-12-31T18:00:00Z")
OLD_JAN1 = page("old-jan1", "1/1", "2025-12-31T18:00:00Z")
# Created in advance on Dec. 31 but dated Jan. 2.
FUTURE_JAN2 = page("future-jan2", "1/2", "2026-12-31T10:00:00Z")


class DailyRolloverTests(unittest.TestCase):
    def setUp(self):
        # Never allow a regression test to contact the real Notion API.
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("Unexpected network request")))

    def run_main(self, today, *, home, archive=(), previous_tree=()):
        by_parent = {daily.HOME_PAGE_ID: home, daily.ARCHIVE_PAGE_ID: archive}
        frozen_datetime = Mock(wraps=dt.datetime)
        frozen_datetime.now.return_value = dt.datetime.combine(today, dt.time(3), daily.TZ)
        with (
            patch("sys.argv", ["daily_calendar.py"]),
            patch.object(daily.dt, "datetime", frozen_datetime),
            patch.object(daily, "NOTION_TOKEN", "test"),
            patch.object(daily, "list_child_pages", side_effect=lambda parent: by_parent.get(parent, [])),
            patch.object(daily, "read_tree", return_value=list(previous_tree)) as read,
            patch.object(daily, "create_page", return_value="new") as create,
            patch.object(daily, "move_page") as move,
            patch.object(daily.reminders, "sources_from_env", return_value=[{"label": "Synthetic"}]),
            patch.object(daily.reminders, "collect", return_value=[]),
            patch.object(daily.reminders, "sync") as sync,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(daily.main(), 0)
        return read, create, move, sync

    def test_list_child_pages_keeps_timestamp(self):
        response = Mock()
        response.json.return_value = {"results": [
            {"type": "child_page", "id": "dec31", "child_page": {"title": "12/31"},
             "created_time": DEC31["created_time"]},
        ]}
        with patch.object(daily.requests, "get", return_value=response):
            self.assertEqual(daily.list_child_pages("synthetic-parent"), [DEC31])

    def test_resolves_seoul_date_and_leaves_undatable_pages_alone(self):
        self.assertEqual(daily.dated_child_page(DEC31), dt.date(2026, 12, 31))
        self.assertEqual(daily.dated_child_page(JAN1), dt.date(2027, 1, 1))
        self.assertEqual(daily.dated_child_page(FUTURE_JAN2), dt.date(2027, 1, 2))
        self.assertIsNone(daily.dated_child_page(page("unknown", "12/31", None)))
        self.assertIsNone(daily.dated_child_page(page("bad", "12/31", "not a timestamp")))
        self.assertIsNone(daily.dated_child_page(page("backfill", "12/31", "2026-08-01T00:00:00Z")))

    def test_jan1_carries_manual_sections_and_archives_dec31_at_home(self):
        tree = [
            node("Must", "heading_3"), node("unfinished", children=[node("detail")]),
            node("Forward", "heading_3"), node("tomorrow"),
            node("Want", "heading_3"), node("optional"),
            node("Reminder", "heading_3"), node("remember"),
            node("Done", "heading_3"), node("finished"),
            node("Daily 1-line", "heading_3"), node("reflection"),
        ]
        read, create, move, sync = self.run_main(
            dt.date(2027, 1, 1), home=[DEC31, FUTURE_JAN2], archive=[OLD_JAN1], previous_tree=tree)
        read.assert_called_once_with("dec31")
        parent, title, blocks = create.call_args.args
        self.assertEqual((parent, title), (daily.HOME_PAGE_ID, "1/1"))
        sections = daily.sectionize_tree(blocks)
        self.assertEqual([n["text"] for n in sections["Must"]], ["unfinished", "tomorrow"])
        self.assertEqual(sections["Must"][0]["children"], [node("detail")])
        self.assertEqual([n["text"] for n in sections["Want"]], ["optional"])
        self.assertEqual([n["text"] for n in sections["Reminder"]], ["remember"])
        for section in ("Forward", "Done", "Daily 1-line"):
            self.assertEqual(sections[section], [])
        move.assert_called_once_with("dec31", daily.ARCHIVE_PAGE_ID)
        self.assertEqual(sync.call_args.args[1], "new")

    def test_jan1_carries_dec31_already_in_archive(self):
        read, create, move, _ = self.run_main(
            dt.date(2027, 1, 1), home=[], archive=[DEC31, OLD_JAN1])
        read.assert_called_once_with("dec31")
        create.assert_called_once()
        move.assert_not_called()

    def test_jan2_prefers_current_year_jan1(self):
        read, create, move, _ = self.run_main(
            dt.date(2027, 1, 2), home=[JAN1], archive=[OLD_JAN1, DEC31])
        read.assert_called_once_with("jan1")
        self.assertEqual(create.call_args.args[1], "1/2")
        move.assert_called_once_with("jan1", daily.ARCHIVE_PAGE_ID)

    def test_rerun_refreshes_only_automatic_content(self):
        read, create, move, sync = self.run_main(
            dt.date(2027, 1, 1), home=[JAN1, OLD_JAN1], archive=[DEC31])
        read.assert_not_called()
        create.assert_not_called()
        move.assert_called_once_with("old-jan1", daily.ARCHIVE_PAGE_ID)
        self.assertEqual(sync.call_args.args[1], "jan1")

    def test_does_not_carry_last_years_stale_or_todays_unreadable_source(self):
        with patch.object(daily, "list_child_pages", return_value=[OLD_JAN1]):
            self.assertEqual(daily.find_prior_daily(dt.date(2027, 1, 1), []), (None, []))
        with self.assertRaisesRegex(RuntimeError, "Cannot date a page with today's title"):
            self.run_main(dt.date(2027, 1, 1), home=[page("no-date", "1/1", None)])

    def test_ambiguous_prior_date_is_not_copied(self):
        other = {**DEC31, "id": "duplicate"}
        with self.assertRaisesRegex(RuntimeError, "ambiguous carry-forward"):
            self.run_main(dt.date(2027, 1, 1), home=[DEC31], archive=[other])


if __name__ == "__main__":
    unittest.main()
