import asyncio
from pathlib import Path

import httpx
import pytest

from hermes_sdk.platform import (
    ChatInfo,
    Media,
    Outbound,
    PlatformSettings,
    Receipt,
)
from hermes_sdk.testing import FakeServices, FakeSettings

from helpers import decrypt_field
from pushover_plugin import adapter


TOKEN = "A" * 30
USER = "B" * 30
OTHER_USER = "C" * 30
HOME = "H" * 30
KEY = "00112233445566778899aabbccddeeff" * 2


def _services(*, token=TOKEN, user=USER, e2ee=KEY, home=HOME):
    secrets = {"PUSHOVER_APP_TOKEN": token, "PUSHOVER_USER_KEY": user}
    if e2ee is not None:
        secrets["PUSHOVER_E2EE_KEY"] = e2ee
    if home is not None:
        secrets["PUSHOVER_HOME_CHANNEL"] = home
    return FakeServices(
        secrets=secrets,
        settings=FakeSettings(platforms={"pushover": PlatformSettings(enabled=True)}),
    )


def _transport(monkeypatch, statuses=(200,)):
    requests = []
    responses = iter(statuses)

    def handle(request):
        requests.append(request)
        status = next(responses)
        if status == 200:
            return httpx.Response(200, json={"status": 1, "request": "abc"})
        return httpx.Response(status, json={"status": 0})

    monkeypatch.setattr(adapter, "HTTP_TRANSPORT", httpx.MockTransport(handle))
    return requests


def test_connect_returns_usable_without_dispatch(monkeypatch):
    services = _services()
    transport = adapter.PushoverTransport(services, PlatformSettings())
    dispatched = []

    async def dispatch(_message):
        dispatched.append(True)

    assert asyncio.run(
        transport.connect(dispatch, report_failure=None, is_reconnect=False)
    )
    assert dispatched == []


def test_connect_rejects_unusable_settings(caplog):
    services = FakeServices(
        secrets={},
        settings=FakeSettings(
            platforms={"pushover": PlatformSettings(extra={"app_token": TOKEN})}
        ),
    )
    transport = adapter.PushoverTransport(services, PlatformSettings())

    with caplog.at_level("WARNING"):
        assert not asyncio.run(
            transport.connect(lambda _: None, report_failure=None, is_reconnect=False)
        )

    assert "Pushover settings unusable: PUSHOVER_APP_TOKEN is invalid" in caplog.text


def test_available_keeps_environment_probe_when_disabled():
    services = _services()

    assert adapter.available(services, PlatformSettings(enabled=False))


def test_effective_disable(monkeypatch):
    requests = _transport(monkeypatch)
    services = _services()
    services.settings._platforms["pushover"] = PlatformSettings(
        enabled=False,
        home_channel=services.settings._platforms["pushover"].home_channel,
    )

    result = asyncio.run(
        adapter.PushoverTransport(services).send(Outbound(chat_id="", text="disabled"))
    )

    assert result == Receipt(
        success=False,
        error="Pushover settings are unusable",
        never_sent=True,
    )
    assert requests == []


def test_destination_policy(monkeypatch):
    requests = _transport(monkeypatch, statuses=(200, 200))
    configured = adapter.PushoverTransport(_services(home="H" * 30))

    result = asyncio.run(configured.send(Outbound(chat_id="", text="configured")))

    assert result == Receipt(success=True, message_id="abc")
    assert httpx.QueryParams(requests[0].content.decode())["user"] == "H" * 30

    missing = adapter.PushoverTransport(_services(home=None))
    result = asyncio.run(missing.send(Outbound(chat_id="", text="implicit")))
    assert result == Receipt(success=False, never_sent=True)

    result = asyncio.run(missing.send(Outbound(chat_id="E" * 30, text="explicit")))
    assert result == Receipt(success=True, message_id="abc")
    assert httpx.QueryParams(requests[1].content.decode())["user"] == "E" * 30


def test_send_refuses_hand_built_settings_without_encryption_or_opt_out(monkeypatch):
    requests = _transport(monkeypatch)
    services = _services()
    transport = adapter.PushoverTransport(services)
    settings = adapter.load_settings(services)
    unsafe = settings.__class__(
        app_token=settings.app_token,
        user_key=settings.user_key,
        home_channel=settings.home_channel,
    )
    monkeypatch.setattr(transport, "_settings", lambda: unsafe)

    result = asyncio.run(transport.send(Outbound(chat_id="", text="must not send")))

    assert result == Receipt(
        success=False,
        error="Pushover settings are unusable",
        never_sent=True,
    )
    assert requests == []


def test_standalone_refuses_hand_built_settings_without_encryption_or_opt_out(
    monkeypatch,
):
    requests = _transport(monkeypatch)
    services = _services()
    unsafe = adapter.load_settings(services)
    unsafe = unsafe.__class__(
        app_token=unsafe.app_token,
        user_key=unsafe.user_key,
        home_channel=unsafe.home_channel,
    )
    monkeypatch.setattr(
        adapter,
        "load_settings",
        lambda _services, _platform_settings=None: unsafe,
    )

    result = asyncio.run(
        adapter.standalone_send(
            services, Outbound(chat_id="", text="must not send"), PlatformSettings()
        )
    )

    assert result == Receipt(
        success=False,
        error="Pushover settings are unusable",
        never_sent=True,
    )
    assert requests == []


def test_send_explicit_chat_id_targets_that_key(monkeypatch):
    requests = _transport(monkeypatch)
    message = Outbound(chat_id=OTHER_USER, text="hi")

    assert asyncio.run(adapter.PushoverTransport(_services()).send(message)).success
    assert httpx.QueryParams(requests[0].content.decode())["user"] == OTHER_USER


def test_send_reloads_settings_for_each_call(monkeypatch):
    requests = _transport(monkeypatch, statuses=(200, 200))
    services = _services()
    transport = adapter.PushoverTransport(services)

    assert asyncio.run(transport.send(Outbound(chat_id="", text="first"))).success
    services.secrets.set("PUSHOVER_APP_TOKEN", OTHER_USER)
    assert asyncio.run(transport.send(Outbound(chat_id="", text="second"))).success

    assert httpx.QueryParams(requests[0].content.decode())["token"] == TOKEN
    assert httpx.QueryParams(requests[1].content.decode())["token"] == OTHER_USER


def test_send_reloads_platform_section_for_each_call(monkeypatch):
    requests = _transport(monkeypatch, statuses=(200, 200))
    initial = PlatformSettings(enabled=True, extra={"default_title": "first"})
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
            "PUSHOVER_HOME_CHANNEL": HOME,
        },
        settings=FakeSettings(platforms={"pushover": initial}),
    )
    transport = adapter.PushoverTransport(services, initial)

    assert asyncio.run(transport.send(Outbound(chat_id="", text="first"))).success
    services.settings._platforms["pushover"] = PlatformSettings(
        enabled=True, extra={"default_title": "second"}
    )
    assert asyncio.run(transport.send(Outbound(chat_id="", text="second"))).success

    assert (
        decrypt_field(
            httpx.QueryParams(requests[0].content.decode())["title"], bytes.fromhex(KEY)
        )
        == "first"
    )
    assert (
        decrypt_field(
            httpx.QueryParams(requests[1].content.decode())["title"], bytes.fromhex(KEY)
        )
        == "second"
    )


def test_settings_lookup_failure_is_sanitized_for_live_and_standalone(monkeypatch):
    requests = _transport(monkeypatch)
    services = _services()
    sentinel = "settings-secret-sentinel"

    def fail_lookup(_name):
        raise RuntimeError(sentinel)

    monkeypatch.setattr(services.settings, "platform", fail_lookup)
    transport = adapter.PushoverTransport(services, PlatformSettings())

    live = asyncio.run(transport.send(Outbound(chat_id=USER, text="live")))
    standalone = asyncio.run(
        adapter.standalone_send(
            services,
            Outbound(chat_id=USER, text="standalone"),
            PlatformSettings(),
        )
    )

    assert live.success is False
    assert live.error == "Pushover settings are unusable"
    assert standalone.success is False
    assert standalone.error == "Pushover settings are unusable"
    assert sentinel not in repr(live)
    assert sentinel not in repr(standalone)
    assert requests == []


def test_platform_lookup_value_error_blocks_environment_delivery(monkeypatch):
    requests = _transport(monkeypatch)
    services = _services()

    def fail_lookup(_name):
        raise ValueError("stale platform registration")

    monkeypatch.setattr(services.settings, "platform", fail_lookup)

    result = asyncio.run(
        adapter.PushoverTransport(services, PlatformSettings()).send(
            Outbound(chat_id=USER, text="must not send")
        )
    )

    assert result.success is False
    assert result.error == "Pushover settings are unusable"
    assert requests == []


@pytest.mark.parametrize("kind", ("image", "voice", "video", "document"))
def test_media_file_kinds_use_send_with_files(monkeypatch, kind):
    calls = []

    def send_with_files(*args, **kwargs):
        calls.append((args, kwargs))
        return adapter.client.Result(success=True, message_id="media-id", attached=True)

    monkeypatch.setattr(adapter.client, "send_with_files", send_with_files)
    message = Outbound(
        chat_id=USER,
        text="caption",
        payload=Media(kind=kind, source="/tmp/file.bin"),
    )

    result = asyncio.run(adapter.PushoverTransport(_services()).send(message))

    assert result == Receipt(success=True, message_id="media-id")
    assert calls[0][1]["user"] == USER
    assert calls[0][1]["message"] == "caption"
    assert calls[0][1]["files"] == ("/tmp/file.bin",)


@pytest.mark.parametrize("kind", ("image_url", "animation_url"))
def test_media_urls_are_never_sent(kind):
    message = Outbound(
        chat_id=USER,
        text="caption",
        payload=Media(kind=kind, source="https://example.test/file"),
    )

    assert asyncio.run(adapter.PushoverTransport(_services()).send(message)) == Receipt(
        success=False, never_sent=True
    )


def test_receipt_from_success():
    result = adapter.client.Result(success=True, message_id="abc")

    assert adapter.receipt_from(result) == Receipt(success=True, message_id="abc")


def test_receipt_from_failure_without_delivered_parts():
    result = adapter.client.Result(
        success=False, error="failed", retry_after=5.0, delivered_parts=0
    )

    assert adapter.receipt_from(result) == Receipt(
        success=False, error="failed", retry_after=5.0, delivered_ids=()
    )


def test_receipt_from_partial_failure_has_one_id_per_delivered_part():
    result = adapter.client.Result(
        success=False, error="failed", delivered_parts=2, total_parts=3
    )

    receipt = adapter.receipt_from(result)

    assert not receipt.success
    assert len(receipt.delivered_ids) == 2
    assert receipt.delivered_ids == ("part-1", "part-2")


def test_receipt_from_partial_failure_uses_message_id_when_present():
    result = adapter.client.Result(
        success=False,
        error="failed",
        message_id="abc",
        delivered_parts=2,
        total_parts=3,
    )

    assert adapter.receipt_from(result).delivered_ids == ("abc", "part-2")


def test_client_exception_returns_generic_error(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError(f"failed with {TOKEN} and {USER}")

    monkeypatch.setattr(adapter.client, "send", fail)
    result = asyncio.run(
        adapter.PushoverTransport(_services()).send(Outbound(chat_id="", text="hi"))
    )

    assert result == Receipt(success=False, error="Pushover delivery failed")
    assert TOKEN not in (result.error or "")
    assert USER not in (result.error or "")


def test_omitted_file_is_partial_delivery(monkeypatch, tmp_path):
    requests = _transport(monkeypatch)
    document = tmp_path / "document.txt"
    document.write_text("not an image")

    result = asyncio.run(
        adapter.PushoverTransport(_services()).send(
            Outbound(
                chat_id=USER,
                text="caption",
                payload=Media(kind="document", source=str(document)),
            )
        )
    )

    assert result == Receipt(
        success=False,
        error="Pushover attachment was omitted",
        delivered_ids=("abc",),
    )
    wire = httpx.QueryParams(requests[0].content.decode())
    assert wire["user"] == USER
    assert decrypt_field(wire["message"], bytes.fromhex(KEY)) == (
        "caption\n[1 attachment withheld: not covered by end-to-end encryption]"
    )


def test_available_requires_both_required_secrets():
    assert adapter.available(_services(), PlatformSettings())
    assert not adapter.available(
        FakeServices(secrets={"PUSHOVER_APP_TOKEN": TOKEN}), PlatformSettings()
    )
    assert not adapter.available(
        FakeServices(secrets={"PUSHOVER_USER_KEY": USER}), PlatformSettings()
    )
    assert not adapter.available(
        FakeServices(secrets={"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER}),
        PlatformSettings(),
    )
    assert not adapter.available(
        FakeServices(
            secrets={
                "PUSHOVER_APP_TOKEN": TOKEN,
                "PUSHOVER_USER_KEY": USER,
            }
        ),
        PlatformSettings(),
    )
    assert adapter.available(
        FakeServices(
            secrets={
                "PUSHOVER_APP_TOKEN": TOKEN,
                "PUSHOVER_USER_KEY": USER,
                "PUSHOVER_E2EE_KEY": "a" * 64,
            }
        ),
        PlatformSettings(),
    )


def test_available_rejects_platform_extra_credentials():
    services = FakeServices()
    settings = PlatformSettings(extra={"app_token": TOKEN, "user_key": USER})

    assert not adapter.available(services, settings)


def test_available_rejects_credentials_mixed_between_sources():
    services = FakeServices(secrets={"PUSHOVER_APP_TOKEN": TOKEN})
    settings = PlatformSettings(extra={"user_key": USER})

    assert not adapter.available(services, settings)


def test_available_rejects_e2ee_without_crypto(monkeypatch):
    monkeypatch.setattr("pushover_plugin.settings.crypto_available", lambda: False)

    assert not adapter.available(_services(e2ee="a" * 64), PlatformSettings())


def test_available_rejects_extra_e2ee_with_missing_credentials():
    settings = PlatformSettings(
        extra={"app_token": TOKEN, "user_key": USER, "e2ee_key": "a" * 64}
    )

    assert not adapter.available(FakeServices(), settings)


def test_send_rejects_extra_e2ee_without_request(monkeypatch):
    requests = _transport(monkeypatch)
    services = FakeServices(
        secrets={"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER},
        settings=FakeSettings(
            platforms={
                "pushover": PlatformSettings(
                    extra={"e2ee_key": "a" * 64},
                )
            }
        ),
    )

    result = asyncio.run(
        adapter.PushoverTransport(services).send(Outbound(chat_id=USER, text="nope"))
    )

    assert result == Receipt(
        success=False,
        error="Pushover settings are unusable",
        never_sent=True,
    )
    assert requests == []


def test_available_rejects_unreadable_e2ee_secret(monkeypatch):
    services = _services()
    original_get = services.secrets.get

    def fail_e2ee(name):
        if name == "PUSHOVER_E2EE_KEY":
            raise RuntimeError("secret store unavailable")
        return original_get(name)

    monkeypatch.setattr(services.secrets, "get", fail_e2ee)

    assert not adapter.available(services, PlatformSettings())


def test_configured_accepts_secret_store_credentials():
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
        }
    )
    platform_settings = PlatformSettings()

    assert adapter.configured(services, platform_settings)


def test_standalone_send_mirrors_text_send(monkeypatch):
    requests = _transport(monkeypatch)

    result = asyncio.run(
        adapter.standalone_send(
            _services(), Outbound(chat_id="", text="hello"), PlatformSettings()
        )
    )

    assert result == Receipt(success=True, message_id="abc")
    assert httpx.QueryParams(requests[0].content.decode())["user"] == HOME


def test_standalone_send_mirrors_media_send(monkeypatch):
    calls = []

    def send_with_files(*args, **kwargs):
        calls.append(kwargs)
        return adapter.client.Result(success=True, message_id="media-id", attached=True)

    monkeypatch.setattr(adapter.client, "send_with_files", send_with_files)

    result = asyncio.run(
        adapter.standalone_send(
            _services(),
            Outbound(
                chat_id=USER,
                text="caption",
                payload=Media(kind="image", source="/tmp/image.png"),
            ),
            PlatformSettings(),
        )
    )

    assert result == Receipt(success=True, message_id="media-id")
    assert calls[0]["message"] == "caption"


def test_standalone_send_mirrors_partial_failure(monkeypatch):
    monkeypatch.setattr(
        adapter.client,
        "send",
        lambda *args, **kwargs: adapter.client.Result(
            success=False,
            error="part failed",
            delivered_parts=1,
            total_parts=2,
        ),
    )

    result = asyncio.run(
        adapter.standalone_send(
            _services(), Outbound(chat_id=USER, text="partial"), PlatformSettings()
        )
    )

    assert result == Receipt(
        success=False, error="part failed", delivered_ids=("part-1",)
    )


def test_standalone_send_reports_omitted_file(monkeypatch, tmp_path):
    requests = _transport(monkeypatch)
    document = tmp_path / "document.txt"
    document.write_text("not an image")

    result = asyncio.run(
        adapter.standalone_send(
            _services(),
            Outbound(
                chat_id=USER,
                text="caption",
                payload=Media(kind="document", source=str(document)),
            ),
            PlatformSettings(),
        )
    )

    assert result == Receipt(
        success=False,
        error="Pushover attachment was omitted",
        delivered_ids=("abc",),
    )
    assert "attachment withheld" in decrypt_field(
        httpx.QueryParams(requests[0].content.decode())["message"],
        bytes.fromhex(KEY),
    )


def test_parse_target():
    assert adapter.parse_target(USER) == (USER, None)
    assert adapter.parse_target("not-a-user-key") is None


def test_get_chat_info():
    result = asyncio.run(adapter.PushoverTransport(_services()).get_chat_info(USER))

    assert result == ChatInfo(name="Pushover", kind="dm")


def test_adapter_has_no_host_imports():
    source = Path(adapter.__file__).read_text(encoding="utf-8")

    assert "gateway" not in source
