# Pushover for Hermes Agent

A Hermes Agent plugin that sends notifications to your phone through
[Pushover](https://pushover.net/), with required end-to-end encryption.

It does three things:

- Adds `pushover` as a delivery target for cron jobs, `hermes send` and
  webhook routes.
- Pings you when the agent starts waiting for an approval, an answer or a
  sudo password.
- Pings you when a long turn finishes or fails.

It is send-only. Pushover cannot carry replies, so you answer in the Hermes
session. The plugin gives the model no tool for starting messages on its own,
and it never uses Pushover's emergency priority.

**0.1.0 beta** | [Install](#install-in-a-profile) |
[Set up encryption](#end-to-end-encryption) | [Known limits](#known-limits)

This beta requires Hermes Agent 1.1.1 or newer with the Hermes Python SDK.

## Before you enable it

Encryption is required. Automatic notifications may include prompt and reply
text. Set up `PUSHOVER_E2EE_KEY` before enabling the plugin.

- The plugin sends HTTPS requests to `api.pushover.net`. Even with encryption,
  Pushover receives the application token, destination and delivery options.
- It runs inside Hermes, uses Hermes's scoped credentials and configuration,
  and does not keep a separate credential store. Hermes logs can contain the
  recipient key for cron delivery.
- Attachments are withheld because Pushover's end-to-end encryption does not
  cover files.
- A background worker handles automatic notifications in each Hermes process.
  The plugin runs no shell commands and has no telemetry or self-updater.

## Requirements

- Hermes Agent 1.1.1 or newer with the Python SDK.
- A Pushover account, an application token
  (<https://pushover.net/apps/build>) and your user key.
- The Python packages `httpx` and `cryptography`, available in the Hermes
  environment.

## Install in a profile

Use `hermes-pushover-e2ee` to install from the catalog and `pushover` to
enable the plugin. Use only one adapter for the `pushover` target per profile.

Select the Hermes profile you intend to use before changing its plugins or
credentials. Each profile has its own `config.yaml`, `.env` and plugin
directory; do not copy one profile's Pushover credentials into another
profile, and do not commit either file.

1. Select the profile and put all three required values in that profile's
   `.env`. Hermes activates the platform from these values, so they belong
   here and not in `config.yaml`:

   ```text
   PUSHOVER_APP_TOKEN=<30-character application token>
   PUSHOVER_USER_KEY=<30-character user key>
   PUSHOVER_E2EE_KEY=<64-character hexadecimal encryption key>
   ```

   For a named profile, its home is
   `~/.hermes/profiles/<profile-name>`. The default profile uses `~/.hermes`.
   The following command uses `<profile-name>` as a placeholder:

   ```bash
   hermes profile use <profile-name>
   ```

2. Configure an explicit home channel for implicit deliveries. Set
   `PUSHOVER_HOME_CHANNEL` in the profile `.env`, or configure Hermes's
   `home_channel` block in that profile's `config.yaml`. Bare `pushover`
   targets, cron delivery and automatic pings are skipped without a home
   channel. Explicit `pushover:<user-key>` targets do not need a configured
   home.

3. Verify the key in the Pushover app before enabling the plugin. Without a
   valid key, the plugin refuses to send. See
   [End-to-end encryption](#end-to-end-encryption).

4. Choose one installation method. If your Hermes catalog lists
   `hermes-pushover-e2ee`, install the commit pinned by the catalog:

   ```bash
   hermes plugins install hermes-pushover-e2ee
   ```

   If the entry is unavailable or you want a specific release, install from
   Git instead. Replace `FULL_COMMIT_SHA` with the 40-character commit SHA
   from the [release notes](https://github.com/dotknewt/hermes-pushover-e2ee/releases).

   ```bash
   hermes plugins install https://github.com/dotknewt/hermes-pushover-e2ee --ref FULL_COMMIT_SHA
   ```

   For development, you can link a clean local checkout instead:

   ```bash
   ln -s /path/to/hermes-pushover ~/.hermes/profiles/<profile-name>/plugins/pushover
   ```

   For the default profile, use `~/.hermes/plugins/pushover` instead. The
   checkout directory may be named `hermes-pushover`; the manifest name is
   `pushover`, so that is the plugin directory name.

5. Enable the plugin and check the selected profile's copy:

   ```bash
   hermes plugins enable pushover
   hermes plugins doctor ~/.hermes/profiles/<profile-name>/plugins/pushover
   ```

6. Restart the gateway and any open Hermes session so they load the plugin.
   Then send a first message as described under [First live test](#first-live-test),
   while that same profile is selected.

## Configuration

Configure the application token, user key and encryption key only in the
selected profile's `.env`. For a named profile this is
`~/.hermes/profiles/<profile-name>/.env`; for the default profile it is
`~/.hermes/.env`. The plugin obtains these values through Hermes's secret
service and refuses recognized secret entries in `platforms.pushover.extra`.
Every other setting can instead go under `platforms.pushover.extra` in that
same profile's `config.yaml`, using the name in the second column.

| Variable | `extra` key | Default | Meaning |
|---|---|---|---|
| `PUSHOVER_APP_TOKEN` | not applicable | required | Application API token |
| `PUSHOVER_USER_KEY` | not applicable | required | Your user or group key |
| `PUSHOVER_E2EE_KEY` | not applicable | required | 64 hex characters for end-to-end encryption |
| `PUSHOVER_DEVICE` | `device` | unset | Limit delivery to the named device or devices |
| `PUSHOVER_SOUND` | `sound` | unset | Sound name; unset keeps your default |
| `PUSHOVER_PRIORITY` | `priority` | `0` | -2 to 1, for deliveries and turn results |
| `PUSHOVER_INPUT_PRIORITY` | `input_priority` | `0` | -2 to 1, for pings when the agent waits on you |
| `PUSHOVER_HOME_CHANNEL` | see below | configured home | Recipient for cron jobs and automatic pings; no user-key fallback |
| `PUSHOVER_NOTIFY` | `notify` | `input,turn` | Automatic pings: `input`, `turn`, both, or `none` |
| `PUSHOVER_NOTIFY_PLATFORMS` | `notify_platforms` | `*` | Session platforms that may ping: a comma-separated string, or a YAML list in `extra` |
| `PUSHOVER_INPUT_DELAY_SECONDS` | `input_delay` | `15` | Seconds to wait before a waiting-on-you ping |
| `PUSHOVER_TURN_MIN_SECONDS` | `turn_min_seconds` | `60` | Shortest turn that produces a "finished" ping |
| `PUSHOVER_DEFAULT_TITLE` | `default_title` | profile name or `Hermes` | Title prefix for messages and automatic pings |

Seven rules differ from what you may expect:

- **`extra` wins for non-secret settings.** Most Hermes platforms let an
  environment variable override `config.yaml`. This plugin does the reverse,
  so a non-secret setting in the profile's `extra` cannot be overridden by a
  stray variable.
- **Titles have a profile-aware fallback.** An explicit title supplied to a
  send wins first, then `extra.default_title`, then
  `PUSHOVER_DEFAULT_TITLE`. If none is set, the title falls back to the
  selected profile name and finally `Hermes`. Blank title values fall through
  to the next choice.
- **The home channel follows Hermes, not that rule.** Bare targets and cron
  resolve the home recipient from `PUSHOVER_HOME_CHANNEL` first, then the
  platform's own `home_channel` block in `config.yaml`. The user key alone is
  not a home-channel fallback. If `extra` names a different `home_channel`
  than those, the plugin refuses to send and reports the setting as ambiguous.
- **Secrets are fail-closed.** A missing, empty or malformed encryption key
  blocks sending. A read that raises also blocks delivery. An empty or null
  value for a token, the user key, a priority, a delay or `notify` stops all
  sending until you fix or remove the line. An empty `device` or `sound` means
  unset, and an empty `notify_platforms` means all platforms.
- **Environment-only setup has defaults.** With valid required values in the
  selected profile `.env`, Hermes can enable this platform without a
  `platforms.pushover` YAML section. In that case the home comes from
  `PUSHOVER_HOME_CHANNEL`, notifications default to `input,turn`, and the
  platform filter defaults to all eligible platforms. The platform's `enabled`
  flag is still checked again at dispatch.
- **Discarded YAML can remove YAML-only restrictions.** If Hermes has to
  discard an unreadable or malformed config section, `.env` credentials can
  still provide encrypted delivery, but YAML-only choices such as `enabled`,
  `notify`, `notify_platforms`, `device`, and a YAML home may fall back to
  their environment-only defaults. Losing a YAML-only device preference may
  restore delivery to all trusted devices. Keep restrictions that must survive
  that failure in a working profile configuration and verify the resulting
  policy.
- **`config.yaml` is read again for every message.** A change there takes
  effect at the next send or ping, in every Hermes process. A change to `.env`
  needs a restart of the gateway and open sessions. The one exception is a
  gateway started with its own `--config <file>`: it keeps the values it loaded
  from that file.

A recipient is always a 30-character ASCII alphanumeric Pushover user or group
key. An explicit target such as `pushover:<key>` is sent to that key and does
not require a configured home. A bare `pushover` target, cron delivery and
automatic input or turn pings are implicit home deliveries: they use the
configured home channel, and are skipped without making a request when no home
is configured. The user key is never used as an implicit home fallback.

## What gets delivered

Text longer than 1024 characters is split into several messages. Each part is
prefixed with a one-based label such as `[1/3] `; sort numerically by that
one-based part index and remove the label to reconstruct the original text.
Do not rely on arrival order. Labels count against the 1024-character message
limit, and each part counts against your application's monthly Pushover limit.

Which host route a message takes decides how it reaches the plugin. The plugin's
actual Pushover transport then applies one file rule: it never uploads files.

| Route | Needs a running gateway | Host routing | Pushover file behavior |
|---|---|---|---|
| Automatic pings | No | Plugin client | No files |
| `hermes send`, cron without the gateway | No | Standalone sender | Files are omitted; encrypted text gets a withholding note |
| Cron with the gateway running | Yes | Live adapter | File paths may reach the adapter, but files are omitted and text is encrypted |
| Webhook routes | Yes | Webhook adapter | Text only |

On standalone and live routes, text plus one image uses one encrypted request:
the image is omitted and the encrypted text includes
`[1 attachment withheld: not covered by end-to-end encryption]`.
With several images, one withholding notice is sent and later images are not
attempted. Pushover never uploads the files.

For 400 or 429 responses, Hermes host routing can make another delivery
attempt on some paths. Such duplicate attempts remain encrypted. Check the
phone before making a manual attempt, because a request may already have
arrived.

## End-to-end encryption

With a key set, Pushover's servers receive only ciphertext for the message,
title and URL. Turn it on in this order, before you enable the plugin or
restart Hermes with it:

1. Generate a key:

   ```bash
   openssl rand -hex 32
   ```

2. Enter that key in the Pushover app on each device, as
   <https://pushover.net/api#e2ee> describes.

3. Set `PUSHOVER_E2EE_KEY` to the same 64 hex characters in the selected
   profile's `.env`.

With a valid key set, the plugin fails closed. It never intentionally falls
back to readable text. Because the key is kept out of `config.yaml`, encrypted
delivery can continue when non-secret YAML settings are discarded; repair the
file promptly and verify the policy.

Before upgrading, follow this ordered procedure:

1. Stop the gateway and all Hermes sessions that can send notifications.
2. For every former plaintext-opt-out profile, remove
   `PUSHOVER_ALLOW_PLAINTEXT` and configure the matching
   `PUSHOVER_E2EE_KEY` in that profile's `.env` before restarting. Enter the
   same key in the Pushover app on each receiving device.
3. Move any app token, user key and encryption key from
   `platforms.pushover.extra` to the selected profile's `.env`.
   Existing users who rely on automatic pings, bare `pushover` targets or
   scheduled delivery must also configure a home explicitly with
   `PUSHOVER_HOME_CHANNEL` or `home_channel`; the user key is no longer an
   implicit home fallback.
4. Repair malformed YAML and remove the old secret entries from
   `config.yaml`.
5. Restart all senders and verify encrypted delivery before resuming normal
   use.

With the fail-closed settings above, a legacy key left in a file Hermes cannot
parse refuses delivery rather than creating a plaintext window.

- A malformed or missing key, a secret read that raises, or a missing
  `cryptography` package blocks every send.
- Attachments are not covered by Pushover's scheme, so no file is sent. The
  text ends with a note such as
  `[1 attachment withheld: not covered by end-to-end encryption]`.
- A URL title is dropped, because even an empty encrypted title is longer than
  Pushover's 100-character limit.
- Encrypted text is longer than the original. Deliveries are split into more
  messages as needed; automatic pings are shortened to fit one. Split
  encrypted deliveries use the same labels for reconstruction.

Know the limits of Pushover's scheme, which this plugin does not change: the
same key encrypts and authenticates, there is no replay protection, and the
server can see how long each message is. The application token, user key,
device, sound and priority stay readable, as the API requires.

## Automatic pings

| When | Title | Text |
|---|---|---|
| The agent waits for an approval | `<title> needs approval` | The prompt, with secrets redacted by Hermes |
| The agent asks a question | `<title> has a question` | The question |
| The agent needs a sudo password | `<title> needs your password` | The prompt |
| A turn of at least `turn_min_seconds` finishes | `<title> finished` | The final reply |
| A turn fails | `<title> turn failed` | A fixed sentence |

A waiting-on-you ping is sent only if you have not answered within
`input_delay` seconds. Interrupted turns, subagent turns and cron sessions
never ping; a cron job reports through its own `deliver` setting.

Platform filtering is exact and case-insensitive; it does not alias one
platform name to another. `cron` and `pushover` remain excluded even when the
filter is `*`. Capture the platform identity of the Hermes launch you intend
to use before narrowing this setting.

**Pings can put prompt and reply text on your phone.** The plugin encrypts
those fields before they pass through Pushover's servers. The default
`PUSHOVER_NOTIFY_PLATFORMS=*` also includes chat sessions, so a reply can
appear both in the chat and as a push. The filter matches exact platform
identifiers. Test the filter in your actual session before relying on it.

Every Hermes process that loads the plugin sends its own pings: the gateway,
each CLI or TUI session, and so on. They do not coordinate.

To tune or silence them:

- `notify: input` or `notify: turn` keeps one kind; `none` turns both off.
- Set either delay to `0` to ping without waiting.
- `input_priority: 1` makes waiting-on-you pings bypass quiet hours.

Pings are best effort. At most 50 wait in the queue, and on exit Hermes waits
at most 10 seconds for pings that are due. The profile policy is rechecked
before dispatch. A policy change cannot cancel a request already in flight.

## Logging and privacy

Treat Hermes logs as sensitive. Cron logs can include the delivery
destination, including a Pushover user or group key. Keep profile logs private
and rotate or remove them according to your local policy.

The plugin's own fixed log and error messages do not include message text,
recipient values or secret values. Pushover still sees the readable metadata
required by its API, including the application token, destination, device,
sound and priority.

## First live test

1. Send a message to your home channel and check that it arrives:

   ```bash
   export PUSHOVER_HOME_CHANNEL=your-user-key
   hermes send --to pushover "test"
   ```

   Set `PUSHOVER_HOME_CHANNEL` for bare `pushover` targets and cron routes when
   no `home_channel` is configured; explicit `pushover:<user-key>` targets can
   use the user key alone.

2. Check that the phone shows the decrypted text. Then
   send a message longer than 1024 characters and check that every part
   arrives and decrypts. That shows the app and the plugin agree.

3. Start a Hermes session, ask for something that needs approval, wait past
   the input delay, and check for the "<resolved title> needs approval" ping.

Before you make another attempt after a doubtful send, look at the phone. A
message may have arrived already.

## Verification notes

Earlier manual experience with Pushover on an iPhone is separate from the
automated Hermes SDK tests. It covered encrypted title and preview behavior on
a configured phone; it is not an SDK compatibility or catalog acceptance
claim. The included tests exercise plugin behavior with the Hermes 1.1.1 SDK
and faked HTTP; Hermes 1.1.1 is the tested compatibility point, not the
declared minimum. Private host integration checks are separate.

## When nothing arrives

The plugin's own log lines and errors are fixed texts. They never contain a
setting's value, a recipient or message text.

| Log or error text | Meaning | Fix |
|---|---|---|
| `Pushover settings unusable: PUSHOVER_... is invalid` | A setting is missing, empty or malformed | Correct the named non-secret value in the selected profile `.env` or `extra` |
| `PUSHOVER_E2EE_KEY is required for encrypted Pushover delivery` | No valid encryption key was found | Set a valid key in the selected profile `.env` |
| `PUSHOVER_... must be set in the profile .env, not in config.yaml` | A recognized secret was found in `platforms.pushover.extra` | Move the secret to `.env` and remove it from `config.yaml` |
| `... PUSHOVER_HOME_CHANNEL is ambiguous` | `extra` and Hermes's own resolution name different home recipients | Keep one of them |
| `... PUSHOVER_E2EE_KEY requires installing cryptography` | A key is set but the package is missing | Install `cryptography` in the Hermes environment |
| `... Pushover settings could not be read` | The profile configuration or secrets could not be loaded | Repair the profile files; sending resumes on the next message |
| `Pushover settings are unusable` | A send or ping was refused for a configuration or profile reason | Check each setting against the table and send from the profile that owns the adapter |
| `Pushover rejected the request` | Pushover answered 400 or another 4xx status | Check the token, user key and device name before another attempt |
| `Pushover monthly quota exceeded` | Pushover answered 429 | Wait for the monthly reset and check the phone before sending again |

## Turn it off

Do these in order and stop at the step that is enough:

1. Stop automatic pings and keep deliveries: set `notify: none` under
   `platforms.pushover.extra`. It takes effect at the next ping.
   `PUSHOVER_NOTIFY=none` in `.env` works too, but needs a restart and loses
   to a `notify` key in `extra`.
2. Run `hermes plugins disable pushover`.
3. Remove only the link or copy at the selected profile's
   `plugins/pushover` directory.
4. Restart the gateway and open sessions.

## Known limits

Not verified yet:

- Installation directly from the public Git repository.
- An attachment travelling through a real cron job. The adapter's file
  handling is tested; Hermes's hand-off of cron media to it is not.
- Adapter paths without Hermes's ownership metadata use their explicit
  configuration and therefore do not apply the profile display-name title
  fallback. This is intentional: the plugin does not perform an unguarded
  profile lookup when trustworthy ownership is unavailable.

This plugin does not change Pushover's readable metadata or its encryption
limits. Check the phone before manually repeating a doubtful delivery.

## Development

You need [`uv`](https://docs.astral.sh/uv/). The tests run on the Hermes
interpreter so they can drive real Hermes SDK code; the Hermes installation is
only read.

Build the environment with the commands in
[instructions/dev-tools.instructions.md](instructions/dev-tools.instructions.md),
and rebuild it after a Hermes update. Set `HERMES_SDK_CHECKOUT` to the absolute
path of the Hermes checkout used to build `.venv`; it must contain the synced
Hermes `venv`. Run the public verification from one fail-fast subshell. It
creates a disposable sibling scratch space under the ignored `.tmp` directory,
so the export and its `TMPDIR` are siblings. The destination guard refuses an
existing export. `pipefail` stops the workflow if archive extraction fails,
before any SDK command can run:

```bash
(
  set -euo pipefail
  checkout="$PWD"
  : "${HERMES_SDK_CHECKOUT:?Set HERMES_SDK_CHECKOUT to an absolute Hermes checkout}"
  [[ "$HERMES_SDK_CHECKOUT" = /* ]] || {
    printf 'HERMES_SDK_CHECKOUT must be absolute\n' >&2
    exit 1
  }
  git -C "$checkout" status --short --branch
  mkdir -p "$checkout/.tmp"
  scratch="$(mktemp -d "$checkout/.tmp/public-check.XXXXXX")"
  trap 'rm -rf "$scratch"' EXIT
  export_dir="$scratch/pushover"
  tmpdir="$scratch/tmp"
  home="$scratch/home"
  hermes_home="$scratch/hermes-home"
  runtime="$scratch/runtime"
  mkdir "$tmpdir" "$home" "$hermes_home" "$runtime"
  [[ ! -e "$export_dir" ]] || {
    printf 'refusing existing export: %s\n' "$export_dir" >&2
    exit 1
  }
  mkdir "$export_dir"
  git -C "$checkout" archive --format=tar HEAD -- . \
    ':(exclude)tests/test_host_paths.py' | tar -x -C "$export_dir"
  test ! -e "$export_dir/tests/test_host_paths.py"
  cd "$scratch"

  hermes="$HERMES_SDK_CHECKOUT/venv/bin/hermes"
  python="$checkout/.venv/bin/python"
  test -x "$hermes"
  test -x "$python"
  isolated=(
    env -i
    "HOME=$home"
    "HERMES_HOME=$hermes_home"
    "HERMES_RUNTIME_DIR=$runtime"
    "TMPDIR=$tmpdir"
    "PATH=$HERMES_SDK_CHECKOUT/venv/bin:$checkout/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    "HERMES_SDK_CHECKOUT=$HERMES_SDK_CHECKOUT"
  )
  "${isolated[@]}" "$hermes" plugins validate ./pushover --require-sdk
  "${isolated[@]}" "$hermes" plugins manifest ./pushover --check
  "${isolated[@]}" "$hermes" plugins doctor ./pushover

  "${isolated[@]}" "$python" -m pytest -q -ra ./pushover/tests
)
```

No included test reaches the network. HTTP is faked, and tests use a temporary
Hermes home. The public source export includes the unit, adapter and install
tests but excludes `tests/test_host_paths.py`, which is a private host
integration check. Private integration checks are separate from the included
public test suite.

The code is split so that the rules can be tested without Hermes:

| File | Role |
|---|---|
| `crypto.py` | Key parsing and field encryption |
| `settings.py` | Settings, validation, the one place that reads Hermes configuration |
| `client.py` | Request building, splitting, sending and error classification |
| `notify.py` | Automatic pings: filter, queue and worker thread |
| `adapter.py`, `register.py` | The Hermes platform adapter and plugin registration |

## Reporting

Use the [bug report](https://github.com/dotknewt/hermes-pushover-e2ee/issues/new?template=bug.yml)
or [feature request](https://github.com/dotknewt/hermes-pushover-e2ee/issues/new?template=feature.yml)
form for non-sensitive reports. Read [SECURITY.md](SECURITY.md) before
reporting a vulnerability; use the private route only after the owner enables
and verifies it, and never use a public issue for vulnerability details if the
route is unavailable. Maintainers should follow the [issue tracker
guide](docs/agents/issue-tracker.md).
