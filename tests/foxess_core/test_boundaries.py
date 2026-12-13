"""Keep the protocol package independent of Home Assistant."""

import ast
from pathlib import Path


def test_core_does_not_import_home_assistant() -> None:
    core = (
        Path(__file__).resolve().parents[2]
        / "custom_components"
        / "foxess_local"
        / "foxess_core"
    )
    for source in core.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Import):
                assert all(
                    item.name.split(".")[0] != "homeassistant" for item in node.names
                ), source
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "homeassistant", source
