import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from x_curator.scheduler import Scheduler

JST = ZoneInfo("Asia/Tokyo")


class SchedulerTest(unittest.TestCase):
    def test_fires_daily_once_per_day_and_intervals_on_schedule(self):
        hits = []
        s = Scheduler(
            daily_fn=lambda: hits.append("daily"),
            send_fn=lambda: hits.append("send"),
            metrics_fn=lambda: hits.append("metrics"),
            daily_time="06:00",
            send_interval_s=600,
            metrics_interval_s=1800,
        )
        t0 = datetime(2026, 12, 8, 5, 50, tzinfo=JST)
        self.assertEqual(s.tick_once(t0), ["send", "metrics"])

        # 5分後: まだ 06:00 前・10分未満なので何も発火しない
        self.assertEqual(s.tick_once(t0 + timedelta(minutes=5)), [])

        # 06:00: daily と send が発火（metrics はまだ 30 分未満）
        self.assertEqual(s.tick_once(t0 + timedelta(minutes=10)), ["daily", "send"])

        # 06:10: daily は当日済みなので再発火しない
        self.assertEqual(s.tick_once(t0 + timedelta(minutes=20)), ["send"])

        # 06:20: metrics も 30 分経過で再発火
        self.assertEqual(s.tick_once(t0 + timedelta(minutes=30)), ["send", "metrics"])

        # 翌日 06:00: daily が再発火
        self.assertEqual(s.tick_once(datetime(2026, 12, 9, 6, 0, tzinfo=JST)), ["daily", "send", "metrics"])

    def test_exception_in_job_does_not_crash_scheduler(self):
        def boom():
            raise RuntimeError("boom")

        ok = []
        s = Scheduler(daily_fn=boom, send_fn=lambda: ok.append("sent"), daily_time="06:00")
        fired = s.tick_once(datetime(2026, 12, 8, 6, 5, tzinfo=JST))
        self.assertEqual(fired, ["daily", "send"])
        self.assertEqual(ok, ["sent"])


if __name__ == "__main__":
    unittest.main()
