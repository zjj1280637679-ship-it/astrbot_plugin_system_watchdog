"""Check the distribution and its user-facing examples, offline with Python 3.12."""

import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check  # noqa: E402
import release  # noqa: E402

sys.path.pop(0)


def verify_links():
    md_files = sorted(check.ROOT.glob("*.md")) + sorted(
        (check.ROOT / "docs").glob("*.md")
    )
    for f in md_files:
        body = f.read_text(encoding="utf-8")
        for url in re.findall(r"!?\[[^][]*\]\(([^)]+)\)", body):
            if url.startswith("https://"):
                continue
            name, _, fragment = url.partition("#")
            path = (f.parent / name).resolve() if name else f.resolve()
            assert path.is_relative_to(check.ROOT) and path.is_file(), (f.name, url)
            if fragment:
                contents = path.read_text(encoding="utf-8")
                headings = re.findall(r"^#+ (.+)$", contents, re.M)
                assert f'id="{fragment}"' in contents or fragment in headings, url
    for f in (check.ROOT / "docs/images").glob("*.svg"):
        root = ET.parse(f).getroot()
        assert root.tag == "{http://www.w3.org/2000/svg}svg"
        assert not any(x.tag.endswith(("script", "foreignObject")) for x in root.iter())


def check_examples():
    # Import the checkout under a local alias without importing the AstrBot adapter.
    import types

    pkg = types.ModuleType(check.NAME)
    pkg.__path__ = [str(check.ROOT)]
    sys.modules[check.NAME] = pkg
    from astrbot_plugin_system_watchdog.wakeboard import Board

    guide = check.read("docs/guide.md").decode()
    demo = check.read("README.md").decode()
    board = Board()
    for body, expected in [(demo, [True]), (guide, [True, False, True, False])]:
        results = []
        for sample, condition in re.findall(
            r"^/syswatch 试算 (\{.*\}) \| (.*)$", body, re.M
        ):
            result = board.apply(
                dict(op="test", event=json.loads(sample), condition=condition), 1
            )
            results.append(result["matched"])
        assert results == expected, results
    assert not board.dump()
    rule = next(
        item
        for item in (
            json.loads(row) for row in re.findall(r"^/syswatch 设置 (.*)$", guide, re.M)
        )
        if item["name"] == "临时慢响应"
    )
    board.apply(rule, 10)
    for now, ms, hit in [
        (11, 6100, True),
        (71, 8000, False),
        (131, 2000, False),
        (811, 7500, False),
    ]:
        event = dict(kind="response", elapsed_ms=ms, success=True)
        assert bool(board.match(event, now)) is hit, ms
        if ms == 2000:
            assert not board.dump()


def main():
    if not __debug__:
        raise SystemExit("Checks require assertions")
    check.structure()
    ref = os.environ.get("GITHUB_REF", "")
    if ref.startswith("refs/tags/"):
        assert ref == "refs/tags/v" + check.VERSION, ref
    assert struct.unpack(">II", check.read("logo.png")[16:24]) == (256, 256)
    metadata = check.read("metadata.yaml").decode()
    owner = re.search(r"^author: (\S+)$", metadata, re.M).group(1)
    assert f"repo: https://github.com/{owner}/{check.NAME}\n" in metadata
    for key in ("desc", "short_desc", "display_name", "category"):
        assert re.search(rf"^{key}: \S", metadata, re.M), key
    assert ("## " + check.VERSION) in check.read("CHANGELOG.md").decode()
    assert f"{check.NAME}-v{check.VERSION}.zip" in check.read("README.md").decode()
    schema = json.loads(check.read("_conf_schema.json"))
    assert schema["sessions"]["_special"] == "umo"
    assert schema["wake_provider_id"]["_special"] == "select_provider"
    verify_links()
    check_examples()
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / "plugin.zip"
        sha = release.archive(archive)
        assert sha == release.archive(archive)
        print("Documentation and distribution OK", archive.stat().st_size, sha)


if __name__ == "__main__":
    main()
