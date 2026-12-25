"""Offline repository checks. Run python -I -B -X utf8 qa/check.py."""

import ast
import json
import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "astrbot_plugin_system_watchdog"
VERSION = "0.2.3"
HOSTS = ("4.30.4", "4.30.5")
HOST_RANGE = f">={HOSTS[0]},<={HOSTS[1]}"
MODULES = (
    "__init__.py",
    "agent.py",
    "conditions.py",
    "desk.py",
    "main.py",
    "memory.py",
    "telemetry.py",
    "wakeboard.py",
)
RUNTIME = (*MODULES, "metadata.yaml", "_conf_schema.json")
PUBLIC = ("README.md", "CHANGELOG.md", "LICENSE", "logo.png")


def read(name):
    path = ROOT / name
    assert path.resolve() == path and path.is_file(), name
    return path.read_bytes()


def structure():
    assert set(MODULES) == {p.name for p in ROOT.glob("*.py")}, (
        "Review runtime file list"
    )
    for name in MODULES:
        tree = ast.parse(read(name), filename=name)
        compile(tree, name, "exec")
        if name == "main.py":
            values = {
                target.id: ast.literal_eval(node.value)
                for node in tree.body
                if isinstance(node, ast.Assign)
                for target in node.targets
                if isinstance(target, ast.Name) and target.id in {"NAME", "VERSION"}
            }
            assert values == {"NAME": NAME, "VERSION": VERSION}, values

    # Check simple top-level scalars only. AstrBot parses the full YAML in host_check.
    metadata = read("metadata.yaml").decode("utf-8")
    expected = {"name": NAME, "version": VERSION, "astrbot_version": HOST_RANGE}
    for key, value in expected.items():
        found = re.findall(rf"^{key}:[ \t]*(.+)$", metadata, re.MULTILINE)
        assert len(found) == 1 and found[0].strip().strip("\"'") == value, key
    schema = json.loads(read("_conf_schema.json"))
    assert schema["wake_provider_id"]["default"] == ""
    assert schema["sessions"]["default"] == []
    for name in PUBLIC:
        assert read(name), name
    assert read("logo.png").startswith(b"\x89PNG\r\n\x1a\n")


def tests():
    # Bind imports to this checkout even under an arbitrary repository directory.
    package = types.ModuleType(NAME)
    package.__path__ = [str(ROOT)]
    sys.modules[NAME] = package
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner().run(suite)
    if not result.wasSuccessful() or result.skipped or result.testsRun < 98:
        raise SystemExit("Offline tests incomplete")
    return result.testsRun


def run():
    if not (
        __debug__
        and sys.flags.isolated
        and sys.dont_write_bytecode
        and sys.flags.utf8_mode
    ):
        raise SystemExit(__doc__)
    structure()
    return tests()


if __name__ == "__main__":
    run()
