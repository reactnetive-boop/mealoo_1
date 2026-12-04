"""
Sending OTPs by SMS.

SMS_PROVIDER picks the gateway:
  * console  - development: the OTP is only logged (and echoed in the API
               response when OTP_ECHO_IN_RESPONSE is on). Never in production.
  * msg91    - MSG91 OTP API (DLT-registered template): MSG91_AUTH_KEY,
               MSG91_TEMPLATE_ID.
  * twilio   - Twilio Messages API: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN,
               TWILIO_FROM.
  * sms4power - net.sms4power.com push API with the DLT-approved Orleeno OTP
               template: SMS4POWER_USER, SMS4POWER_AUTHKEY, SMS4POWER_SENDER,
               SMS4POWER_ENTITY_ID, SMS4POWER_TEMPLATE_ID.
  * none     - nothing is sent (production without a gateway: registration
               and password reset cannot complete, see validate_settings).

Numbers are stored as 10-digit Indian mobiles; the gateways get +91.
A failed send raises DomainError(502) so the app can tell the user to retry;
the code itself is never logged outside the console provider.
"""

import logging

import httpx

from app.core.config import (
    MSG91_AUTH_KEY,
    MSG91_TEMPLATE_ID,
    SMS4POWER_AUTHKEY,
    SMS4POWER_BASE_URL,
    SMS4POWER_ENTITY_ID,
    SMS4POWER_OTP_TEMPLATE,
    SMS4POWER_SENDER,
    SMS4POWER_TEMPLATE_ID,
    SMS4POWER_USER,
    SMS_PROVIDER,
    TWILIO_ACCOUNT_SID,
    TWILIO_AUTH_TOKEN,
    TWILIO_FROM,
)
from app.core.errors import DomainError

logger = logging.getLogger("app.sms")
# httpx logs every request URL at INFO; the sms4power URL carries the authkey
logging.getLogger("httpx").setLevel(logging.WARNING)

TIMEOUT_SECONDS = 8
_transport = None  # tests inject an httpx.MockTransport


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_SECONDS, transport=_transport)


def _e164(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    return f"+91{digits}" if len(digits) == 10 else f"+{digits}"


def _failed(provider: str, detail) -> DomainError:
    logger.error("sms send failed provider=%s detail=%s", provider, detail)
    return DomainError("We could not send the OTP right now. Please try again in a minute.", 502, code="SMS_FAILED")


def _msg91(phone: str, code: str) -> None:
    try:
        with _client() as c:
            r = c.post(
                "https://control.msg91.com/api/v5/otp",
                params={"template_id": MSG91_TEMPLATE_ID, "mobile": _e164(phone).lstrip("+"), "otp": code},
                headers={"authkey": MSG91_AUTH_KEY or ""},
            )
    except httpx.HTTPError as exc:
        raise _failed("msg91", type(exc).__name__) from None
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400 or body.get("type") == "error":
        raise _failed("msg91", f"{r.status_code} {body.get('message')}")


def _twilio(phone: str, code: str, purpose: str) -> None:
    text = f"{code} is your Orleeno {'password reset' if purpose == 'password_reset' else 'verification'} code. " \
           "It expires in a few minutes. Do not share it with anyone."
    try:
        with _client() as c:
            r = c.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json",
                data={"To": _e164(phone), "From": TWILIO_FROM or "", "Body": text},
                auth=(TWILIO_ACCOUNT_SID or "", TWILIO_AUTH_TOKEN or ""),
            )
    except httpx.HTTPError as exc:
        raise _failed("twilio", type(exc).__name__) from None
    if r.status_code >= 400:
        raise _failed("twilio", r.status_code)


# 100 = submitted with a tracking UID, 150 = submitted
_SMS4POWER_OK = {"100", "150"}


def _sms4power(phone: str, code: str) -> None:
    params = {
        "user": SMS4POWER_USER or "",  # the PDF says usr, but the gateway only accepts user
        "authkey": SMS4POWER_AUTHKEY or "",
        "sender": SMS4POWER_SENDER or "",
        "mobile": _e164(phone)[-10:],
        "text": SMS4POWER_OTP_TEMPLATE.replace("{#var#}", code),
        "unicode": 0,
        "rpt": 0,
    }
    if SMS4POWER_ENTITY_ID:
        params["entityid"] = SMS4POWER_ENTITY_ID
    if SMS4POWER_TEMPLATE_ID:
        params["templateid"] = SMS4POWER_TEMPLATE_ID
    try:
        with _client() as c:
            r = c.get(f"{SMS4POWER_BASE_URL.rstrip('/')}/api/pushsms", params=params)
    except httpx.HTTPError as exc:
        # never log the exception text: it can carry the URL with the authkey
        raise _failed("sms4power", type(exc).__name__) from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    resp = body.get("RESPONSE") if isinstance(body, dict) else None
    resp = resp if isinstance(resp, dict) else {}
    result_code = str(resp.get("CODE", ""))
    if r.status_code >= 400 or body.get("STATUS") != "OK" or result_code not in _SMS4POWER_OK:
        raise _failed("sms4power", f"{r.status_code} code={result_code or '-'} info={resp.get('INFO', '-')}")
    logger.info("sms sent provider=sms4power to=...%s uid=%s", phone[-4:], resp.get("UID", "-"))


def send_otp(phone: str, code: str, purpose: str) -> None:
    """Deliver an OTP. Raises DomainError(502) if the gateway refuses or is unreachable."""
    provider = SMS_PROVIDER
    if provider == "console":
        logger.info("OTP for ...%s (%s): %s", phone[-4:], purpose, code)
    elif provider == "msg91":
        _msg91(phone, code)
    elif provider == "twilio":
        _twilio(phone, code, purpose)
    elif provider == "sms4power":
        _sms4power(phone, code)
    else:
        logger.warning("SMS_PROVIDER=%s: OTP for ...%s was not sent", provider, phone[-4:])
