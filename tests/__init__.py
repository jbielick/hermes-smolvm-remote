"""Prepares Hermes and makes the plugin importable as `smolvm_remote`, whatever this repository's directory is called."""

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

# Before anything imports Hermes, so that no test touches the real one
os.environ["HERMES_HOME"] = tempfile.mkdtemp()
os.environ["HERMES_EXEC_ASK"] = "1"

_root = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "smolvm_remote", _root / "__init__.py", submodule_search_locations=[str(_root)])
sys.modules["smolvm_remote"] = _module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
