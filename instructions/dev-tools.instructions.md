# Development tools

Set `HERMES_SDK_CHECKOUT` to a Hermes checkout that contains `hermes_sdk` and
has a `venv` synced with `uv sync --frozen --no-dev`, then create the local
test environment:

```bash
uv venv --python "$HERMES_SDK_CHECKOUT/venv/bin/python" .venv
uv pip install --python .venv/bin/python 'pytest>=8,<10'
site="$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
bundle_site="$("$HERMES_SDK_CHECKOUT/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
printf '%s\n%s\n' "$bundle_site" "$HERMES_SDK_CHECKOUT" > "$site/hermes-sdk.pth"
```

Verify the local environment:

```bash
.venv/bin/python -c 'import httpx, cryptography, pytest, hermes_sdk; print(hermes_sdk.API_VERSION)'
```

Expected output: `0.1.0-beta`.
