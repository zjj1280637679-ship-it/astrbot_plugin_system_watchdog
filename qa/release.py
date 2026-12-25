"""Build a reproducible plugin ZIP and test it before publishing to OUTPUT_DIR."""

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check  # noqa: E402

sys.path.pop(0)

DOC_TYPES = {".md", ".svg", ".webp", ".png"}
# Catch common accidental leaks without printing any matching value.
PRIVATE = re.compile(
    rb"(?i)(?:\b[a-z]:[\\/]|file:///|/(?:users|home)/[^/\s]+/|"
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk-|gh[pousr]_|github_pat_)[\w-]{16,}|"
    rb"bearer\s+[\w./+-]{16,}|https?://[^\s/@]+:[^\s/@]+@|"
    rb"(?:api[_-]?key|password|access[_-]?token|secret)[\"']?\s*[:=]\s*[\"']?[\w.-]{8,})"
)


def payload():
    docs = check.ROOT / "docs"
    assert docs.resolve() == docs and docs.is_dir()
    paths = [
        p.relative_to(check.ROOT).as_posix()
        for p in docs.rglob("*")
        if p.suffix.lower() in DOC_TYPES
        and not any(part.startswith(".") for part in p.relative_to(docs).parts)
    ]
    files = {}
    for name in sorted([*check.RUNTIME, *check.PUBLIC, *paths]):
        data = check.read(name)
        if Path(name).suffix.lower() in {".png", ".webp"}:
            # Search readable metadata without treating compressed pixels as paths.
            chunks = re.findall(rb"[\x20-\x7e]{12,}", data)
        else:
            data = data.decode("utf-8").replace("\r\n", "\n").encode("utf-8")
            chunks = [data]
        if PRIVATE.search(name.encode()) or any(map(PRIVATE.search, chunks)):
            raise ValueError("Possible private path or credential in release files")
        files[check.NAME + "/" + name] = data
    return files


def archive(target):
    files = payload()
    with ZipFile(target, "w") as out:
        for name, data in files.items():
            # Fixed timestamps, permissions and ordering, independent of checkout.
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            out.writestr(entry, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    assert target.stat().st_size < 16_000_000, "ZIP must be under 16 MB"
    with ZipFile(target) as out:
        assert out.namelist() == list(files)
        for name, data in files.items():
            assert out.read(name) == data, name
    return hashlib.sha256(target.read_bytes()).hexdigest()


def validate(core, filename):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(check.ROOT / "qa/host_check.py"),
            str(core),
            str(filename),
        ],
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=90,
    )
    trace = [json.loads(row) for row in result.stdout.splitlines() if row.strip()]
    assert trace[0]["source"] == "zip" and trace[-1]["phase"] == "ok"
    assert trace[-1]["network"] is False and trace[-1]["host"] in check.HOSTS
    assert {
        "archive_validated",
        "usage_verified",
        "no_conversation",
        "conversation_created",
        "loaded",
        "reloaded",
        "command",
        "rules_restored",
        "uninstalled",
        "dispatched",
        "identity_checked",
        "automatic_stop",
        "attribution",
        "tool_role",
    } <= {r["phase"] for r in trace}
    assert {r["mode"] for r in trace if r["phase"] == "attribution"} == {
        "active",
        "paused",
        "evicted",
        "ended",
        "pre_upgrade",
    }
    print(result.stdout.strip())
    return trace


def run():
    if len(sys.argv) != 3:
        raise SystemExit("Use python -I -B -X utf8 qa/release.py CORE OUTPUT_DIR")
    core = Path(sys.argv[1]).resolve(strict=True)
    out = Path(sys.argv[2]).resolve()
    cases = check.run()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        filename = Path(temp) / f"{check.NAME}-v{check.VERSION}.zip"
        checksum = archive(filename)
        trace = validate(core, filename)
        report = dict(
            plugin=filename.name,
            sha256=checksum,
            bytes=filename.stat().st_size,
            tests=cases,
            test_failures=0,
            skipped=0,
            host=trace,
        )
        record = Path(temp) / "验收记录.json"
        record.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        filename.replace(out / filename.name)
        record.replace(out / record.name)
    print("SHA256", checksum, filename.name)


if __name__ == "__main__":
    run()
