"""The unified package exposes a Python SDK entry point, not legacy registration."""

import importlib.util
from pathlib import Path

from hermes_sdk import Plugin


def test_package_exports_sdk_plugin_without_legacy_registration():
    entrypoint = Path(__file__).resolve().parents[1] / "__init__.py"
    spec = importlib.util.spec_from_file_location("newswire_entrypoint", entrypoint)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert isinstance(getattr(module, "plugin", None), Plugin)
    assert not hasattr(module, "register")
