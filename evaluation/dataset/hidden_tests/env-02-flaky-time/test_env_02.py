import tempfile
import time
from pathlib import Path


def test_time_dependent_window_race() -> None:
    marker = Path(tempfile.gettempdir()) / "tasksched_flaky_window.ts"
    now = time.time()
    if not marker.exists():
        marker.write_text(str(now), encoding="utf-8")
        first = now
    else:
        first = float(marker.read_text(encoding="utf-8"))
    assert (now - first) >= 0.05, "Time-dependent schedule window has not elapsed yet"
