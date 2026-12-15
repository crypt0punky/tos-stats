"""Два отчета CFTC в неделю (с 16.12.2026): ряд для расчетов остается недельным.

Запуск: python -m unittest discover -s tests -v
"""

import asyncio
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from ingest import config, db, fetch_cot, narrate, post_discord, publish, run, williams


def _report(pair, d, am):
    r = {"pair": pair, "report_date": d.isoformat(), "open_interest": 500000}
    for g in ("am", "lf", "dealer", "other"):
        net = am if g == "am" else 0
        r[f"{g}_long"], r[f"{g}_short"], r[f"{g}_net"] = max(net, 0), max(-net, 0), net
    return r


LAST_TUESDAY = date(2026, 12, 8)
OLD = [LAST_TUESDAY - timedelta(weeks=i) for i in range(200)]


class SemiweeklyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "stats.db")
        db.init_db(self.path)
        # 200 старых вторников: am_net = 1000 * номер недели от старых к новым.
        self.add(*[(d, 1000 * (200 - i)) for i, d in enumerate(OLD)])

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, *points):
        db.save_reports([_report(p, d, am) for p in config.PAIRS for d, am in points], self.path)

    def history(self):
        return db.get_history("EURUSD", 200, self.path)

    def dates(self):
        return [r["report_date"] for r in self.history()]


class TestWeeklySeries(SemiweeklyBase):
    def test_old_weekly_data_untouched(self):
        self.assertEqual(self.dates(), [d.isoformat() for d in OLD])

    def test_wednesday_release_is_provisional_point(self):
        self.add((date(2026, 12, 14), 205000))
        self.assertEqual(self.dates()[:2], ["2026-12-14", "2026-12-08"])

    def test_friday_release_replaces_monday_point(self):
        self.add((date(2026, 12, 14), 205000), (date(2026, 12, 16), 207000))
        self.assertEqual(self.dates()[:2], ["2026-12-16", "2026-12-08"])
        m = williams.compute_pair_metrics("EURUSD", self.history())
        self.assertEqual(m.am_wow, 7000)                # к 08.12, а не к 14.12
        self.assertEqual(m.am_mom, 207000 - 197000)     # 4 недели, а не 4 отчета
        self.assertEqual(m.am_3m, 207000 - 188000)      # 13 недель

    def test_year_boundary(self):
        self.add((date(2026, 12, 28), 1), (date(2026, 12, 30), 2), (date(2027, 1, 4), 3))
        self.assertEqual(self.dates()[:2], ["2027-01-04", "2026-12-30"])

    def test_three_year_window_survives_a_year_of_two_reports(self):
        d = date(2026, 12, 14)
        for _ in range(52):
            self.add((d, 1), (d + timedelta(days=2), 2))
            d += timedelta(weeks=1)
        db.trim_old(db_path=self.path)
        h = self.history()
        self.assertEqual(len(h), 200)
        span = date.fromisoformat(h[0]["report_date"]) - date.fromisoformat(h[155]["report_date"])
        self.assertAlmostEqual(span.days, 155 * 7, delta=2)


class TestPost(unittest.TestCase):
    def snap(self, report_date, prev):
        return {
            "report_date": report_date, "prev_report_date": prev,
            "preliminary": publish.is_preliminary(report_date),
            "week": 51, "year": 2026, "updated_at": "2026-12-16T20:36:00", "tldr": "t",
            "pairs": [{"id": "EURUSD", "tag": "extreme", "am_net": 1, "am_wow": 1, "oi": 1,
                       "williams": {"w3y": 95}, "narrative": {"snapshot": "s"}}],
            "dxy_aggregate": {"tag": "neutral", "weighted_net": 1, "wow": 1, "williams": {"w3y": 50}},
        }

    def post(self, snapshot):
        sent = []

        async def fake(url, payload):
            sent.append(payload)

        env = {"DISCORD_WEBHOOK_WEEKLY": "http://test.invalid", "DISCORD_SWING_ROLE_ID": "42"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(post_discord, "_post_webhook", fake), \
             mock.patch.object(post_discord.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(post_discord.post_weekly(snapshot, "https://example.test"))
        return sent

    def test_wednesday_no_role_ping(self):
        sent = self.post(self.snap("2026-12-14", "2026-12-08"))
        self.assertEqual(len(sent), 2)
        self.assertNotIn("<@&", sent[1]["content"])
        self.assertEqual(sent[1]["allowed_mentions"], {"roles": []})
        self.assertIn("14.12", sent[0]["embeds"][0]["title"])
        self.assertIn("Предварительно", sent[0]["embeds"][0]["description"])

    def test_friday_pings_role(self):
        sent = self.post(self.snap("2026-12-16", "2026-12-08"))
        self.assertIn("<@&42>", sent[1]["content"])
        self.assertIn("с 08.12 по 16.12", sent[0]["embeds"][0]["description"])


class TestSchedule(unittest.TestCase):
    def test_release_days(self):
        for day, expected in ((14, False), (15, False), (16, True), (17, False), (18, True)):
            now = datetime(2026, 12, day, 20, 35, tzinfo=timezone.utc)
            self.assertEqual(run.is_release_day(now), expected, day)

    def _run(self, release_day, fetch):
        with mock.patch.object(run.db, "init_db"), \
             mock.patch.object(run.db, "get_latest_date", return_value="2026-12-08"), \
             mock.patch.object(run, "is_release_day", return_value=release_day), \
             mock.patch.object(run.fetch_cot, "fetch_with_retry", fetch), \
             mock.patch.object(run.alerter, "notify", mock.AsyncMock()) as notify:
            return asyncio.run(run.run_pipeline()), notify

    def test_off_day_is_single_and_silent(self):
        fetch = mock.AsyncMock(return_value=[])
        stats, notify = self._run(False, fetch)
        self.assertEqual(fetch.await_args.kwargs["max_attempts"], 1)
        self.assertTrue(stats["quiet"])
        notify.assert_not_awaited()

    def test_off_day_fetch_error_is_silent(self):
        _, notify = self._run(False, mock.AsyncMock(side_effect=fetch_cot.CFTCFetchError("x")))
        notify.assert_not_awaited()

    def test_release_day_retries_and_warns(self):
        fetch = mock.AsyncMock(return_value=[])
        _, notify = self._run(True, fetch)
        self.assertEqual(fetch.await_args.kwargs["max_attempts"], config.RETRY_MAX_ATTEMPTS)
        notify.assert_awaited_once()


class TestPeriodNote(unittest.TestCase):
    def test_note(self):
        note = narrate.period_note("2026-12-14", "2026-12-08", True)
        self.assertIn("дней: 6", note)
        self.assertIn("не закрыта", note)
        self.assertNotIn("не закрыта", narrate.period_note("2026-12-16", "2026-12-08", False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
