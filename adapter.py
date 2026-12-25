import asyncio
import logging

from hermes_sdk.platform import ChatInfo, Media, Outbound, PlatformSettings, Receipt

from . import client
from .settings import Settings, is_user_key, load_settings


# Tests replace this seam with httpx.MockTransport. Production leaves it as None.
HTTP_TRANSPORT = None
_FILE_KINDS = frozenset(("image", "voice", "video", "document"))
_URL_KINDS = frozenset(("image_url", "animation_url"))
logger = logging.getLogger(__name__)


def available(services, platform_settings: PlatformSettings) -> bool:
    settings = load_settings(services, platform_settings)
    return (
        settings.usable
        and isinstance(settings.e2ee_key, bytes)
        and len(settings.e2ee_key) == 32
    )


def configured(services, platform_settings: PlatformSettings) -> bool:
    return load_settings(services, platform_settings).usable


def create(services, platform_settings: PlatformSettings):
    return PushoverTransport(services, platform_settings)


def parse_target(ref: str) -> tuple[str, None] | None:
    return (ref, None) if is_user_key(ref) else None


def receipt_from(result: client.Result) -> Receipt:
    delivered_ids = ()
    if result.delivered_parts >= 1:
        delivered_ids = tuple(
            result.message_id if index == 1 and result.message_id else f"part-{index}"
            for index in range(1, result.delivered_parts + 1)
        )
    return Receipt(
        success=result.success,
        message_id=result.message_id or None,
        error=result.error or None,
        retry_after=result.retry_after,
        delivered_ids=delivered_ids,
    )


class PushoverTransport:
    def __init__(self, services, platform_settings=None):
        self.services = services

    def _settings(self):
        return load_settings(self.services)

    @staticmethod
    def _user(settings: Settings, chat_id: str) -> str:
        return chat_id or settings.home_channel

    async def connect(self, dispatch, *, report_failure, is_reconnect) -> bool:
        del dispatch, report_failure, is_reconnect
        settings = self._settings()
        if not settings.may_send():
            logger.warning(
                "Pushover settings unusable: %s", ", ".join(settings.problems)
            )
            return False
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, message: Outbound) -> Receipt:
        settings = self._settings()
        if not settings.may_send():
            return Receipt(
                success=False,
                error="Pushover settings are unusable",
                never_sent=True,
            )
        user = self._user(settings, message.chat_id)
        if not user:
            return Receipt(success=False, never_sent=True)
        payload = message.payload
        file_requested = isinstance(payload, Media) and payload.kind in _FILE_KINDS
        try:
            if payload is None:
                result = await asyncio.to_thread(
                    client.send,
                    settings,
                    user=user,
                    message=message.text,
                    priority=settings.priority,
                    transport=HTTP_TRANSPORT,
                )
            elif file_requested:
                result = await asyncio.to_thread(
                    client.send_with_files,
                    settings,
                    user=user,
                    message=message.text,
                    files=(payload.source,),
                    priority=settings.priority,
                    transport=HTTP_TRANSPORT,
                )
            elif isinstance(payload, Media) and payload.kind in _URL_KINDS:
                return Receipt(success=False, never_sent=True)
            else:
                return Receipt(
                    success=False,
                    error="Pushover delivery failed",
                    never_sent=True,
                )
        except Exception:
            return Receipt(success=False, error="Pushover delivery failed")
        if file_requested and result.success and not result.attached:
            delivered_ids = (result.message_id,) if result.message_id else ("part-1",)
            return Receipt(
                success=False,
                error="Pushover attachment was omitted",
                delivered_ids=delivered_ids,
            )
        return receipt_from(result)

    async def get_chat_info(self, chat_id: str) -> ChatInfo:
        del chat_id
        return ChatInfo(name="Pushover", kind="dm")


async def standalone_send(
    services, message: Outbound, platform_settings: PlatformSettings
) -> Receipt:
    return await PushoverTransport(services, platform_settings).send(message)
