import importlib.util
import sys
from pathlib import Path


def _load_plugin_package():
    root = Path(__file__).resolve().parent.parent
    root_text = str(root)
    sys.path[:] = [entry for entry in sys.path if entry != root_text]
    spec = importlib.util.spec_from_file_location(
        "pushover_plugin",
        root / "__init__.py",
        submodule_search_locations=[root_text],
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules["pushover_plugin"] = package
    spec.loader.exec_module(package)
    sys.modules["__init__"] = package


_load_plugin_package()
tests_dir = str(Path(__file__).resolve().parent)
if tests_dir not in sys.path:
    sys.path.insert(0, tests_dir)
