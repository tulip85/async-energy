"""Browserless client for the my.ekz.ch portal.

Logs in through the portal's Keycloak form with plain HTTP (no JavaScript is
needed), answers the authenticator app (TOTP) step if the account has one,
then reads the consumption JSON.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import asyncio
import base64
import hashlib
import hmac
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import json
import logging
import re
import struct
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
import homeassistant.util.dt as dt_util

from .const import (
    CONSUMPTION_URL,
    DOMAIN,
    DETAILED_KEYS,
    LOCAL_TIMEZONE,
    LOGIN_URL,
    PORTAL_HOST,
    REQUEST_TIMEOUT,
    TYPE_15MIN,
    TYPE_DAILY,
)
from .tariffs import DEFAULT_SCHEDULE, MissingTariff, TariffSchedule

_LOGGER = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class ApiError(Exception):
    """The portal could not be reached or returned unusable data."""


class InvalidAuth(ApiError):
    """The portal rejected the login (password or authenticator code)."""


_TOTP_PERIOD = 30
_TOTP_DIGITS = 6
# Field names Keycloak uses for the one-time code (newer, older versions).
_OTP_FIELDS = ("otp", "totp")


def normalize_totp_secret(secret: str) -> str:
    """Return the base32 secret from a setup key or otpauth:// URI.

    Raises ValueError if it is not a usable secret.
    """
    secret = secret.strip()
    if secret.lower().startswith("otpauth://"):
        values = parse_qs(urlsplit(secret).query).get("secret")
        if not values:
            raise ValueError("otpauth URI without a secret")
        secret = values[0]
    secret = re.sub(r"[\s-]", "", secret).upper().rstrip("=")
    if not secret:
        raise ValueError("empty secret")
    base64.b32decode(secret + "=" * (-len(secret) % 8))  # raises binascii.Error (a ValueError)
    return secret


def totp_code(secret: str, step: int) -> str:
    """RFC 6238 code (SHA-1, 6 digits) for one 30 second time step."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**_TOTP_DIGITS).zfill(_TOTP_DIGITS)


@dataclass(frozen=True)
class HourlyReading:
    """Consumption and cost of one hour."""

    start: datetime  # UTC, on the hour
    kwh: float
    chf: float


@dataclass(frozen=True)
class FetchResult:
    """Readings plus the days skipped because no tariff covers them."""

    readings: list[HourlyReading]
    missing_tariff_days: list[date]


class _LoginFormParser(HTMLParser):
    """Find the form that contains a username/password field."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attributes = dict(attrs)
        if tag == "form":
            self._current = {"action": attributes.get("action"), "fields": {}}
            self.forms.append(self._current)
        elif tag == "input" and self._current is not None and attributes.get("name"):
            # Like a browser: unchecked checkboxes / radios are not submitted.
            if attributes.get("type") in ("checkbox", "radio") and (
                "checked" not in attributes
            ):
                return
            self._current["fields"][attributes["name"]] = attributes.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None


def _find_login_form(html: str) -> dict[str, Any] | None:
    parser = _LoginFormParser()
    parser.feed(html)
    for form in parser.forms:
        if "username" in form["fields"] or "password" in form["fields"]:
            return form
    return None


def _find_otp_form(html: str) -> tuple[dict[str, Any], str] | None:
    """Return (form, name of the code field) of an authenticator code page."""
    parser = _LoginFormParser()
    parser.feed(html)
    for form in parser.forms:
        for name in _OTP_FIELDS:
            if name in form["fields"]:
                return form, name
    return None


async def _async_login(
    shared: _Shared, username: str, password: str, totp_secret: str | None
) -> None:
    """Log in; the session's cookie jar then carries the portal session."""
    session = shared.session
    async with session.get(LOGIN_URL) as response:
        response.raise_for_status()
        html = await response.text()
        page_url = response.url

    form = _find_login_form(html)
    if form is None or not form["action"]:
        raise ApiError("Login page has no login form; the portal may have changed")

    data = {**form["fields"], "username": username, "password": password}
    async with session.post(page_url.join(URL(form["action"])), data=data) as response:
        html = await response.text()
        final_url = response.url

    if final_url.host != PORTAL_HOST and (otp := _find_otp_form(html)):
        if not totp_secret:
            raise InvalidAuth(
                "EKZ asks for an authenticator code: add the authenticator secret"
            )
        form, field_name = otp
        if not form["action"]:
            raise ApiError("Authenticator page has no form; the portal may have changed")
        code = await _async_next_totp(shared, totp_secret)
        data = {**form["fields"], field_name: code}
        async with session.post(
            final_url.join(URL(form["action"])), data=data
        ) as response:
            html = await response.text()
            final_url = response.url
        if final_url.host != PORTAL_HOST and _find_otp_form(html):
            raise InvalidAuth(
                "Authenticator code rejected: check the secret and the clock of the Home Assistant host"
            )

    if final_url.host != PORTAL_HOST:
        if _find_login_form(html) is not None:
            raise InvalidAuth("Username or password rejected")
        raise ApiError(
            "Login did not return to the portal (unsupported verification step, "
            f"e.g. SMS?). Stopped at {final_url.host}{final_url.path}, "
            f"form fields: {_describe_forms(html)}"
        )


def _describe_forms(html: str) -> str:
    """Names (never values) of the form fields on a page, for error messages."""
    parser = _LoginFormParser()
    parser.feed(html)
    if not parser.forms:
        return "none"
    return "; ".join(
        ", ".join(sorted(form["fields"])) or "(no fields)" for form in parser.forms
    )


async def _async_next_totp(shared: _Shared, secret: str) -> str:
    """Return a code for a time step not used before.

    Keycloak can refuse a code that was already used, and logins can follow
    each other within 30 seconds (setup right after the config flow): wait for
    the next step in that case.
    """
    step = int(time.time()) // _TOTP_PERIOD
    if step <= shared.last_totp_step:
        step = shared.last_totp_step + 1
        await asyncio.sleep(max(0.0, step * _TOTP_PERIOD - time.time()) + 1)
    shared.last_totp_step = step
    return totp_code(secret, step)


async def _async_get_day(
    session: aiohttp.ClientSession, installation_id: str, data_type: str, day: date
) -> tuple[str, dict[str, Any]]:
    """Return (raw text, parsed JSON) for one day and data type."""
    params = {
        "installationId": installation_id,
        "type": data_type,
        "from": day.isoformat(),
        "to": day.isoformat(),
    }
    async with session.get(CONSUMPTION_URL, params=params) as response:
        response.raise_for_status()
        text = await response.text()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as err:
        raise ApiError(f"Response for {day} is not JSON") from err
    if not isinstance(parsed, dict):
        raise ApiError(f"Response for {day} has an unexpected shape")
    return text, parsed


# Called with (file name, raw JSON text) for every response worth archiving.
ArchiveFn = Callable[[str, str], Awaitable[None]]


def hourly_from_detailed(
    day: date, detailed: dict[str, Any], schedule: TariffSchedule = DEFAULT_SCHEDULE
) -> list[HourlyReading]:
    """Sum the 15 minute values of one day into priced hourly readings.

    A series that is null (EKZ has no data for the day yet, typically
    yesterday in the morning) or values without a number are skipped: the
    day is imported by a later run, which fetches the last days again.
    """
    zone = dt_util.get_time_zone(LOCAL_TIMEZONE)
    values = [
        item
        for key in DETAILED_KEYS
        for item in ((detailed.get(key) or {}).get("values") or [])
        if item and item.get("value") is not None
    ]

    per_hour: dict[int, float] = {}
    for item in values:
        hour = int(item["time"].split(":")[0])
        per_hour[hour] = per_hour.get(hour, 0.0) + float(item["value"])

    readings = []
    for hour, kwh in sorted(per_hour.items()):
        local = datetime(day.year, day.month, day.day, hour, tzinfo=zone)
        readings.append(
            HourlyReading(
                start=dt_util.as_utc(local),
                kwh=kwh,
                chf=kwh * schedule.rate(local),
            )
        )
    return readings


async def async_fetch_hourly(
    hass: HomeAssistant,
    username: str,
    password: str,
    installation_id: str,
    days: int,
    archive: ArchiveFn | None = None,
    schedule: TariffSchedule = DEFAULT_SCHEDULE,
    totp_secret: str | None = None,
) -> FetchResult:
    """Log in and return hourly readings for the `days` days ending yesterday.

    `totp_secret` is the authenticator app secret, needed if the account has
    two-factor login with an authenticator app.

    If `archive` is given it receives the raw responses (15 minute and daily).
    Days that no tariff period covers are skipped and reported in the result.
    Raises InvalidAuth for bad credentials and ApiError for anything else.
    """
    shared = _get_shared(hass)
    # One run at a time: the session's cookie jar holds the portal login.
    async with shared.lock:
        shared.session.cookie_jar.clear()
        return await _async_fetch_hourly(
            hass,
            shared,
            username,
            password,
            totp_secret,
            installation_id,
            days,
            archive,
            schedule,
        )


@dataclass
class _Shared:
    """State shared by all runs of one Home Assistant instance."""

    session: aiohttp.ClientSession
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_totp_step: int = 0


def _new_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    return async_create_clientsession(
        hass,
        cookie_jar=aiohttp.CookieJar(),
        headers={"User-Agent": _USER_AGENT},
        timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
    )


def _get_shared(hass: HomeAssistant) -> _Shared:
    """Return the shared state (session with own cookie jar, closed by Home Assistant).

    Home Assistant closes the session when the config entry that created it
    unloads (e.g. on a reload after changing options), so a cached session
    can be closed already: create a new one in that case.
    """
    key = f"{DOMAIN}_ekz_session"
    shared: _Shared | None = hass.data.get(key)
    if shared is None:
        shared = hass.data[key] = _Shared(_new_session(hass))
    elif shared.session.closed:
        shared.session = _new_session(hass)
    return shared


async def _async_fetch_hourly(
    hass: HomeAssistant,
    shared: _Shared,
    username: str,
    password: str,
    totp_secret: str | None,
    installation_id: str,
    days: int,
    archive: ArchiveFn | None,
    schedule: TariffSchedule,
) -> FetchResult:
    missing_tariff_days: list[date] = []
    readings: list[HourlyReading] = []
    failures = 0
    session = shared.session
    today = dt_util.now(dt_util.get_time_zone(LOCAL_TIMEZONE)).date()
    try:
        await _async_login(shared, username, password, totp_secret)

        for offset in range(days, 0, -1):
            day = today - timedelta(days=offset)
            try:
                text, detailed = await _async_get_day(
                    session, installation_id, TYPE_15MIN, day
                )
                if any(key not in detailed for key in DETAILED_KEYS):
                    raise ApiError(f"Response for {day} lacks {DETAILED_KEYS}")
                day_readings = hourly_from_detailed(day, detailed, schedule)
                if not day_readings:
                    _LOGGER.debug("No data from EKZ for %s yet", day)
                if archive is not None:
                    await archive(f"{day}-detailed.json", text)
                    daily_text, _ = await _async_get_day(
                        session, installation_id, TYPE_DAILY, day
                    )
                    await archive(f"{day}-daily.json", daily_text)
            except InvalidAuth:
                raise
            except MissingTariff:
                missing_tariff_days.append(day)
                continue
            except (
                ApiError,
                aiohttp.ClientError,
                TimeoutError,
                KeyError,
                TypeError,
                ValueError,
            ) as err:
                failures += 1
                _LOGGER.warning("Skipping %s: %s", day, err)
                continue
            readings.extend(day_readings)
    except InvalidAuth:
        raise
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ApiError(f"Error talking to my.ekz.ch: {err}") from err

    if failures and not readings and not missing_tariff_days:
        raise ApiError("No day could be retrieved")
    return FetchResult(readings, missing_tariff_days)
