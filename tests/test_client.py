import base64
import builtins
from email.parser import BytesParser
from email.policy import default as email_default
import logging
import os
import random
import re
from urllib.parse import parse_qs

import httpx
import pytest

import pushover_plugin.client as client_module
from hermes_sdk.platform import PlatformSettings
from hermes_sdk.testing import FakeServices

from helpers import decrypt_field
from pushover_plugin.client import (
    API_URL,
    Attachment,
    SendRefused,
    build_requests,
    send,
    send_with_files,
)
from pushover_plugin.settings import (
    Settings,
    load_settings,
    settings_from_mapping,
)


TOKEN = "A" * 30
USER = "B" * 30
KEY = "00112233445566778899aabbccddeeff" * 2


def plain_settings(**extra):
    values = {
        "app_token": TOKEN,
        "user_key": USER,
        "e2ee_key": KEY,
        **extra,
    }
    return settings_from_mapping(values)


def test_plain_fields():
    settings = plain_settings(device="phone", sound="pushover", priority=1)
    request = build_requests(
        settings,
        user=USER,
        message="hello",
        title="title",
    )[0]
    assert set(request) == {
        "token",
        "user",
        "message",
        "title",
        "device",
        "sound",
        "priority",
        "encrypted",
    }
    for field, expected in (
        ("message", "hello"),
        ("title", "title"),
    ):
        assert decrypt_field(request[field], settings.e2ee_key) == expected
    assert request["encrypted"] == "1"
    assert "html" not in request
    assert "monospace" not in request


@pytest.mark.parametrize(
    "settings",
    (
        Settings(),
        Settings(app_token=TOKEN, user_key=USER),
        Settings(app_token=TOKEN, user_key=USER, allow_plaintext=True),
        Settings(app_token=TOKEN, user_key=USER, e2ee_key=b"malformed"),
    ),
)
def test_keyless_client_refuses(monkeypatch, settings):

    class NoHttp:
        def __init__(self, *args, **kwargs):
            raise AssertionError("keyless settings must not create an HTTP client")

    monkeypatch.setattr(client_module.httpx, "Client", NoHttp)

    result = send(settings, user=USER, message="must not send")

    assert result.success is False
    assert result.error == "Pushover settings are unusable"


def test_keyless_file_client_refuses_without_file_or_http(monkeypatch):
    filesystem_calls = []
    http_calls = []

    def no_filesystem(*args, **kwargs):
        filesystem_calls.append((args, kwargs))
        raise AssertionError("keyless settings must not inspect files")

    class NoHttp:
        def __init__(self, *args, **kwargs):
            http_calls.append((args, kwargs))
            raise AssertionError("keyless settings must not create an HTTP client")

    monkeypatch.setattr("os.path.getsize", no_filesystem)
    monkeypatch.setattr(builtins, "open", no_filesystem)
    monkeypatch.setattr(client_module.httpx, "Client", NoHttp)

    result = send_with_files(
        Settings(app_token=TOKEN, user_key=USER, allow_plaintext=True),
        user=USER,
        message="must not send",
        files=("/does/not/exist.png",),
    )

    assert result.success is False
    assert result.error == "Pushover settings are unusable"
    assert filesystem_calls == []
    assert http_calls == []


def test_plain_long_message_splits():
    requests = build_requests(
        plain_settings(),
        user=USER,
        message="x" * 2500,
        title="title",
        url="https://example.test",
        url_title="Example",
    )
    assert (
        "".join(
            re.sub(
                r"^\[\d+/\d+\] ",
                "",
                decrypt_field(item["message"], plain_settings().e2ee_key),
            )
            for item in requests
        )
        == "x" * 2500
    )
    assert all(
        decrypt_field(item["title"], plain_settings().e2ee_key) == "title"
        for item in requests
    )
    assert "url" not in requests[0] and "url" not in requests[1]
    assert (
        decrypt_field(requests[-1]["url"], plain_settings().e2ee_key)
        == "https://example.test"
    )


def test_title_cut():
    request = build_requests(
        plain_settings(), user=USER, message="hello", title="x" * 300
    )[0]
    assert len(request["title"]) <= 250
    assert decrypt_field(request["title"], plain_settings().e2ee_key).endswith("...")


def test_explicit_title_overrides_default_and_blank_falls_through():
    settings = plain_settings(default_title="Penny")

    assert (
        decrypt_field(
            build_requests(settings, user=USER, message="hello", title="Report")[0][
                "title"
            ],
            settings.e2ee_key,
        )
        == "Report"
    )
    assert (
        decrypt_field(
            build_requests(settings, user=USER, message="hello")[0]["title"],
            settings.e2ee_key,
        )
        == "Penny"
    )
    assert (
        decrypt_field(
            build_requests(settings, user=USER, message="hello", title="   ")[0][
                "title"
            ],
            settings.e2ee_key,
        )
        == "Penny"
    )


def test_empty_message_refused():
    with pytest.raises(SendRefused):
        build_requests(plain_settings(), user=USER, message="")
    with pytest.raises(SendRefused):
        build_requests(
            plain_settings(),
            user=USER,
            message="",
            attachment=Attachment("a.txt", b"x", "text/plain"),
        )


def test_bad_priority_refused():
    with pytest.raises(SendRefused):
        build_requests(plain_settings(), user=USER, message="hello", priority=2)


def test_unusable_settings_refused():
    settings = settings_from_mapping({"app_token": TOKEN})
    with pytest.raises(SendRefused) as error:
        build_requests(settings, user=USER, message="hello")
    assert TOKEN not in str(error.value)
    assert USER not in str(error.value)


@pytest.mark.parametrize(
    "recipient",
    (
        "",
        USER[:-1],
        USER + "X",
        USER[:-1] + ",",
        USER[:-1] + " ",
        "\u2603" * 30,
        None,
        7,
    ),
)
def test_invalid_final_recipient(recipient, monkeypatch):
    calls = []
    file_calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"status": 1, "request": "abc"})

    def forbidden_file_access(*args, **kwargs):
        file_calls.append((args, kwargs))
        raise AssertionError("invalid recipients must not access files")

    monkeypatch.setattr("builtins.open", forbidden_file_access)
    monkeypatch.setattr("os.path.getsize", forbidden_file_access)
    transport = httpx.MockTransport(handler)

    direct = send(
        plain_settings(),
        user=recipient,
        message="hello",
        transport=transport,
    )
    with_files = send_with_files(
        plain_settings(),
        user=recipient,
        message="hello",
        files=("/does/not/exist.png",),
        transport=transport,
    )

    assert direct.success is False
    assert with_files.success is False
    assert direct.error == "Pushover recipient is invalid"
    assert with_files.error == "Pushover recipient is invalid"
    assert calls == []
    assert file_calls == []
    assert all(value not in repr(direct) for value in (TOKEN, USER))
    assert all(value not in repr(with_files) for value in (TOKEN, USER))


def test_url_limit():
    with pytest.raises(SendRefused):
        build_requests(plain_settings(), user=USER, message="hello", url="x" * 513)


def test_encrypted_fields():
    settings = plain_settings(
        e2ee_key=KEY, device="phone", sound="pushover", priority=1
    )
    request = build_requests(
        settings,
        user=USER,
        message="hello",
        title="Title",
        url="https://example.test",
        url_title="ignored",
    )[0]
    assert request["encrypted"] == "1"
    assert "url_title" not in request
    for field, expected in (
        ("message", "hello"),
        ("title", "Title"),
        ("url", "https://example.test"),
    ):
        assert decrypt_field(request[field], settings.e2ee_key) == expected
    assert request["token"] == TOKEN
    assert request["user"] == USER
    assert request["device"] == "phone"
    assert request["sound"] == "pushover"
    assert request["priority"] == "1"


def test_encrypted_fields_fit():
    settings = plain_settings(e2ee_key=KEY)
    random_message = base64.b64encode(os.urandom(768)).decode()
    for message in (random_message, "\u4e00" * 1024):
        requests = build_requests(settings, user=USER, message=message)
        if message == random_message:
            assert len(requests) > 1
        assert all(len(item["message"]) <= 1024 for item in requests)
        assert (
            "".join(
                re.sub(
                    r"^\[\d+/\d+\] ",
                    "",
                    decrypt_field(item["message"], settings.e2ee_key),
                )
                for item in requests
            )
            == message
        )


def test_encrypted_compressible_message_splits_plaintext():
    settings = plain_settings(e2ee_key=KEY)
    message = "x" * 2048
    requests = build_requests(settings, user=USER, message=message)
    decrypted = [decrypt_field(item["message"], settings.e2ee_key) for item in requests]
    assert len(decrypted) > 1
    assert all(len(part) <= 1024 for part in decrypted)
    assert "".join(re.sub(r"^\[\d+/\d+\] ", "", part) for part in decrypted) == message


@pytest.mark.parametrize("encrypted", (True,))
def test_multipart_reassembly(encrypted):
    settings = plain_settings(e2ee_key=KEY)
    random_text = base64.b64encode(bytes(range(256)) * 5).decode()
    messages = (
        ("a" * 1024, 1),
        ("a" * 1025, 2),
        ("x" * 2500, 3),
        ("x" * 9150, 9),
        ("x" * 9163, 10),
        (random_text, 2),
        (("line\n" * 400) + "end", 2),
        ("word " * 500, 3),
        ("  \u2603\t" + ("\u4e00" * 1100) + "\nend", 2),
        ("single ping", 1),
    )

    for message, expected_count in messages:
        requests = build_requests(settings, user=USER, message=message)
        if isinstance(expected_count, tuple):
            expected_count = expected_count[bool(encrypted)]
        assert len(requests) == expected_count
        assert all(len(request["message"]) <= 1024 for request in requests)
        decoded = [
            decrypt_field(request["message"], settings.e2ee_key)
            if encrypted
            else request["message"]
            for request in requests
        ]
        numbered = []
        for part in decoded:
            match = re.match(r"\[(\d+)/(\d+)\] ", part)
            if match:
                numbered.append(
                    (int(match.group(1)), int(match.group(2)), part[match.end() :])
                )
            else:
                numbered.append((0, 0, part))
        shuffled = list(numbered)
        random.Random(7).shuffle(shuffled)
        if len(shuffled) > 1:
            assert all(total == len(shuffled) for _, total, _ in shuffled)
            shuffled.sort()
            assert [index for index, _, _ in shuffled] == list(
                range(1, len(shuffled) + 1)
            )
        else:
            assert numbered[0][0] == 0
        assert "".join(part for _, _, part in shuffled) == message

    natural = build_requests(
        settings,
        user=USER,
        message=("line\n" * 400) + "end",
    )
    natural_parts = [
        decrypt_field(request["message"], settings.e2ee_key)
        if encrypted
        else request["message"]
        for request in natural
    ]
    assert any(part.endswith("\n") for part in natural_parts[:-1])
    whitespace = build_requests(
        settings,
        user=USER,
        message="word " * 500,
    )
    whitespace_parts = [
        decrypt_field(request["message"], settings.e2ee_key)
        if encrypted
        else request["message"]
        for request in whitespace
    ]
    assert any(part.endswith(" ") for part in whitespace_parts[:-1])


@pytest.mark.parametrize("encrypted", (True,))
def test_early_newline_does_not_create_tiny_part(encrypted):
    settings = plain_settings(e2ee_key=KEY)
    message = "\n" + ("x" * 1024)
    requests = build_requests(settings, user=USER, message=message)
    decoded = [
        decrypt_field(request["message"], settings.e2ee_key)
        if encrypted
        else request["message"]
        for request in requests
    ]
    bodies = [re.sub(r"^\[\d+/\d+\] ", "", part) for part in decoded]

    assert len(requests) == 2
    assert len(bodies[0]) > 900
    assert "".join(bodies) == message


def test_encrypted_sizing_probe_count_is_bounded(monkeypatch):
    calls = 0
    original = client_module.encrypt_field

    def traced(value, key):
        nonlocal calls
        calls += 1
        return original(value, key)

    monkeypatch.setattr(client_module, "encrypt_field", traced)
    message = "".join(chr(0x4000 + (index % 4096)) for index in range(3500))
    requests = build_requests(
        plain_settings(e2ee_key=KEY),
        user=USER,
        message=message,
    )

    assert calls <= len(requests) * 40
    assert all(len(request["message"]) <= 1024 for request in requests)


def test_encrypted_sizing_packs_just_over_boundary_into_two_parts():
    message = base64.b64encode(bytes(range(256)) * 5).decode("ascii")
    requests = build_requests(
        plain_settings(e2ee_key=KEY),
        user=USER,
        message=message,
    )

    assert len(requests) == 2
    assert all(len(request["message"]) <= 1024 for request in requests)
    decrypted = [
        re.sub(
            r"^\[\d+/\d+\] ",
            "",
            decrypt_field(request["message"], bytes.fromhex(KEY)),
        )
        for request in requests
    ]
    assert "".join(decrypted) == message


def test_encrypted_title_fits():
    settings = plain_settings(e2ee_key=KEY)
    title = base64.b64encode(os.urandom(187)).decode()
    request = build_requests(settings, user=USER, message="hello", title=title)[0]
    assert len(request["title"]) <= 250
    decrypted = decrypt_field(request["title"], settings.e2ee_key)
    assert title.startswith(decrypted.rstrip("..."))


def test_omitted_encrypted_title_is_repeated_for_every_part():
    settings = plain_settings(e2ee_key=KEY, default_title="Penny")
    requests = build_requests(settings, user=USER, message="x" * 2500)

    assert len(requests) > 1
    assert [
        decrypt_field(request["title"], settings.e2ee_key) for request in requests
    ] == ["Penny"] * len(requests)

    long_title = "Penny " * 100
    long_settings = plain_settings(e2ee_key=KEY, default_title=long_title)
    long_request = build_requests(long_settings, user=USER, message="hello")[0]
    assert len(long_request["title"]) <= 250
    assert long_title.startswith(
        decrypt_field(long_request["title"], long_settings.e2ee_key).rstrip("...")
    )


def test_encrypted_url_too_long_refused():
    settings = plain_settings(e2ee_key=KEY)
    with pytest.raises(SendRefused):
        build_requests(
            settings,
            user=USER,
            message="hello",
            url=base64.b64encode(os.urandom(384)).decode(),
        )


def test_attachment_with_key_refused():
    with pytest.raises(SendRefused):
        build_requests(
            plain_settings(e2ee_key=KEY),
            user=USER,
            message="hello",
            attachment=Attachment("a", b"x", "text/plain"),
        )


def test_encrypt_failure_sends_nothing(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"status": 1})

    monkeypatch.setattr(
        "pushover_plugin.client.encrypt_field",
        lambda value, key: (_ for _ in ()).throw(RuntimeError("secret body")),
    )
    result = send(
        plain_settings(e2ee_key=KEY),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(handler),
    )
    assert not result.success
    assert not result.retryable
    assert calls == []


def test_success():
    def handler(request):
        assert request.url == httpx.URL(API_URL)
        return httpx.Response(200, json={"status": 1, "request": "abc"})

    result = send(
        plain_settings(),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(handler),
    )
    assert result.success and result.message_id == "abc" and result.status == 200


def test_4xx():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            400, json={"status": 0, "errors": ["user identifier is invalid"]}
        )

    result = send(
        plain_settings(),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(handler),
    )
    assert not result.success
    assert not result.retryable
    assert result.retry_after is None
    assert result.error == "Pushover rejected the request"
    assert len(calls) == 1


def test_429():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"status": 0})

    result = send(
        plain_settings(),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(handler),
    )
    assert not result.success
    assert not result.retryable
    assert "monthly quota" in result.error
    assert len(calls) == 1


def test_5xx():
    result = send(
        plain_settings(),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    assert not result.success
    assert result.retryable
    assert result.retry_after == 5.0


def test_network_error():
    for error in (
        httpx.ConnectError("body AAAAAAAAA BBBBBBBBBB CCCCCCCC"),
        httpx.ReadTimeout("body AAAAAAAAA BBBBBBBBBB CCCCCCCC"),
    ):

        def handler(request, error=error):
            raise error

        result = send(
            plain_settings(),
            user=USER,
            message="hello",
            transport=httpx.MockTransport(handler),
        )
        assert not result.success
        assert result.retryable
        assert result.retry_after == 5.0
        assert result.error.endswith(type(error).__name__)


def test_200_with_status_0():
    result = send(
        plain_settings(),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"status": 0})
        ),
    )
    assert not result.success and not result.retryable


def test_sensitive_data_redacted(caplog):
    caplog.set_level(logging.DEBUG)
    sensitive = (TOKEN, USER, KEY, "C" * 30, "secret body")
    calls = []

    def bad_response(request):
        calls.append(request)
        return httpx.Response(
            400,
            content=("body " + " ".join(sensitive)).encode(),
        )

    result = send(
        plain_settings(e2ee_key=KEY),
        user="C" * 30,
        message="hello",
        transport=httpx.MockTransport(bad_response),
    )
    assert result.error == "Pushover rejected the request"
    assert len(calls) == 1
    assert all(value not in result.error for value in sensitive)
    assert all(value not in repr(result) for value in sensitive)
    assert all(
        value not in record.getMessage()
        for record in caplog.records
        for value in sensitive
    )


def test_sensitive_transport_redaction(caplog):
    caplog.set_level(logging.DEBUG)
    sensitive = (TOKEN, USER, KEY, "C" * 30, "secret body")

    def bad_transport(request):
        raise httpx.ConnectError("body " + " ".join(sensitive), request=request)

    result = send(
        plain_settings(e2ee_key=KEY),
        user="C" * 30,
        message="hello",
        transport=httpx.MockTransport(bad_transport),
    )
    assert result.error == "Pushover network error: ConnectError"
    assert all(value not in result.error for value in sensitive)
    assert all(value not in repr(result) for value in sensitive)
    assert all(
        value not in record.getMessage()
        for record in caplog.records
        for value in sensitive
    )


def test_invalid_crypto_state_sends_nothing(monkeypatch):
    monkeypatch.setattr("pushover_plugin.settings.crypto_available", lambda: False)
    settings = settings_from_mapping(
        {"app_token": TOKEN, "user_key": USER, "e2ee_key": KEY}
    )
    calls = []
    result = send(
        settings,
        user=USER,
        message="hello",
        transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200)
        ),
    )
    assert not result.success
    assert result.error == "Pushover settings are unusable"
    assert not calls


def test_settings_read_failure_sends_nothing(monkeypatch):
    services = FakeServices(
        secrets={"PUSHOVER_APP_TOKEN": TOKEN, "PUSHOVER_USER_KEY": USER},
        profile="lab",
    )

    def fail(name):
        raise RuntimeError("reader failed")

    monkeypatch.setattr(services.secrets, "get", fail)
    settings = load_settings(services, PlatformSettings())
    assert settings.problems == ("Pushover settings could not be read",)
    calls = []
    result = send(
        settings,
        user=USER,
        message="hello",
        transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200)
        ),
    )
    assert result.error == "Pushover settings are unusable"
    assert not calls


@pytest.mark.parametrize(
    "bad_key",
    (
        "a" * 63,
        "a" * 63 + "g",
        "",
        "   ",
    ),
)
def test_invalid_key_state_sends_nothing(bad_key):
    settings = load_settings(
        FakeServices(
            secrets={
                "PUSHOVER_APP_TOKEN": TOKEN,
                "PUSHOVER_USER_KEY": USER,
                "PUSHOVER_E2EE_KEY": bad_key,
            },
            profile="lab",
        ),
        PlatformSettings(),
    )
    calls = []
    result = send(
        settings,
        user=USER,
        message="hello",
        transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200)
        ),
    )
    assert not result.success
    assert result.error == "Pushover settings are unusable"
    assert not calls


def test_invalid_extra_none_sends_nothing():
    settings = load_settings(
        FakeServices(
            secrets={
                "PUSHOVER_APP_TOKEN": TOKEN,
                "PUSHOVER_USER_KEY": USER,
                "PUSHOVER_E2EE_KEY": KEY,
            },
            profile="lab",
        ),
        PlatformSettings(extra={"e2ee_key": None}),
    )
    calls = []
    result = send(
        settings,
        user=USER,
        message="hello",
        transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200)
        ),
    )
    assert not result.success
    assert result.error == "Pushover settings are unusable"
    assert not calls


def test_multipart_stops_on_failure():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200 if len(calls) == 1 else 500,
            json={"status": 1} if len(calls) == 1 else None,
        )

    result = send(
        plain_settings(),
        user=USER,
        message="x" * 2500,
        transport=httpx.MockTransport(handler),
    )
    assert len(calls) == 2
    assert not result.success
    assert not result.retryable
    assert result.error == "Pushover part 2 of 3 failed"
    assert result.delivered_parts == 1
    assert result.total_parts == 3


def test_first_request_timeout_is_not_confirmed_partial():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("timed out", request=request)

    result = send(
        plain_settings(),
        user=USER,
        message="hello",
        transport=httpx.MockTransport(handler),
    )

    assert not result.success
    assert result.delivered_parts == 0
    assert result.total_parts == 0


def test_attachment_multipart():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"status": 1})

    result = send(
        plain_settings(),
        user=USER,
        message="x" * 2500,
        attachment=Attachment("sample.txt", b"contents", "text/plain"),
        transport=httpx.MockTransport(handler),
    )
    assert not result.success
    assert result.error == "Pushover attachments are incompatible with encryption"
    assert calls == []


def test_files_plain_first_image(tmp_path):
    image = tmp_path / "a.png"
    other = tmp_path / "b.pdf"
    image.write_bytes(b"png")
    other.write_bytes(b"pdf")
    calls = []

    result = send_with_files(
        plain_settings(),
        user=USER,
        message="hello",
        files=(str(image), str(other)),
        transport=httpx.MockTransport(
            lambda request: (
                calls.append(request) or httpx.Response(200, json={"status": 1})
            )
        ),
    )
    assert result.success
    assert result.attached is False
    assert result.error == ""
    assert len(calls) == 1
    assert "multipart/form-data" not in calls[0].headers["content-type"]
    assert decrypt_field(
        parse_qs(calls[0].content.decode())["message"][0], plain_settings().e2ee_key
    ).endswith("[2 attachments withheld: not covered by end-to-end encryption]")
    assert result.message_id == ""


def test_files_are_withheld_without_reading():
    calls = []
    result = send_with_files(
        plain_settings(),
        user=USER,
        message="hello",
        files=("/does/not/exist.png",),
        transport=httpx.MockTransport(
            lambda request: (
                calls.append(request) or httpx.Response(200, json={"status": 1})
            )
        ),
    )
    assert result.success
    assert result.message_id == ""
    message = decrypt_field(
        parse_qs(calls[0].content.decode())["message"][0], plain_settings().e2ee_key
    )
    assert message.endswith(
        "[1 attachment withheld: not covered by end-to-end encryption]"
    )
    assert "multipart/form-data" not in calls[0].headers["content-type"]


def test_files_with_key_withheld():
    settings = plain_settings(e2ee_key=KEY)
    calls = []
    result = send_with_files(
        settings,
        user=USER,
        message="hello",
        files=("a.png", "b.pdf"),
        transport=httpx.MockTransport(
            lambda request: (
                calls.append(request) or httpx.Response(200, json={"status": 1})
            )
        ),
    )
    assert result.success
    assert not any(
        "multipart/form-data" in request.headers["content-type"] for request in calls
    )
    decrypted = decrypt_field(
        parse_qs(calls[0].content.decode())["message"][0], settings.e2ee_key
    )
    assert decrypted.endswith(
        "[2 attachments withheld: not covered by end-to-end encryption]"
    )


def test_files_missing_path():
    calls = []
    result = send_with_files(
        plain_settings(),
        user=USER,
        message="hello",
        files=("/does/not/exist.png",),
        transport=httpx.MockTransport(
            lambda request: (
                calls.append(request) or httpx.Response(200, json={"status": 1})
            )
        ),
    )
    assert result.success
    assert len(calls) == 1
    message = decrypt_field(
        parse_qs(calls[0].content.decode())["message"][0], plain_settings().e2ee_key
    )
    assert message.endswith(
        "[1 attachment withheld: not covered by end-to-end encryption]"
    )
