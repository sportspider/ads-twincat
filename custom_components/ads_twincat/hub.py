"""ADS connection, monitored subscriptions and recovery for TwinCAT."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import logging
import re
import struct
import threading
from time import monotonic
from typing import Any

import pyads

from .const import CONNECTION_RETRY_INTERVAL, HEALTH_INTERVAL

_LOGGER = logging.getLogger(__name__)
# A removed/renamed symbol must not disconnect unrelated entities.
_SYMBOL_ERRORS = {1794, 1795, 1796, 1797, 1808, 1809, 1812, 1826, 1827}
_IO_ERRORS = (pyads.ADSError, OSError)
_VERIFY_INTERVAL = 30


def _symbol_error(error):
    """Distinguish local size/decoding failures from a lost ADS route."""
    return (
        getattr(error, "err_code", None) in _SYMBOL_ERRORS
        or isinstance(error, UnicodeError)
        or (isinstance(error, RuntimeError) and str(error).startswith("Insufficient data"))
    )


@dataclass(eq=False)
class Subscription:
    """Keep the request alive independently of a PLC's temporary handles."""

    name: str
    datatype: type
    callback: Callable[[Any], None]
    handles: tuple[int, int] | None = None
    token: object | None = None
    invalid: bool = False
    last: Any = None
    failed: bool = False


class AdsHub:
    """Serialize blocking pyads operations in executor threads."""

    def __init__(self, ads_client, hass):
        self.calibration_covers: dict[str, str] = {}
        self._client = ads_client
        self._hass = hass
        self._lock = threading.Lock()
        self._subscriptions: set[Subscription] = set()
        self._listeners: set[Callable[[], None]] = set()
        self._connected = False
        self._session = 0
        self._stopped = False
        self._cancel_timer = None
        self._failures = 0
        self._next_verify = 0.0
        self._checks = self._recoveries = self._registrations = 0
        self._invalidations = 0
        self._last_state = self._last_error = None

    @property
    def connected(self) -> bool:
        return self._connected and not self._stopped

    def add_connection_callback(self, callback):
        """Called only on the HA event loop."""
        self._listeners.add(callback)

    def remove_connection_callback(self, callback):
        self._listeners.discard(callback)

    def _notify(self):
        for callback in tuple(self._listeners):
            try:
                callback()
            except Exception:
                _LOGGER.exception("ADS availability update failed")

    def _set_connected(self, connected):
        if self._connected != connected:
            self._session += 1
            self._connected = connected
            self._hass.loop.call_soon_threadsafe(self._notify)

    def start(self):
        """Schedule one check at a time, including during retries."""
        from homeassistant.helpers.event import async_call_later

        if self._stopped or self._cancel_timer is not None:
            return

        async def check(_now):
            self._cancel_timer = None
            try:
                await self._hass.async_add_executor_job(self.check_connection)
            finally:
                if not self._stopped:
                    self.start()

        delay = HEALTH_INTERVAL
        if self._failures:
            index = min(self._failures, len(CONNECTION_RETRY_INTERVAL)) - 1
            delay = CONNECTION_RETRY_INTERVAL[index]
        self._cancel_timer = async_call_later(self._hass, delay, check)

    async def async_stop(self, *_):
        """Stop the timer before waiting for a running executor operation."""
        self._stopped = True
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None
        await self._hass.async_add_executor_job(self.shutdown)

    def _open(self):
        try:
            self._client.open()
        except pyads.ADSError:
            # pyads 3.4.0 opens a local port before adding the Linux route.
            # Its close() skips a partially opened connection on route failure.
            if not self._client.is_open and getattr(self._client, "_port", None):
                pyads.pyads_ex.adsPortCloseEx(self._client._port)
                self._client._port = None
            raise

    def check_connection(self) -> bool:
        """Check PLC RUN even if no entity has changed since the last check."""
        with self._lock:
            if self._stopped:
                return False
            self._checks += 1
            self._last_state = None
            try:
                if not self._connected:
                    self._open()
                state = self._client.read_state()
                self._last_state = state[0] if state else None
                if self._last_state != pyads.ADSSTATE_RUN:
                    self._offline("PLC not in RUN")
                    return False

                verify = monotonic() >= self._next_verify
                for sub in self._subscriptions:
                    if self._stopped:
                        return False
                    if sub.invalid:
                        self._invalidations += 1
                        self._detach(sub)
                    if sub.handles and verify:
                        self._verify(sub)
                    if not sub.handles:
                        self._subscribe(sub)
                if verify:
                    self._next_verify = monotonic() + _VERIFY_INTERVAL
            except (*_IO_ERRORS, RuntimeError) as err:
                self._offline(err)
                return False

            if self._failures:
                self._recoveries += 1
                _LOGGER.info("ADS connection restored, refreshed PLC subscriptions")
            self._failures = 0
            self._set_connected(True)
            return True

    def _offline(self, error):
        self._last_error = (
            error
            if isinstance(error, str)
            else getattr(error, "err_code", type(error).__name__)
        )
        if not self._failures:
            _LOGGER.warning("ADS unavailable (%s), will retry", error)
        self._failures += 1
        self._set_connected(False)
        self._close()

    def _close(self):
        if not self._client.is_open:
            return
        # Bound cleanup time if the PLC is no longer reachable.
        try:
            self._client.set_timeout(100)
        except _IO_ERRORS:
            _LOGGER.debug("Could not shorten ADS cleanup timeout")
        for sub in self._subscriptions:
            self._detach(sub)
        try:
            self._client.close()
        except _IO_ERRORS as err:
            _LOGGER.debug("ADS close failed: %s", err)

    def shutdown(self):
        with self._lock:
            self._stopped = True
            self._connected = False
            self._close()
            self._subscriptions.clear()

    def discover_calibration(self, entities):
        """Recognize the optional GVL_Blinds_Control extension without moving a blind."""
        covers = {}
        for config in entities:
            if config.get("type") != "cover" or not config.get("name"):
                continue
            for key, value in config.items():
                if not key.startswith("adsvar") or not isinstance(value, str):
                    continue
                match = re.fullmatch(
                    r"GVL_Blinds_Control\.[bn]Blind([1-8])_(Open|Close|Stop|Current|Position)",
                    value.strip(), re.IGNORECASE,
                )
                if match:
                    prefix = f"GVL_Blinds_Control.bBlind{match[1]}"
                    covers[prefix] = config["name"]
                    break
        if not covers:
            return
        with self._lock:
            try:
                self._client.read_by_name("GVL_Blinds_Control.bCalibrateAll", pyads.PLCTYPE_BOOL)
            except (*_IO_ERRORS, RuntimeError, UnicodeError) as err:
                _LOGGER.debug("Optional blind calibration unavailable: %s", err)
                return
        self.calibration_covers = covers

    def write_by_name(self, name, value, plc_datatype):
        """Never queue or replay a command across a reconnect."""
        session = self._session
        if not self.connected:
            return None
        with self._lock:
            if not self.connected or self._session != session:
                return None
            try:
                self._client.write_by_name(name, value, plc_datatype)
                return True  # pyads returns None even on success
            except _IO_ERRORS as err:
                if getattr(err, "err_code", None) in _SYMBOL_ERRORS:
                    _LOGGER.error("Cannot write ADS symbol %s: %s", name, err)
                else:
                    self._offline(err)
                return None

    def add_device_notification(self, name, datatype, callback):
        sub = Subscription(name, datatype, callback)
        with self._lock:
            if not self._stopped:
                self._subscriptions.add(sub)
                if self.connected:
                    try:
                        self._subscribe(sub)
                    except (*_IO_ERRORS, RuntimeError) as err:
                        self._offline(err)
        return sub

    def remove_device_notification(self, sub):
        with self._lock:
            self._subscriptions.discard(sub)
            self._detach(sub)

    def _detach(self, sub):
        handles, sub.handles = sub.handles, None
        sub.token = sub.last = None
        sub.invalid = False
        if handles:
            try:
                self._client.del_device_notification(*handles)
            except (*_IO_ERRORS, KeyError) as err:
                _LOGGER.debug("Old ADS notification already gone: %s", err)

    def _verify(self, sub):
        """Catch missed notifications even if a quick PLC restart escaped the timer."""
        previous = sub.last
        try:
            current = self._client.read_by_name(
                sub.name, sub.datatype, handle=sub.handles[1]
            )
        except (*_IO_ERRORS, RuntimeError, UnicodeError) as err:
            if not _symbol_error(err):
                raise
        else:
            if current == previous or sub.last != previous:
                return
        self._invalidations += 1
        self._detach(sub)

    def _subscribe(self, sub):
        token = sub.token = object()
        size = ctypes.sizeof(sub.datatype)
        if sub.datatype == pyads.PLCTYPE_STRING:
            size = pyads.PLC_DEFAULT_STRING_SIZE + 1

        # Do not let an initial read overwrite a newer push during registration.
        received = 0

        def deliver(value, snapshot=None):
            # Handle numbers can be reused after a PLC restart.
            if snapshot is not None and snapshot != received:
                return
            if not self._stopped and sub.token is token and not sub.invalid:
                sub.last = value
                sub.callback(value)

        def receive(notification, _name):
            nonlocal received
            # Runs on an AdsLib thread. Never wait for the I/O lock here.
            if sub.token is not token or self._stopped:
                return
            try:
                length = notification.contents.cbSampleSize
                if length == 0 or (
                    length != size and sub.datatype != pyads.PLCTYPE_STRING
                ):
                    raise ValueError("Invalidated ADS notification")
                _, _, value = self._client.parse_notification(
                    notification, sub.datatype, timestamp_as_filetime=True
                )
            except (ValueError, struct.error):
                if sub.token is token:
                    sub.invalid = True
                    self._hass.loop.call_soon_threadsafe(self._invalidate, sub, token)
                return
            received += 1
            self._hass.loop.call_soon_threadsafe(deliver, value)

        try:
            sub.handles = self._client.add_device_notification(
                sub.name, pyads.NotificationAttrib(size), receive
            )
            before_read = received
            value = self._client.read_by_name(
                sub.name, sub.datatype, handle=sub.handles[1]
            )
        except (*_IO_ERRORS, RuntimeError, UnicodeError) as err:
            self._detach(sub)
            if not _symbol_error(err):
                raise
            if not sub.failed:
                _LOGGER.warning("Cannot subscribe to %s: %s, will retry", sub.name, err)
            sub.failed = True
            self._hass.loop.call_soon_threadsafe(sub.callback, None)
            return
        sub.failed = False
        self._registrations += 1
        self._hass.loop.call_soon_threadsafe(deliver, value, before_read)

    @staticmethod
    def _invalidate(sub, token):
        if sub.token is token:
            sub.callback(None)

    def diagnostics(self):
        """Return aggregate counters only, without names, values or addresses."""
        with self._lock:
            return {
                "connected": self.connected,
                "last_ads_state": self._last_state,
                "last_failure": self._last_error,
                "health_checks": self._checks,
                "consecutive_failures": self._failures,
                "recoveries": self._recoveries,
                "subscriptions_requested": len(self._subscriptions),
                "subscriptions_active": sum(
                    1 for sub in self._subscriptions if sub.handles and not sub.invalid
                ),
                "registrations_total": self._registrations,
                "invalidations": self._invalidations,
            }
