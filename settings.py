from dataclasses import dataclass, replace
import math
import re
from typing import Mapping

from .crypto import E2EEKeyError, crypto_available, parse_key
from hermes_sdk.platform import PlatformSettings
from hermes_sdk.services import Services


ENV_KEYS = (
    ("PUSHOVER_APP_TOKEN", "app_token"),
    ("PUSHOVER_USER_KEY", "user_key"),
    ("PUSHOVER_E2EE_KEY", "e2ee_key"),
    ("PUSHOVER_DEVICE", "device"),
    ("PUSHOVER_SOUND", "sound"),
    ("PUSHOVER_PRIORITY", "priority"),
    ("PUSHOVER_INPUT_PRIORITY", "input_priority"),
    ("PUSHOVER_HOME_CHANNEL", "home_channel"),
    ("PUSHOVER_NOTIFY", "notify"),
    ("PUSHOVER_NOTIFY_PLATFORMS", "notify_platforms"),
    ("PUSHOVER_INPUT_DELAY_SECONDS", "input_delay"),
    ("PUSHOVER_TURN_MIN_SECONDS", "turn_min_seconds"),
    ("PUSHOVER_DEFAULT_TITLE", "default_title"),
)
SECRET_KEYS = ("app_token", "user_key", "e2ee_key")
_SECRET_ENV = {
    "app_token": "PUSHOVER_APP_TOKEN",
    "user_key": "PUSHOVER_USER_KEY",
    "e2ee_key": "PUSHOVER_E2EE_KEY",
}

_USER_KEY_RE = re.compile(r"[A-Za-z0-9]{30}\Z")
_TOKEN_RE = _USER_KEY_RE


@dataclass(frozen=True)
class Settings:
    app_token: str = ""
    user_key: str = ""
    home_channel: str = ""
    profile_id: str = "default"
    default_title: str = "Hermes"
    e2ee_key: bytes | None = None
    allow_plaintext: bool = False
    device: str = ""
    sound: str = ""
    priority: int = 0
    input_priority: int = 0
    notify: frozenset[str] = frozenset({"input", "turn"})
    notify_platforms: frozenset[str] | None = None
    input_delay: float = 15.0
    turn_min_seconds: float = 60.0
    enabled: bool = True
    problems: tuple[str, ...] = ()

    @property
    def usable(self) -> bool:
        return not self.problems

    def may_send(self) -> bool:
        return (
            self.usable
            and self.enabled
            and isinstance(self.e2ee_key, bytes)
            and len(self.e2ee_key) == 32
        )


def is_user_key(value: object) -> bool:
    return isinstance(value, str) and _USER_KEY_RE.fullmatch(value) is not None


def _text(value: object) -> str:
    return value if isinstance(value, str) else str(value)


def _title(value: object, fallback: str = "Hermes") -> str:
    if value is None:
        return fallback
    result = _text(value).strip()
    return result or fallback


def _problem(problems: list[str], env: str, detail: str = "is invalid") -> None:
    problems.append(f"{env} {detail}")


def _required(
    values: Mapping[str, object], key: str, env: str, problems: list[str]
) -> str:
    value = values.get(key)
    if not isinstance(value, str) or not value or not _TOKEN_RE.fullmatch(value):
        _problem(problems, env)
        return ""
    return value


def _priority(
    values: Mapping[str, object], key: str, env: str, problems: list[str]
) -> int:
    value = values.get(key, 0)
    try:
        if isinstance(value, bool):
            raise ValueError
        result = int(value)
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        _problem(problems, env)
        return 0
    if result not in (-2, -1, 0, 1):
        _problem(problems, env)
        return 0
    return result


def _number(
    values: Mapping[str, object],
    key: str,
    env: str,
    default: float,
    problems: list[str],
) -> float:
    value = values.get(key, default)
    try:
        if isinstance(value, bool):
            raise ValueError
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        _problem(problems, env)
        return default
    if not math.isfinite(result) or result < 0:
        _problem(problems, env)
        return default
    return result


def settings_from_mapping(values: Mapping[str, object]) -> Settings:
    problems: list[str] = []
    app_token = _required(values, "app_token", "PUSHOVER_APP_TOKEN", problems)
    user_key = _required(values, "user_key", "PUSHOVER_USER_KEY", problems)

    home_is_explicit = "home_channel" in values
    home_value = values.get("home_channel", "")
    home_channel = _text(home_value)
    if not is_user_key(home_channel):
        if home_is_explicit:
            _problem(problems, "PUSHOVER_HOME_CHANNEL")
        home_channel = ""

    e2ee_key: bytes | None = None
    e2ee_is_explicit = "e2ee_key" in values
    e2ee_value = values.get("e2ee_key")
    e2ee_is_present = e2ee_value is not None and bool(_text(e2ee_value).strip())
    if e2ee_is_explicit and e2ee_is_present:
        try:
            e2ee_key = parse_key(_text(e2ee_value))
        except (E2EEKeyError, TypeError, ValueError):
            _problem(problems, "PUSHOVER_E2EE_KEY")
        else:
            if not crypto_available():
                _problem(
                    problems,
                    "PUSHOVER_E2EE_KEY",
                    "requires installing cryptography",
                )

    allow_plaintext = False
    if e2ee_key is None and not e2ee_is_present:
        problems.append("PUSHOVER_E2EE_KEY is required for encrypted Pushover delivery")

    notify_value = values.get("notify", "input,turn")
    notify: frozenset[str]
    if not isinstance(notify_value, str) or not notify_value:
        _problem(problems, "PUSHOVER_NOTIFY")
        notify = frozenset()
    else:
        notify_parts = frozenset(
            item.strip().lower() for item in notify_value.split(",") if item.strip()
        )
        if notify_parts == frozenset({"none"}):
            notify = frozenset()
        elif notify_parts and notify_parts <= {"input", "turn"}:
            notify = notify_parts
        else:
            _problem(problems, "PUSHOVER_NOTIFY")
            notify = frozenset()

    platforms_value = values.get("notify_platforms")
    if platforms_value is None:
        notify_platforms = None
    elif isinstance(platforms_value, str):
        if not platforms_value.strip():
            notify_platforms = None
        else:
            platform_names = frozenset(
                item.strip().lower()
                for item in platforms_value.split(",")
                if item.strip()
            )
            notify_platforms = None if "*" in platform_names else platform_names
    elif isinstance(platforms_value, list) and platforms_value:
        if not all(isinstance(item, str) and item.strip() for item in platforms_value):
            _problem(problems, "PUSHOVER_NOTIFY_PLATFORMS")
            notify_platforms = None
        else:
            platform_names = frozenset(item.strip().lower() for item in platforms_value)
            notify_platforms = None if "*" in platform_names else platform_names
    else:
        _problem(problems, "PUSHOVER_NOTIFY_PLATFORMS")
        notify_platforms = None

    device_value = values.get("device", "")
    sound_value = values.get("sound", "")
    device = (
        device_value
        if isinstance(device_value, str)
        else ("" if device_value is None else _text(device_value))
    )
    sound = (
        sound_value
        if isinstance(sound_value, str)
        else ("" if sound_value is None else _text(sound_value))
    )
    if not device:
        device = ""
    if not sound:
        sound = ""

    return Settings(
        app_token=app_token,
        user_key=user_key,
        home_channel=home_channel,
        profile_id=_text(values.get("profile_id", "default")),
        default_title=_title(values.get("default_title")),
        e2ee_key=e2ee_key,
        allow_plaintext=allow_plaintext,
        device=device,
        sound=sound,
        priority=_priority(values, "priority", "PUSHOVER_PRIORITY", problems),
        input_priority=_priority(
            values, "input_priority", "PUSHOVER_INPUT_PRIORITY", problems
        ),
        notify=notify,
        notify_platforms=notify_platforms,
        input_delay=_number(
            values, "input_delay", "PUSHOVER_INPUT_DELAY_SECONDS", 15.0, problems
        ),
        turn_min_seconds=_number(
            values, "turn_min_seconds", "PUSHOVER_TURN_MIN_SECONDS", 60.0, problems
        ),
        problems=tuple(problems),
    )


def _home_chat_id(home: object) -> str:
    if isinstance(home, str):
        return home
    if isinstance(home, Mapping):
        value = home.get("chat_id")
    else:
        value = getattr(home, "chat_id", None)
    if value is None:
        raise RuntimeError("Pushover home channel could not be resolved")
    return _text(value)


def _read_failure() -> Settings:
    return Settings(
        profile_id="default",
        problems=("Pushover settings could not be read",),
    )


def load_settings(
    services: Services,
    platform_settings: PlatformSettings | None = None,
) -> Settings:
    try:
        to_services = getattr(services, "to_services", None)
        if callable(to_services):
            services = to_services()
        if platform_settings is None:
            platform_settings = services.settings.platform("pushover")
        enabled = (
            bool(getattr(platform_settings, "enabled", True))
            if platform_settings is not None
            else True
        )

        supplied = (
            platform_settings.extra
            if platform_settings is not None
            and isinstance(platform_settings.extra, Mapping)
            else {}
        )
        environment: dict[str, str] = {}
        for env_name, key in ENV_KEYS:
            value = services.secrets.get(env_name)
            if value is not None:
                if not isinstance(value, str):
                    raise RuntimeError("secret reader returned an invalid value")
                environment[key] = value

        values: dict[str, object] = {}
        problems: list[str] = []
        for _, key in ENV_KEYS:
            if key in SECRET_KEYS:
                if key in supplied:
                    _problem(
                        problems,
                        _SECRET_ENV[key],
                        "must be set in the profile .env, not in config.yaml",
                    )
                if key in environment:
                    values[key] = environment[key]
            elif key in supplied and key != "home_channel":
                values[key] = supplied[key]
            elif key in environment and key != "home_channel":
                values[key] = environment[key]

        if "home_channel" in environment:
            resolved_home: object = environment["home_channel"]
        elif (
            platform_settings is not None and platform_settings.home_channel is not None
        ):
            resolved_home = _home_chat_id(platform_settings.home_channel)
        else:
            resolved_home = ""
        if (
            "home_channel" in environment
            or (
                platform_settings is not None
                and platform_settings.home_channel is not None
            )
            or "home_channel" in supplied
        ):
            values["home_channel"] = resolved_home

        if "home_channel" in supplied:
            try:
                configured_home = _home_chat_id(supplied["home_channel"])
            except (AttributeError, RuntimeError, TypeError):
                configured_home = object()
            if configured_home != resolved_home:
                _problem(problems, "PUSHOVER_HOME_CHANNEL", "is ambiguous")

        values["profile_id"] = services.profile
        values["default_title"] = _title(
            supplied.get("default_title"),
            _title(environment.get("default_title"), _title(services.profile)),
        )
        result = settings_from_mapping(values)
        result = replace(result, enabled=enabled)
        if problems:
            if any(
                problem.startswith("PUSHOVER_E2EE_KEY must be set")
                for problem in problems
            ):
                result = replace(
                    result,
                    problems=tuple(
                        problem
                        for problem in result.problems
                        if not problem.startswith("PUSHOVER_E2EE_KEY is required")
                    ),
                )
            return replace(result, problems=result.problems + tuple(problems))
        return result
    except Exception:
        return _read_failure()
