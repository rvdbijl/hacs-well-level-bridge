"""Runtime bridge for the Well Level Bridge integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_CONNECTED,
    ATTR_LAST_ERROR,
    ATTR_LAST_FRAME,
    ATTR_REJECT_REASON,
    DEFAULT_CONNECT_ON_START,
    DEFAULT_DELIMITER,
    DEFAULT_DERIVATIVE_THRESHOLD,
    DEFAULT_HOST,
    DEFAULT_INVERT_SIGN,
    DEFAULT_MAX_VALUE,
    DEFAULT_MIN_VALUE,
    DEFAULT_PORT,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_WINDOW_SIZE,
)
from .filtering import WellLevelFilter, interval_median

_LOGGER = logging.getLogger(__name__)
_VALUE_BEFORE_FT = re.compile(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*ft\b", re.IGNORECASE)

FrameCallback = Callable[[], None]

# A quiet but established TCP socket can survive a converter power cycle.
# Allow several normal reporting intervals before reconnecting.
MIN_FRAME_IDLE_TIMEOUT = 60.0
FRAME_IDLE_INTERVALS = 3.0
CONNECT_TIMEOUT = 10.0
CLOSE_TIMEOUT = 5.0
RETRY_DELAY = 10.0
MAX_FRAME_BUFFER = 64 * 1024


@dataclass(frozen=True)
class BridgeConfig:
    """Runtime configuration."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    delimiter: str = DEFAULT_DELIMITER
    invert_sign: bool = DEFAULT_INVERT_SIGN
    connect_on_start: bool = DEFAULT_CONNECT_ON_START
    window_size: int = DEFAULT_WINDOW_SIZE
    update_interval: float = DEFAULT_UPDATE_INTERVAL
    min_value: float = DEFAULT_MIN_VALUE
    max_value: float = DEFAULT_MAX_VALUE
    derivative_threshold: float = DEFAULT_DERIVATIVE_THRESHOLD


class WellLevelBridge:
    """Read a TCP serial stream and maintain raw/filtered well-level values."""

    def __init__(self, hass: HomeAssistant, config: BridgeConfig) -> None:
        """Initialize the bridge."""

        self.hass = hass
        self.config = config
        self.raw_value: float | None = None
        self.filtered_value: float | None = None
        self.last_raw_update: datetime | None = None
        self.last_filtered_update: datetime | None = None
        self.last_frame: str | None = None
        self.last_error: str | None = None
        self.last_reject_reason: str | None = None
        self.connected = False

        self._filter = WellLevelFilter(
            window_size=config.window_size,
            min_value=config.min_value,
            max_value=config.max_value,
            derivative_threshold=config.derivative_threshold,
        )
        self._interval_values: list[float] = []
        self._last_raw_emit = 0.0
        self._last_listener_emit = 0.0
        self._listeners: set[FrameCallback] = set()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connect_unsub: Callable[[], None] | None = None

    async def async_start(self) -> None:
        """Start the bridge if enabled."""

        if not self.config.connect_on_start:
            _LOGGER.info(
                "Well Level Bridge is configured but not connecting because "
                "connect_on_start is disabled"
            )
            return

        self._stop_event.clear()
        self._task = self.hass.loop.create_task(self._run())

    async def async_stop(self) -> None:
        """Stop the bridge."""

        if self._connect_unsub is not None:
            self._connect_unsub()
            self._connect_unsub = None

        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._writer is not None:
            await self._close_writer(self._writer)
            self._writer = None

        self.connected = False
        self._notify_listeners()

    @callback
    def async_add_listener(self, listener: FrameCallback) -> Callable[[], None]:
        """Register a listener for sensor state updates."""

        self._listeners.add(listener)

        def remove_listener() -> None:
            self._listeners.discard(listener)

        return remove_listener

    @property
    def sample_count(self) -> int:
        """Return the current moving-average sample count."""

        return self._filter.sample_count

    @property
    def common_attributes(self) -> dict[str, Any]:
        """Return attributes shared by raw and filtered sensors."""

        return {
            ATTR_CONNECTED: self.connected,
            ATTR_LAST_ERROR: self.last_error,
            ATTR_LAST_FRAME: self.last_frame,
            ATTR_REJECT_REASON: self.last_reject_reason,
        }

    async def _run(self) -> None:
        """Keep the TCP stream connected until stopped."""

        while not self._stop_event.is_set():
            try:
                await self._read_forever()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.connected = False
                self.last_error = str(err)
                self._notify_listeners()
                _LOGGER.warning(
                    "Well Level Bridge connection to %s:%s failed: %s",
                    self.config.host,
                    self.config.port,
                    err,
                )

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=RETRY_DELAY)
            except TimeoutError:
                pass

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        """Bound transport shutdown even if the remote converter vanished."""
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=CLOSE_TIMEOUT)
        except (TimeoutError, OSError):
            writer.transport.abort()
        except asyncio.CancelledError:
            writer.transport.abort()
            raise

    async def _read_forever(self) -> None:
        """Connect and process framed stream data; reconnect on inactivity."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.port),
                timeout=CONNECT_TIMEOUT,
            )
        except TimeoutError as err:
            raise ConnectionError("TCP connection timed out") from err
        self._writer = writer
        self._interval_values.clear()
        self._filter.clear_pending_reacquisition()
        self.connected = True
        self._notify_listeners()
        buffer = ""
        idle_timeout = max(
            MIN_FRAME_IDLE_TIMEOUT,
            FRAME_IDLE_INTERVALS * self.config.update_interval,
        )
        deadline = self.hass.loop.time() + idle_timeout

        def inactivity_error() -> ConnectionError:
            return ConnectionError(
                f"No valid well-level frame for {idle_timeout:g} seconds"
            )

        try:
            while not self._stop_event.is_set():
                remaining = deadline - self.hass.loop.time()
                if remaining <= 0:
                    raise inactivity_error()
                try:
                    data = await asyncio.wait_for(
                        reader.read(1024), timeout=remaining
                    )
                except TimeoutError as err:
                    raise inactivity_error() from err
                if not data:
                    raise ConnectionError("connection closed")

                buffer += data.decode("utf-8", errors="ignore")
                while self.config.delimiter in buffer:
                    frame, buffer = buffer.split(self.config.delimiter, 1)
                    # Count well-formed measurements, not arbitrary TCP bytes or
                    # partial frames. Range/derivative rejection is filtering,
                    # not a transport failure.
                    if self._parse_frame(frame) is not None:
                        deadline = self.hass.loop.time() + idle_timeout
                        if self.last_error is not None:
                            self.last_error = None
                            self._process_frame(frame)
                            self._notify_listeners()
                            continue
                    self._process_frame(frame)
                if len(buffer) > MAX_FRAME_BUFFER:
                    raise ConnectionError("Unframed serial data exceeded buffer limit")
        finally:
            self.connected = False
            try:
                await self._close_writer(writer)
            finally:
                if self._writer is writer:
                    self._writer = None
                self._notify_listeners()

    @callback
    def _process_frame(self, frame: str) -> None:
        """Process one incoming frame."""

        self.last_frame = frame.strip()
        parsed_value = self._parse_frame(frame)
        if parsed_value is None:
            self.last_reject_reason = "unparsable_frame"
            self._notify_listeners(force=False)
            return

        raw_value = -parsed_value if self.config.invert_sign else parsed_value
        self._interval_values.append(raw_value)
        loop_now = self.hass.loop.time()
        should_emit = (
            self._last_raw_emit == 0.0
            or loop_now - self._last_raw_emit >= self.config.update_interval
        )
        if not should_emit:
            self.last_reject_reason = None
            return

        now = dt_util.utcnow()
        interval_value = interval_median(self._interval_values)
        self._interval_values.clear()
        self._last_raw_emit = loop_now
        self.raw_value = interval_value
        self.last_raw_update = now
        result = self._filter.process(interval_value)
        self.last_reject_reason = result.reject_reason
        if not result.accepted:
            self._notify_listeners()
            return

        self.filtered_value = result.filtered_value
        self.last_filtered_update = now
        if result.reacquired:
            _LOGGER.info(
                "Well Level Bridge confirmed a sustained level change at %s ft",
                result.filtered_value,
            )

        self._notify_listeners()

    def _parse_frame(self, frame: str) -> float | None:
        """Parse the well-level value from an incoming text frame."""

        unit_match = _VALUE_BEFORE_FT.search(frame)
        if unit_match is not None:
            try:
                return float(unit_match.group(1))
            except ValueError:
                pass
        return None

    @callback
    def _notify_listeners(self, *, force: bool = True) -> None:
        """Notify registered HA entities."""

        loop_now = self.hass.loop.time()
        if not force and self._last_listener_emit != 0.0:
            elapsed = loop_now - self._last_listener_emit
            if elapsed < self.config.update_interval:
                return

        self._last_listener_emit = loop_now
        for listener in list(self._listeners):
            listener()
