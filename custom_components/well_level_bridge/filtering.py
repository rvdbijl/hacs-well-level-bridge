"""Robust filtering for well-level interval measurements."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import median

REACQUISITION_SAMPLE_COUNT = 3


@dataclass(frozen=True)
class FilterResult:
    """Result of processing one well-level interval value."""

    accepted: bool
    filtered_value: float | None
    reject_reason: str | None
    reacquired: bool = False


def interval_median(values: Sequence[float]) -> float:
    """Return a spike-resistant representative value for an interval."""

    if not values:
        raise ValueError("Cannot aggregate an empty well-level interval")
    return round(float(median(values)), 2)


class WellLevelFilter:
    """Maintain the moving average and recover from sustained level changes."""

    def __init__(
        self,
        *,
        window_size: int,
        min_value: float,
        max_value: float,
        derivative_threshold: float,
    ) -> None:
        """Initialize the filter."""

        self._min_value = min_value
        self._max_value = max_value
        self._derivative_threshold = derivative_threshold
        self._values: deque[float] = deque(maxlen=max(1, window_size))
        self._pending_reacquisition: deque[float] = deque(
            maxlen=REACQUISITION_SAMPLE_COUNT
        )
        self._last_accepted_value: float | None = None
        self._filtered_value: float | None = None

    @property
    def sample_count(self) -> int:
        """Return the current moving-average sample count."""

        return len(self._values)

    @property
    def pending_reacquisition_count(self) -> int:
        """Return the number of recent out-of-band candidates being considered."""

        return len(self._pending_reacquisition)

    @property
    def last_accepted_value(self) -> float | None:
        """Return the current derivative-check baseline."""

        return self._last_accepted_value

    def clear_pending_reacquisition(self) -> None:
        """Discard candidates when continuity of the input stream is broken."""

        self._pending_reacquisition.clear()

    def process(self, interval_value: float) -> FilterResult:
        """Process an interval value and return the current filter result."""

        if not self._min_value <= interval_value <= self._max_value:
            self.clear_pending_reacquisition()
            return FilterResult(
                accepted=False,
                filtered_value=self._filtered_value,
                reject_reason="outside_accepted_range",
            )

        if self._last_accepted_value is not None:
            delta = abs(interval_value - self._last_accepted_value)
            if delta > self._derivative_threshold:
                self._pending_reacquisition.append(interval_value)
                if not self._pending_reacquisition_is_confirmed():
                    return FilterResult(
                        accepted=False,
                        filtered_value=self._filtered_value,
                        reject_reason="delta_too_high",
                    )

                confirmed_values = list(self._pending_reacquisition)
                self.clear_pending_reacquisition()
                confirmed_value = round(float(median(confirmed_values)), 2)
                self._values.clear()
                self._values.append(confirmed_value)
                self._last_accepted_value = confirmed_value
                self._filtered_value = self._moving_average()
                return FilterResult(
                    accepted=True,
                    filtered_value=self._filtered_value,
                    reject_reason=None,
                    reacquired=True,
                )

        self.clear_pending_reacquisition()
        self._last_accepted_value = interval_value
        self._values.append(interval_value)
        self._filtered_value = self._moving_average()
        return FilterResult(
            accepted=True,
            filtered_value=self._filtered_value,
            reject_reason=None,
        )

    def _pending_reacquisition_is_confirmed(self) -> bool:
        """Return whether three candidates confirm a coherent new level."""

        if len(self._pending_reacquisition) < REACQUISITION_SAMPLE_COUNT:
            return False

        candidates = list(self._pending_reacquisition)
        candidate_span = max(candidates) - min(candidates)
        return candidate_span <= self._derivative_threshold

    def _moving_average(self) -> float:
        """Return the rounded moving average of accepted values."""

        return round(sum(self._values) / len(self._values), 2)
