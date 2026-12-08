from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest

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
    def read(self, cfg, now):
        return notice.parse_feed((FIX / "calendar.atom").read_bytes(), cfg, now)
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
    def test_start_send_end_and_non_aligned_send(self):
        c = setup(self.tmp.name, POLL_INTERVAL_MINUTES="7", SEND_TIME="12:02")
        self.assertFalse(notice.scheduled(c, self.at(10, 59)))
        self.assertTrue(notice.scheduled(c, self.at(11)))
        self.assertFalse(notice.scheduled(c, self.at(11, 5)))
        self.assertTrue(notice.scheduled(c, self.at(12, 2)))
        self.assertTrue(notice.scheduled(c, self.at(23, 59)))
        self.assertFalse(notice.scheduled(c, self.at(12, day=26)))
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

    def test_carryover_sends_previous_slot_and_persists_before_webhook(self):
        xml = b"""<feed xmlns:a="http://purl.org/atompub/rank/1.0">
          <entry><a:rank>1</a:rank><title>Late</title>
          <published>2026-12-02T00:05:00+09:00</published>
          <link href="https://example.org/late"/></entry></feed>"""
        def read(cfg, now, target=None):
            return notice.parse_feed(xml, cfg, now, target=target)
        def post(cfg, payload):
            self.assertEqual(self.db.get(D)[0], "sending")
            self.assertIsNone(self.db.get(date(2026, 12, 2)))
            self.assertIn("Late", payload["content"])
            return "sent", 0
        self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(0, day=2), read, post),
                         [(D, "not-found")])
        self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(0, 5, 2), read, post),
                         [(D, "sent")])
        reopened = notice.Journal(self.cfg)
        self.addCleanup(reopened.db.close)
        self.assertEqual(notice.run_scheduled(self.cfg, reopened, self.at(0, 10, 2),
                                             lambda *_: self.fail("must not fetch after sent"), post),
                         [(D, "sent")])

    def test_today_has_priority_at_cutoff_and_no_older_backfill(self):
        today = date(2026, 12, 2)
        def read(cfg, now, target=None):
            self.assertIsNone(target)
            return notice.Entry("Today", "https://example.org/today", "", today, "", "")
        sent = []
        def post(cfg, payload):
            sent.append(payload["content"])
            return "sent", 0
        self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(12, day=2), read, post),
                         [(today, "sent"), (D, "closed")])
        self.assertEqual(len(sent), 1)
        self.assertIn("Today", sent[0])
        self.assertIsNone(self.db.get(D))
        self.assertIsNone(notice.carryover_date(self.cfg, self.at(12, 1, 2)))
        self.assertEqual(notice.carryover_date(self.cfg, self.at(12, day=26)), date(2026, 12, 25))
        self.assertIsNone(notice.carryover_date(self.cfg, self.at(0, day=27)))

    def test_previous_can_send_on_noon_tick_when_today_is_missing(self):
        today = date(2026, 12, 2)
        def read(cfg, now, target=None):
            if target == D:
                return notice.Entry("Late", "https://example.org/late", "", D, "", "")
            return None
        self.assertEqual(notice.run_scheduled(self.cfg, self.db, self.at(12, day=2),
                                             read, lambda *_: ("sent", 0)),
                         [(today, "not-found"), (D, "sent")])

if __name__ == "__main__":
    unittest.main()
