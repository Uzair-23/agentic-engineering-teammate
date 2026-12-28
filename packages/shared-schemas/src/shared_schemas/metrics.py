from __future__ import annotations

import threading
from collections import defaultdict

FORBIDDEN_METRIC_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "user",
        "user_id",
        "email",
        "repo",
        "repository",
        "repository_id",
        "owner",
        "secret",
        "token",
        "password",
        "api_key",
        "authorization",
        "issue_title",
        "issue_body",
        "prompt",
        "diff",
        "branch",
    }
)

_DEFAULT_HISTOGRAM_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _validate_label_names(label_names: tuple[str, ...]) -> None:
    for name in label_names:
        if name.lower() in FORBIDDEN_METRIC_LABEL_KEYS:
            raise ValueError(f"Forbidden metric label name: {name!r}")


def _format_labels(label_names: tuple[str, ...], values: tuple[str, ...]) -> str:
    if not label_names:
        return ""
    pairs = [
        f'{name}="{_escape_label_value(str(val))}"'
        for name, val in zip(label_names, values, strict=True)
    ]
    return "{" + ",".join(pairs) + "}"


class Counter:
    """Thread-safe Prometheus counter metric."""

    def __init__(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> None:
        _validate_label_names(label_names)
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = defaultdict(float)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("Counter increment must be non-negative")
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] += amount

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} counter"]
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            lines.append(f"{self.name}{_format_labels(self.label_names, key)} {value}")
        return lines


class Gauge:
    """Thread-safe Prometheus gauge metric."""

    def __init__(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> None:
        _validate_label_names(label_names)
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = defaultdict(float)

    def set(self, value: float, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] = value

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] += amount

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] -= amount

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} gauge"]
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            lines.append(f"{self.name}{_format_labels(self.label_names, key)} {value}")
        return lines


class Histogram:
    """Thread-safe Prometheus histogram metric."""

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        buckets: tuple[float, ...] = _DEFAULT_HISTOGRAM_BUCKETS,
    ) -> None:
        _validate_label_names(label_names)
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self.buckets = tuple(sorted(buckets))
        self._lock = threading.Lock()
        self._bucket_counts: dict[tuple[str, ...], list[int]] = {}
        self._sums: dict[tuple[str, ...], float] = defaultdict(float)
        self._counts: dict[tuple[str, ...], int] = defaultdict(int)

    def observe(self, value: float, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            if key not in self._bucket_counts:
                self._bucket_counts[key] = [0] * len(self.buckets)
            counts = self._bucket_counts[key]
            for idx, upper in enumerate(self.buckets):
                if value <= upper:
                    counts[idx] += 1
            self._sums[key] += value
            self._counts[key] += 1

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} histogram"]
        with self._lock:
            keys = sorted(self._counts.keys())
            snapshot = {
                key: (list(self._bucket_counts[key]), self._sums[key], self._counts[key])
                for key in keys
            }
        for key in keys:
            bucket_counts, total_sum, total_count = snapshot[key]
            base_pairs = [
                f'{name}="{_escape_label_value(str(val))}"'
                for name, val in zip(self.label_names, key, strict=True)
            ]
            for upper, count in zip(self.buckets, bucket_counts, strict=True):
                le_pairs = [*base_pairs, f'le="{upper}"']
                lines.append(f"{self.name}_bucket{{{','.join(le_pairs)}}} {count}")
            inf_pairs = [*base_pairs, 'le="+Inf"']
            lines.append(f"{self.name}_bucket{{{','.join(inf_pairs)}}} {total_count}")
            label_str = _format_labels(self.label_names, key)
            lines.append(f"{self.name}_sum{label_str} {total_sum}")
            lines.append(f"{self.name}_count{label_str} {total_count}")
        return lines


class MetricsRegistry:
    """Registry of Prometheus metrics with safe text exposition rendering."""

    def __init__(self) -> None:
        self._metrics: list[Counter | Gauge | Histogram] = []

    def counter(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> Counter:
        metric = Counter(name, help_text, label_names)
        self._metrics.append(metric)
        return metric

    def gauge(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> Gauge:
        metric = Gauge(name, help_text, label_names)
        self._metrics.append(metric)
        return metric

    def histogram(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        buckets: tuple[float, ...] = _DEFAULT_HISTOGRAM_BUCKETS,
    ) -> Histogram:
        metric = Histogram(name, help_text, label_names, buckets)
        self._metrics.append(metric)
        return metric

    def render_prometheus_text(self) -> str:
        lines: list[str] = []
        for metric in self._metrics:
            lines.extend(metric.render())
        return "\n".join(lines) + "\n"
