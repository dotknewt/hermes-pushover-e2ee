import base64
from dataclasses import replace
import logging
import random
import threading
from types import SimpleNamespace
import time
from urllib.parse import parse_qs

import httpx
from hermes_sdk.testing import FakeServices
import pytest

from helpers import decrypt_field
import pushover_plugin.client as client_module
from pushover_plugin.client import (
    MESSAGE_LIMIT,
    Result,
    SendRefused,
    send as real_send,
)
from pushover_plugin.crypto import parse_key
import pushover_plugin.notify as notify_module
from pushover_plugin.notify import Notifier, should_notify
from pushover_plugin.settings import Settings, settings_from_mapping


KEY_HEX = "00112233445566778899aabbccddeeff" * 2
SERVICE = object()


def event(**kwargs):
    return SimpleNamespace(**kwargs)


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def make_settings(**overrides):
    values = {
        "app_token": "a" * 30,
        "user_key": "b" * 30,
        "home_channel": "c" * 30,
        "e2ee_key": KEY_HEX,
    }
    values.update(overrides)
    return settings_from_mapping(values)


class Recorder:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or Result(success=True)

    def __call__(self, settings, **kwargs):
        self.calls.append((settings, kwargs))
        return self.result


def build_notifier(settings=None, *, clock=None, send=None, start_worker=False):
    current = [settings or make_settings()]

    def load(_services):
        value = current[0]
        return value(_services) if callable(value) else value

    return (
        Notifier(
            load,
            send or Recorder(),
            clock=clock or Clock(),
            start_worker=start_worker,
        ),
        current,
    )


def test_ping_keeps_raising_services():
    clock = Clock()
    send = Recorder()
    services_a = object()
    services_b = object()
    reads = []
    settings = make_settings()

    def load(services):
        reads.append(services)
        return settings

    notifier = Notifier(load, send, clock=clock, start_worker=False)
    try:
        notifier.on_input_requested(
            services_a,
            event(kind="approval", request_id="origin", platform="cli", prompt="x"),
        )
        clock.advance(15)
        assert notifier.run_due() == 1
        assert reads == [services_a, services_a, services_a]
        assert services_b not in reads
    finally:
        notifier.close()


def test_two_profiles_do_not_cross():
    clock = Clock()
    send = Recorder()
    services_a = FakeServices(profile="alpha")
    services_b = FakeServices(profile="beta")
    settings_a = make_settings(
        app_token="a" * 30, user_key="b" * 30, home_channel="c" * 30
    )
    settings_b = make_settings(
        app_token="d" * 30, user_key="e" * 30, home_channel="f" * 30
    )
    settings_by_service = {id(services_a): settings_a, id(services_b): settings_b}
    notifier = Notifier(
        lambda services: settings_by_service[id(services)],
        send,
        clock=clock,
        start_worker=False,
    )
    try:
        notifier.on_turn_start(
            services_a,
            event(turn_id="a", platform="cli", parent_session_id=""),
        )
        notifier.on_turn_start(
            services_b,
            event(turn_id="b", platform="cli", parent_session_id=""),
        )
        clock.advance(61)
        notifier.on_turn_end(
            services_a,
            event(turn_id="a", platform="cli", completed=True, failed=False),
        )
        notifier.on_turn_end(
            services_b,
            event(turn_id="b", platform="cli", completed=True, failed=False),
        )
        assert notifier.run_due() == 2
        assert [
            (settings.app_token, settings.user_key, call["user"])
            for settings, call in send.calls
        ] == [
            ("a" * 30, "b" * 30, "c" * 30),
            ("d" * 30, "e" * 30, "f" * 30),
        ]
    finally:
        notifier.close()
        services_a.dispose()
        services_b.dispose()


def test_settings_changed_between_queue_and_delivery_drops(caplog):
    clock = Clock()
    send = Recorder()
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": "a" * 30,
            "PUSHOVER_USER_KEY": "b" * 30,
            "PUSHOVER_HOME_CHANNEL": "c" * 30,
        }
    )

    def load(current):
        return make_settings(
            app_token=current.secrets.get("PUSHOVER_APP_TOKEN"),
            user_key=current.secrets.get("PUSHOVER_USER_KEY"),
            home_channel=current.secrets.get("PUSHOVER_HOME_CHANNEL"),
        )

    notifier = Notifier(load, send, clock=clock, start_worker=False)
    try:
        notifier.on_input_requested(
            services,
            event(
                kind="approval", request_id="changed", platform="cli", prompt="private"
            ),
        )
        services.secrets.set("PUSHOVER_APP_TOKEN", "d" * 30)
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert not send.calls
        assert "Pushover settings changed; notification dropped" in caplog.text
        assert "private" not in caplog.text
    finally:
        notifier.close()
        services.dispose()


@pytest.mark.parametrize(
    "revoke",
    (
        lambda settings: replace(settings, profile_id="other"),
        lambda settings: replace(settings, home_channel="d" * 30),
        lambda settings: make_settings(notify="none"),
        lambda settings: make_settings(notify_platforms="other"),
        lambda settings: replace(settings, enabled=False),
        "resolve",
    ),
)
def test_revoked_during_preparation(revoke, monkeypatch):
    clock = Clock()
    send = Recorder()
    notifier, current = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="revoked",
                platform="cli",
                prompt="private",
            ),
        )

        def shorten(_body, _settings, _title, _priority):
            if revoke == "resolve":
                notifier.on_input_resolved(SERVICE, event(request_id="revoked"))
            else:
                current[0] = revoke(current[0])
            return "prepared"

        monkeypatch.setattr(notifier, "_shortened_body", shorten)
        clock.advance(15)
        assert notifier.run_due() == 1
        assert send.calls == []
    finally:
        notifier.close()


def test_unchanged_policy_sends_once_after_preparation(monkeypatch):
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        monkeypatch.setattr(
            notifier,
            "_shortened_body",
            lambda _body, _settings, _title, _priority: "prepared",
        )
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="unchanged",
                platform="cli",
                prompt="private",
            ),
        )
        clock.advance(15)
        assert notifier.run_due() == 1
        assert len(send.calls) == 1
        assert send.calls[0][1]["user"] == "c" * 30
    finally:
        notifier.close()


def test_revocation_while_client_waits_for_send_lock_drops_before_posting():
    clock = Clock()
    settings = make_settings()
    current = [settings]
    requests = []
    entered_client = threading.Event()
    transport = httpx.MockTransport(
        lambda request: (
            requests.append(request)
            or httpx.Response(200, json={"status": 1, "request": "id"})
        )
    )

    def load(_services):
        return current[0]

    def sending(current_settings, **kwargs):
        entered_client.set()
        kwargs["transport"] = transport
        return real_send(current_settings, **kwargs)

    notifier = Notifier(load, sending, clock=clock, start_worker=False)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="serialized-revocation", platform="cli"),
        )
        clock.advance(15)
        client_module._SEND_LOCK.acquire()
        try:
            dispatch = threading.Thread(target=notifier.run_due)
            dispatch.start()
            assert entered_client.wait(1)
            current[0] = replace(settings, enabled=False)
        finally:
            client_module._SEND_LOCK.release()
        dispatch.join(1)
        assert not dispatch.is_alive()
        assert requests == []
    finally:
        if client_module._SEND_LOCK.locked():
            client_module._SEND_LOCK.release()
        notifier.close()


def test_resolution_while_client_waits_for_send_lock_drops_before_posting():
    clock = Clock()
    settings = make_settings()
    requests = []
    entered_client = threading.Event()
    transport = httpx.MockTransport(
        lambda request: (
            requests.append(request)
            or httpx.Response(200, json={"status": 1, "request": "id"})
        )
    )

    def sending(current_settings, **kwargs):
        entered_client.set()
        kwargs["transport"] = transport
        return real_send(current_settings, **kwargs)

    notifier = Notifier(
        lambda _services: settings,
        sending,
        clock=clock,
        start_worker=False,
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="serialized-resolution", platform="cli"),
        )
        clock.advance(15)
        client_module._SEND_LOCK.acquire()
        try:
            dispatch = threading.Thread(target=notifier.run_due)
            dispatch.start()
            assert entered_client.wait(1)
            notifier.on_input_resolved(
                SERVICE, event(request_id="serialized-resolution")
            )
        finally:
            client_module._SEND_LOCK.release()
        dispatch.join(1)
        assert not dispatch.is_alive()
        assert requests == []
    finally:
        if client_module._SEND_LOCK.locked():
            client_module._SEND_LOCK.release()
        notifier.close()


def test_unchanged_policy_after_client_wait_sends_once():
    clock = Clock()
    settings = make_settings()
    requests = []
    entered_client = threading.Event()
    transport = httpx.MockTransport(
        lambda request: (
            requests.append(request)
            or httpx.Response(200, json={"status": 1, "request": "id"})
        )
    )

    def sending(current_settings, **kwargs):
        entered_client.set()
        kwargs["transport"] = transport
        return real_send(current_settings, **kwargs)

    notifier = Notifier(
        lambda _services: settings,
        sending,
        clock=clock,
        start_worker=False,
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="serialized-unchanged", platform="cli"),
        )
        clock.advance(15)
        client_module._SEND_LOCK.acquire()
        try:
            dispatch = threading.Thread(target=notifier.run_due)
            dispatch.start()
            assert entered_client.wait(1)
        finally:
            client_module._SEND_LOCK.release()
        dispatch.join(1)
        assert not dispatch.is_alive()
        assert len(requests) == 1
    finally:
        if client_module._SEND_LOCK.locked():
            client_module._SEND_LOCK.release()
        notifier.close()


def test_final_settings_read_failure_drops_without_disclosure(caplog, monkeypatch):
    clock = Clock()
    send = Recorder()
    notifier, current = build_notifier(clock=clock, send=send)

    def failed(_services):
        raise RuntimeError("settings reader secret")

    def shorten(_body, _settings, _title, _priority):
        current[0] = failed
        return "prepared"

    monkeypatch.setattr(notifier, "_shortened_body", shorten)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="final-read-failure",
                platform="cli",
                prompt="private prompt",
            ),
        )
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert send.calls == []
        assert (
            "Pushover settings could not be read; notification dropped" in caplog.text
        )
        assert "settings reader secret" not in caplog.text
        assert "private prompt" not in caplog.text
    finally:
        notifier.close()


def test_notifier_refuses_hand_built_settings_without_encryption_or_opt_out():
    clock = Clock()
    send = Recorder()
    unsafe = Settings(
        app_token="a" * 30,
        user_key="b" * 30,
        home_channel="c" * 30,
    )
    notifier, _ = build_notifier(unsafe, clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="unsafe", platform="cli", prompt="private"
            ),
        )
        clock.advance(15)

        assert notifier.run_due() == 0
        assert send.calls == []
    finally:
        notifier.close()


def test_notifier_unsafe_reload_drops_before_building_or_sending(monkeypatch):
    clock = Clock()
    send = Recorder()
    safe = make_settings()
    unsafe = Settings(
        app_token="a" * 30,
        user_key="b" * 30,
        home_channel="c" * 30,
    )
    notifier, current = build_notifier(safe, clock=clock, send=send)
    build_calls = []
    original_build_requests = notify_module.build_requests

    def traced_build_requests(*args, **kwargs):
        build_calls.append((args, kwargs))
        return original_build_requests(*args, **kwargs)

    monkeypatch.setattr(notify_module, "build_requests", traced_build_requests)
    try:
        assert notifier._shortened_body("private", unsafe, "Hermes", 0) is None
        assert build_calls == []

        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="unsafe-reload",
                platform="cli",
                prompt="private",
            ),
        )
        current[0] = unsafe
        clock.advance(15)

        assert notifier.run_due() == 1
        assert build_calls == []
        assert send.calls == []
    finally:
        notifier.close()


def test_handlers_return_none():
    current = [make_settings(turn_min_seconds=0)]
    load_calls = []
    broken_calls = []

    def broken(services):
        broken_calls.append(services)
        raise RuntimeError("settings failure")

    def load(services):
        load_calls.append(services)
        value = current[0]
        return value(services) if callable(value) else value

    notifier = Notifier(load, Recorder(), start_worker=False)
    try:
        current[0] = broken
        assert (
            notifier.on_input_requested(
                SERVICE,
                event(request_id="input", kind="approval", platform="cli", prompt="x"),
            )
            is None
        )
        assert broken_calls == [SERVICE]
        assert notifier.on_input_resolved(SERVICE, event(request_id="input")) is None

        current[0] = make_settings(turn_min_seconds=0)
        assert (
            notifier.on_turn_start(
                SERVICE, event(turn_id="turn", platform="cli", parent_session_id="")
            )
            is None
        )
        assert (
            notifier.on_turn_reply(
                SERVICE, event(turn_id="turn", assistant_response="reply")
            )
            is None
        )
        start_end_reads = len(load_calls)
        current[0] = broken
        assert (
            notifier.on_turn_end(
                SERVICE, event(turn_id="turn", completed=True, failed=False)
            )
            is None
        )
        assert len(load_calls) == start_end_reads + 1
        assert len(broken_calls) == 2
        assert notifier.pending() == 0
    finally:
        notifier.close()


def test_event_with_none_platform():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="none-platform", platform=None, prompt="x"
            ),
        )
        clock.advance(15)
        assert notifier.run_due() == 1
        assert len(send.calls) == 1
    finally:
        notifier.close()


def test_should_notify():
    settings = make_settings()
    assert not should_notify(settings, "input", "pushover")
    assert not should_notify(settings, "turn", "CRON")
    assert not should_notify(
        settings_from_mapping(
            {
                "app_token": "a" * 30,
                "user_key": "b" * 30,
                "notify": "turn",
            }
        ),
        "input",
        "cli",
    )
    filtered = make_settings(notify_platforms=["cli"])
    assert should_notify(filtered, "input", "cli")
    assert should_notify(filtered, "input", "CLI")
    assert not should_notify(filtered, "input", "telegram")
    assert not should_notify(filtered, "input", "")
    assert not should_notify(filtered, "input", "cron")
    assert not should_notify(filtered, "input", "pushover")
    assert should_notify(settings, "input", "telegram")


def test_malformed_platform_filter_does_not_widen_hook_delivery():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(
        make_settings(notify_platforms=["cli"]), clock=clock, send=send
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="filtered", platform="telegram", prompt="x"
            ),
        )
        clock.advance(15)
        assert notifier.run_due() == 0
        assert not send.calls
    finally:
        notifier.close()


def test_mapping_platform_filter_does_not_widen_hook_delivery():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(
        make_settings(notify_platforms={"platform": "cli"}),
        clock=clock,
        send=send,
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="invalid-map",
                platform="telegram",
                prompt="x",
            ),
        )
        clock.advance(15)
        assert notifier.run_due() == 0
        assert not send.calls
    finally:
        notifier.close()


def test_input_ping_after_delay():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="r1", platform="cli", prompt="rm -rf build"
            ),
        )
        assert notifier.run_due() == 0
        clock.advance(15)
        assert notifier.run_due() == 1
        settings, call = send.calls[0]
        assert call["user"] == settings.home_channel
        assert call["user"] != settings.user_key
        assert call["title"] == "Hermes needs approval"
        assert call["message"] == "rm -rf build"
        assert call["priority"] == settings.input_priority
    finally:
        notifier.close()


def test_automatic_ping_without_home_is_not_sent(monkeypatch, caplog):
    settings = Settings(
        app_token="a" * 30,
        user_key="b" * 30,
        e2ee_key=parse_key(KEY_HEX),
        home_channel="",
    )
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(settings, clock=clock, send=send)
    sizing_calls = []
    original_build_requests = notify_module.build_requests

    def traced_build_requests(*args, **kwargs):
        sizing_calls.append((args, kwargs))
        return original_build_requests(*args, **kwargs)

    monkeypatch.setattr(notify_module, "build_requests", traced_build_requests)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="no-home",
                platform="cli",
                prompt="private",
            ),
        )
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert send.calls == []
        assert sizing_calls == []
        assert (
            "Pushover notification did not fit; notification dropped" not in caplog.text
        )
    finally:
        notifier.close()


def test_input_titles():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        for kind in ("clarify", "sudo", "other"):
            notifier.on_input_requested(
                SERVICE, event(kind=kind, request_id=kind, platform="cli", prompt="x")
            )
        clock.advance(15)
        assert notifier.run_due() == 3
        assert [call[1]["title"] for call in send.calls] == [
            "Hermes has a question",
            "Hermes needs your password",
            "Hermes is waiting for you",
        ]
    finally:
        notifier.close()


def test_automatic_titles_use_personalized_default():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(
        make_settings(default_title="Ada"), clock=clock, send=send
    )
    try:
        for kind in ("approval", "clarify", "sudo", "other"):
            notifier.on_input_requested(
                SERVICE, event(kind=kind, request_id=kind, platform="cli", prompt="x")
            )
        clock.advance(15)
        assert notifier.run_due() == 4
        assert [call[1]["title"] for call in send.calls] == [
            "Ada needs approval",
            "Ada has a question",
            "Ada needs your password",
            "Ada is waiting for you",
        ]

        notifier.on_turn_start(
            SERVICE, event(turn_id="done", platform="cli", parent_session_id="")
        )
        clock.advance(61)
        notifier.on_turn_reply(
            SERVICE, event(turn_id="done", assistant_response="reply")
        )
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="done", completed=True, failed=False, interrupted=False),
        )
        notifier.on_turn_start(
            SERVICE, event(turn_id="failed", platform="cli", parent_session_id="")
        )
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="failed", completed=False, failed=True, interrupted=False),
        )
        assert notifier.run_due() == 2
        assert [call[1]["title"] for call in send.calls[-2:]] == [
            "Ada finished",
            "Ada turn failed",
        ]
    finally:
        notifier.close()


def test_input_empty_prompt():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE, event(kind="approval", request_id="r1", platform="cli", prompt="")
        )
        clock.advance(15)
        notifier.run_due()
        assert send.calls[0][1]["message"] == "Open the session to answer."
    finally:
        notifier.close()


def test_input_cancelled_when_resolved():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE, event(kind="approval", request_id="r1", platform="cli", prompt="x")
        )
        notifier.on_input_resolved(SERVICE, event(request_id="r1", outcome="approved"))
        clock.advance(15)
        assert notifier.run_due() == 0
        assert not send.calls
    finally:
        notifier.close()


def test_input_resolved_while_settings_read_is_blocked():
    started = threading.Event()
    release = threading.Event()
    clock = Clock()
    send = Recorder()
    settings = make_settings()
    reads = 0

    def slow_load(_services):
        nonlocal reads
        reads += 1
        if reads == 1:
            started.set()
            release.wait(1)
        return settings

    notifier = Notifier(slow_load, send, clock=clock, start_worker=False)
    callback = threading.Thread(
        target=lambda: notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="r1",
                platform="cli",
                prompt="private",
            ),
        ),
    )
    try:
        callback.start()
        assert started.wait(1)
        notifier.on_input_resolved(SERVICE, event(request_id="r1", outcome="cancelled"))
        for index in range(200):
            notifier.on_input_requested(
                SERVICE,
                event(
                    kind="approval",
                    request_id=f"new-{index}",
                    platform="cron",
                    prompt="ignored",
                ),
            )
        release.set()
        callback.join(1)
        assert not callback.is_alive()
        assert notifier.pending() == 0
        clock.advance(15)
        assert notifier.run_due() == 0
        assert not send.calls
    finally:
        release.set()
        callback.join(1)
        notifier.close()


def test_input_resolved_during_dispatch_settings_read_is_cancelled():
    started = threading.Event()
    release = threading.Event()
    clock = Clock()
    send = Recorder()
    settings = make_settings()
    reads = 0

    def slow_load(_services):
        nonlocal reads
        reads += 1
        if reads == 2:
            started.set()
            release.wait(1)
        return settings

    notifier = Notifier(slow_load, send, clock=clock, start_worker=False)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="dispatch", platform="cli", prompt="x"),
        )
        clock.advance(15)
        dispatch = threading.Thread(target=notifier.run_due)
        dispatch.start()
        assert started.wait(1)
        notifier.on_input_resolved(
            SERVICE, event(request_id="dispatch", outcome="cancelled")
        )
        release.set()
        dispatch.join(1)
        assert not dispatch.is_alive()
        assert not send.calls
    finally:
        release.set()
        notifier.close()


def test_dispatch_settings_load_keeps_originating_profile_context():
    settings_a = make_settings(profile_id="A", app_token="a" * 30)
    settings_b = make_settings(profile_id="B", app_token="b" * 30)
    services_a = object()
    services_b = object()
    send = Recorder()
    notifier = Notifier(
        lambda services: settings_a if services is services_a else settings_b,
        send,
        clock=Clock(),
        start_worker=False,
    )
    try:
        notifier.on_input_requested(
            services_a,
            event(
                kind="approval",
                request_id="profile",
                platform="cli",
                prompt="x",
            ),
        )
        notifier._clock.advance(15)
        notifier.run_due()
        assert len(send.calls) == 1
        assert send.calls[0][0] == settings_a
    finally:
        notifier.close()


def test_input_duplicate_request_id():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="r1", platform="cli", prompt="one"),
        )
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="r1", platform="cli", prompt="before"),
        )
        clock.advance(15)
        notifier.run_due()
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="r1", platform="cli", prompt="two"),
        )
        clock.advance(15)
        notifier.run_due()
        assert len(send.calls) == 1
        assert send.calls[0][1]["message"] == "one"
    finally:
        notifier.close()


def test_auxiliary_and_subagent_turns_are_ignored_and_multiple_calls_finish_once():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_turn_start(
            SERVICE, event(turn_id="aux", platform="cli", parent_session_id="parent")
        )
        notifier.on_turn_reply(SERVICE, event(turn_id="aux", assistant_response="aux"))
        clock.advance(61)
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="aux", completed=True, failed=False, interrupted=False),
        )
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="auxiliary", completed=True, failed=False, interrupted=False),
        )
        notifier.on_turn_start(
            SERVICE, event(turn_id="t1", platform="cli", parent_session_id="")
        )
        notifier.on_turn_reply(SERVICE, event(turn_id="t1", assistant_response="first"))
        notifier.on_turn_reply(SERVICE, event(turn_id="t1", assistant_response="final"))
        clock.advance(61)
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="t1", completed=True, failed=False, interrupted=False),
        )
        assert notifier.run_due() == 1
        assert notifier.run_due() == 0
        assert len(send.calls) == 1
        assert send.calls[0][1]["message"] == "final"
    finally:
        notifier.close()


def test_profile_switch_settings_change_and_failed_read_drop(caplog):
    clock = Clock()
    send = Recorder()
    notifier, current = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="switch", platform="cli", prompt="secret"
            ),
        )
        current[0] = make_settings(profile_id="other")
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert not send.calls
        assert "Pushover settings changed; notification dropped" in caplog.text
        assert "secret" not in caplog.text
        assert current[0].home_channel not in caplog.text

        current[0] = make_settings()
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="same-profile",
                platform="cli",
                prompt="private",
            ),
        )
        current[0] = make_settings(priority=1)
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert not send.calls
        assert caplog.text.count("Pushover settings changed; notification dropped") >= 2
        assert "private" not in caplog.text
        assert current[0].home_channel not in caplog.text

        failed_calls = []

        def failed(services):
            failed_calls.append(services)
            raise RuntimeError("secret settings reader failure")

        current[0] = make_settings()
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="failed", platform="cli", prompt="private"
            ),
        )
        current[0] = failed
        clock.advance(15)
        assert notifier.run_due() == 1
        assert (
            "Pushover settings could not be read; notification dropped" in caplog.text
        )
        assert failed_calls == [SERVICE]
        assert "secret settings reader failure" not in caplog.text
        assert "private" not in caplog.text
        assert current[0] is failed
    finally:
        notifier.close()


def test_encrypted_prompt_and_reply_are_shortened_with_real_client():
    key = parse_key(KEY_HEX)
    settings = make_settings(e2ee_key=KEY_HEX)
    clock = Clock()
    requests = []
    prompt = base64.b64encode(random.Random(12345).randbytes(3000)).decode("ascii")
    reply = base64.b64encode(random.Random(67890).randbytes(3000)).decode("ascii")
    prompt_cut = prompt[: MESSAGE_LIMIT - 3] + "..."
    reply_cut = reply[: MESSAGE_LIMIT - 3] + "..."
    prompt_requests = notify_module.build_requests(
        settings,
        user=settings.home_channel,
        message=prompt_cut,
        title="Hermes needs approval",
        priority=settings.input_priority,
    )
    reply_requests = notify_module.build_requests(
        settings,
        user=settings.home_channel,
        message=reply_cut,
        title="Hermes finished",
        priority=settings.priority,
    )
    assert len(prompt_requests) > 1
    assert len(reply_requests) > 1
    assert all(len(request["message"]) <= MESSAGE_LIMIT for request in prompt_requests)
    assert all(len(request["message"]) <= MESSAGE_LIMIT for request in reply_requests)

    def transport(request):
        requests.append(request)
        return httpx.Response(200, json={"status": 1, "request": "id"})

    def sending(current, **kwargs):
        return real_send(current, transport=httpx.MockTransport(transport), **kwargs)

    notifier, _ = build_notifier(settings, clock=clock, send=sending)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="e", platform="cli", prompt=prompt),
        )
        clock.advance(15)
        assert notifier.run_due() == 1
        assert len(requests) == 1
        assert requests[0].content
        encrypted = parse_qs(requests[0].content.decode())["message"][0]
        assert len(encrypted) <= MESSAGE_LIMIT
        decrypted = decrypt_field(encrypted, key)
        assert decrypted == prompt[: len(decrypted) - 3] + "..."
        assert len(decrypted) < len(prompt_cut)
        assert not decrypted.startswith("[")
        notifier.on_turn_start(
            SERVICE, event(turn_id="e2", platform="cli", parent_session_id="")
        )
        clock.advance(61)
        notifier.on_turn_reply(SERVICE, event(turn_id="e2", assistant_response=reply))
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="e2", completed=True, failed=False, interrupted=False),
        )
        assert notifier.run_due() == 1
        assert len(requests) == 2
        encrypted = parse_qs(requests[1].content.decode())["message"][0]
        assert len(encrypted) <= MESSAGE_LIMIT
        decrypted = decrypt_field(encrypted, key)
        assert decrypted == reply[: len(decrypted) - 3] + "..."
        assert len(decrypted) < len(reply_cut)
        assert not decrypted.startswith("[")
    finally:
        notifier.close()


def test_input_long_prompt_cut():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="long", platform="cli", prompt="x" * 3000
            ),
        )
        clock.advance(15)
        notifier.run_due()
        message = send.calls[0][1]["message"]
        assert len(message) == MESSAGE_LIMIT
        assert message.endswith("...")
    finally:
        notifier.close()


def test_non_size_refusal_does_not_retry_build(monkeypatch):
    clock = Clock()
    send = Recorder()
    calls = []

    def refusing(*args, **kwargs):
        calls.append(kwargs["message"])
        raise SendRefused("Pushover priority is invalid")

    monkeypatch.setattr(notify_module, "build_requests", refusing)
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="refused", platform="cli", prompt="x" * 3000
            ),
        )
        clock.advance(15)
        assert notifier.run_due() == 1
        assert len(calls) == 1
        assert not send.calls
    finally:
        notifier.close()


def _finished(clock, notifier, turn_id="t1", **end):
    notifier.on_turn_start(
        SERVICE, event(turn_id=turn_id, platform="cli", parent_session_id="")
    )
    clock.advance(end.pop("advance", 61))
    notifier.on_turn_reply(
        SERVICE, event(turn_id=turn_id, assistant_response=end.pop("reply", "done"))
    )
    notifier.on_turn_end(
        SERVICE,
        event(
            turn_id=turn_id,
            completed=True,
            failed=False,
            interrupted=False,
            platform="cli",
            **end,
        ),
    )


def test_turn_finished():
    clock = Clock()
    send = Recorder()
    notifier, current = build_notifier(clock=clock, send=send)
    try:
        notifier.on_turn_start(
            SERVICE, event(turn_id="t1", platform="cli", parent_session_id="")
        )
        clock.advance(61)
        notifier.on_turn_reply(SERVICE, event(turn_id="t1", assistant_response="done"))
        notifier.on_turn_end(
            SERVICE,
            event(
                turn_id="t1",
                completed=True,
                failed=False,
                interrupted=False,
                platform="cli",
            ),
        )
        assert notifier.run_due() == 1
        assert send.calls[0][1]["title"] == "Hermes finished"
        assert send.calls[0][1]["message"] == "done"
        assert send.calls[0][1]["priority"] == current[0].priority
    finally:
        notifier.close()


def test_turn_too_short():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        _finished(clock, notifier, advance=59)
        assert notifier.run_due() == 0
    finally:
        notifier.close()


def test_turn_min_zero():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(
        make_settings(turn_min_seconds=0), clock=clock, send=send
    )
    try:
        _finished(clock, notifier, advance=0)
        assert notifier.run_due() == 1
    finally:
        notifier.close()


def test_turn_empty_reply():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        _finished(clock, notifier, reply="")
        assert notifier.run_due() == 1
        assert send.calls[0][1]["message"] == "The turn finished."
    finally:
        notifier.close()


def test_turn_failed():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_turn_start(
            SERVICE, event(turn_id="failed", platform="cli", parent_session_id="")
        )
        clock.advance(1)
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="failed", completed=False, failed=True, interrupted=False),
        )
        assert notifier.run_due() == 1
        assert send.calls[0][1]["title"] == "Hermes turn failed"
        assert send.calls[0][1]["message"] == "The turn ended with an error."
    finally:
        notifier.close()


def test_turn_interrupted():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_turn_start(
            SERVICE, event(turn_id="i", platform="cli", parent_session_id="")
        )
        notifier.on_turn_end(SERVICE, event(completed=False, interrupted=True))
        notifier.on_turn_end(
            SERVICE, event(turn_id="i", completed=False, failed=False, interrupted=True)
        )
        assert notifier.run_due() == 0
    finally:
        notifier.close()


def test_turn_subagent():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_turn_start(
            SERVICE, event(turn_id="s", platform="cli", parent_session_id="p1")
        )
        clock.advance(100)
        notifier.on_turn_reply(SERVICE, event(turn_id="s", assistant_response="reply"))
        notifier.on_turn_end(
            SERVICE, event(turn_id="s", completed=True, failed=False, interrupted=False)
        )
        assert notifier.run_due() == 0
    finally:
        notifier.close()


def test_turn_unknown():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="unknown", completed=True, failed=False, interrupted=False),
        )
        assert notifier.run_due() == 0
    finally:
        notifier.close()


def test_filtered_platform():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="cron-input", platform="cron", prompt="x"
            ),
        )
        notifier.on_turn_start(
            SERVICE, event(turn_id="cron-turn", platform="cron", parent_session_id="")
        )
        clock.advance(100)
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="cron-turn", completed=True, failed=False, interrupted=False),
        )
        assert notifier.run_due() == 0
        assert not send.calls
    finally:
        notifier.close()


def test_notify_none():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(make_settings(notify="none"), clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="none", platform="cli", prompt="x"),
        )
        notifier.on_turn_start(
            SERVICE, event(turn_id="none", platform="cli", parent_session_id="")
        )
        clock.advance(100)
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="none", completed=True, failed=False, interrupted=False),
        )
        assert notifier.pending() == 0
        assert notifier.run_due() == 0
    finally:
        notifier.close()


def test_queue_bound():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        for index in range(60):
            notifier.on_input_requested(
                SERVICE,
                event(
                    kind="approval",
                    request_id=str(index),
                    platform="cli",
                    prompt=str(index),
                ),
            )
        clock.advance(15)
        assert notifier.pending() == 50
        notifier.run_due()
        assert [call[1]["message"] for call in send.calls] == [
            str(i) for i in range(10, 60)
        ]
    finally:
        notifier.close()


def test_turn_state_bound():
    notifier, _ = build_notifier()
    try:
        for index in range(500):
            notifier.on_turn_start(
                SERVICE, event(turn_id=str(index), platform="cli", parent_session_id="")
            )
        assert len(notifier._turns) <= 200
    finally:
        notifier.close()


def test_callbacks_return_none_and_never_raise(caplog):
    clock = Clock()
    send = Recorder()
    notifier, current = build_notifier(clock=clock, send=send)
    try:
        assert notifier.on_input_requested(SERVICE, event()) is None
        assert notifier.on_input_resolved(SERVICE, event(unexpected=True)) is None
        assert notifier.on_turn_start(SERVICE, event(unexpected=True)) is None
        assert notifier.on_turn_reply(SERVICE, event(unexpected=True)) is None
        assert notifier.on_turn_end(SERVICE, event(unexpected=True)) is None

        broken_calls = []

        def broken(services):
            broken_calls.append(services)
            raise RuntimeError("broken")

        current[0] = broken
        assert (
            notifier.on_input_requested(
                SERVICE,
                event(kind="approval", request_id="bad", platform="cli", prompt="x"),
            )
            is None
        )
        assert broken_calls == [SERVICE]
        notifier.on_turn_start(
            SERVICE, event(turn_id="bad", platform="cli", parent_session_id="")
        )
        assert broken_calls == [SERVICE, SERVICE]
        clock.advance(100)
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="bad", completed=True, failed=False, interrupted=False),
        )
        assert notifier.run_due() == 0

        current[0] = make_settings()

        def failing_send(*args, **kwargs):
            raise RuntimeError("secret send exception")

        notifier._send = failing_send
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="send-fail", platform="cli", prompt="x"),
        )
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert "Pushover notification send failed; notification dropped" in caplog.text
        assert "secret send exception" not in caplog.text
        assert "send-fail" not in caplog.text
        assert current[0].home_channel not in caplog.text
    finally:
        notifier.close()


def test_unusable_settings_send_nothing(caplog):
    clock = Clock()
    send = Recorder()
    settings = make_settings()
    broken = Settings(problems=("bad settings",))
    notifier, current = build_notifier(broken, clock=clock, send=send)
    try:
        with caplog.at_level(logging.WARNING):
            notifier.on_input_requested(
                SERVICE,
                event(
                    kind="approval",
                    request_id="enqueue-bad",
                    platform="cli",
                    prompt="x",
                ),
            )
        assert notifier.pending() == 0
        assert "Pushover settings unusable; notification dropped" in caplog.text
        assert "x" not in caplog.text
        current[0] = settings
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="dispatch-bad",
                platform="cli",
                prompt="private",
            ),
        )
        current[0] = broken
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert not send.calls
        assert (
            caplog.text.count("Pushover settings unusable; notification dropped") >= 2
        )
        assert "private" not in caplog.text
        assert settings.home_channel not in caplog.text
    finally:
        notifier.close()


def test_send_failure_dropped(caplog):
    clock = Clock()
    send = Recorder(Result(success=False, error="fixed"))
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="bad-send", platform="cli", prompt="x"),
        )
        clock.advance(15)
        with caplog.at_level(logging.WARNING):
            assert notifier.run_due() == 1
        assert notifier.pending() == 0
        assert len(send.calls) == 1
        assert "Pushover notification send failed; notification dropped" in caplog.text
        assert "fixed" not in caplog.text
        assert "bad-send" not in caplog.text
        assert send.calls[0][1]["user"] not in caplog.text
    finally:
        notifier.close()


def test_flush_sends_due_only():
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(
        make_settings(input_delay=15, turn_min_seconds=0),
        clock=clock,
        send=send,
        start_worker=True,
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval", request_id="future", platform="cli", prompt="future"
            ),
        )
        notifier.on_turn_start(
            SERVICE, event(turn_id="due", platform="cli", parent_session_id="")
        )
        notifier.on_turn_end(
            SERVICE,
            event(turn_id="due", completed=True, failed=False, interrupted=False),
        )
        notifier.flush(timeout=1)
        assert len(send.calls) == 1
        assert send.calls[0][1]["message"] == "The turn finished."
        assert notifier.pending() == 0
    finally:
        notifier.close()


def test_shutdown_does_not_wait_for_enqueue_settings_read():
    started = threading.Event()
    release = threading.Event()
    settings = make_settings(input_delay=0)
    send = Recorder()

    def slow_load(_services):
        started.set()
        release.wait(1)
        return settings

    notifier = Notifier(slow_load, send, start_worker=True)
    callback = threading.Thread(
        target=lambda: notifier.on_input_requested(
            SERVICE,
            event(
                kind="approval",
                request_id="slow-read",
                platform="cli",
                prompt="private",
            ),
        ),
    )
    try:
        callback.start()
        assert started.wait(1)
        start = time.monotonic()
        notifier.flush(timeout=0.05)
        notifier.close()
        assert time.monotonic() - start < 0.5
        assert notifier.pending() == 0
        assert not send.calls
    finally:
        release.set()
        callback.join(1)
        notifier.close(timeout=1)


def test_shutdown_does_not_start_after_blocked_preparation():
    started = threading.Event()
    release = threading.Event()
    settings = make_settings(input_delay=0)
    send = Recorder()
    reads = 0

    def slow_load(_services):
        nonlocal reads
        reads += 1
        if reads == 1:
            return settings
        started.set()
        release.wait(1)
        return settings

    notifier = Notifier(slow_load, send, start_worker=True)
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="prep", platform="cli", prompt="private"),
        )
        assert started.wait(1)
        start = time.monotonic()
        notifier.flush(timeout=0.05)
        notifier.close()
        assert time.monotonic() - start < 0.5
        release.set()
        notifier._worker.join(1)
        assert not notifier._worker.is_alive()
        assert not send.calls
    finally:
        release.set()
        notifier.close(timeout=1)


def test_worker_owns_run_due_and_shutdown_drops_late_due_ping():
    started = threading.Event()
    release = threading.Event()
    calls = []

    def blocked(settings, **kwargs):
        calls.append(threading.current_thread())
        started.set()
        release.wait(1)
        return Result(success=True)

    clock = Clock()
    notifier, _ = build_notifier(
        make_settings(input_delay=0), clock=clock, send=blocked, start_worker=True
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="blocked", platform="cli", prompt="x"),
        )
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="late", platform="cli", prompt="late"),
        )
        assert started.wait(1)
        result = []
        caller = threading.Thread(target=lambda: result.append(notifier.run_due()))
        caller.start()
        caller.join(1)
        assert result == [0]
        start = time.monotonic()
        notifier.flush(timeout=0.05)
        notifier.close()
        assert time.monotonic() - start < 1
        assert len(calls) == 1
        assert calls[0] is notifier._worker
        release.set()
        notifier.close(timeout=1)
        notifier._worker.join(1)
        assert len(calls) == 1
        assert notifier.pending() == 0
    finally:
        release.set()
        notifier.close(timeout=1)


def test_worker_sends():
    send = Recorder()
    notifier, _ = build_notifier(
        make_settings(input_delay=0), send=send, start_worker=True
    )
    try:
        notifier.on_input_requested(
            SERVICE,
            event(kind="approval", request_id="worker", platform="cli", prompt="x"),
        )
        deadline = time.monotonic() + 2
        while not send.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(send.calls) == 1
    finally:
        notifier.close()
        assert not notifier._worker.is_alive()


def test_no_content_logged(caplog):
    clock = Clock()
    send = Recorder()
    notifier, _ = build_notifier(clock=clock, send=send)
    try:
        with caplog.at_level(logging.DEBUG):
            notifier.on_input_requested(
                SERVICE,
                event(
                    kind="approval",
                    request_id="log",
                    platform="cli",
                    prompt="secret prompt",
                ),
            )
            clock.advance(15)
            notifier.run_due()
            notifier.on_turn_start(
                SERVICE, event(turn_id="reply", platform="cli", parent_session_id="")
            )
            notifier.on_turn_reply(
                SERVICE, event(turn_id="reply", assistant_response="secret reply")
            )
            clock.advance(61)
            notifier.on_turn_end(
                SERVICE,
                event(turn_id="reply", completed=True, failed=False, interrupted=False),
            )
            notifier.run_due()
        assert all(
            "secret prompt" not in record.getMessage()
            and "secret reply" not in record.getMessage()
            for record in caplog.records
        )
    finally:
        notifier.close()
