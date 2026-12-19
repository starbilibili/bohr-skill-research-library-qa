"""Offline package, parity, permission and PDF checks."""

import argparse
import json
import py_compile
import re
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from common import ROOT, extract_pdf, load
from vault_inventory import scan


def pdf(lines, annots=False, encrypted=False, scan_only=False, second=None):
    kinds = ["Highlight", "Underline", "Text", "FreeText"] if annots is True else annots or []
    refs = " ".join("%d 0 R" % (i + 8) for i in range(len(kinds)))
    content = "\n".join("BT /F1 12 Tf %d %d Td (%s) Tj ET" % row for row in lines).encode()
    xmp = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><dc:subject xmlns:dc="http://purl.org/dc/elements/1.1/">XMP subject</dc:subject></x:xmpmeta>'

    def stream(raw, extra=b""):
        return (
            b"<< " + extra + b" /Length " + str(len(raw)).encode() + b" >>\nstream\n" + raw + b"\nendstream"
        )

    objs = [
        b"<< /Type /Catalog /Pages 2 0 R /Metadata 7 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R "
        + (("/Annots [" + refs + "]").encode() if annots else b"")
        + b" >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        stream(zlib.compress(content), b"/Filter /FlateDecode"),
        b"<< /Title (Fixture) /Author (Lin) /CreationDate (D:20230201) >>",
        stream(xmp, b"/Type /Metadata /Subtype /XML"),
    ]
    for i, kind in enumerate(kinds):
        props = "/QuadPoints [49 716 130 716 49 697 130 697]" if kind in ("Highlight", "Underline") else ""
        if kind == "FreeText":
            props = "/DA (/F1 12 Tf 0 g)"
        comment = "" if kind in ("Link", "Popup", "Widget") else "check %d" % i
        objs.append(
            (
                "<< /Type /Annot /Subtype /%s /Rect [49 697 130 716] /C [1 1 0] /Contents (%s) %s >>"
                % (kind, comment, props)
            ).encode()
        )
    if scan_only:
        objs[2] = objs[2].replace(b"/Resources <<", b"/Resources << /XObject << /Im 8 0 R >>")
        objs[4] = stream(b"q 256 0 0 256 0 0 cm /Im Do Q")
        objs.append(
            stream(
                b"\\x7f",
                b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8",
            )
        )
    if second:
        n = str(len(objs) + 1).encode()
        objs[1] = objs[1].replace(b"Count 1", b"Count 2").replace(b"3 0 R]", b"3 0 R " + n + b" 0 R]")
        objs.append(objs[2].replace(b"Contents 5", b"Contents " + str(len(objs) + 2).encode()))
        objs.append(stream(second))
    raw = b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n"
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(raw))
        raw += str(i).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    start = len(raw)
    raw += ("xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)).encode()
    raw += "".join("%010d 00000 n \n" % n for n in offsets).encode()
    return (
        raw
        + (
            "trailer\n<< /Size %d /Root 1 0 R /Info 6 0 R %s >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objs) + 1, "/Encrypt 99 0 R" if encrypted else "", start)
        ).encode()
    )


def ensure(ok, message):
    if not ok:
        raise ValueError(message)


def compliance(root, tmp, strict=False):
    total = count = 0
    secret = (
        r"(?i)(?:gh[pousr]_|sk-|AKIA)[\w-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:api[_-]?key|password|secret|to"
        + r'ken)\s*[:=]\s*["\x27][\w.-]{10,}["\x27]|[\w.-]+@[\w.-]+\.[A-Za-z]{2,}'
    )
    for f in root.rglob("*"):
        ensure(not f.is_symlink() and f.name not in {".git", "__py" + "cache__", ".DS_" + "Store"}, str(f))
        if f.is_dir():
            continue
        ensure(
            f.is_file()
            and (
                f.name == "LICENSE"
                or f.suffix in (".py", ".md", ".txt", ".json", ".yaml", ".yml", ".tex", ".bib", ".csv")
            ),
            str(f),
        )
        data = f.read_bytes()
        text = data.decode("utf8")
        total += len(data)
        count += 1
        ensure(len(data) <= 500000 and b"\0" not in data, "invalid bytes " + str(f))
        ensure(
            not any(
                s in text
                for s in (
                    "/Us" + "ers/",
                    "/ho" + "me/",
                    "C" + ":\\",
                    "__py" + "cache__",
                    ".p" + "yc",
                    ".DS_" + "Store",
                )
            )
            and not re.search(secret, text),
            "sensitive " + str(f),
        )
        if f.suffix == ".py":
            py_compile.compile(str(f), cfile=str(tmp / str(count)), doraise=True)
        if f.suffix in (".json", ".yaml"):
            load(f)
    git = root / "GITHUB_URL.txt"
    ensure(total <= 2000000 and count <= 50, "package limit")
    if strict or git.exists():
        rows = git.read_text("utf8").splitlines()
        if strict:
            ensure(
                len(rows) == 1
                and rows[0] == "https://github.com/starbilibili/bohr-skill-research-library-qa",
                "GitHub URL",
            )
        else:
            ensure(
                1 <= len(rows) <= 2
                and re.fullmatch(r"https://github\.com/[A-Za-z0-9_-]+/[\w.-]+(?:/[\w./%-]*)?", rows[0]),
                "GitHub URL",
            )
            if len(rows) == 2:
                path = Path(rows[1])
                ensure(
                    bool(rows[1])
                    and not path.is_absolute()
                    and ".." not in path.parts
                    and (root / path).exists(),
                    "GitHub path",
                )
    skill_bytes = (root / "SKILL.md").read_bytes()
    skill = skill_bytes.decode("utf8")
    ensure(len(skill_bytes) <= 6800 and len(skill.splitlines()) <= 200, "SKILL.md size/lines")
    ensure(re.match(r"^---\nname: source-linked-research-qa\ndescription: .+\n---\n", skill), "frontmatter")
    for hc_name in ("__init__.py", "bootstrap_skeleton.py", "bounded_io.py", "common_schema.py", "error_accumulator.py", "skill_runner.py"):
        ensure((root / "scripts/harness_core" / hc_name).is_file(), "missing harness_core/" + hc_name)
    ensure((root / "scripts/skill_runner.py").is_file(), "missing scripts/skill_runner.py")
    doc = (root / "SUBMISSION.md").read_text("utf8")
    ensure(re.findall(r"^## (.+)$", doc, re.M) == ["好任务", "好作品", "好效果"], "submission headings")
    ensure(
        load(root / "examples/sample_outputs/expected_result_example.json")["_example_notice"]
        == "ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY",
        "example notice",
    )
    return dict(files=count, bytes=total)


def probes(base, stdlib):
    base.mkdir()
    for name, raw, status in [
        ("clean", pdf([(45, 710, "Optics sample")]), "ok"),
        ("scan", pdf([], scan_only=True), "unextractable_scan_layer"),
        ("locked", pdf([], encrypted=True), "corrupt_or_encrypted"),
        ("clear", pdf([(45, 710, "Readable sample")], encrypted=True), "ok"),
    ]:
        path = base / (name + ".pdf")
        path.write_bytes(raw)
        ensure(extract_pdf(path, stdlib)["status"] == status, name)
    f = base / "hidden.txt"
    f.write_text("private")
    d = base / "restricted"
    d.mkdir()
    try:
        f.chmod(0)
        d.chmod(0)
        blocks = scan(base, set(), [])[2]
        ensure(
            "file_unreadable:hidden.txt" in blocks and "directory_unreadable:restricted" in blocks,
            "permission guard",
        )
    finally:
        d.chmod(0o700)
        f.chmod(0o600)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strict-github", action="store_true")
    p.add_argument("--stdlib-only", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        stats = compliance(ROOT, tmp, a.strict_github)
        results = []
        for pure in [True] if a.stdlib_only else [False, True]:
            probes(tmp / str(pure), pure)
            cmd = [sys.executable, "-B", ROOT / "examples/run_minimal_demo.py"] + (
                ["--stdlib-only"] if pure else []
            )
            results.append(json.loads(subprocess.check_output(cmd, timeout=180)))
        ensure(results[0] == results[-1], "parity")
        print(json.dumps(dict(package=stats, probes="passed", modes=len(results), **results[0])))


if __name__ == "__main__":
    main()
