"""Однократные запросы Bot API через внедрённый Cloudflare transport."""
from dataclasses import dataclass
from io import BytesIO

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from src import bundle_resources
from src.logging_setup import get_logger

log = get_logger(__name__)
PHOTO_REQUEST_MAX_BYTES = 15_000  # Тело multipart целиком, включая подпись и кнопки.


@dataclass(frozen=True)
class ApiResult:
    ok: bool
    result: object = None
    uncertain: bool = False
    # True только для транспортных исключений (таймаут, обрыв): исход неизвестен,
    # запрос можно повторить. Разобранный ответ (включая ok=false) не повторяется.
    retryable: bool = False
    # True, только если запрос гарантированно не ушёл (соединение не установлено):
    # Telegram его не получал, повтор не может создать дубль.
    unsent: bool = False
    # Безопасная причина: только имена классов исключения, без текста и URL.
    detail: str = ""


def _failure(exc):
    """Исход транспортного исключения: (unsent, безопасная причина).

    requests/urllib3 оборачивают ошибку установки соединения в
    MaxRetryError(reason=NewConnectionError | NameResolutionError) или
    ConnectTimeout. Ошибка после отправки (ProtocolError, ReadTimeout, TLS)
    остаётся неопределённой: Telegram мог принять запрос.
    """
    cause = exc.args[0] if exc.args else None
    reason = getattr(cause, "reason", None) if isinstance(cause, MaxRetryError) else cause
    detail = type(exc).__name__ + (f"/{type(reason).__name__}" if isinstance(reason, BaseException) else "")
    unsent = isinstance(exc, requests.ConnectTimeout) or (
        isinstance(exc, requests.ConnectionError) and isinstance(reason, NewConnectionError))
    return unsent, detail


class TelegramTransport:
    def __init__(self, base_url, token, chat_id, timeout=10):
        self._base = base_url.rstrip("/") + "/bot" + token
        self._token = token
        self.chat_id = chat_id
        self.timeout = timeout

    def photo_budget(self, data):
        """Размер PNG с учётом UTF-8 полей и multipart; без сетевого запроса."""
        prepared = requests.Request(
            "POST", "https://telegram.invalid/sendPhoto",
            data={"chat_id": self.chat_id, **data},
            files={"photo": ("trade.png", b"", "image/png")},
        ).prepare()
        return PHOTO_REQUEST_MAX_BYTES - len(prepared.body)

    def request(self, method, data=None, photo=None):
        data = {"chat_id": self.chat_id, **(data or {})}
        try:
            if photo is None:
                response = bundle_resources.post(self._base + "/" + method, data=data, timeout=self.timeout)
            else:
                with BytesIO(photo) as stream:
                    response = bundle_resources.post(self._base + "/" + method, data=data,
                        files={"photo": ("trade.png", stream, "image/png")}, timeout=self.timeout)
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("invalid response")
        except Exception as exc:
            # requests exceptions may embed the entire URL/token; never log them.
            unsent, detail = _failure(exc)
            if unsent:
                log.warning("Telegram %s: запрос не ушёл (%s).", method, detail)
                return ApiResult(False, retryable=True, unsent=True, detail=detail)
            log.warning("Telegram %s: ошибка транспорта (%s), исход неизвестен.", method, detail)
            return ApiResult(False, uncertain=True, retryable=True, detail=detail)
        description = str(body.get("description", ""))
        if method.startswith("edit") and "message is not modified" in description.lower():
            return ApiResult(True)
        if response.status_code == 200 and body.get("ok") is True:
            result = body.get("result")
            if method in {"sendPhoto", "sendMessage"} and (
                    not isinstance(result, dict) or not isinstance(result.get("message_id"), int)
                    or isinstance(result.get("message_id"), bool) or result["message_id"] <= 0):
                log.warning("Telegram %s: отсутствует подтверждённый message_id.", method)
                return ApiResult(False, uncertain=True, detail="no-message-id")
            return ApiResult(True, result)
        parameters = body.get("parameters") or {}
        log.warning("Telegram %s: HTTP %s, ok=false, retry_after=%s, запрос не повторяется. %s",
                    method, response.status_code, parameters.get("retry_after") if isinstance(parameters, dict) else None,
                    description.replace(self._token, "[скрыто]").replace(self._base, "[адрес скрыт]")[:300])
        return ApiResult(False, detail=f"HTTP {response.status_code}")
