from dataclasses import dataclass
import threading
from typing import Callable, Sequence

import httpx

from .crypto import encrypt_field
from .settings import Settings, is_user_key


MESSAGE_LIMIT = 1024
NATURAL_CUT_WINDOW = 128
TITLE_LIMIT = 250
URL_LIMIT = 512
URL_TITLE_LIMIT = 100
RETRY_AFTER = 5.0
API_URL = "https://api.pushover.net/1/messages.json"


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    mime: str


@dataclass(frozen=True)
class Result:
    success: bool
    message_id: str = ""
    error: str = ""
    retryable: bool = False
    retry_after: float | None = None
    status: int = 0
    delivered_parts: int = 0
    total_parts: int = 0
    attached: bool = False


class SendRefused(Exception):
    pass


_SEND_LOCK = threading.Lock()


def _cut(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _part_prefix(index: int, total: int) -> str:
    return f"[{index}/{total}] "


def _natural_cut(value: str, start: int, end: int) -> int | None:
    natural_start = max(start, end - NATURAL_CUT_WINDOW)
    newline = value.rfind("\n", natural_start, end)
    if newline >= natural_start:
        return newline + 1
    for index in range(end - 1, natural_start - 1, -1):
        if value[index].isspace():
            return index + 1
    return None


def _numbered_parts(message: str, fits) -> list[tuple[str, object]]:
    total = max(2, (len(message) + MESSAGE_LIMIT - 1) // MESSAGE_LIMIT)
    for _ in range(100):
        parts: list[tuple[str, object]] = []
        start = 0
        while start < len(message):
            prefix = _part_prefix(len(parts) + 1, total)
            maximum = MESSAGE_LIMIT - len(prefix)
            end = min(len(message), start + maximum)
            accepted = None
            failed = None
            while end > start:
                candidate = prefix + message[start:end]
                result = fits(candidate)
                if result:
                    accepted = (end, result)
                    if failed is not None:
                        low = end
                        high = failed
                        while high - low > 1:
                            refined = low + (high - low + 1) // 2
                            refined_result = fits(prefix + message[start:refined])
                            if refined_result:
                                low = refined
                                accepted = (refined, refined_result)
                            else:
                                high = refined
                    break
                failed = end
                span = end - start
                if span == 1:
                    break
                end = start + max(1, span // 2)
            if accepted is None:
                raise SendRefused("Pushover message is too long")
            end, result = accepted
            if end < len(message):
                natural = _natural_cut(message, start, end)
                if natural is not None and natural > start and natural != end:
                    natural_result = fits(prefix + message[start:natural])
                    if natural_result:
                        end, result = natural, natural_result
            parts.append((prefix + message[start:end], result))
            start = end
        if len(parts) == total:
            return parts
        total = len(parts)
    raise SendRefused("Pushover message is too long")


def _encrypted_pieces(message: str, key: bytes) -> list[tuple[str, str]]:
    ciphertexts: dict[str, str] = {}

    def encrypted(value: str) -> str:
        if value in ciphertexts:
            return ciphertexts[value]
        try:
            ciphertexts[value] = encrypt_field(value, key)
        except Exception:
            raise SendRefused("Pushover encryption failed") from None
        return ciphertexts[value]

    if len(message) <= MESSAGE_LIMIT:
        encoded = encrypted(message)
        if len(encoded) <= MESSAGE_LIMIT:
            return [(message, encoded)]

    def encrypted_if_fits(value: str) -> str | bool:
        if len(value) > MESSAGE_LIMIT:
            return False
        encoded = encrypted(value)
        return encoded if len(encoded) <= MESSAGE_LIMIT else False

    parts = _numbered_parts(message, encrypted_if_fits)
    return [(part, ciphertext) for part, ciphertext in parts]


def _encrypted_title(title: str, key: bytes) -> str:
    current = _cut(title, TITLE_LIMIT)
    while current:
        try:
            encrypted = encrypt_field(current, key)
        except Exception:
            raise SendRefused("Pushover encryption failed") from None
        if len(encrypted) <= TITLE_LIMIT:
            return encrypted
        if len(current) <= 3:
            break
        size = max(1, int(len(current) * 0.9))
        if size >= len(current):
            size = len(current) - 1
        current = _cut(current[:size], TITLE_LIMIT)
    return ""


def build_requests(
    settings: Settings,
    *,
    user: str,
    message: str,
    title: str = "",
    url: str = "",
    url_title: str = "",
    priority: int | None = None,
    attachment: Attachment | None = None,
) -> list[dict[str, str]]:
    if not settings.may_send():
        raise SendRefused("Pushover settings are unusable")
    if not is_user_key(user):
        raise SendRefused("Pushover recipient is invalid")
    if len(url) > URL_LIMIT:
        raise SendRefused("Pushover URL is too long")
    if attachment is not None:
        raise SendRefused("Pushover attachments are incompatible with encryption")
    selected_priority = settings.priority if priority is None else priority
    if selected_priority not in (-2, -1, 0, 1):
        raise SendRefused("Pushover priority is invalid")
    if not message and attachment is None:
        raise SendRefused("Pushover message is empty")
    if not message:
        message = "Attachment"
    title = (
        title.strip()
        if isinstance(title, str) and title.strip()
        else settings.default_title
    )

    fields: dict[str, str] = {"token": settings.app_token, "user": user}
    if settings.device:
        fields["device"] = settings.device
    if settings.sound:
        fields["sound"] = settings.sound
    if selected_priority != 0:
        fields["priority"] = str(selected_priority)

    key = settings.e2ee_key
    encrypted_pieces = _encrypted_pieces(message, key)
    encrypted_url = ""
    if url:
        try:
            encrypted_url = encrypt_field(url, key)
        except Exception:
            raise SendRefused("Pushover encryption failed") from None
        if len(encrypted_url) > URL_LIMIT:
            raise SendRefused("Pushover encrypted URL is too long")
    encrypted_title = _encrypted_title(title, key) if title else ""
    output = []
    for index, (_, encrypted_message) in enumerate(encrypted_pieces):
        request = dict(fields)
        request["encrypted"] = "1"
        request["message"] = encrypted_message
        if encrypted_title:
            request["title"] = encrypted_title
        if encrypted_url and index == len(encrypted_pieces) - 1:
            request["url"] = encrypted_url
        output.append(request)
    return output


def _failure_for_response(response: httpx.Response) -> Result:
    status = response.status_code
    if status == 429:
        return Result(
            success=False,
            error="Pushover monthly quota exceeded",
            status=status,
        )
    if 400 <= status < 500:
        return Result(
            success=False, error="Pushover rejected the request", status=status
        )
    if status >= 500:
        return Result(
            success=False,
            error="Pushover server error",
            retryable=True,
            retry_after=RETRY_AFTER,
            status=status,
        )
    return Result(success=False, error="Pushover delivery failed", status=status)


def _response_result(response: httpx.Response) -> Result:
    if response.status_code != 200:
        return _failure_for_response(response)
    try:
        body = response.json()
    except (ValueError, TypeError):
        return Result(success=False, error="Pushover delivery failed", status=200)
    if not isinstance(body, dict) or body.get("status") != 1:
        return Result(success=False, error="Pushover rejected the request", status=200)
    request_id = body.get("request")
    return Result(
        success=True,
        message_id=request_id if isinstance(request_id, str) else "",
        status=200,
    )


def _network_failure(error: BaseException) -> Result:
    if isinstance(error, httpx.TransportError):
        return Result(
            success=False,
            error=f"Pushover network error: {type(error).__name__}",
            retryable=True,
            retry_after=RETRY_AFTER,
        )
    return Result(success=False, error="Pushover delivery failed")


def send(
    settings: Settings,
    *,
    user: str,
    message: str,
    title: str = "",
    url: str = "",
    url_title: str = "",
    priority: int | None = None,
    attachment: Attachment | None = None,
    transport=None,
    admit: Callable[[], bool] | None = None,
) -> Result:
    with _SEND_LOCK:
        if admit is not None:
            try:
                if not admit():
                    return Result(success=False, error="Pushover delivery not admitted")
            except Exception:
                return Result(success=False, error="Pushover delivery not admitted")
        try:
            requests = build_requests(
                settings,
                user=user,
                message=message,
                title=title,
                url=url,
                url_title=url_title,
                priority=priority,
                attachment=attachment,
            )
        except SendRefused as error:
            return Result(success=False, error=str(error))

        try:
            with httpx.Client(transport=transport, timeout=15.0) as client:
                message_id = ""
                for index, data in enumerate(requests):
                    try:
                        response = client.post(API_URL, data=data)
                    except Exception as error:
                        result = _network_failure(error)
                    else:
                        result = _response_result(response)
                    if not result.success:
                        if index:
                            return Result(
                                success=False,
                                error=f"Pushover part {index + 1} of {len(requests)} failed",
                                status=result.status,
                                delivered_parts=index,
                                total_parts=len(requests),
                            )
                        return result
                    if result.message_id:
                        message_id = result.message_id
                return Result(
                    success=True,
                    message_id=message_id,
                    status=200,
                )
        except Exception:
            return Result(success=False, error="Pushover delivery failed")


def send_with_files(
    settings: Settings,
    *,
    user: str,
    message: str,
    files: Sequence[str] = (),
    title: str = "",
    priority: int | None = None,
    transport=None,
) -> Result:
    paths = tuple(files)
    if not paths:
        return send(
            settings,
            user=user,
            message=message,
            title=title,
            priority=priority,
            transport=transport,
        )

    not_sent = len(paths)
    note = (
        f"[{not_sent} attachment{'s' if not_sent != 1 else ''} withheld: "
        "not covered by end-to-end encryption]"
    )

    final_message = message
    if note:
        final_message = f"{message}\n{note}" if message else note
    result = send(
        settings,
        user=user,
        message=final_message,
        title=title,
        priority=priority,
        transport=transport,
    )
    return result
