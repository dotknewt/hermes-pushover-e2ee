import shutil
from pathlib import Path

import hermes_cli.plugins_cmd_install as installer
import hermes_cli.plugins_transaction as transaction


def test_manifest_install_name(monkeypatch, tmp_path):
    home = tmp_path / "hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    repository = Path(__file__).resolve().parent.parent
    clone_calls = []

    def fake_clone(
        target,
        git_url,
        requested_revision,
        inspected_sha,
        subdir,
        *,
        catalog_pin,
    ):
        clone_calls.append((git_url, subdir))
        target.mkdir(parents=True)
        shutil.copy2(repository / "plugin.yaml", target / "plugin.yaml")
        (target / "__init__.py").write_text("")
        return "a" * 40

    def fake_publish(staged, target, old_metadata, new_metadata, **kwargs):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staged, target)

    monkeypatch.setattr(installer, "_clone_at_reviewed_commit", fake_clone)
    monkeypatch.setattr(transaction, "publish_plugin", fake_publish)

    target, manifest, plugin_name = installer._install_plugin_core(
        "https://github.com/dotknewt/hermes-pushover-e2ee.git",
        force=False,
        python_deps=False,
        allow_removed=True,
    )

    assert clone_calls == [
        ("https://github.com/dotknewt/hermes-pushover-e2ee.git", None)
    ]
    assert manifest["name"] == "pushover"
    assert plugin_name == "pushover"
    assert target == home / "plugins" / "pushover"
    assert target.is_dir()
