import threading

from hermes_sdk import Plugin, input, turn
from hermes_sdk.platform import Platform, PlatformTraits, SendPolicy
from hermes_sdk.services import SetupContext

from . import client
from .adapter import (
    available,
    configured,
    create,
    parse_target,
    standalone_send,
)
from .notify import Notifier
from .settings import load_settings


plugin = Plugin()
_notifiers = {}
_notifier_lock = threading.Lock()


plugin.platform(
    Platform(
        name="pushover",
        label="Pushover",
        available=available,
        create=create,
        configured=configured,
        home_channel_env="PUSHOVER_HOME_CHANNEL",
        standalone_send=standalone_send,
        parse_target=parse_target,
        send_policy=SendPolicy(
            all_sends=True, media=True, captionable=True, max_length=0
        ),
        traits=PlatformTraits(
            splits_long_messages=True,
            max_message_length=0,
            pii_safe=True,
            display_tier="minimal",
            supports_message_editing=False,
            platform_hint=(
                "Pushover is a one-way push channel limited to short plain text. "
                "Keep messages concise and do not expect replies."
            ),
        ),
    )
)


@plugin.setup
def _setup(ctx: SetupContext):
    notifier = Notifier(load_settings=load_settings, send=client.send)
    profile = ctx.services.profile
    with _notifier_lock:
        _notifiers[profile] = notifier

    def cleanup():
        notifier.close()
        with _notifier_lock:
            if _notifiers.get(profile) is notifier:
                _notifiers.pop(profile, None)

    ctx.on_cleanup(cleanup)


def _for_context(ctx):
    with _notifier_lock:
        return _notifiers.get(ctx.services.profile)


@plugin.on(input.requested)
def _on_input_requested(ctx, event):
    notifier = _for_context(ctx)
    if notifier is not None:
        notifier.on_input_requested(ctx.services, event)


@plugin.on(input.resolved)
def _on_input_resolved(ctx, event):
    notifier = _for_context(ctx)
    if notifier is not None:
        notifier.on_input_resolved(ctx.services, event)


@plugin.on(turn.before_start)
def _on_turn_start(ctx, event):
    notifier = _for_context(ctx)
    if notifier is not None:
        notifier.on_turn_start(ctx.services, event)


@plugin.on(turn.reply_ready)
def _on_turn_reply(ctx, event):
    notifier = _for_context(ctx)
    if notifier is not None:
        notifier.on_turn_reply(ctx.services, event)


@plugin.on(turn.end)
def _on_turn_end(ctx, event):
    notifier = _for_context(ctx)
    if notifier is not None:
        notifier.on_turn_end(ctx.services, event)
