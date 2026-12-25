from pathlib import Path

import pytest

import pushover_plugin.settings as settings
from hermes_sdk.platform import HomeChat, PlatformSettings
from hermes_sdk.testing import FakeServices

from pushover_plugin.settings import (
    Settings,
    is_user_key,
    load_settings,
    settings_from_mapping,
)


TOKEN = "A" * 30
USER = "B" * 30
HOME = "C" * 30
KEY = "00112233445566778899aabbccddeeff" * 2


def test_defaults():
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "e2ee_key": KEY}
    )
    assert result.usable
    assert result.default_title == "Hermes"
    assert result.e2ee_key == bytes.fromhex(KEY)
    assert result.priority == 0
    assert result.input_priority == 0
    assert result.notify == {"input", "turn"}
    assert result.notify_platforms is None
    assert result.input_delay == 15.0
    assert result.turn_min_seconds == 60.0
    assert result.allow_plaintext is False


def test_missing_required():
    assert not settings_from_mapping({"user_key": USER}).usable
    assert any(
        "PUSHOVER_APP_TOKEN" in problem
        for problem in settings_from_mapping({"user_key": USER}).problems
    )
    assert not settings_from_mapping({"app_token": TOKEN}).usable
    assert any(
        "PUSHOVER_USER_KEY" in problem
        for problem in settings_from_mapping({"app_token": TOKEN}).problems
    )


def test_missing_e2ee_key_is_required():
    result = settings_from_mapping({"app_token": TOKEN, "user_key": USER})

    assert result.problems == (
        "PUSHOVER_E2EE_KEY is required for encrypted Pushover delivery",
    )


@pytest.mark.parametrize("value", ("true", " TRUE ", "TrUe"))
def test_obsolete_plaintext_flag_does_not_enable_delivery(value):
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "allow_plaintext": value}
    )

    assert not result.usable
    assert result.allow_plaintext is False
    assert result.e2ee_key is None


@pytest.mark.parametrize("value", ("false", "yes", "1", " true\nfalse "))
def test_obsolete_plaintext_flag_values_do_not_enable_delivery(value):
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "allow_plaintext": value}
    )

    assert not result.usable
    assert result.problems == (
        "PUSHOVER_E2EE_KEY is required for encrypted Pushover delivery",
    )


def test_obsolete_plaintext_flag_is_ignored_with_encryption_key():
    result = settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "allow_plaintext": "true",
        }
    )

    assert result.usable
    assert result.allow_plaintext is False


def test_bad_token_format():
    assert not settings_from_mapping({"app_token": "A" * 29, "user_key": USER}).usable
    assert not settings_from_mapping(
        {"app_token": "A" * 29 + "-", "user_key": USER}
    ).usable


def test_invalid_e2ee_key_blocks():
    for value in ("a" * 63, "a" * 63 + "g"):
        result = settings_from_mapping(
            {"app_token": TOKEN, "user_key": USER, "e2ee_key": value}
        )
        assert not result.usable
        assert result.e2ee_key is None
        assert any("PUSHOVER_E2EE_KEY" in problem for problem in result.problems)
        assert value not in repr(result.problems)


def test_valid_e2ee_key():
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "e2ee_key": KEY}
    )
    assert result.e2ee_key == bytes.fromhex(KEY)


def test_e2ee_key_without_cryptography(monkeypatch):
    monkeypatch.setattr("pushover_plugin.settings.crypto_available", lambda: False)
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "e2ee_key": KEY}
    )
    assert not result.usable
    assert "cryptography" in " ".join(result.problems)


@pytest.mark.parametrize("value", (2, -3, "high"))
def test_priority_range(value):
    result = settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "priority": value,
        }
    )
    assert not result.usable
    result = settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "input_priority": value,
        }
    )
    assert not result.usable
    assert settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "priority": -2,
            "input_priority": 1,
        }
    ).usable


def test_notify_values():
    assert (
        settings_from_mapping(
            {
                "app_token": TOKEN,
                "user_key": USER,
                "e2ee_key": KEY,
                "notify": "none",
            }
        ).notify
        == frozenset()
    )
    assert settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "notify": "turn",
        }
    ).notify == {"turn"}
    assert settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "notify": " Input , TURN ",
        }
    ).notify == {"input", "turn"}
    assert not settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "notify": "bogus",
        }
    ).usable


def test_notify_platforms():
    assert (
        settings_from_mapping(
            {
                "app_token": TOKEN,
                "user_key": USER,
                "e2ee_key": KEY,
                "notify_platforms": "*",
            }
        ).notify_platforms
        is None
    )
    assert (
        settings_from_mapping(
            {
                "app_token": TOKEN,
                "user_key": USER,
                "e2ee_key": KEY,
                "notify_platforms": "",
            }
        ).notify_platforms
        is None
    )
    assert settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "notify_platforms": "cli",
        }
    ).notify_platforms == {"cli"}
    assert settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "notify_platforms": "cli, Telegram",
        }
    ).notify_platforms == {"cli", "telegram"}
    assert (
        settings_from_mapping(
            {
                "app_token": TOKEN,
                "user_key": USER,
                "e2ee_key": KEY,
                "notify_platforms": "cli, *",
            }
        ).notify_platforms
        is None
    )
    assert settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "notify_platforms": ["cli", " Telegram "],
        }
    ).notify_platforms == {"cli", "telegram"}
    for value in ([], {}, True, 7, ["cli", 1], [""]):
        result = settings_from_mapping(
            {
                "app_token": TOKEN,
                "user_key": USER,
                "e2ee_key": KEY,
                "notify_platforms": value,
            }
        )
        assert not result.usable
        assert "PUSHOVER_NOTIFY_PLATFORMS is invalid" in result.problems


@pytest.mark.parametrize("field", ("input_delay", "turn_min_seconds"))
def test_numbers(field):
    base = {
        "app_token": TOKEN,
        "user_key": USER,
        "e2ee_key": KEY,
        field: "0",
    }
    assert getattr(settings_from_mapping(base), field) == 0.0
    for value in ("-1", "abc"):
        result = settings_from_mapping(
            {
                "app_token": TOKEN,
                "user_key": USER,
                "e2ee_key": KEY,
                field: value,
            }
        )
        assert not result.usable


def test_is_user_key():
    assert is_user_key(USER)
    assert not is_user_key("B" * 29)
    assert not is_user_key("B" * 31)
    assert not is_user_key("B" * 29 + ":B")


def test_home_channel_valid():
    result = settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "home_channel": "C" * 30,
        }
    )
    assert result.usable
    assert result.home_channel == "C" * 30


def test_home_channel_absent_is_empty():
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "e2ee_key": KEY}
    )
    assert result.usable
    assert result.home_channel == ""


def test_home_channel_invalid_override():
    result = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "home_channel": "bad"}
    )
    assert not result.usable
    assert any("PUSHOVER_HOME_CHANNEL" in problem for problem in result.problems)


def test_explicit_null_device_and_sound_are_unset():
    result = settings_from_mapping(
        {
            "app_token": TOKEN,
            "user_key": USER,
            "e2ee_key": KEY,
            "device": None,
            "sound": None,
        }
    )

    assert result.usable
    assert result.device == ""
    assert result.sound == ""


def test_load_reads_declared_secrets():
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
            "PUSHOVER_HOME_CHANNEL": HOME,
        },
        profile="lab",
    )

    result = load_settings(services, PlatformSettings())

    assert result.usable
    assert result.home_channel == HOME


def test_load_missing_optional_secret_is_unset():
    services = FakeServices(
        secrets={"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER},
        profile="lab",
    )

    result = load_settings(services, PlatformSettings())

    assert result.device == ""
    assert result.e2ee_key is None
    assert not result.usable
    assert result.problems == (
        "PUSHOVER_E2EE_KEY is required for encrypted Pushover delivery",
    )


@pytest.mark.parametrize(
    ("key", "env_name"),
    (
        ("app_token", "PUSHOVER_APP_TOKEN"),
        ("user_key", "PUSHOVER_USER_KEY"),
        ("e2ee_key", "PUSHOVER_E2EE_KEY"),
    ),
)
@pytest.mark.parametrize("extra_value", ("valid", "", None))
def test_secret_in_extra_is_refused(key, env_name, extra_value):
    valid_values = {
        "app_token": TOKEN,
        "user_key": USER,
        "e2ee_key": KEY,
    }
    extra = {
        key: valid_values[key] if extra_value == "valid" else extra_value,
    }
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            **({} if key == "e2ee_key" else {"PUSHOVER_E2EE_KEY": KEY}),
        },
        profile="lab",
    )

    result = load_settings(services, PlatformSettings(extra=extra))

    assert not result.usable
    assert result.problems == (
        f"{env_name} must be set in the profile .env, not in config.yaml",
    )
    assert all(value not in repr(result.problems) for value in (TOKEN, USER, KEY))


def test_secret_in_extra_is_refused_without_env_copy():
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
        },
        profile="lab",
    )

    result = load_settings(
        services,
        PlatformSettings(extra={"e2ee_key": KEY}),
    )

    assert not result.usable
    assert result.e2ee_key is None
    assert result.problems == (
        "PUSHOVER_E2EE_KEY must be set in the profile .env, not in config.yaml",
    )


def test_allow_plaintext_in_extra_is_ignored():
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
        },
        profile="lab",
    )

    result = load_settings(
        services,
        PlatformSettings(extra={"allow_plaintext": True}),
    )

    assert result.usable
    assert result.allow_plaintext is False


def test_encryption_key_comes_from_secret_only():
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
        },
        profile="lab",
    )

    result = load_settings(services, PlatformSettings(extra={}))

    assert result.usable
    assert result.e2ee_key == bytes.fromhex(KEY)


def test_non_secret_extra_still_wins():
    services = FakeServices(
        secrets={
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
            "PUSHOVER_PRIORITY": "0",
        },
        profile="lab",
    )

    result = load_settings(
        services,
        PlatformSettings(extra={"priority": 1}),
    )

    assert result.usable
    assert result.priority == 1


def test_load_title_order():
    def load(*, title=None):
        secrets = {
            "PUSHOVER_APP_TOKEN": TOKEN,
            "PUSHOVER_USER_KEY": USER,
            "PUSHOVER_E2EE_KEY": KEY,
        }
        if title is not None:
            secrets["PUSHOVER_DEFAULT_TITLE"] = title
        return load_settings(
            FakeServices(secrets=secrets, profile="lab"),
            PlatformSettings(extra={"default_title": "platform"}),
        ).default_title

    assert load(title="environment") == "platform"
    assert (
        load_settings(
            FakeServices(
                secrets={
                    "PUSHOVER_APP_TOKEN": TOKEN,
                    "PUSHOVER_USER_KEY": USER,
                    "PUSHOVER_DEFAULT_TITLE": "environment",
                },
                profile="lab",
            ),
            PlatformSettings(),
        ).default_title
        == "environment"
    )
    assert load() == "platform"
    assert (
        load_settings(
            FakeServices(
                secrets={"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER},
                profile="lab",
            ),
            PlatformSettings(),
        ).default_title
        == "lab"
    )


def test_load_home_order():
    secrets = {"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER}
    assert (
        load_settings(
            FakeServices(
                secrets={**secrets, "PUSHOVER_HOME_CHANNEL": "C" * 30},
                profile="lab",
            ),
            PlatformSettings(home_channel=HomeChat("D" * 30)),
        ).home_channel
        == "C" * 30
    )
    assert (
        load_settings(
            FakeServices(secrets=secrets, profile="lab"),
            PlatformSettings(home_channel=HomeChat("D" * 30)),
        ).home_channel
        == "D" * 30
    )
    assert (
        load_settings(
            FakeServices(secrets=secrets, profile="lab"),
            PlatformSettings(),
        ).home_channel
        == ""
    )


def test_load_ambiguous_home():
    result = load_settings(
        FakeServices(
            secrets={
                "PUSHOVER_APP_TOKEN": TOKEN,
                "PUSHOVER_USER_KEY": USER,
                "PUSHOVER_HOME_CHANNEL": "C" * 30,
            },
            profile="lab",
        ),
        PlatformSettings(extra={"home_channel": "D" * 30}),
    )

    assert "PUSHOVER_HOME_CHANNEL is ambiguous" in result.problems


def test_load_failure_is_generic(monkeypatch):
    services = FakeServices(
        secrets={"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER},
        profile="lab",
    )

    def fail(name):
        raise RuntimeError("reader failed")

    monkeypatch.setattr(services.secrets, "get", fail)
    result = load_settings(services, PlatformSettings())

    assert result.problems == ("Pushover settings could not be read",)
    assert TOKEN not in repr(result)
    assert USER not in repr(result)


def test_settings_has_no_host_imports():
    source = Path(settings.__file__).read_text(encoding="utf-8")

    for forbidden in (
        "gateway",
        "hermes_constants",
        "agent.secret_scope",
        "profile.yaml",
    ):
        assert forbidden not in source
