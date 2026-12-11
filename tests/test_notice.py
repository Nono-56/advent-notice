from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import notice

FIX = Path(__file__).parent / "fixtures"
D = date(2026, 12, 1)
E = {
    "SOURCE_URL": "https://qiita.com/advent-calendar/2026/shibalab",
    "ACTIVE_START_DATE": "2026-12-01", "ACTIVE_END_DATE": "2026-12-25",
    "DISCORD_ROLE_ID": "123456789012345678",
    "DISCORD_PAYLOAD_JSON": '{"content":"{{role_mention}} {{title}}","embeds":[{"url":"{{url}}"}]}',
}
def setup(tmp, **env):
    return notice.Config.load({**E, "STATE_DIR": tmp, **env}, live=False)

class BotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = setup(self.tmp.name)
        self.db = notice.Journal(self.cfg)
        self.addCleanup(self.db.db.close)
    def at(self, hour, minute=0, day=1):
        return datetime(2026, 12, day, hour, minute, tzinfo=self.cfg.zone)
    def read(self, cfg, now, target=None):
        return notice.parse_feed((FIX / "calendar.atom").read_bytes(), cfg, now, target=target)
    def test_rank_future_filter_and_json(self):
        entry = self.read(self.cfg, self.at(12))
        self.assertEqual(entry.url, "https://zenn.dev/example/articles/sample")
        self.assertEqual(entry.author, "著者")
        value = self.cfg.payload(entry)
        self.assertIn('@\u200beveryone', value["content"])
        self.assertIn('<@&123456789012345678>', value["content"])
        self.assertEqual(value["allowed_mentions"], {"parse": [], "roles": ["123456789012345678"]})
    def test_shibalab_sample_all_days_and_top_role(self):
        sample = dict(line.split("=", 1) for line in
                      (FIX.parent.parent / ".env.example").read_text().splitlines()
                      if line and not line.startswith("#"))
        env = {k: v.removeprefix("'").removesuffix("'") for k, v in sample.items()}
        for role in ("", "123456789012345678"):
            cfg = notice.Config.load({**env, "DISCORD_ROLE_ID": role}, live=False)
            self.assertEqual(len(cfg.headlines), 25)
            for day_no in range(1, 26):
                d = date(2026, 12, day_no)
                item = notice.Entry("タイトル", "https://example.org/article", "", d, "", "")
                payload = cfg.payload(item)
                prefix = [f"<@&{role}>"] if role else []
                self.assertEqual(payload["content"].splitlines(), prefix + [
                    cfg.headlines[d.isoformat()], f"🎄ShibaLab Advent Calendar 2026🎄 day{day_no}",
                    "タイトル", "https://example.org/article",
                ])
                self.assertEqual(payload["allowed_mentions"],
                                 {"parse": [], "roles": [role] if role else []})
            self.assertEqual(cfg.headlines["2026-12-02"], "12/2(水) 日本人宇宙飛行記念日です")

    def test_invalid_daily_headline_and_fallback(self):
        for bad in ('[]', '{"2026-12-32":"line"}', '{"2026-12-01":7}',
                    r'{"2026-12-01":"line\nnext"}'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "DAILY_HEADLINES_JSON"):
                setup(self.tmp.name, DAILY_HEADLINES_JSON=bad)
        cfg = setup(self.tmp.name, DISCORD_PAYLOAD_JSON='{"content":"{{daily_headline}}"}')
        self.assertEqual(cfg.payload(self.read(cfg, self.at(12)))["content"], "2026-12-01")

    def test_rss_date_uses_jst_not_edit_time(self):
        cfg = setup(self.tmp.name, SOURCE_URL="https://example.org/rss.xml")
        e = notice.parse_feed((FIX / "rss.xml").read_bytes(), cfg, self.at(12))
        self.assertEqual(e.title, "Today & useful")
    def test_noon_enrollment_and_non_aligned_send(self):
        c = setup(self.tmp.name, POLL_INTERVAL_MINUTES="7", SEND_TIME="12:02")
        self.assertFalse(notice.scheduled(c, self.at(11, 54)))
        self.assertTrue(notice.scheduled(c, self.at(12, 2)))
        self.assertTrue(notice.scheduled(c, self.at(0, day=3)))
        self.assertEqual(list(notice.eligible_dates(c, self.at(12, 1, 3))),
                         [date(2026, 12, 2), D])
        self.assertEqual(len(list(notice.eligible_dates(c, self.at(12, 2, 27)))), 25)
    def test_no_send_until_noon_and_reopen(self):
        events = []
        def post(_cfg, _data):
            events.append(self.db.get(D)[0])
            return "sent", 0
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(11), self.read, post), "waiting-send-time")
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12), self.read, post), "sent")
        reopened = notice.Journal(self.cfg)
        self.addCleanup(reopened.db.close)
        self.assertEqual(notice.tick(self.cfg, reopened, self.at(12, 5), lambda *_: self.fail(), post), "sent")
        self.assertEqual(events, ["sending"])
    def test_late_429_then_success(self):
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12), lambda *_: None), "not-found")
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12, 5), self.read, lambda *_: ("retry", 400)), "retry")
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12, 10), lambda *_: self.fail()), "retry")
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12, 15), self.read, lambda *_: ("sent", 0)), "sent")
    def test_ambiguous_not_retried(self):
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12), self.read, lambda *_: ("uncertain", 0)), "uncertain")
        self.assertEqual(notice.tick(self.cfg, self.db, self.at(12, 5), lambda *_: self.fail()), "uncertain")
    def test_reservation_also_blocks_a_second_process(self):
        second = notice.Journal(self.cfg)
        self.addCleanup(second.db.close)
        self.assertTrue(self.db.reserve(self.at(12)))
        self.assertFalse(second.reserve(self.at(12)))
        self.assertEqual(notice.tick(self.cfg, second, self.at(12, 5), lambda *_: self.fail()), "sending")

    def test_native_qiita_rankless_feed_uses_calendar_slots(self):
        html = (FIX / "qiita-slots.html").read_text()
        atom = (FIX / "qiita-rankless.atom").read_bytes()
        now = self.at(12, day=12)
        dec11 = date(2026, 12, 11)
        dec12 = now.date()
        slots = notice.qiita_slots(html, 2026)
        self.assertIsNone(notice.parse_feed(atom, self.cfg, now, target=dec11))
        self.assertEqual(notice.parse_feed(atom, self.cfg, now, target=dec11, slots=slots).title,
                         "Late day 11")
        self.assertEqual(notice.parse_feed(atom, self.cfg, now, target=dec12, slots=slots).title,
                         "Day 12")

    def test_gap_does_not_block_today_and_can_arrive_days_later(self):
        day2 = date(2026, 12, 2)
        day3 = date(2026, 12, 3)
        sent = []
        def post(cfg, payload):
            sent.append(payload["content"])
            return "sent", 0

        def feed(*entries):
            parts = "".join(
                f'<entry><a:rank>{i}</a:rank><title>Day {i}</title>'
                f'<published>{ts}+09:00</published>'
                f'<link href="https://example.org/{i}"/></entry>'
                for i, ts in entries
            )
            return (f'<feed xmlns:a="http://purl.org/atompub/rank/1.0">{parts}</feed>'.encode(),
                    "https://example.org/feed")

        with patch.object(notice, "fetch_snapshot", return_value=feed((2, "2026-12-02T07:00:00"))) as fetch:
            self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(11, day=2), post=post),
                             [(D, "not-found")])
            self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(12, day=2), post=post),
                             [(day2, "sent"), (D, "not-found")])
            self.assertEqual(fetch.call_count, 2)

        with patch.object(notice, "fetch_snapshot", return_value=feed(
            (1, "2026-12-03T13:00:00"), (2, "2026-12-02T07:00:00"),
            (3, "2026-12-03T11:00:00")
        )) as fetch:
            self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(13, day=3), post=post),
                             [(day3, "sent"), (D, "sent")])
            self.assertEqual(fetch.call_count, 1)
            reopened = notice.Journal(self.cfg)
            self.addCleanup(reopened.db.close)
            self.assertEqual(notice.run_scheduled(self.cfg, reopened, self.at(0, day=4), post=post), [])
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual([s.rsplit(" ", 2)[-2:] for s in sent],
                         [["Day", "2"], ["Day", "3"], ["Day", "1"]])

if __name__ == "__main__":
    unittest.main()
