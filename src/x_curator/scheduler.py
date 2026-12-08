"""OS 非依存の内蔵スケジューラ（SPEC_oss 6.3）。

launchd / cron を使わずに、Docker・VPS・Grok Bot クラウド Linux 上で
`x-curator serve --scheduler` の 1 プロセスだけで定期実行を回す。
"""
import sys
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")


def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"時刻の形式が違います（HH:MM）: {value!r}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"時刻の範囲外です: {value!r}")
    return h, m


class Scheduler:
    def __init__(
        self,
        *,
        daily_fn=None,
        send_fn=None,
        metrics_fn=None,
        harness_fn=None,
        daily_time: str = "06:00",
        harness_weekday: int = 0,
        harness_time: str = "07:00",
        send_interval_s: int = 600,
        metrics_interval_s: int = 1800,
        tz=JST,
        now_fn=None,
        poll_s: float = 30.0,
    ):
        self.daily_fn = daily_fn
        self.send_fn = send_fn
        self.metrics_fn = metrics_fn
        self.harness_fn = harness_fn
        self.daily_hm = _parse_hhmm(daily_time)
        self.harness_weekday = harness_weekday
        self.harness_hm = _parse_hhmm(harness_time)
        self.send_interval_s = send_interval_s
        self.metrics_interval_s = metrics_interval_s
        self.tz = tz
        self.now_fn = now_fn or (lambda: datetime.now(self.tz))
        self.poll_s = poll_s
        self._last_daily_day: str | None = None
        self._last_harness_week: tuple[int, int] | None = None
        self._last_send_ts: float | None = None
        self._last_metrics_ts: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick_once(self, now: datetime | None = None) -> list[str]:
        """現在時刻に応じて必要なジョブを実行し、発火したジョブ名の一覧を返す。"""
        cur = (now or self.now_fn()).astimezone(self.tz)
        ts = cur.timestamp()
        fired: list[str] = []

        day = cur.date().isoformat()
        if self.daily_fn is not None and self._last_daily_day != day:
            if (cur.hour, cur.minute) >= self.daily_hm:
                self._last_daily_day = day
                self._run_safe("daily", self.daily_fn)
                fired.append("daily")

        if self.send_fn is not None:
            if self._last_send_ts is None or (ts - self._last_send_ts) >= self.send_interval_s:
                self._last_send_ts = ts
                self._run_safe("send", self.send_fn)
                fired.append("send")

        if self.metrics_fn is not None:
            if self._last_metrics_ts is None or (ts - self._last_metrics_ts) >= self.metrics_interval_s:
                self._last_metrics_ts = ts
                self._run_safe("metrics", self.metrics_fn)
                fired.append("metrics")

        if self.harness_fn is not None:
            iso = cur.isocalendar()
            wk = (iso.year, iso.week)
            if self._last_harness_week != wk and cur.weekday() == self.harness_weekday and (cur.hour, cur.minute) >= self.harness_hm:
                self._last_harness_week = wk
                self._run_safe("harness", self.harness_fn)
                fired.append("harness")

        return fired

    def _run_safe(self, name: str, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"[scheduler] {name} failed: {type(e).__name__}: {e}\n")
            sys.stderr.flush()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="x-curator-scheduler")
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.tick_once()
            self._stop.wait(self.poll_s)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
