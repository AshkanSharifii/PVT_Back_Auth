from __future__ import annotations

import logging
from typing import Any

import httpx
import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat

from app.config import get_settings

logger = logging.getLogger(__name__)

SMS_IR_BASE = "https://api.sms.ir/v1"


class SmsError(Exception):
    def __init__(self, message: str, *, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def normalize_iran_phone(phone: str) -> str:
    """Normalize to E.164 digits without '+' (98XXXXXXXXXX)."""
    raw = (phone or "").strip()
    if not raw:
        return ""
    try:
        parsed = phonenumbers.parse(raw, "IR")
        if not phonenumbers.is_possible_number(parsed):
            raise NumberParseException(NumberParseException.NOT_A_NUMBER, "invalid")
        e164 = phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
        return e164.lstrip("+")
    except NumberParseException:
        digits = "".join(ch for ch in raw if ch.isdigit())
        if digits.startswith("0098"):
            digits = digits[2:]
        if digits.startswith("0") and len(digits) == 11:
            digits = "98" + digits[1:]
        if digits.startswith("9") and len(digits) == 10:
            digits = "98" + digits
        return digits


def to_sms_ir_mobile(phone: str) -> str:
    """sms.ir expects local Iranian mobiles like 09xxxxxxxxx."""
    digits = normalize_iran_phone(phone)
    if digits.startswith("98") and len(digits) >= 12:
        return "0" + digits[2:]
    if digits.startswith("9") and len(digits) == 10:
        return "0" + digits
    if digits.startswith("0"):
        return digits
    return digits


class SmsIrClient:
    """sms.ir REST client (OTP verify + bulk text)."""

    def __init__(self) -> None:
        self.settings = get_settings()

    @property
    def configured(self) -> bool:
        return self.settings.sms_live

    async def send_otp(self, *, phone: str, code: str) -> dict[str, Any]:
        mobile = to_sms_ir_mobile(phone)
        if not self.settings.sms_ir_api_key.strip():
            logger.warning(
                "SMS_IR_API_KEY is empty — OTP for %s not sent via SMS (demo/local).",
                mobile,
            )
            return {"ok": True, "provider": "sms.ir", "sent": False, "demo": True}

        template_id = self.settings.sms_ir_otp_template_id
        if template_id:
            return await self._send_verify(mobile=mobile, code=code, template_id=template_id)

        if self.settings.sms_ir_line_number:
            message = self.settings.sms_ir_otp_message_template.format(code=code)
            return await self._send_bulk(mobile=mobile, message=message)

        logger.warning(
            "sms.ir key is set but SMS_IR_OTP_TEMPLATE_ID (or SMS_IR_LINE_NUMBER) is missing — OTP not sent; demo code returned."
        )
        return {"ok": True, "provider": "sms.ir", "sent": False, "demo": True}

    async def send_text(self, *, phone: str, message: str) -> dict[str, Any]:
        mobile = to_sms_ir_mobile(phone)
        if not self.settings.sms_ir_api_key.strip():
            logger.warning(
                "SMS_IR_API_KEY is empty — SMS to %s skipped (demo/local).",
                mobile,
            )
            return {"ok": True, "provider": "sms.ir", "sent": False, "demo": True}
        if not self.settings.sms_ir_line_number:
            logger.warning(
                "SMS_IR_LINE_NUMBER missing — plain SMS to %s skipped (demo/local).",
                mobile,
            )
            return {"ok": True, "provider": "sms.ir", "sent": False, "demo": True}
        return await self._send_bulk(mobile=mobile, message=message)

    async def _send_verify(self, *, mobile: str, code: str, template_id: int) -> dict[str, Any]:
        param_name = self.settings.sms_ir_otp_parameter_name.strip() or "Code"
        body = {
            "mobile": mobile,
            "templateId": int(template_id),
            "parameters": [{"name": param_name, "value": str(code)}],
        }
        return await self._request("POST", "/send/verify", json_body=body)

    async def _send_bulk(self, *, mobile: str, message: str) -> dict[str, Any]:
        body = {
            "lineNumber": int(self.settings.sms_ir_line_number),
            "messageText": message,
            "mobiles": [mobile],
        }
        return await self._request("POST", "/send/bulk", json_body=body)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any],
    ) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-api-key": self.settings.sms_ir_api_key.strip(),
        }
        timeout = self.settings.sms_ir_timeout_seconds
        url = f"{SMS_IR_BASE}{path}"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.request(method, url, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            logger.exception("sms.ir request failed")
            raise SmsError("SMS provider unavailable.") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise SmsError("Invalid response from SMS provider.") from exc

        status = payload.get("status") if isinstance(payload, dict) else None
        if response.status_code >= 400 or status not in (1, "1"):
            message = "SMS send failed."
            if isinstance(payload, dict):
                message = str(payload.get("message") or message)
            logger.error("sms.ir error: %s", payload)
            raise SmsError(message)

        return {
            "ok": True,
            "provider": "sms.ir",
            "sent": True,
            "demo": False,
            "raw": payload,
        }


sms_client = SmsIrClient()
