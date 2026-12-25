from collections import Counter
import importlib
from pathlib import Path

import pytest

from hermes_sdk import Plugin, input, turn
from hermes_sdk.platform import PlatformSettings
from hermes_sdk.testing import FakeServices, FakeSettings, TestHost

from hermes_cli.plugins_manifest import fast_safe_load
from hermes_cli.plugin_sdk.platform import bind_platform

import pushover_plugin
from pushover_plugin.settings import ENV_KEYS


HOOKS = {
    "on_human_input_request",
    "on_human_input_resolved",
    "pre_llm_call",
    "post_llm_call",
    "on_session_end",
}


def _registration():
    return importlib.import_module("pushover_plugin.register")


class FakeNotifier:
    instances = []

    def __init__(self, load_settings, send):
        self.load_settings = load_settings
        self.send = send
        self.events = []
        self.closed = 0
        type(self).instances.append(self)

    def _record(self, name, services, event):
        self.events.append((name, services, event))

    def on_input_requested(self, services, event):
        self._record("requested", services, event)

    def on_input_resolved(self, services, event):
        self._record("resolved", services, event)

    def on_turn_start(self, services, event):
        self._record("start", services, event)

    def on_turn_reply(self, services, event):
        self._record("reply", services, event)

    def on_turn_end(self, services, event):
        self._record("end", services, event)

    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def reset_registration(monkeypatch):
    registration = _registration()
    FakeNotifier.instances.clear()
    registration._notifiers.clear()
    monkeypatch.setattr(registration, "Notifier", FakeNotifier)
    yield


def test_package_exports_plugin_only():
    package = importlib.import_module("pushover_plugin")
    assert isinstance(package.plugin, Plugin)
    assert not callable(getattr(package, "register", None))


def test_platform_declaration():
    assert len(pushover_plugin.plugin.platforms) == 1
    platform = pushover_plugin.plugin.platforms[0]

    assert platform.name == "pushover"
    assert platform.label == "Pushover"
    assert platform.home_channel_env == "PUSHOVER_HOME_CHANNEL"
    assert platform.cards is False
    assert platform.traits.splits_long_messages is True
    assert platform.traits.max_message_length == 0
    assert platform.traits.pii_safe is True
    assert platform.traits.display_tier == "minimal"
    assert platform.traits.supports_message_editing is False
    assert (
        platform.traits.platform_hint
        == "Pushover is a one-way push channel limited to short plain text. "
        "Keep messages concise and do not expect replies."
    )
    assert platform.send_policy.all_sends is True
    assert platform.send_policy.media is True
    assert platform.send_policy.captionable is True
    assert platform.send_policy.max_length == 0


def test_platform_availability_binds_platform_settings():
    class Registrar:
        def register_sdk_platform(self, name, label, **callbacks):
            self.name = name
            self.label = label
            self.callbacks = callbacks

    platform_settings = PlatformSettings()
    fake_services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": "A" * 30,
            "PUSHOVER_USER_KEY": "B" * 30,
            "PUSHOVER_E2EE_KEY": "00112233445566778899aabbccddeeff" * 2,
        },
        settings=FakeSettings(platforms={"pushover": platform_settings}),
    )
    registrar = Registrar()

    try:
        bind_platform(
            registrar, pushover_plugin.plugin.platforms[0], fake_services.to_services()
        )
        assert registrar.callbacks["available"]()
    finally:
        fake_services.dispose()


def test_hooks_declared():
    assert {
        subscription.hook.name for subscription in pushover_plugin.plugin.subscriptions
    } == HOOKS
    assert len(pushover_plugin.plugin.subscriptions) == len(HOOKS)
    assert pushover_plugin.plugin.tools == ()
    assert pushover_plugin.plugin.wrappers == ()


def test_hooks_return_none_through_host():
    with TestHost(pushover_plugin.plugin, services=FakeServices()) as host:
        assert host.fire_hook(
            input.requested,
            {
                "request_id": "request",
                "kind": "clarify",
                "prompt": "Question",
            },
        ) == [None]
        assert host.fire_hook(
            input.resolved,
            {
                "request_id": "request",
                "kind": "clarify",
                "prompt": "Question",
                "outcome": "answered",
            },
        ) == [None]
        assert host.fire_hook(
            turn.before_start,
            {
                "turn_id": "turn",
                "user_message": "Hello",
                "conversation_history": [],
                "is_first_turn": True,
            },
        ) == [None]
        assert host.fire_hook(
            turn.reply_ready,
            {
                "turn_id": "turn",
                "user_message": "Hello",
                "assistant_response": "Hi",
                "conversation_history": [],
            },
        ) == [None]
        assert host.fire_hook(
            turn.end,
            {
                "turn_id": "turn",
                "completed": True,
            },
        ) == [None]


def test_setup_creates_and_cleans_notifier():
    registration = _registration()
    services = FakeServices(profile="work")
    with TestHost(pushover_plugin.plugin, services=services):
        assert len(FakeNotifier.instances) == 1
        first = FakeNotifier.instances[0]
        assert registration._notifiers.get("work") is first
        assert first.load_settings is registration.load_settings
        assert first.send is registration.client.send
    assert first.closed == 1
    assert "work" not in registration._notifiers

    with TestHost(pushover_plugin.plugin, services=FakeServices(profile="work")):
        assert len(FakeNotifier.instances) == 2
        assert FakeNotifier.instances[1] is not first
        assert registration._notifiers.get("work") is FakeNotifier.instances[1]
    assert "work" not in registration._notifiers


def test_hook_without_notifier_is_inert():
    registration = _registration()
    with TestHost(
        pushover_plugin.plugin, services=FakeServices(profile="inactive")
    ) as host:
        registration._notifiers.clear()
        assert host.fire_hook(
            turn.before_start,
            {
                "turn_id": "turn",
                "user_message": "Hello",
                "conversation_history": [],
                "is_first_turn": True,
            },
        ) == [None]
        assert FakeNotifier.instances[0].events == []


def test_home_channel_manifest_value_is_password():
    manifest = fast_safe_load(
        Path(__file__).parent.parent.joinpath("plugin.yaml").read_text()
    )
    item = next(
        value
        for value in manifest["optional_env"]
        if value["name"] == "PUSHOVER_HOME_CHANNEL"
    )

    assert item["password"] is True


def test_manifest():
    manifest = fast_safe_load(
        (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text()
    )
    assert manifest["name"] == "pushover"
    assert manifest["kind"] == "platform"
    assert set(manifest["provides_hooks"]) == HOOKS
    names = [
        item["name"] if isinstance(item, dict) else item
        for item in manifest["requires_env"] + manifest["optional_env"]
    ]
    expected = list(
        dict.fromkeys([name for name, _ in ENV_KEYS] + ["PUSHOVER_HOME_CHANNEL"])
    )
    assert Counter(names) == Counter(expected)
    for name in ("PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY", "PUSHOVER_E2EE_KEY"):
        item = next(
            item
            for item in manifest["requires_env"] + manifest["optional_env"]
            if (item["name"] if isinstance(item, dict) else item) == name
        )
        assert item["password"] is True
    from hermes_cli.plugins_manifest import _KNOWN_MANIFEST_FIELDS

    assert set(manifest) <= _KNOWN_MANIFEST_FIELDS
