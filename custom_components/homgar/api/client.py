"""
HomGar API client.

This module contains the main HomGarClient class for communicating
with the HomGar/RainPoint cloud API.
"""

import asyncio
import hashlib
import logging
import random
import time
from datetime import datetime, timedelta, timezone

import aiohttp
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)

# Explicit per-request timeout. Without this, requests inherit aiohttp's 300s
# default total timeout, which lets a single stalled/poisoned connection wedge a
# whole coordinator cycle for up to 5 minutes during upstream flakiness.
# The connect budget covers the TLS handshake, not just the TCP connect:
# aiohttp runs loop.create_connection inside ceil_timeout(sock_connect), and
# anything timing out inside connector.connect() surfaces as
# ConnectionTimeoutError. A field probe during a brownout (issue #82) measured a
# 4.5s handshake on a *successful* request against the old 10s budget — barely
# any headroom — while TCP connect stayed flat at ~0.17s. Raised to 20s, which
# stays inside the unchanged 30s total, so the worst case for a single attempt
# does not grow.
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=20, sock_connect=20)

# HomGar's cloud (region3.homgarus.com, plain nginx) returns 403 Forbidden to any
# request whose User-Agent contains "HomeAssistant". HA's shared aiohttp session
# stamps "HomeAssistant/<ver> aiohttp/... Python/..." by default, so every call
# was blocked (login/token-refresh 403 on every coordinator cycle). Send a
# neutral, app-style User-Agent on every request instead. The block is purely the
# UA substring — not IP- or TLS-fingerprint-based — so any non-"HomeAssistant"
# value works; this mirrors the RainPoint/HomGar phone app. See issue #76.
_USER_AGENT = "okhttp/4.9.2"


def _response_payload(data: dict, default):
    """Return a response's ``data`` section, substituting *default* for null.

    ``data.get("data", default)`` is not enough: the cloud answers
    ``{"code": 0, "msg": "SUCCESS", "data": null}`` for a device that has no
    status to report, and a dict default only applies when the key is *absent*.
    The explicit null therefore leaked through as None and blew up one loop
    later as ``'NoneType' object has no attribute 'get'``. See issue #97.

    A present-but-empty payload (``{}`` / ``[]``) is passed through unchanged —
    it is a real answer, not a missing one.
    """
    value = data.get("data")
    return default if value is None else value

# Transient upstream failures worth retrying within a single coordinator poll:
# connection resets, DNS/connect timeouts, and 5xx from the cloud. The cloud
# (region3.homgarus.com) intermittently returns these while the RainPoint app
# keeps working; a short in-poll backoff lets a blip self-heal instead of
# blanking entities or spamming the log. Total wait stays well inside the 120s
# poll interval. See issue #82.
_TRANSIENT_RETRY_BACKOFF = (1, 2, 4)  # seconds between attempts (3 retries)

# aiohttp raises ClientError for connector/DNS/disconnect failures; connection
# and server timeouts subclass asyncio.TimeoutError.
_TRANSIENT_NETWORK_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError)

# Write commands resend only on provably pre-send failures (see
# _is_pre_send_error), but the envelope is deliberately much wider than the
# read one. An independent per-minute probe from a reporter's LAN (issue #82,
# 2026-08-22) showed these cloud brownouts lasting *minutes*, with the handshake
# degrading and recovering over a ~7 minute window. The previous single 1s
# resend landed squarely inside the same bad window and rarely helped.
#
# The asymmetry with reads is intentional and the opposite way round from what
# it looks like: a failed read self-heals on the next 120s poll, so it needs no
# more than a few seconds of retrying. A failed valve command has no next poll —
# the garden simply does not get watered — so it is the one that has to keep
# trying. Widening it is safe by construction, because a pre-send failure means
# no request byte was transmitted and a resend cannot double-actuate.
_WRITE_PRE_SEND_RETRY_BACKOFF = (2, 8, 20)

# region3.homgarus.com resolves to a single Alibaba host with no CDN in front of
# it. If every installation retried on an identical schedule they would arrive
# in lockstep and add to whatever pile-up caused the brownout, so each delay is
# spread by +/- this fraction.
_WRITE_PRE_SEND_JITTER = 0.25

# Hard wall-clock ceiling on a single write. _request_json is awaited straight
# from the service call, so every second spent retrying blocks the calling
# script step; a watering automation opening valves in sequence would multiply
# it. The nominal backoff sums to 30s, so this leaves room for jitter and slow
# attempts while keeping a stuck command from wedging an automation.
_WRITE_PRE_SEND_DEADLINE = 75.0


def _jittered(delay: float) -> float:
    """Spread a backoff delay by +/-_WRITE_PRE_SEND_JITTER, never below zero."""
    spread = delay * _WRITE_PRE_SEND_JITTER
    return max(0.0, random.uniform(delay - spread, delay + spread))

# Failures that prove the request never left the client, so resending a
# non-idempotent write cannot double-actuate:
#   * ConnectionTimeoutError — aiohttp raises this when connector.connect()
#     times out, before any request bytes are written.
#   * ClientConnectorError — DNS failure or refused/unreachable TCP connect.
# Deliberately narrow. Two nearby classes must NOT be included:
#   * SocketTimeoutError shares ServerTimeoutError as a base but fires while
#     reading the response, i.e. after the request was sent.
#   * ClientOSError is ClientConnectorError's own base and also covers
#     mid-flight socket errors, so matching on it would admit post-send cases.
# ConnectionTimeoutError arrived in aiohttp 3.10; on older versions a connect
# timeout is a plain ServerTimeoutError, indistinguishable from a read timeout,
# so we fall back to the connector-error case only — fewer retries, never an
# unsafe one.
# Both names are resolved defensively: an absent one simply drops out of the
# tuple, which costs a retry opportunity but can never make an unsafe one. An
# empty tuple degrades cleanly to the old fail-fast-on-everything behaviour.
_PRE_SEND_ERRORS = tuple(
    err for err in (
        getattr(aiohttp, "ConnectionTimeoutError", None),
        getattr(aiohttp, "ClientConnectorError", None),
    ) if isinstance(err, type) and issubclass(err, BaseException)
)


def _is_pre_send_error(err: BaseException) -> bool:
    """Whether ``err`` proves the request never reached the server.

    Used to decide if a non-idempotent write may be safely resent. Anything
    ambiguous must answer False: failing a valve command is recoverable by the
    user, re-actuating irrigation behind their back is not.
    """
    return isinstance(err, _PRE_SEND_ERRORS)


class HomGarApiError(HomeAssistantError):
    """Any failure talking to the HomGar cloud.

    The ``HomeAssistantError`` base is load-bearing, not cosmetic. Home
    Assistant's script engine only allows ``continue_on_error: true`` to swallow
    exceptions derived from it (``Script._handle_exception``: "Only Home
    Assistant errors can be ignored"); anything else aborts the whole automation
    as an unexpected error. Deriving from plain ``Exception`` meant a failed
    valve command killed the automation mid-run, so a user's own safety branch —
    e.g. closing an already-open master valve — never got to execute. See
    issue #82.
    """


class HomGarTransientError(HomGarApiError):
    """A transient upstream failure (network error or 5xx) that outlived its
    retries. Kept distinct so callers can tell a passing cloud blip from a
    genuine API/protocol error."""


class HomGarClient:
    def __init__(self, area_code: str, email: str, password: str, session: aiohttp.ClientSession, app_type: str = "homgar"):
        self._area_code = area_code
        self._email = email
        self._password = password  # cleartext, HA will store
        self._session = session
        self._app_type = app_type
        
        # Import constants from const module
        from ..const import APP_CODE_MAPPING
        self._app_code = APP_CODE_MAPPING.get(app_type, "1")  # Default to homgar
        
        _LOGGER.info("HomGarClient initialized with app_type: %s, app_code: %s", self._app_type, self._app_code)

        self._token: str | None = None
        self._refresh_token: str | None = None
        self._token_expires_at: datetime | None = None
        self._mqtt_credentials: dict = {}
        # time.monotonic() of the last subscribeStatus the cloud accepted. The
        # cloud only keeps multipleDeviceStatus current while a hub has a live
        # subscriber, so the subscription keepalive in __init__.py reads this to
        # decide when to subscribe again (issue #19).
        self.last_subscribe_status_ok: float | None = None

        # Session-scoped write-failure telemetry (exposed via diagnostic sensors
        # and a notification). A control command that fails has a real-world
        # consequence and no next poll to recover on, so it must not be silent.
        # Reads are deliberately excluded: they self-heal, and counting them
        # here would bury the signal. See issue #82.
        self._write_failure_count = 0
        self._last_write_failure_at: datetime | None = None
        self._last_write_failure_what: str | None = None
        self._last_write_failure_error: str | None = None
        # Set by the coordinator to surface a failed command to the user.
        # Signature: (what: str, detail: str) -> None.
        self.on_write_failure = None

        # Session-scoped token re-auth telemetry (exposed via diagnostic sensors).
        self._reauth_count = 0
        self._last_reauth_at: datetime | None = None
        self._last_reauth_trigger: str | None = None
        self._last_reauth_code: int | None = None
        # Serialises re-authentication so concurrent callers (e.g. a coordinator
        # poll and the independent MQTT-renewal) that hit a rejected token in the
        # same window collapse into a single login instead of a re-login storm.
        self._auth_lock = asyncio.Lock()

        # region host: you had region3; we can later make this configurable
        self._base_url = "https://region3.homgarus.com"
        
        # Generate a random deviceId for this session
        self._device_id = self._generate_device_id()

    def _generate_device_id(self) -> str:
        """Generate a deterministic deviceId for authentication."""
        # Device ID is required; generate deterministic 16 bytes hex from email+areaCode
        return hashlib.md5(f"{self._email}{self._area_code}".encode("utf-8")).hexdigest()

    # --- request helpers ---

    def _get(self, url: str, **kwargs):
        """Issue a GET via the shared session with an explicit timeout."""
        kwargs.setdefault("timeout", _REQUEST_TIMEOUT)
        # Force the app User-Agent last so it always overrides HA's session default.
        kwargs["headers"] = {**(kwargs.get("headers") or {}), "User-Agent": _USER_AGENT}
        return self._session.get(url, **kwargs)

    def _post(self, url: str, **kwargs):
        """Issue a POST via the shared session with an explicit timeout."""
        kwargs.setdefault("timeout", _REQUEST_TIMEOUT)
        # Force the app User-Agent last so it always overrides HA's session default.
        kwargs["headers"] = {**(kwargs.get("headers") or {}), "User-Agent": _USER_AGENT}
        return self._session.post(url, **kwargs)

    async def _request_json(self, method: str, url: str, *, what: str,
                            retry: bool = True, **kwargs) -> dict:
        """Perform an HTTP request and return the parsed JSON body, retrying
        transient upstream failures with a short backoff.

        Transient = a network error (connection reset, DNS/connect timeout) or a
        5xx response. When ``retry`` is true these are retried up to
        ``len(_TRANSIENT_RETRY_BACKOFF)`` times; if still failing, a
        ``HomGarTransientError`` is raised so the coordinator surfaces a single
        ``UpdateFailed`` (which preserves last-good state) rather than treating
        the blip as a real error mid-poll.

        ``retry`` is false for write/control endpoints (valve open/close, set
        state): those commands are absolute ("run for N seconds"), not
        idempotent, so a post-send disconnect must NOT auto-resend and risk
        re-actuating irrigation.

        Those endpoints are not entirely un-retried, though. A failure that
        proves the request never left the client (see ``_is_pre_send_error``)
        cannot have actuated anything, so it gets one short resend from
        ``_WRITE_PRE_SEND_RETRY_BACKOFF`` — that turns a connect timeout from a
        dead valve command the user must repeat by hand into a self-healing
        one, with the no-double-actuation guarantee intact. Every ambiguous
        failure (read timeout, disconnect, 5xx) still fails fast.

        Any other non-200 (e.g. 4xx) raises ``HomGarApiError`` immediately and is
        never retried. This centralises the timeout + retry policy; callers keep
        their own ``code``/token-reauth handling on the returned dict.
        """
        opener = self._get if method == "get" else self._post
        backoff = _TRANSIENT_RETRY_BACKOFF if retry else _WRITE_PRE_SEND_RETRY_BACKOFF
        attempts = len(backoff) + 1
        last_error: HomGarTransientError | None = None
        started = time.monotonic()
        for attempt in range(attempts):
            pre_send = False
            try:
                async with opener(url, **kwargs) as resp:
                    if resp.status >= 500:
                        raise HomGarTransientError(f"{what} HTTP {resp.status}")
                    if resp.status != 200:
                        raise HomGarApiError(f"{what} HTTP {resp.status}")
                    return await resp.json()
            except _TRANSIENT_NETWORK_ERRORS as err:
                pre_send = _is_pre_send_error(err)
                last_error = HomGarTransientError(f"{what}: {err}")
            except HomGarTransientError as err:
                # A 5xx means the request was delivered and answered, so it is
                # never pre-send.
                last_error = err
            except HomGarApiError as err:
                # A 4xx is final, but it is just as invisible to the user as a
                # timeout was: the valve simply did not move. Record it before
                # letting it propagate untouched.
                if not retry:
                    self._record_write_failure(what, err)
                raise
            made = attempt + 1
            if not retry and not pre_send:
                break
            if attempt + 1 < attempts:
                delay = backoff[attempt]
                if not retry:
                    # Writes are jittered so installations do not retry in
                    # lockstep against a single origin, and bounded by a
                    # wall-clock deadline because this call is blocking a
                    # service call. Reads keep an exact, predictable budget so a
                    # failing poll stays inside the coordinator interval.
                    delay = _jittered(delay)
                    if time.monotonic() - started + delay > _WRITE_PRE_SEND_DEADLINE:
                        _LOGGER.debug(
                            "%s giving up after %.1fs: another %.1fs would exceed "
                            "the %.0fs write deadline",
                            what, time.monotonic() - started, delay,
                            _WRITE_PRE_SEND_DEADLINE,
                        )
                        break
                _LOGGER.debug(
                    "%s transient failure (attempt %d/%d), retrying in %.1fs: %s",
                    what, attempt + 1, attempts, delay, last_error,
                )
                await asyncio.sleep(delay)
        # Report attempts actually made, not the ceiling — a write that failed
        # fast on an ambiguous error made one, not len(backoff) + 1.
        _LOGGER.warning("%s failed after %d attempts: %s", what, made, last_error)
        if not retry:
            self._record_write_failure(what, last_error)
        raise last_error

    # --- write-failure telemetry ---

    @property
    def write_failure_count(self) -> int:
        """Control commands that failed outright since HA (re)started."""
        return self._write_failure_count

    @property
    def last_write_failure_at(self) -> datetime | None:
        return self._last_write_failure_at

    @property
    def last_write_failure_what(self) -> str | None:
        return self._last_write_failure_what

    @property
    def last_write_failure_error(self) -> str | None:
        return self._last_write_failure_error

    def _record_write_failure(self, what: str, error: BaseException) -> None:
        """Record a control command that gave up, and tell the coordinator.

        The callback is best-effort by design: notification plumbing must never
        turn a cloud failure into a different, more confusing traceback for the
        user, so anything it raises is swallowed here.
        """
        self._write_failure_count += 1
        self._last_write_failure_at = datetime.now(timezone.utc)
        self._last_write_failure_what = what
        self._last_write_failure_error = str(error)
        callback = self.on_write_failure
        if callback is None:
            return
        try:
            callback(what, str(error))
        except Exception as err:  # noqa: BLE001 - see docstring
            _LOGGER.debug("write-failure callback raised (ignored): %s", err)

    # --- token state helpers ---

    def _auth_headers(self) -> dict:
        """Generate authentication headers for API calls."""
        if not self._token:
            raise HomGarApiError("Token not available")
        return {
            "auth": self._token, 
            "lang": "en", 
            "appCode": self._app_code,  # Use dynamic app_code based on user selection
            "version": "1.16.1065",
            "sceneType": "1"
        }

    def restore_tokens(self, data: dict) -> None:
        """Restore tokens from config entry data."""
        from ..const import CONF_TOKEN, CONF_REFRESH_TOKEN, CONF_TOKEN_EXPIRES_AT, \
            CONF_MQTT_PRODUCT_KEY, CONF_MQTT_DEVICE_NAME, CONF_MQTT_DEVICE_SECRET, CONF_MQTT_HOST
        
        self._token = data.get(CONF_TOKEN)
        self._refresh_token = data.get(CONF_REFRESH_TOKEN)
        ts = data.get(CONF_TOKEN_EXPIRES_AT)
        try:
            self._token_expires_at = datetime.fromisoformat(ts) if ts else None
        except (ValueError, TypeError):
            self._token_expires_at = None

        if data.get(CONF_MQTT_PRODUCT_KEY) and data.get(CONF_MQTT_DEVICE_NAME):
            self._mqtt_credentials = {
                "product_key": data[CONF_MQTT_PRODUCT_KEY],
                "device_name": data[CONF_MQTT_DEVICE_NAME],
                "device_secret": data.get(CONF_MQTT_DEVICE_SECRET, ""),
                "mqtt_host": data.get(CONF_MQTT_HOST, ""),
                "mqtt_port": 1883,
            }

    def get_mqtt_credentials(self) -> dict:
        """Get MQTT credentials for real-time updates."""
        return self._mqtt_credentials.copy()

    def export_tokens(self) -> dict:
        """Export tokens for config entry storage."""
        from ..const import CONF_TOKEN, CONF_REFRESH_TOKEN, CONF_TOKEN_EXPIRES_AT, \
            CONF_MQTT_PRODUCT_KEY, CONF_MQTT_DEVICE_NAME, CONF_MQTT_DEVICE_SECRET, CONF_MQTT_HOST
        
        result = {
            CONF_TOKEN: self._token,
            CONF_REFRESH_TOKEN: self._refresh_token,
            CONF_TOKEN_EXPIRES_AT: self._token_expires_at.isoformat() if self._token_expires_at else None,
        }
        if self._mqtt_credentials.get("product_key"):
            result[CONF_MQTT_PRODUCT_KEY] = self._mqtt_credentials["product_key"]
            result[CONF_MQTT_DEVICE_NAME] = self._mqtt_credentials["device_name"]
            result[CONF_MQTT_DEVICE_SECRET] = self._mqtt_credentials.get("device_secret", "")
            result[CONF_MQTT_HOST] = self._mqtt_credentials.get("mqtt_host", "")
        return result

    def is_token_valid(self) -> bool:
        """Check if current token is valid and not expired."""
        if not self._token:
            return False
        if not self._token_expires_at:
            return True  # No expiry info, assume valid
        return datetime.now(timezone.utc) < self._token_expires_at

    # --- authentication ---

    async def ensure_logged_in(self) -> None:
        """Ensure we have a valid token, logging in if necessary."""
        if not self.is_token_valid():
            success = await self.login()
            if not success:
                raise HomGarApiError("Failed to login")

    async def login(self) -> bool:
        """Perform login and store tokens."""
        url = f"{self._base_url}/auth/basic/app/login"
        
        # Hash password with MD5 as required by the API
        password_md5 = hashlib.md5(self._password.encode()).hexdigest()
        
        payload = {
            "areaCode": self._area_code,
            "phoneOrEmail": self._email,
            "password": password_md5,
            "deviceId": self._device_id,
        }
        
        headers = {
            "Content-Type": "application/json",
            "lang": "en",
            "appCode": self._app_code,
        }
        
        _LOGGER.debug("API call: login URL=%s appCode=%s deviceId=%s", url, self._app_code, self._device_id)
        
        async with self._post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                _LOGGER.error("Login failed: %d %s", resp.status, await resp.text())
                return False
            data = await resp.json()
            _LOGGER.debug("API response: login data=%s", data)
            
            if data.get("code") != 0:
                _LOGGER.error("Login API error: %s", data.get("msg"))
                return False
                
            d = data["data"]
            self._token = d["token"]
            self._refresh_token = d.get("refreshToken")
            
            # Extract MQTT credentials from user data (only if present)
            user_data = d.get("user", {})
            mqtt_host = d.get("mqttHostUrl", "")
            _LOGGER.debug("HomGar login response keys: top=%s, user_keys=%s, mqtt_host=%s, productKey=%s, deviceName=%s",
                list(d.keys()), list(user_data.keys()) if user_data else [], mqtt_host,
                user_data.get("productKey"), user_data.get("deviceName"))
            
            if user_data.get("productKey") and user_data.get("deviceName") and mqtt_host:
                self._mqtt_credentials = {
                    "product_key": user_data.get("productKey"),
                    "device_name": user_data.get("deviceName"),
                    "device_secret": user_data.get("deviceSecret", ""),
                    "mqtt_host": mqtt_host.replace(":1883", ""),  # Remove port if present
                    "mqtt_port": 1883,
                }
                
                _LOGGER.info(
                    "HomGar MQTT credentials extracted: product_key=%s device_name=%s mqtt_host=%s",
                    self._mqtt_credentials.get("product_key"),
                    self._mqtt_credentials.get("device_name"),
                    self._mqtt_credentials.get("mqtt_host"),
                )
            else:
                _LOGGER.debug("HomGar MQTT credentials not present in login response")
            
            # Use server's tokenExpired field instead of hardcoded 7 days
            token_expired_secs = d.get("tokenExpired", 0)
            ts_server = data.get("ts")  # ms since epoch
            
            if ts_server:
                base = datetime.fromtimestamp(ts_server / 1000, tz=timezone.utc)
            else:
                base = datetime.now(timezone.utc)
                
            self._token_expires_at = base + timedelta(seconds=token_expired_secs)
            
            _LOGGER.info("HomGar login successful; token expires in %s seconds", token_expired_secs)
            return True

    async def refresh_token(self) -> bool:
        """Refresh access token using refresh token."""
        if not self._refresh_token:
            return await self.login()
        
        url = f"{self._base_url}/app/refreshToken"
        payload = {
            "refreshToken": self._refresh_token,
        }
        async with self._post(url, json=payload) as resp:
            if resp.status != 200:
                _LOGGER.warning("Token refresh failed: %d %s", resp.status, await resp.text())
                return await self.login()
            data = await resp.json()
            if data.get("code") != 0:
                _LOGGER.warning("Token refresh API error: %s", data.get("msg"))
                return await self.login()
            self._token = data["data"]["token"]
            self._token_expires_at = datetime.now(timezone.utc) + timedelta(days=7)
            _LOGGER.info("Token refreshed")
            return True

    async def _ensure_auth(self) -> None:
        """Ensure we have a valid token, refreshing if necessary."""
        if not self.is_token_valid():
            if not await self.refresh_token():
                raise HomGarApiError("Authentication failed")

    async def _reauth(
        self,
        trigger: str | None = None,
        code: int | None = None,
        rejected_token: str | None = None,
    ) -> None:
        """Force a fresh login, invalidating the current token.

        Serialised via ``_auth_lock``. ``rejected_token`` is the token the
        failing request actually used; if, once we hold the lock, the current
        token differs from it, a concurrent caller already re-authenticated —
        reuse that fresh token instead of forcing another login. This collapses a
        simultaneous coordinator-poll + MQTT-renewal rejection into one login
        regardless of scheduling order.
        """
        async with self._auth_lock:
            if (
                rejected_token is not None
                and self._token is not None
                and self._token != rejected_token
            ):
                _LOGGER.debug(
                    "HomGar: token already refreshed by a concurrent call "
                    "(trigger=%s code=%s); skipping duplicate login",
                    trigger, code,
                )
                return
            self._reauth_count += 1
            self._last_reauth_at = datetime.now(timezone.utc)
            self._last_reauth_trigger = trigger
            self._last_reauth_code = code
            _LOGGER.info(
                "HomGar: token rejected by server (trigger=%s code=%s), forcing fresh login (reauth #%d)",
                trigger, code, self._reauth_count,
            )
            self._token = None
            self._token_expires_at = None
            if not await self.login():
                raise HomGarApiError("Re-authentication failed")

    @property
    def reauth_count(self) -> int:
        return self._reauth_count

    @property
    def last_reauth_at(self) -> datetime | None:
        return self._last_reauth_at

    @property
    def last_reauth_trigger(self) -> str | None:
        return self._last_reauth_trigger

    @property
    def last_reauth_code(self) -> int | None:
        return self._last_reauth_code

    @property
    def token_expires_at(self) -> datetime | None:
        return self._token_expires_at

    # --- API calls ---

    async def list_homes(self) -> list[dict]:
        """Get list of homes for the user."""
        await self.ensure_logged_in()
        url = f"{self._base_url}/app/member/appHome/list"
        _LOGGER.debug("API call: list_homes URL=%s", url)

        used_token = self._token
        data = await self._request_json("get", url, what="list_homes", headers=self._auth_headers())
        _LOGGER.debug("API response: list_homes data=%s", data)
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="list_homes", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json("get", url, what="list_homes", headers=self._auth_headers())
        if data.get("code") != 0:
            raise HomGarApiError(f"list_homes failed: {data}")
        return _response_payload(data, [])

    async def get_devices_by_hid(self, hid: int) -> list[dict]:
        """Get devices by home ID (HID)."""
        await self._ensure_auth()
        url = f"{self._base_url}/app/device/getDeviceByHid"
        params = {"hid": hid}
        _LOGGER.debug("API call: get_devices_by_hid URL=%s params=%s", url, params)
        used_token = self._token
        data = await self._request_json(
            "get", url, what="getDeviceByHid", headers=self._auth_headers(), params=params
        )
        _LOGGER.debug("API response: get_devices_by_hid data=%s", data)
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="getDeviceByHid", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "get", url, what="getDeviceByHid", headers=self._auth_headers(), params=params
            )
        if data.get("code") != 0:
            raise HomGarApiError(f"getDeviceByHid failed: {data}")
        return _response_payload(data, [])

    async def get_multiple_device_status(self, devices: list) -> list[dict]:
        """Get status for multiple devices in one call."""
        await self._ensure_auth()
        url = f"{self._base_url}/app/device/multipleDeviceStatus"
        
        # Format devices array as expected by API
        device_list = []
        for device in devices:
            device_list.append({
                "deviceName": device.get("deviceName", ""),
                "mid": device["mid"],
                "productKey": device.get("productKey", "")
            })
        
        payload = {"devices": device_list}
        _LOGGER.debug("API call: get_multiple_device_status URL=%s payload=%s", url, payload)
        used_token = self._token
        data = await self._request_json(
            "post", url, what="multipleDeviceStatus", headers=self._auth_headers(), json=payload
        )
        _LOGGER.debug("API response: get_multiple_device_status data=%s", data)
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="multipleDeviceStatus", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "post", url, what="multipleDeviceStatus", headers=self._auth_headers(), json=payload
            )
        if data.get("code") != 0:
            raise HomGarApiError(f"Device status API error: {data.get('msg')}")
        
        # Convert response format - API returns "status" but coordinator expects "subDeviceStatus"
        response_data = _response_payload(data, [])
        converted_data = []
        for device in response_data:
            converted_device = device.copy()
            if "status" in device:
                converted_device["subDeviceStatus"] = device["status"]
                # Remove the original "status" to avoid confusion
                del converted_device["status"]
            converted_data.append(converted_device)
        
        return converted_data

    async def get_device_status(self, mid: int) -> dict:
        """Get status for a single device by MID."""
        await self._ensure_auth()
        url = f"{self._base_url}/app/device/getDeviceStatus"
        params = {"mid": mid}
        _LOGGER.debug("API call: get_device_status URL=%s params=%s", url, params)
        used_token = self._token
        data = await self._request_json(
            "get", url, what="getDeviceStatus", headers=self._auth_headers(), params=params
        )
        _LOGGER.debug("API response: get_device_status data=%s", data)
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="getDeviceStatus", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "get", url, what="getDeviceStatus", headers=self._auth_headers(), params=params
            )
        if data.get("code") != 0:
            raise HomGarApiError(f"getDeviceStatus failed: {data}")
        return _response_payload(data, {})

    async def raw_device_status(self, mid: int) -> dict:
        """Return getDeviceStatus's full envelope, unnormalised, for diagnostics.

        ``get_device_status`` deliberately substitutes ``{}`` for a null payload
        so callers cannot crash on it (issue #97), which also makes "no status at
        all" indistinguishable from "empty status" downstream. Diagnostics need
        that distinction — a Bluetooth device with no cloud mirror answers
        ``"data": null`` — so this returns ``code``/``msg``/``data``/``ts`` as
        received. Read-only; no reauth retry, since a diagnostics download should
        report a token problem rather than paper over it.
        """
        await self._ensure_auth()
        url = f"{self._base_url}/app/device/getDeviceStatus"
        return await self._request_json(
            "get",
            url,
            what="getDeviceStatus(diagnostics)",
            headers=self._auth_headers(),
            params={"mid": mid},
        )

    async def subscribe_status(
        self,
        hid: int,
        hubs: list[dict],
        hid_list: list[int] | None = None,
    ) -> dict:
        """Call /app/device/subscribeStatus to get fresh per-session MQTT credentials.

        Returns the full response data dict including:
          deviceName, productKey, deviceSecret, mqttHostUrl (physical hub observer session)
        """
        await self._ensure_auth()
        url = f"{self._base_url}/app/device/subscribeStatus"

        import uuid as _uuid
        subscribe_list = [
            {"deviceName": h.get("deviceName", ""), "mid": h["mid"], "productKey": h.get("productKey", "")}
            for h in hubs
        ]
        selected_hids: list[str] = []

        def add_hid(value) -> None:
            if value is None or str(value) == "":
                return
            value = str(value)
            if value not in selected_hids:
                selected_hids.append(value)

        for candidate in hid_list or []:
            add_hid(candidate)
        for hub in hubs:
            add_hid(hub.get("hid"))
        add_hid(hid)

        payload = {
            "hid": str(hid),
            "hidList": selected_hids,
            "subscribe": subscribe_list,
            "unsubscribe": [],
            "userInfo": {
                "deviceName": self._mqtt_credentials.get("device_name", ""),
                "deviceType": 1,
                "notice": 0,
                "productKey": self._mqtt_credentials.get("product_key", ""),
                "pushId": _uuid.uuid4().hex,
            },
        }
        _LOGGER.debug("API call: subscribe_status URL=%s payload=%s", url, payload)
        used_token = self._token
        data = await self._request_json(
            "post", url, what="subscribeStatus", headers=self._auth_headers(), json=payload
        )
        _LOGGER.debug("API response: subscribe_status data=%s", data)
        # A rejected token (1001 NOT_TOKEN / 1004) here strands the periodic MQTT
        # renewal in a retry storm, since ensure_auth only checks the local clock.
        # Re-auth and retry once, as the read endpoints do.
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="subscribeStatus", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "post", url, what="subscribeStatus", headers=self._auth_headers(), json=payload
            )
            _LOGGER.debug("API response (after reauth): subscribe_status data=%s", data)
        if data.get("code") != 0:
            raise HomGarApiError(f"subscribeStatus failed: {data}")
        self.last_subscribe_status_ok = time.monotonic()
        return _response_payload(data, {})

    async def set_device_state(self, home_id: int, device_name: str, mid: int, product_key: str, state: dict) -> bool:
        """Set device state."""
        await self._ensure_auth()
        url = f"{self._base_url}/app/device/setDeviceStatus"
        payload = {
            "homeId": home_id,
            "deviceName": device_name,
            "mid": mid,
            "productKey": product_key,
            "status": state,
        }
        used_token = self._token
        data = await self._request_json(
            "post", url, what="setDeviceStatus", retry=False, headers=self._auth_headers(), json=payload
        )
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="setDeviceStatus", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "post", url, what="setDeviceStatus", retry=False, headers=self._auth_headers(), json=payload
            )
        if data.get("code") != 0:
            raise HomGarApiError(f"Set device state API error: {data.get('msg')}")
        return True

    async def get_product_models(self, version: int = 0) -> list[dict]:
        """Get full product model list from API.
        
        Returns list of all device models supported by the platform.
        """
        await self.ensure_logged_in()
        url = f"{self._base_url}/app/common/core/productModel"
        params = {"version": version}
        
        _LOGGER.debug("API call: get_product_models URL=%s params=%s", url, params)
        used_token = self._token
        data = await self._request_json(
            "get", url, what="get_product_models", headers=self._auth_headers(), params=params
        )

        _LOGGER.warning("API response: get_product_models received, code=%s", data.get('code'))

        if isinstance(data, dict) and data.get("code") in (1001, 1004):
            await self._reauth(trigger="productModel", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "get", url, what="get_product_models", headers=self._auth_headers(), params=params
            )
            _LOGGER.warning("API response (after reauth): get_product_models code=%s",
                            data.get('code') if isinstance(data, dict) else None)

        # Log full response to file for inspection
        try:
            with open('/tmp/product_models.json', 'w') as f:
                import json
                json.dump(data, f, indent=2)
            _LOGGER.warning("Full product models written to /tmp/product_models.json")
        except Exception as e:
            _LOGGER.warning("Could not write product models to file: %s", e)
        
        # Handle unexpected response format
        if not isinstance(data, dict):
            _LOGGER.warning("Unexpected product_models response type: %s", type(data))
            return []
        
        if data.get("code") != 0:
            _LOGGER.warning("get_product_models API error: %s", data)
            return []
        
        # Extract models from data['data']['models'] structure
        data_section = _response_payload(data, {})
        if isinstance(data_section, dict):
            result = data_section.get("models", [])
        else:
            result = []
        
        _LOGGER.warning("Extracted %d product models", len(result))
        
        if not isinstance(result, list):
            _LOGGER.warning("Unexpected product_models data type: %s", type(result))
            return []
        
        return result

    def _extract_control_response_state(self, data: dict) -> str | None:
        """Extract an optional state payload from a control endpoint response."""
        response_data = data.get("data")
        if isinstance(response_data, dict):
            state = response_data.get("state")
            if isinstance(state, str):
                return state
        return None

    def _encode_control_work_mode_dp_param(self, mode: int, duration: int) -> str:
        """Encode BLE valve runtime as the little-endian hex blob used by the app."""
        if mode == 0:
            return "00000000"
        duration = max(0, int(duration))
        return duration.to_bytes(4, byteorder="little", signed=False).hex()

    def _build_control_work_mode_dp_payload(
        self,
        mid: int,
        addr: int,
        device_name: str,
        product_key: str,
        port: int,
        mode: int,
        duration: int,
        dp_code: int = 1,
    ) -> dict:
        """Build the BLE valve control payload used by the RainPoint app."""
        return {
            "mid": str(mid),
            "productKey": product_key,
            "deviceName": device_name,
            "mode": mode,
            "addr": addr,
            "port": port,
            "param": self._encode_control_work_mode_dp_param(mode, duration),
            "dpCode": dp_code,
        }

    async def control_work_mode(
        self,
        mid: int,
        addr: int,
        device_name: str,
        product_key: str,
        port: int,
        mode: int,
        duration: int,
        hid: int | None = None,
    ) -> str | None:
        """
        Control a valve zone via the legacy RF-oriented controlWorkMode endpoint.
        """
        await self.ensure_logged_in()
        url = f"{self._base_url}/app/device/controlWorkMode"
        payload = {
            "deviceName": device_name,
            "productKey": product_key,
            "mid": str(mid),
            "addr": addr,
            "port": port,
            "mode": mode,
            "duration": duration,
            "param": "",
        }
        if hid is not None:
            payload["hid"] = str(hid)
        _LOGGER.debug("API call: control_work_mode URL=%s payload=%s", url, payload)

        used_token = self._token
        data = await self._request_json(
            "post", url, what="controlWorkMode", retry=False, json=payload, headers=self._auth_headers()
        )

        _LOGGER.debug("API response: control_work_mode data=%s", data)

        # Token rejected server-side (expired/rotated). Re-auth and retry once, as
        # the read endpoints do — otherwise a stale token turns a valve command
        # into a hard "code=1004 token error" even though a fresh login would
        # succeed. Surfaced once the #75/#76 User-Agent fix let control calls
        # actually reach the cloud.
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="controlWorkMode", code=data.get("code"), rejected_token=used_token)
            data = await self._request_json(
                "post", url, what="controlWorkMode", retry=False, json=payload, headers=self._auth_headers()
            )
            _LOGGER.debug("API response (after reauth): control_work_mode data=%s", data)

        code = data.get("code")
        if code == 4:
            _LOGGER.warning(
                "controlWorkMode returned code 4 (busy/already in state), treating as non-fatal: %s",
                data,
            )
            return self._extract_control_response_state(data)
        if code != 0:
            raise HomGarApiError(f"controlWorkMode failed: code={code} msg={data.get('msg')}")
        return self._extract_control_response_state(data)

    async def control_work_mode_dp(
        self,
        mid: int,
        addr: int,
        device_name: str,
        product_key: str,
        port: int,
        mode: int,
        duration: int,
        hid: int | None = None,
        dp_code: int = 1,
    ) -> str | None:
        """
        Control a BLE-backed valve zone via the app's controlWorkModeDP endpoint.
        """
        await self.ensure_logged_in()
        url = f"{self._base_url}/app/device/controlWorkModeDP"
        payload = self._build_control_work_mode_dp_payload(
            mid=mid,
            addr=addr,
            device_name=device_name,
            product_key=product_key,
            port=port,
            mode=mode,
            duration=duration,
            dp_code=dp_code,
        )
        headers = self._auth_headers()
        if hid is not None:
            headers["hid"] = str(hid)

        _LOGGER.debug("API call: control_work_mode_dp URL=%s payload=%s", url, payload)

        used_token = self._token
        data = await self._request_json(
            "post", url, what="controlWorkModeDP", retry=False, json=payload, headers=headers
        )

        _LOGGER.debug("API response: control_work_mode_dp data=%s", data)

        # Token rejected server-side (expired/rotated). Re-auth and retry once, as
        # the read endpoints do — otherwise a stale token turns a valve command
        # into a hard "code=1004 token error" even though a fresh login would
        # succeed. Surfaced once the #75/#76 User-Agent fix let control calls
        # actually reach the cloud.
        if data.get("code") in (1001, 1004):
            await self._reauth(trigger="controlWorkModeDP", code=data.get("code"), rejected_token=used_token)
            headers = self._auth_headers()
            if hid is not None:
                headers["hid"] = str(hid)
            data = await self._request_json(
                "post", url, what="controlWorkModeDP", retry=False, json=payload, headers=headers
            )
            _LOGGER.debug("API response (after reauth): control_work_mode_dp data=%s", data)

        code = data.get("code")
        if code == 4:
            _LOGGER.warning(
                "controlWorkModeDP returned code 4 (busy/already in state), treating as non-fatal: %s",
                data,
            )
            return self._extract_control_response_state(data)
        if code != 0:
            raise HomGarApiError(f"controlWorkModeDP failed: code={code} msg={data.get('msg')}")
        return self._extract_control_response_state(data)
