from collections import OrderedDict, deque
from contextvars import Context, copy_context
from dataclasses import dataclass
import logging
import threading
import time
from typing import Callable

from hermes_sdk.services import Services

from .client import MESSAGE_LIMIT, SendRefused, build_requests
from .client import Result
from .settings import Settings


logger = logging.getLogger(__name__)
QUEUE_LIMIT = 50
_TURN_LIMIT = 200
_REQUEST_LIMIT = 200


def should_notify(settings: Settings, kind: str, platform: str) -> bool:
    if not settings.may_send():
        return False
    if kind not in {"input", "turn"}:
        return False
    surface = str(platform or "").lower()
    if surface in {"pushover", "cron"}:
        return False
    if kind not in settings.notify:
        return False
    return settings.notify_platforms is None or surface in settings.notify_platforms


@dataclass
class _Ping:
    due: float
    settings: Settings
    services: Services
    title: str
    message: str
    priority: int
    context: Context
    request_id: str = ""


@dataclass
class _Turn:
    started: float
    eligible: bool
    platform: str
    reply: str = ""


@dataclass
class _Request:
    reservation: object
    cancelled: bool = False


_INPUT_TITLES = {
    "approval": "needs approval",
    "clarify": "has a question",
    "sudo": "needs your password",
}


def _title(settings: Settings, suffix: str) -> str:
    return f"{settings.default_title} {suffix}"


class Notifier:
    def __init__(
        self,
        load_settings: Callable[[Services], Settings],
        send: Callable[..., Result],
        *,
        clock: Callable[[], float] = time.monotonic,
        start_worker: bool = True,
    ):
        self._load_settings = load_settings
        self._send = send
        self._clock = clock
        self._condition = threading.Condition()
        self._queue: deque[_Ping] = deque()
        self._turns: OrderedDict[str, _Turn] = OrderedDict()
        self._request_ids: OrderedDict[str, _Request] = OrderedDict()
        self._accepting = True
        self._shutdown = False
        self._shutdown_deadline: float | None = None
        self._worker: threading.Thread | None = None
        if start_worker:
            self._worker = threading.Thread(
                target=self._worker_loop, name="pushover-notifier", daemon=True
            )
            self._worker.start()

    def _settings(self, services: Services) -> Settings | None:
        try:
            settings = self._load_settings(services)
        except Exception:
            logger.warning("Pushover settings could not be read; notification dropped")
            return None
        if not isinstance(settings, Settings):
            logger.warning("Pushover settings could not be read; notification dropped")
            return None
        return settings

    def _delivery_settings(
        self, ping: _Ping, expected: Settings | None = None
    ) -> Settings | None:
        try:
            settings = ping.context.run(self._load_settings, ping.services)
        except Exception:
            logger.warning("Pushover settings could not be read; notification dropped")
            return None
        if not isinstance(settings, Settings) or not settings.may_send():
            logger.warning("Pushover settings unusable; notification dropped")
            return None
        if expected is not None and settings != expected:
            logger.warning("Pushover settings changed; notification dropped")
            return None
        return settings

    def _remember_request_id(self, request_id: str) -> _Request | None:
        if not request_id:
            return None
        if request_id in self._request_ids:
            return None
        reservation = _Request(object())
        self._request_ids[request_id] = reservation
        if len(self._request_ids) > _REQUEST_LIMIT:
            self._request_ids.popitem(last=False)
            logger.warning("Pushover notification request history limit reached")
        return reservation

    def _append(self, ping: _Ping) -> None:
        if len(self._queue) >= QUEUE_LIMIT:
            self._queue.popleft()
            logger.warning("Pushover notification queue limit reached")
        self._queue.append(ping)
        self._condition.notify()

    def on_input_requested(self, services: Services, event) -> None:
        try:
            with self._condition:
                if not self._accepting:
                    return None
                request_id = str(getattr(event, "request_id", "") or "")
                reservation = self._remember_request_id(request_id)
                if reservation is None:
                    return None
            settings = self._settings(services)
            if settings is None:
                return None
            if not settings.may_send():
                logger.warning("Pushover settings unusable; notification dropped")
                return None
            with self._condition:
                if not self._accepting:
                    return None
                if (
                    self._request_ids.get(request_id) is not reservation
                    or reservation.cancelled
                ):
                    return None
                if not should_notify(settings, "input", getattr(event, "platform", "")):
                    return None
                prompt = getattr(event, "prompt", "") or "Open the session to answer."
                if not isinstance(prompt, str):
                    prompt = str(prompt)
                kind = str(getattr(event, "kind", "") or "").lower()
                title = _title(settings, _INPUT_TITLES.get(kind, "is waiting for you"))
                self._append(
                    _Ping(
                        self._clock() + settings.input_delay,
                        settings,
                        services,
                        title,
                        prompt,
                        settings.input_priority,
                        copy_context(),
                        request_id,
                    )
                )
        except Exception:
            logger.warning("Pushover input notification callback failed")
        return None

    def on_input_resolved(self, services: Services, event) -> None:
        try:
            with self._condition:
                request_id = str(getattr(event, "request_id", "") or "")
                if not request_id:
                    return None
                request = self._request_ids.get(request_id)
                if request is None:
                    self._request_ids[request_id] = _Request(object(), cancelled=True)
                else:
                    request.cancelled = True
                if len(self._request_ids) > _REQUEST_LIMIT:
                    self._request_ids.popitem(last=False)
                    logger.warning(
                        "Pushover notification request history limit reached"
                    )
                self._queue = deque(
                    ping for ping in self._queue if ping.request_id != request_id
                )
        except Exception:
            logger.warning("Pushover input resolution callback failed")
        return None

    def on_turn_start(self, services: Services, event) -> None:
        try:
            turn_id = str(getattr(event, "turn_id", "") or "")
            if not turn_id:
                return None
            with self._condition:
                if not self._accepting or turn_id in self._turns:
                    return None
                platform = getattr(event, "platform", "")
                parent = getattr(event, "parent_session_id", "") or ""
            if parent:
                eligible = False
            else:
                settings = self._settings(services)
                if settings is None:
                    eligible = False
                elif not settings.may_send():
                    logger.warning("Pushover settings unusable; notification dropped")
                    eligible = False
                else:
                    eligible = should_notify(settings, "turn", platform)
            with self._condition:
                if not self._accepting or turn_id in self._turns:
                    return None
                self._turns[turn_id] = _Turn(
                    self._clock(), eligible, str(platform or "")
                )
                if len(self._turns) > _TURN_LIMIT:
                    self._turns.popitem(last=False)
                    logger.warning("Pushover turn state limit reached")
        except Exception:
            logger.warning("Pushover pre-LLM notification callback failed")
        return None

    def on_turn_reply(self, services: Services, event) -> None:
        try:
            turn_id = str(getattr(event, "turn_id", "") or "")
            if not turn_id:
                return None
            with self._condition:
                turn = self._turns.get(turn_id)
                if turn is not None:
                    reply = getattr(event, "assistant_response", "") or ""
                    turn.reply = reply if isinstance(reply, str) else str(reply)
        except Exception:
            logger.warning("Pushover post-LLM notification callback failed")
        return None

    def on_turn_end(self, services: Services, event) -> None:
        try:
            turn_id = str(getattr(event, "turn_id", "") or "")
            if not turn_id:
                return None
            with self._condition:
                turn = self._turns.pop(turn_id, None)
                if turn is None or not turn.eligible or not self._accepting:
                    return None
                if getattr(event, "interrupted", False) or not (
                    getattr(event, "completed", False)
                    or getattr(event, "failed", False)
                ):
                    return None
                elapsed = max(0.0, self._clock() - turn.started)
            settings = self._settings(services)
            if settings is None:
                return None
            if not settings.may_send():
                logger.warning("Pushover settings unusable; notification dropped")
                return None
            with self._condition:
                if not self._accepting or not should_notify(
                    settings, "turn", getattr(event, "platform", turn.platform)
                ):
                    return None
                failed = bool(getattr(event, "failed", False))
                if not failed and elapsed < settings.turn_min_seconds:
                    return None
                if failed:
                    title = _title(settings, "turn failed")
                    message = "The turn ended with an error."
                else:
                    title = _title(settings, "finished")
                    message = turn.reply or "The turn finished."
                self._append(
                    _Ping(
                        self._clock(),
                        settings,
                        services,
                        title,
                        message,
                        settings.priority,
                        copy_context(),
                    )
                )
        except Exception:
            logger.warning("Pushover session-end notification callback failed")
        return None

    def pending(self) -> int:
        with self._condition:
            return len(self._queue)

    @staticmethod
    def _shortened_body(
        body: str, settings: Settings, title: str, priority: int
    ) -> str | None:
        if not settings.may_send():
            return None
        if len(body) > MESSAGE_LIMIT:
            current = body[: MESSAGE_LIMIT - 3] + "..."
        else:
            current = body
        while current:
            try:
                requests = build_requests(
                    settings,
                    user=settings.home_channel,
                    message=current,
                    title=title,
                    priority=priority,
                )
            except SendRefused:
                return None
            if requests is not None and len(requests) == 1:
                return current
            if len(current) <= 4:
                return None
            prefix = max(1, (len(current) - 3) // 2)
            current = current[:prefix] + "..."
        return None

    def _deliver(self, ping: _Ping) -> None:
        if not self._send_admitted() or self._request_cancelled(ping):
            return
        settings = self._delivery_settings(ping, ping.settings)
        if settings is None:
            return
        if not settings.home_channel:
            return
        body = self._shortened_body(ping.message, settings, ping.title, ping.priority)
        if body is None:
            logger.warning("Pushover notification did not fit; notification dropped")
            return
        settings = self._delivery_settings(ping, settings)
        if settings is None:
            return
        if not self._send_admitted() or self._request_cancelled(ping):
            return
        try:
            result = self._send(
                settings,
                user=settings.home_channel,
                message=body,
                title=ping.title,
                priority=ping.priority,
                admit=lambda: self._admit_delivery(ping, settings),
            )
        except Exception:
            logger.warning("Pushover notification send failed; notification dropped")
            return
        if not isinstance(result, Result) or not result.success:
            logger.warning("Pushover notification send failed; notification dropped")

    def _send_admitted(self) -> bool:
        with self._condition:
            return not (
                self._shutdown
                and self._shutdown_deadline is not None
                and time.monotonic() >= self._shutdown_deadline
            )

    def _request_cancelled(self, ping: _Ping) -> bool:
        if not ping.request_id:
            return False
        with self._condition:
            request = self._request_ids.get(ping.request_id)
            return request is None or request.cancelled

    def _admit_delivery(self, ping: _Ping, expected: Settings) -> bool:
        if self._delivery_settings(ping, expected) is None:
            return False
        return self._send_admitted() and not self._request_cancelled(ping)

    def run_due(self, now: float | None = None) -> int:
        if self._worker is not None and threading.current_thread() is not self._worker:
            return 0
        due_count = 0
        current = self._clock() if now is None else now
        while True:
            with self._condition:
                if (
                    self._shutdown
                    and self._shutdown_deadline is not None
                    and time.monotonic() >= self._shutdown_deadline
                ):
                    self._queue.clear()
                    break
                index = next(
                    (
                        index
                        for index, item in enumerate(self._queue)
                        if item.due <= current
                    ),
                    None,
                )
                if index is None:
                    break
                ping = self._queue[index]
                del self._queue[index]
            due_count += 1
            self._deliver(ping)
        return due_count

    def _worker_loop(self) -> None:
        while True:
            with self._condition:
                while True:
                    now = self._clock()
                    if self._shutdown:
                        if (
                            self._shutdown_deadline is not None
                            and time.monotonic() >= self._shutdown_deadline
                        ):
                            self._queue.clear()
                            return
                        if (
                            not self._queue
                            or min(item.due for item in self._queue) > now
                        ):
                            self._queue.clear()
                            return
                        break
                    if not self._queue:
                        self._condition.wait()
                        continue
                    delay = max(0.0, min(item.due for item in self._queue) - now)
                    if delay:
                        self._condition.wait(delay)
                        continue
                    break
            self.run_due()

    def flush(self, timeout: float = 10.0) -> None:
        self._stop(timeout)

    def close(self, timeout: float | None = None) -> None:
        self._stop(10.0 if timeout is None else timeout)

    def _stop(self, timeout: float) -> None:
        deadline = time.monotonic() + min(10.0, max(0.0, timeout))
        with self._condition:
            self._accepting = False
            if self._shutdown_deadline is None or deadline < self._shutdown_deadline:
                self._shutdown_deadline = deadline
            self._shutdown = True
            worker = self._worker
            if worker is None:
                self._queue.clear()
            else:
                now = self._clock()
                self._queue = deque(item for item in self._queue if item.due <= now)
            self._condition.notify_all()
        if worker is not None and worker is not threading.current_thread():
            remaining = max(0.0, self._shutdown_deadline - time.monotonic())
            worker.join(remaining)
