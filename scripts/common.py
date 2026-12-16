"""Local parsers and shared I/O. All positions refer to the input, never a renamed copy."""

import base64
import copy
import csv
import hashlib
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import Path

VERSION = "1.0"
ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hashfile(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def uid(*values):
    return digest(json.dumps(values, ensure_ascii=False, sort_keys=True).encode())[:20]


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def load(path):
    return json.loads(Path(path).read_text("utf-8-sig"))


def write(path, obj):
    path = Path(path)
    if isinstance(obj, bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as f:
            f.write(obj)
        try:
            os.chmod(f.name, 0o644)
        except OSError:
            pass
        os.replace(f.name, path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
    ) as f:
        f.write(obj if isinstance(obj, str) else dump(obj))
    try:
        os.chmod(f.name, 0o644)
    except OSError:
        pass
    os.replace(f.name, path)


def yaml(text):
    """Indentation maps/sequences, scalar values and JSON flow syntax. No evaluation."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    rows = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s in ("---", "..."):
            continue
        n = len(line) - len(line.lstrip())
        if s.startswith("- ") and re.match(r'[^{}"\[\]]+:(?: |$)', s[2:]):
            rows.append((n, "-"))
            n, s = n + 2, s[2:]
        rows.append((n, s))

    def scalar(s):
        try:
            return json.loads(s)
        except ValueError:
            if s.startswith("[") and s.endswith("]"):
                return [scalar(a.strip()) for a in s[1:-1].split(",") if a.strip()]
            return s.strip("'")

    def sequence(i):
        return rows[i][1] == "-" or rows[i][1].startswith("- ")

    def block(i, depth, indentless=False):
        seq = sequence(i)
        out = [] if seq else {}
        while i < len(rows) and rows[i][0] == depth:
            if indentless and not sequence(i):
                break
            s = rows[i][1]
            i += 1
            if seq:
                if not s.startswith("-"):
                    raise ValueError("mixed YAML block")
                value = s[1:].strip()
            else:
                match = re.match(r"""("[^"]*"|'[^']*'|[^:]+)(:)(.*)""", s)
                key, sep, value = match.groups() if match else ("", "", "")
                if not sep:
                    raise ValueError("unsupported YAML")
                key, value = key.strip(" \"'"), value.strip()
            if not value and not seq and i < len(rows) and rows[i][0] == depth and sequence(i):
                value, i = block(i, depth, True)
            elif not value and i < len(rows) and rows[i][0] > depth:
                value, i = block(i, rows[i][0])
            else:
                value = scalar(value)
            if seq:
                out.append(value)
            else:
                out[key] = value
        return out, i

    if not rows:
        return {}
    result, end = block(0, rows[0][0])
    if end != len(rows):
        raise ValueError("YAML indentation")
    return result


def mark(kind, quote="", comment="", color=None, tags=None, confidence="high", **anchor):
    return dict(
        type=kind,
        quote=str(quote or "").strip(),
        comment=str(comment or "").strip(),
        color=color,
        tags=tags or [],
        confidence=confidence,
        anchor=anchor,
    )


def identifiers(text, meta):
    front = re.split(
        r"(?im)(?:^|\f)\s*(?:\d+\.?\s*)?(?:[# ]*(?:references\b|参考文献|bibliography\b|works cited))", text
    )[0]
    for field, pattern in [
        ("doi", r"\b(10\.\d{4,9}/[-._;()/:A-Z0-9]+)"),
        ("arxiv", r"\barxiv\s*:?\s*(\d{4}\.\d{4,5}(?:v\d+)?|[a-z.-]+/\d{7}(?:v\d+)?)"),
    ]:
        hit = re.search(pattern, front, re.I)
        if hit and not meta.get(field):
            meta[field] = hit[1].rstrip(".,;)")


def local(tag):
    return tag.split("}")[-1]


def xmlmeta(root):
    meta = {}
    for el in root.iter():
        key = local(el.tag).lower()
        key = {
            "creator": "author",
            "creators": "author",
            "date": "date",
            "creationdate": "created",
            "publicationyear": "year",
            "identifier": "identifier",
            "subject": "subject",
        }.get(key, key)
        if key in (
            "title",
            "author",
            "year",
            "doi",
            "created",
            "date",
            "subject",
            "identifier",
            "keywords",
            "publisher",
        ):
            value = " ".join(" ".join(el.itertext()).split())
            if value:
                meta.setdefault(key, value)
    identifiers(meta.get("identifier", ""), meta)
    return meta


def pdfstr(b):
    if not isinstance(b, bytes):
        return str(b or "")
    if b.startswith((b"\xfe\xff", b"\xff\xfe")):
        return b.decode("utf-16", "replace")
    try:
        return b.decode()
    except UnicodeError:
        return b.decode("cp1252", "replace")


LEX = re.compile(rb"%[^\r\n]*|<<|>>|<[a-fA-F0-9\s]*>|\[|\]|\(|/?[^\s<>\[\]()%/]+")
REF = re.compile(rb"(\d+)\s+\d+\s+R\b")


def pdf_tokens(data):
    i = 0
    while True:
        m = LEX.search(data, i)
        if not m:
            return
        t, i = m[0], m.end()
        if t.startswith(b"%"):
            continue
        if t == b"(":
            depth, buf = 1, bytearray()
            while i < len(data) and depth:
                c = data[i : i + 1]
                i += 1
                if c == b"\\":
                    octal = re.match(rb"[0-7]{1,3}", data[i : i + 3])
                    if octal:
                        buf.append(int(octal[0], 8) % 256)
                        i += len(octal[0])
                        continue
                    c = data[i : i + 1]
                    i += 1
                    if c in (b"\r", b"\n"):
                        i += int(c == b"\r" and data[i : i + 1] == b"\n")
                        continue
                    c = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}.get(c, c)
                else:
                    depth += (c == b"(") - (c == b")")
                if depth:
                    buf.extend(c)
            yield bytes(buf)
        elif t.startswith(b"<") and t != b"<<":
            h = b"".join(t[1:-1].split())
            yield bytes.fromhex((h + b"0" * (len(h) % 2)).decode())
        elif re.fullmatch(rb"[+-]?(?:\d+\.?\d*|\.\d+)", t):
            ref = REF.match(data, m.start())
            if ref:
                yield (int(t),)
                i = ref.end()
            else:
                yield float(t) if b"." in t else int(t)
        else:
            yield t.decode("latin1")


def values(stream):
    for t in stream:
        if t in ("]", ">>"):
            return
        if t in ("[", "<<"):
            a = list(values(stream))
            yield a if t == "[" else dict(zip(a[::2], a[1::2]))
        else:
            yield t


def pdf_lines(stream, maps):
    x = y = ox = oy = leading = 0
    sx = sy = 1
    size, font, stack, spans = 12, "", [], []
    ctm = (1, 0, 0, 1, 0, 0)
    saved = []

    def point(x, y):
        a, b, c, d, e, f = ctm
        return a * x + c * y + e, b * x + d * y + f

    for op in values(pdf_tokens(stream)):
        if not isinstance(op, str) or op.startswith("/"):
            stack.append(op)
            continue
        args, stack = stack, []
        if op == "q":
            saved.append(ctm)
        elif op == "Q" and saved:
            ctm = saved.pop()
        elif op == "cm" and len(args) >= 6:
            a, b, c, d, e, f = args[-6:]
            A, B, C, D, _, _ = ctm
            ctm = (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, *point(e, f))
        elif op == "BT":
            x = y = ox = oy = 0
            sx = sy = 1
        elif op == "Tf":
            font, size = args[-2:]
        elif op == "Tm":
            sx, sy = args[-6], args[-3]
            x, y = ox, oy = args[-2:]
        elif op in ("Td", "TD"):
            if op == "TD":
                leading = -args[-1]
            x = ox = ox + sx * args[-2]
            y = oy = oy + sy * args[-1]
        elif op == "TL":
            leading = args[-1]
        elif op in ("T*", "'", '"', "Tj", "TJ"):
            if op in ("T*", "'", '"'):
                x = ox
                y = oy = oy - sy * leading
            if op == "T*":
                continue
            cmap = maps.get(font, {})

            def decode(raw):
                if not cmap:
                    return pdfstr(raw)
                n = len(next(iter(cmap)))
                return "".join(cmap.get(raw[i : i + n], "�") for i in range(0, len(raw), n))

            s = "".join(
                decode(v) if isinstance(v, bytes) else (" " if v < -120 else "")
                for v in (args[-1] if op == "TJ" else [args[-1]])
            )
            width = sx * size * sum(1 if ord(c) > 255 else 0.5 for c in s)
            X, Y = point(x, y)
            if s.strip():
                spans.append((X, Y, s, abs(point(x + width, y)[0] - X), abs(sy * size * ctm[3])))
            x += width
    return spans


def ordered(spans, width):
    rows = sorted(spans, key=lambda s: (-round(s[1], 1), s[0]))
    left = [s for s in rows if s[0] < width * 0.45 and s[0] + s[3] <= width * 0.54]
    right = [s for s in rows if s[0] >= width * 0.48]
    if min(len(left), len(right)) >= 2 and max(min(s[1] for s in col) for col in (left, right)) <= min(
        max(s[1] for s in col) for col in (left, right)
    ):
        top = max(s[1] for s in right)
        return (
            [s for s in rows if s[1] > top]
            + [s for s in left if s[1] <= top]
            + [s for s in right]
            + [s for s in rows if s not in left + right and s[1] <= top]
        ), True
    return rows, False


def cmap_for(data):
    out = {}
    for kind, block in re.findall(rb"beginbf(char|range)(.*?)endbf\1", data, re.S):
        entries = values(pdf_tokens(block))
        for first in entries:
            last = first if kind == b"char" else next(entries)
            dest = next(entries)
            start = int.from_bytes(first, "big")
            count = min(65536, int.from_bytes(last, "big") - start + 1)
            for j in range(count):
                key = (start + j).to_bytes(len(first), "big")
                if isinstance(dest, list):
                    value = dest[j]
                else:
                    value = (int.from_bytes(dest, "big") + j).to_bytes(len(dest), "big")
                out[key] = value.decode("utf-16-be", "replace")
    return out


TEXT_MARKS = ("highlight", "underline", "strikeout", "squiggly")


def pdf_boxes(rect, quads):
    boxes = []
    for i in range(0, len(quads) - 7, 8):
        xx, yy = quads[i : i + 8 : 2], quads[i + 1 : i + 8 : 2]
        boxes.append([min(xx), min(yy), max(xx), max(yy)])
    return boxes or ([rect] if len(rect) == 4 else [])


def parse_pdf(data, path, stdlib):
    if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-2048:]:
        raise ValueError("truncated_pdf")
    objects, streams, issues = {}, {}, []

    def resolve(obj):
        return objects.get(obj[0]) if isinstance(obj, tuple) else obj

    def dictionary(ref):
        obj = resolve(ref)
        return obj if isinstance(obj, dict) else {}

    def numbers(ref):
        seq = resolve(ref)
        if not isinstance(seq, list):
            return []
        try:
            vals = [float(resolve(v)) for v in seq]
            return [int(v) if v.is_integer() else v for v in vals] if all(map(math.isfinite, vals)) else []
        except (TypeError, ValueError, OverflowError):
            return []

    for m in re.finditer(rb"(?s)(\d+)\s+\d+\s+obj\b(.*?)endobj", data):
        num = int(m[1])
        parts = re.split(rb"\bstream\r?\n|\bstream\r", m[2], 1)
        obj = next(values(pdf_tokens(parts[0])), None)
        objects[num] = obj
        if len(parts) > 1:
            raw = parts[1].rsplit(b"endstream", 1)[0]
            filters = obj.get("/Filter", []) if isinstance(obj, dict) else []
            if isinstance(filters, str):
                filters = [filters]
            if isinstance(obj, dict) and obj.get("/Subtype") == "/Image":
                continue
            try:
                for filt in filters:
                    if filt in ("/ASCII85Decode", "/A85"):
                        raw = base64.a85decode(raw.strip(), adobe=True)
                    elif filt in ("/ASCIIHexDecode", "/AHx"):
                        raw = bytes.fromhex(raw.strip().rstrip(b">").decode("ascii"))
                    elif filt in ("/FlateDecode", "/Fl"):
                        raw = zlib.decompress(raw)
                    else:
                        raise ValueError("unsupported PDF filter")
            except (ValueError, zlib.error):
                issues.append("stream_decode_error")
                continue
            streams[num] = raw
            if isinstance(obj, dict) and obj.get("/Type") == "/ObjStm":
                try:
                    first = int(obj["/First"])
                    idx = list(map(int, raw[:first].split()))
                    if not 0 < first < len(raw) or not idx or len(idx) % 2:
                        raise ValueError("invalid index")
                    for k, off in zip(idx[::2], idx[1::2]):
                        if not 0 <= off < len(raw) - first:
                            raise ValueError("invalid offset")
                        objects[k] = next(values(pdf_tokens(raw[first + off :])))
                except (KeyError, ValueError, TypeError, OverflowError, StopIteration, RecursionError):
                    issues.append("invalid_object_stream")
    meta, marks, pages, columns = {}, [], [], []
    xmp = {}
    for k, d in objects.items():
        if not isinstance(d, dict):
            continue
        if d.get("/Type") == "/Metadata" and k in streams:
            try:
                xmp.update(xmlmeta(ET.fromstring(streams[k])))
            except ET.ParseError:
                issues.append("invalid_xmp")
    for i in re.findall(rb"/Info\s+(\d+)\s+\d+\s+R", data):
        d = dictionary((int(i),))
        for key in ["Title", "Author", "Subject", "Keywords", "CreationDate", "DOI", "ModDate"]:
            if d.get("/" + key):
                meta[key.lower()] = pdfstr(resolve(d["/" + key]))
    if xmp:
        meta["xmp"] = xmp
        for k, v in xmp.items():
            meta.setdefault(k, v)
    tree, seen = [], set()

    def descend(node, inherited):
        d = resolve(node)
        if not isinstance(d, dict) or id(d) in seen:
            return
        seen.add(id(d))
        params = {**inherited, **{k: d[k] for k in ["/MediaBox", "/Resources", "/Rotate"] if k in d}}
        if d.get("/Type") == "/Page":
            tree.append({**params, **d})
        for child in resolve(d.get("/Kids")) or []:
            descend(child, params)

    for d in objects.values():
        if isinstance(d, dict) and d.get("/Type") == "/Catalog":
            descend(d.get("/Pages"), {})
    if not tree:
        tree = [d for d in objects.values() if isinstance(d, dict) and d.get("/Type") == "/Page"]
        issues.append("page_order_unverified")
    if not tree:
        raise ValueError("no_page_tree")
    has_content = False
    for p, d in enumerate(tree, 1):
        media = numbers(d.get("/MediaBox"))
        if len(media) != 4:
            media = [0, 0, 612, 792]
        contents = d.get("/Contents")
        refs = resolve(contents) if isinstance(resolve(contents), list) else [contents]
        spans, maps = [], {}
        resources = dictionary(d.get("/Resources"))
        for name, ref in dictionary(resources.get("/Font")).items():
            font = dictionary(ref)
            to = font.get("/ToUnicode")
            if isinstance(to, tuple):
                try:
                    maps[name] = cmap_for(streams[to[0]])
                except Exception:
                    issues.append("unsupported_cmap")
            elif font.get("/Subtype") == "/Type0":
                issues.append("missing_cmap")
        for ref in refs:
            if isinstance(ref, tuple):
                try:
                    has_content |= bool(streams[ref[0]].strip())
                    spans.extend(pdf_lines(streams[ref[0]], maps))
                except Exception:
                    issues.append("unsupported_page_stream")
        rows, two = ordered(spans, media[2] - media[0])
        if two:
            columns.append(p)
        pages.append("\n".join(s[2] for s in rows))
        for index, ref in enumerate(resolve(d.get("/Annots")) or []):
            a = resolve(ref)
            if not isinstance(a, dict):
                issues.append("missing_annotation_object")
                continue
            subtype = a.get("/Subtype", "/Other")[1:]
            rect = numbers(a.get("/Rect"))
            if len(rect) == 4:
                x0, y0, x1, y1 = rect
                rect = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            quads = numbers(a.get("/QuadPoints"))
            boxes = pdf_boxes(rect, quads)
            selected = []
            for x, y, s, w, h in rows if subtype.lower() in TEXT_MARKS else ():
                for l, b, r, t in boxes:
                    if b - 1 <= y + 0.3 * h <= t + 1 and x < r and x + w > l and w:
                        lo, hi = round((l - x) * len(s) / w), round((r - x) * len(s) / w)
                        selected.append(s[max(0, lo) : max(0, hi)])
                        break
            quote = " ".join(selected)
            ann = mark(
                subtype.lower(),
                quote,
                pdfstr(resolve(a.get("/Contents"))),
                resolve(a.get("/C")),
                confidence="medium" if quote.strip() and "�" not in quote else "low",
                page=p,
                rect=rect,
                quad_points=quads,
                native_id=pdfstr(a.get("/NM")) or str(ref[0] if isinstance(ref, tuple) else index),
                ink_list=resolve(a.get("/InkList")),
                rotation=d.get("/Rotate", 0),
                media_box=media,
                coordinate_system="PDF user space",
            )
            if (
                subtype in ("Link", "Popup", "Widget")
                and not ann["quote"]
                and not ann["comment"]
                and not ann["anchor"]["ink_list"]
            ):
                meta["skipped_non_reading_annots"] = meta.get("skipped_non_reading_annots", 0) + 1
                continue
            ann.update(author=pdfstr(a.get("/T")), date=pdfstr(a.get("/M")), subtype=subtype)
            marks.append(ann)
    backend = "stdlib"
    identifiers("\n".join(pages[:2]), meta)
    return dict(
        text="\f".join(pages),
        annotations=marks,
        metadata=meta,
        issues=sorted(set(issues)),
        two_column_pages=columns,
        backend=backend,
        empty_pages=[i for i, s in enumerate(pages, 1) if not s.strip()],
    )


def attr(el, name):
    return next((v for k, v in el.attrib.items() if local(k) == name), "")


def paragraph_content(node):
    # Nested paragraphs have their own paragraph numbers and runs.
    for child in node:
        if local(child.tag) != "p":
            yield child
            yield from paragraph_content(child)


def docx(data):
    notes, comments, meta, lines, active = [], {}, {}, [], {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if "docProps/core.xml" in z.namelist():
            meta = xmlmeta(ET.fromstring(z.read("docProps/core.xml")))
        if "word/comments.xml" in z.namelist():
            for c in ET.fromstring(z.read("word/comments.xml")):
                comments[attr(c, "id")] = ("".join(c.itertext()).strip(), attr(c, "author"), attr(c, "date"))
        root = ET.fromstring(z.read("word/document.xml"))
        for p in (e for e in root.iter() if local(e.tag) == "p"):
            number = len(lines) + 1
            line = ""
            for el in paragraph_content(p):
                name, key = local(el.tag), attr(el, "id")
                if name == "commentRangeStart":
                    active[key] = [number, len(line), ""]
                elif name == "commentRangeEnd" and key in active:
                    first, start, span = active.pop(key)
                    msg, author, date = comments.pop(key, ("", "", ""))
                    item = mark(
                        "comment",
                        span,
                        msg,
                        paragraph=first,
                        offset=start,
                        end_paragraph=number,
                        native_id=key,
                    )
                    item.update(author=author, date=date)
                    notes.append(item)
                elif name == "r":
                    content = list(paragraph_content(el))
                    s = "".join(t.text or "" for t in content if local(t.tag) == "t")
                    for t in content:
                        kind = {"highlight": "highlight", "u": "underline", "strike": "strikeout"}.get(
                            local(t.tag)
                        )
                        if kind and s.strip() and attr(t, "val") not in ("false", "none", "0"):
                            notes.append(
                                mark(
                                    kind,
                                    s,
                                    color=attr(t, "val") if kind == "highlight" else attr(t, "color") or None,
                                    paragraph=number,
                                    offset=len(line),
                                )
                            )
                    line += s
                    for a in active.values():
                        a[2] += s
            lines.append(line)
        for key, (msg, author, date) in comments.items():
            notes.append(
                dict(mark("comment", comment=msg, native_id=key, confidence="low"), author=author, date=date)
            )
    return dict(text="\n".join(lines), metadata=meta, annotations=notes)


def bib_entries(text):
    for m in re.finditer(r"(?im)@\s*(\w+)\s*[{(]\s*([^,\s]+)\s*,", text):
        if m[1].lower() in ("comment", "preamble", "string"):
            continue
        pos = m.end()
        row = dict(entrytype=m[1], citekey=m[2])
        while True:
            key = re.match(r"\s*,?\s*([\w:-]+)\s*=\s*", text[pos:])
            if not key:
                break
            pos += key.end()
            if pos >= len(text):
                break
            start = pos
            if text[pos] in '{"':
                opener = text[pos]
                pos += 1
                depth = 1
                while depth and pos < len(text):
                    c = text[pos]
                    if c == "\\":
                        pos += 1
                    elif opener == '"':
                        depth -= c == '"'
                    else:
                        depth += (c == "{") - (c == "}")
                    pos += 1
                if depth:
                    raise ValueError("unclosed_bib_field")
                value = text[start + 1 : pos - 1]
            else:
                while pos < len(text) and text[pos] not in ",})\n":
                    pos += 1
                value = text[start:pos].strip()
            row[key[1].lower()] = value
        yield row


def prose_lines(text):
    fence = ""
    for line in text.splitlines():
        if fence:
            if line.strip().startswith(fence) and not line.strip().rstrip(fence[0]):
                fence = ""
            yield ""
            continue
        start = re.match(r"^\s*(`{3,}|~{3,})", line)
        if start:
            fence = start[1]
        yield "" if fence else line


def ris_records(text):
    key_map = {
        "TI": "title",
        "T1": "title",
        "AU": "authors",
        "A1": "authors",
        "PY": "year",
        "Y1": "year",
        "JO": "venue",
        "JF": "venue",
        "T2": "venue",
        "DO": "doi",
        "L1": "file",
        "ID": "alias",
    }
    record = {}
    for line in text.splitlines():
        match = re.match(r"([A-Z0-9]{2})\s+-\s*(.*)", line)
        if not match:
            continue
        tag, value = match.groups()
        if tag in ("TY", "ER"):
            if record:
                yield str(record.get("alias", "")), record
            record = {}
        elif tag in key_map:
            key = key_map[tag]
            if key == "authors":
                record.setdefault(key, []).append(value)
            else:
                record.setdefault(key, value)
    if record:
        yield str(record.get("alias", "")), record


def tagged_records(text, ext):
    if ext == ".enw":
        pattern = r"^%(\S)\s+(.+)"
        mapping = {
            "T": "title",
            "A": "authors",
            "D": "year",
            "J": "venue",
            "R": "doi",
            "K": "keywords",
            ">": "file",
            "F": "alias",
        }
    else:
        pattern = r"^([A-Z0-9]{2,4})\s*-\s*(.+)"
        mapping = {
            "PMID": "alias",
            "TI": "title",
            "AU": "authors",
            "FAU": "full_authors",
            "DP": "year",
            "JT": "venue",
            "AID": "doi",
            "LID": "doi",
            "OT": "keywords",
        }
    record = {}
    for line in [*text.splitlines(), ""]:
        match = re.match(pattern, line)
        if not line.strip() or match and match[1] in ("0", "PMID"):
            if record:
                if "full_authors" in record:
                    record["authors"] = record.pop("full_authors")
                yield str(record.get("alias", "")), record
                record = {}
        if match and match[1] in mapping:
            name, value = mapping[match[1]], match[2]
            if name in ("authors", "full_authors", "keywords"):
                record.setdefault(name, []).append(value)
            elif name != "doi" or re.search(r"10\.\d{4,9}/", value):
                record.setdefault(name, value)


def normalize(s, join=False):
    s = unicodedata.normalize("NFKC", s).replace("\u00ad", "")
    s = re.sub("[‐‑‒–—―−]", "-", s)
    s = s.translate(str.maketrans("‘’“”", "''\"\""))
    if join:
        s = re.sub(r"(?<=\w)-[ \t]*\n\s*(?=\w)", "", s)
    return re.sub(r"\s+", " ", re.sub(r"-\s*\n\s*", "-", s)).strip()


BODY_HEADING = re.compile(
    r"[#\s\d.IVX-]*(?:Appendix|Supplementary|Supporting Information|Extended Data|Tables|Figures|"
    r"Introduction|Methods|Results|Discussion|Conclusions?|附录|补充材料|引言|方法|结果|讨论)"
    r"(?:\s*(?:[A-Z]\d*|\d+|Materials?|Information|Methods|Tables|Figures))?"
    r"(?:\s*[:：–—-].*)?",
    re.I,
)


def leaves_references(title, line):
    parts = re.split(r"[:：–—-]", title.lstrip("- "), maxsplit=1)
    if len(parts) == 1 or not parts[1].strip():
        return True
    head, subtitle = parts
    if re.search(
        r"\b(?:press|publisher\w*|springer|elsevier|wiley|proceedings|journal|vol|pp?|pages?|eds?|"
        r"et al|review)\b|^\s*in\b|\d+\s*[-–—]\s*\d+|出版社|综述|第.+页", subtitle, re.I
    ):
        return False
    return bool(
        re.match(r"^(?:#|\d|[IVX]+\.|\\(?:sub)*section)", line)
        or re.search(r"\b(?:Appendix|Supplementary|Supporting Information|Extended Data)\b|附录|补充材料", head, re.I)
    )


TYPES = {
    "array": list,
    "object": dict,
    "string": str,
    "integer": int,
    "number": (float, int),
    "boolean": bool,
    "null": type(None),
}
ANNOTATIONS = {
    "type",
    "description",
    "title",
    "nullable",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "default",
    "examples",
    "$schema",
    "$id",
    "minItems",
    "minLength",
    "minimum",
    "maximum",
}
WRAPS = (
    "output_contract",
    "result.json",
    "schema",
    "json_schema",
    "result_schema",
    "output_schema",
    "contract",
    "result",
    "output",
    "response_format",
    "structure",
    "result_json",
    "response_schema",
    "result_json_schema",
)


sha256_bytes = digest
atomic_write_text = atomic_write_json = write
normalize_text = normalize


def obj(v):
    return v if isinstance(v, dict) else {}


def arr(v):
    return v if isinstance(v, list) else []


def string(v):
    return v.strip() if isinstance(v, str) else ""


def unique(values):
    return list(dict.fromkeys(values))


def signature(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode())


def lines(rows):
    return "".join(json.dumps(x, ensure_ascii=False, default=str) + "\n" for x in rows)


def readlines(path):
    return [json.loads(x) for x in Path(path).read_text("utf8").splitlines() if x.strip()]


def csv_text(rows, keys):
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(keys)
    for row in rows:
        w.writerow(
            [
                json.dumps(row[k], ensure_ascii=False) if isinstance(row.get(k), (list, dict)) else row.get(k)
                for k in keys
            ]
        )
    return out.getvalue()


class TraceLogger:
    def __init__(self, work):
        self.work = Path(work)
        self.work.mkdir(parents=True, exist_ok=True)

    def log(self, tool, data, input_sha256, params=None, status="ok", **more):
        h = digest(data) if isinstance(data, bytes) else signature(data)
        row = dict(
            tool=tool,
            params=params or {},
            status=status,
            sha256=h,
            input_sha256=input_sha256,
            replay_cmd=shlex.join(["python3", "-B", *sys.argv]),
            time=time.time(),
            **more,
        )
        path = self.work / "tool_trace.jsonl"
        with (self.work / ".trace.lock").open("a+b") as lock:
            if os.name == "posix":
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            write(path, (path.read_bytes() if path.exists() else b"") + lines([row]).encode())
        return row


def decode_text(data):
    candidates = ["utf-8-sig"]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        candidates.append("utf-16")
    for enc in candidates + ["gb18030", "cp1252"]:
        try:
            text = data.decode(enc)
        except UnicodeError:
            continue
        notes = [] if enc == "utf-8-sig" else ["decoded_as:" + enc]
        if "\0" in text:
            notes.append("nul_bytes")
        return text, enc, notes
    return data.decode("cp1252", "replace"), "cp1252", ["undecodable_bytes"]


PDF_BACKENDS = {
    "fitz": """import fitz
doc=fitz.open(p)
if doc.needs_pass and not doc.authenticate(''): raise ValueError('locked')
pages=[x.get_text('text') for x in doc]""",
    "pdftotext": None,
    "pypdf": """from pypdf import PdfReader
doc=PdfReader(p)
if doc.is_encrypted and not doc.decrypt(''): raise ValueError('locked')
pages=[x.extract_text() or '' for x in doc.pages]""",
    "pdfminer": "from pdfminer.high_level import extract_text\npages=extract_text(p).split('\\f')",
    "pdfplumber": "import pdfplumber\npages=[x.extract_text() or '' for x in pdfplumber.open(p,password='').pages]",
}


BAD_GLYPH = re.compile(r"�|\(cid:\d+\)")
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")
MIN_READABLE = 20


def clean(s):
    return any(c.isalnum() for c in s) and not (BAD_GLYPH.search(s) or UNSAFE_CONTROL.search(s))


def extract_pdf(path, stdlib_only=False):
    path = Path(path).resolve()
    raw = path.read_bytes()
    locked = bool(re.search(rb"/Encrypt\s+(?:\d+\s+\d+\s+R\b|<<)", raw))
    images = len(re.findall(rb"/Subtype\s*/Image\b", raw))
    issues = []
    attempts = []
    text = ""
    engine = "none"
    base = {}
    best_fallback = None

    def consider(out, name):
        nonlocal text, engine, best_fallback
        if clean(out):
            text, engine = out, name
            return True
        if not locked:
            readable, lost = BAD_GLYPH.subn("", out)
            count = sum(c.isalnum() for c in readable)
            if count >= MIN_READABLE and lost * 10 < count + lost:
                score = (count, -lost)
                if best_fallback is None or score > best_fallback[0]:
                    best_fallback = score, name, UNSAFE_CONTROL.sub("", out)
        return False

    if b"%%EOF" not in raw[-2048:] or b"%PDF-" not in raw[:1024]:
        issues.append("truncated_pdf")
    else:
        if not stdlib_only:
            for name, script in PDF_BACKENDS.items():
                cmd = ["pdftotext", "-enc", "UTF-8", str(path), "-"]
                if script:
                    cmd = [
                        sys.executable,
                        "-B",
                        "-c",
                        "import sys\np=sys.argv[1]\n"
                        + script
                        + "\nsys.stdout.buffer.write('\\f'.join(pages).encode())",
                        str(path),
                    ]
                attempts.append(name)
                try:
                    out = subprocess.run(cmd, capture_output=True, check=True, timeout=30).stdout.decode(
                        "utf8", errors="replace"
                    )
                    if consider(out, name):
                        break
                except (subprocess.SubprocessError, OSError):
                    pass
        try:
            base = parse_pdf(raw, path, True)
            issues.extend(base["issues"])
            if not text:
                attempts.append("stdlib")
                consider(base["text"], "stdlib")
        except Exception as exc:
            issues.append("stdlib:" + str(exc)[:120])
    status = "ok"
    if not text and best_fallback:
        _, engine, text = best_fallback
        issues.append("partial_glyph_loss")
    elif not text and (locked or "truncated_pdf" in issues or not images):
        status = "corrupt_or_encrypted"
    elif images and sum(c.isalnum() for c in text) < min(MIN_READABLE, max(8, images * 3)):
        status = "unextractable_scan_layer"
    # Stream exporters terminate pages. Page-list backends only join them.
    if engine in ("pdftotext", "pdfminer"):
        text = text.rstrip("\r\n \t")
        n = text.count("\f") + 1
        real_blank = n in base.get("empty_pages", []) and n == base["text"].count("\f") + 1
        if not real_blank:
            text = text.removesuffix("\f")
    pages = [(i, p.splitlines()) for i, p in enumerate(text.split("\f"), 1)] if status == "ok" else []
    meta = base.get("metadata") or {}
    identifiers("\n".join("\n".join(ls) for _, ls in pages[:2]), meta)
    if status == "ok" and any(not any(s.strip() for s in ls) for _, ls in pages):
        issues.append("empty_pdf_page")
    return dict(
        pages=pages,
        metadata=meta,
        status=status,
        extractor=engine,
        issues=issues,
        encrypted=locked,
        attempts=attempts,
        two_column_pages=base.get("two_column_pages") or [],
        annotations=base.get("annotations") or [],
    )


class Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = 0
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in ("p", "li", "tr", "br", "h1", "h2", "h3", "div"):
            self.items.append("\n\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if not self.skip:
            self.items.append(data)


def parse_structured_doc(path, raw_bytes):
    ext = Path(path).suffix.lower()
    rows = []
    meta = {}
    notes = []
    marks = []
    if ext == ".docx":
        data = docx(raw_bytes)
        text = data["text"]
        meta = data["metadata"]
        marks = data["annotations"]
        enc = "docx"
    else:
        text, enc, notes = decode_text(raw_bytes)
        if "nul_bytes" in notes:
            raise ValueError("nul_bytes")
        if ext in (".htm", ".html"):
            parser = Article()
            parser.feed(text)
            text = "".join(parser.items)
        elif ext == ".xml":
            tree = ET.fromstring(text)
            meta = xmlmeta(tree)
            text = "\n\n".join(x.strip() for x in tree.itertext() if x.strip())
        elif ext == ".bib":
            rows = list(bib_entries(text))
            for r in rows:
                r["attachments"] = []
                for part in (r.get("file") or "").split(";"):
                    part = re.sub(r":[\w.+-]+/[\w.+-]+$", "", part.strip())
                    if part:
                        r["attachments"].append(part.split(":")[-1].replace("\\", "/"))
        elif ext in (".enw", ".ris", ".nbib"):
            rows = [v for k, v in (ris_records(text) if ext == ".ris" else tagged_records(text, ext))]
        elif ext in (".csv", ".tsv"):
            rows = list(csv.DictReader(io.StringIO(text), delimiter="," if ext == ".csv" else "\t"))
        elif ext in (".yaml", ".yml", ".json", ".jsonl"):
            v = (
                [json.loads(x) for x in text.splitlines() if x.strip()]
                if ext == ".jsonl"
                else json.loads(text)
                if ext == ".json"
                else yaml(text)
            )
            rows = arr(v) or [obj(v)]
            if isinstance(v, dict):
                meta = {k: v[k] for k in ("title", "year", "authors", "version", "doi", "arxiv") if v.get(k)}
        elif ext in (".md", ".markdown", ".txt", ".tex"):
            match = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?=\r?\n|$)", text, re.S)
            if match:
                try:
                    meta = obj(yaml(match[1]))
                except ValueError:
                    notes.append("invalid_frontmatter")
                text = "\n" * match[0].count("\n") + text[match.end() :]
            text = "\f".join("\n".join(prose_lines(page)) for page in text.split("\f"))
    pages = [(i, p.splitlines()) for i, p in enumerate(text.split("\f"), 1)]
    return dict(
        metadata=meta,
        pages=pages,
        records=rows,
        extractor=enc,
        issues=notes,
        annotations=marks,
        status="ok" if text.strip() else "empty_text",
    )


def tokenize_bilingual(s):
    tokens = []
    for word in re.findall(r"[a-z0-9]+(?:\.\d+)?|[\u3400-\u9fff]+", normalize(s).lower()):
        tokens.extend(
            [word[i : i + 2] for i in range(len(word) - 1)]
            if len(word) > 1 and ord(word[0]) > 127
            else [word]
        )
    return tokens


def quote_in_text(quote, text):
    if not string(quote) or not string(text):
        return False

    def form(s):
        return normalize(re.sub(r"(?<=\w)[-‐‑]\s*\n\s*(?=\w)", "\ue000", s))

    hay = form(text)
    for join in (False, True):
        parts = [p.strip() for p in re.split(r"\.{3,}", normalize(quote, join))]
        if len(parts) > 1 and any(
            len(re.findall("[A-Za-z]", p)) < 8 and len(re.findall("[\u3400-\u9fff]", p)) < 4 for p in parts
        ):
            continue
        pos = 0
        for part in parts:
            if not part:
                break
            if "\ue000" in hay or part[0].isdigit() or part[-1].isdigit():
                pattern = "\ue000?".join("[-\ue000]" if c == "-" else re.escape(c) for c in part)
                if part[0].isdigit():
                    pattern = r"(?<![\d.])" + pattern
                if part[-1].isdigit():
                    pattern = pattern + r"(?!\d|\.\d)"
                m = re.search(pattern, hay[pos:])
                if not m:
                    break
                pos += m.end()
            else:
                index = hay.find(part, pos)
                if index < 0:
                    break
                pos = index + len(part)
        else:
            return True
    return False


ANCHOR = re.compile(r"\[[\w.-]+:[\w.-]+:p\d+:para\d+:l\d+-l\d+\]")


def compact_anchors(anchors, max_n=12):
    if isinstance(anchors, str):
        matches = list(ANCHOR.finditer(anchors))
        if len(matches) <= max_n:
            return anchors
        pos = matches[max_n].start()
        return (
            anchors[:pos].rstrip(" ,|–-")
            + f" …(+{len(matches) - max_n}) "
            + ANCHOR.sub("", anchors[pos:]).strip(" ,|[]–-")
        )
    return compact_anchors(" ".join(anchors), max_n)


def compact(text):
    return "\n".join(compact_anchors(x) for x in text.split("\n"))


def split_into_chunks(doc_id, version_id, version_status, pages, rowwise=False):
    chunks = []
    refs = False
    section = ""
    for page, ls in pages:
        buf = []
        para = 0

        def flush():
            nonlocal para
            if not buf:
                return
            para += 1
            a = buf[0][0]
            b = buf[-1][0]
            anchor = f"[{doc_id}:{version_id}:p{page}:para{para}:l{a}-l{b}]"
            chunks.append(
                dict(
                    doc_id=doc_id,
                    version_id=version_id,
                    version_status=version_status,
                    page=page,
                    paragraph=para,
                    line_start=a,
                    line_end=b,
                    section=section,
                    in_references=refs,
                    text="\n".join(s for _, s in buf),
                    anchor=anchor,
                    chunk_id=anchor[1:-1],
                )
            )
            buf.clear()

        for i, line in enumerate(ls, 1):
            s = line.strip()
            title = re.sub(r"^\\(?:sub)*section\*?\{(.+)\}$", r"\1", s.strip("* "))
            ref = re.fullmatch(
                r"(?:[#\s\d.IVX-]*)(?:References|Bibliography|Works Cited|参考文献)[:：]?", title, re.I
            )
            body = (
                len(title) <= 80
                and not re.search(r"[.。]$|https?://|www\.|doi\b|10\.\d{4,9}/|(?:19|20)\d\d", title, re.I)
                and BODY_HEADING.fullmatch(title)
                and (not refs or leaves_references(title, s))
            )
            heading = ref or body or re.match(r"^#{1,6}\s", s) or s.startswith("\\section")
            if not s or heading or rowwise or sum(len(x) for _, x in buf) > 1600:
                flush()
            if heading:
                if ref:
                    refs = True
                elif body:
                    refs = False
                section = title.lstrip("# ")
            if s:
                buf.append((i, line))
            if heading:
                flush()
        flush()
    return chunks


ANNOTATIONS.update(
    "$ref $defs definitions anyOf oneOf allOf maxItems maxLength pattern exclusiveMinimum exclusiveMaximum uniqueItems $comment".split()
)


def discover_output_contract(case_obj, notes=None):
    notes = [] if notes is None else notes
    raw = obj(case_obj).get("output_contract")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {"text_spec": raw}

    def structured(x):
        return isinstance(x, dict) and (
            bool(
                set(x)
                & {
                    "type",
                    "properties",
                    "fields",
                    "required",
                    "required_fields",
                    "anyOf",
                    "oneOf",
                    "$ref",
                    "$schema",
                }
            )
            or any(structured(x.get(k)) for k in WRAPS)
        )

    def unwrap(x):
        if not isinstance(x, dict) or "properties" in x:
            return x
        for k in WRAPS:
            if structured(x.get(k)):
                return {
                    **{
                        j: x[j]
                        for j in ("required", "additionalProperties", "$defs", "definitions")
                        if j in x
                    },
                    **unwrap(x[k]),
                }
        return x

    raw = unwrap(raw)
    if not raw or obj(raw).get("text_spec") or isinstance(raw, str):
        notes.append("text_spec: " + str(raw) if raw else "fallback contract")
        return load(ROOT / "schemas/result_fallback.schema.json")
    if isinstance(raw, list):
        raw = {"fields": raw}
    raw = obj(raw).copy()
    fields = raw.pop("fields", None) or raw.pop("required_fields", None)
    if isinstance(fields, list):
        fields = {
            v if isinstance(v, str) else string(obj(v).get("name") or obj(v).get("key")): obj(v)
            for v in fields
        }
        fields.pop("", None)
    if isinstance(fields, dict):
        raw["properties"] = fields
    if not set(raw) & {"type", "properties", "oneOf", "anyOf", "allOf", "$ref"}:
        raw["properties"] = {k: raw.pop(k) for k in list(raw) if k not in ANNOTATIONS}

    def shape(v):
        if isinstance(v, str) and v in TYPES:
            return {"type": v}
        if isinstance(v, bool):
            return v
        if not isinstance(v, dict):
            notes.append("descriptive field: " + str(v))
            return {}
        out = v.copy()
        for k in v.keys() - ANNOTATIONS:
            notes.append("unverified annotation: " + k)
        for k in ("properties", "$defs", "definitions"):
            if k in v:
                out[k] = {name: shape(val) for name, val in obj(v[k]).items()}
        if "items" in v:
            out["items"] = shape(v["items"])
        for k in ("anyOf", "oneOf", "allOf"):
            if k in v:
                out[k] = list(map(shape, arr(v[k])))
        return out

    return shape(raw)


def resolve_spec(s, root):
    seen = set()
    while isinstance(s, dict) and "$ref" in s:
        ref = s["$ref"]
        dest = root
        if not string(ref).startswith("#/") or ref in seen:
            raise ValueError("unsupported reference " + str(ref))
        seen.add(ref)
        for key in ref[2:].split("/"):
            key = key.replace("~1", "/").replace("~0", "~")
            dest = dest[int(key)] if isinstance(dest, list) else dest[key]
        s = {**dest, **{k: v for k, v in s.items() if k != "$ref"}} if isinstance(dest, dict) else dest
    return s


def validate_against_contract(value, contract, notes):
    def check(v, s, path):
        s = resolve_spec(s, contract)
        if s is False:
            return [path + " forbidden"]
        s = obj(s)
        if v is None and s.get("nullable"):
            return []
        errs = []
        for kind in ("anyOf", "oneOf", "allOf"):
            if kind in s:
                variants = arr(s[kind])
                count = sum(not check(v, r, path) for r in variants)
                if not {"anyOf": count > 0, "oneOf": count == 1, "allOf": count == len(variants)}[kind]:
                    errs.append(path + " " + kind)
        types = s.get("type") or []
        if isinstance(types, str):
            types = [types]
        known = [t for t in arr(types) if string(t) in TYPES]
        if known != types:
            notes.append(path + " unknown type")
        if known and not any(
            isinstance(v, TYPES[t]) and not (type(v) == bool and t in ("number", "integer")) for t in known
        ):
            return [path + " expected " + str(types)]
        if ("enum" in s and v not in arr(s["enum"])) or ("const" in s and s["const"] != v):
            errs.append(path + " enum/const")
        if isinstance(v, dict):
            for k in arr(s.get("required")):
                if k not in v:
                    errs.append(path + "." + str(k) + " missing")
            for k, x in v.items():
                sub = obj(s.get("properties")).get(k)
                if sub is None:
                    sub = s.get("additionalProperties")
                if sub is not None:
                    errs += check(x, sub, path + "." + k)
        if isinstance(v, list) and "items" in s:
            for i, x in enumerate(v):
                errs += check(x, s["items"], f"{path}[{i}]")
        if isinstance(v, list) and s.get("uniqueItems") and len(set(map(signature, v))) != len(v):
            errs.append(path + " duplicates")
        if isinstance(v, str) and s.get("pattern") and not re.search(s["pattern"], v):
            errs.append(path + " pattern")
        if isinstance(v, (str, list)) or type(v) in (int, float):
            suffix = "Length" if isinstance(v, str) else "Items" if isinstance(v, list) else "imum"
            num = len(v) if suffix != "imum" else v
            for k, sign in [("min", 1), ("max", -1)]:
                bound = s.get(k + suffix)
                if bound is not None and sign * num < sign * bound:
                    errs.append(path + " " + k + suffix)
                exc = s.get("exclusive" + k.capitalize() + "imum")
                if suffix == "imum" and exc is not None and sign * num <= sign * exc:
                    errs.append(path + " exclusive " + k)
        return errs

    try:
        return check(value, contract, "$")
    except (ValueError, KeyError, IndexError, TypeError, re.error, RecursionError) as exc:
        return ["contract: " + str(exc)]


def properties(contract):
    try:
        return obj(obj(resolve_spec(contract, contract)).get("properties"))
    except (ValueError, KeyError, IndexError, TypeError):
        return {}


def closed(contract):
    try:
        return obj(resolve_spec(contract, contract)).get("additionalProperties") is False
    except (ValueError, KeyError, IndexError, TypeError):
        return False


def field(contract, k):
    try:
        return obj(resolve_spec(properties(contract).get(k), contract))
    except (ValueError, KeyError, IndexError, TypeError):
        return {}


def set_status_alias(out, contract, partial=False):
    if closed(contract) and "status" not in properties(contract):
        out.pop("status", None)
        return
    spec = field(contract, "status")
    choices = arr(spec.get("enum")) or ([spec["const"]] if "const" in spec else [])
    for sub in arr(spec.get("anyOf")) + arr(spec.get("oneOf")):
        choices = choices + arr(obj(sub).get("enum")) + ([sub["const"]] if "const" in obj(sub) else [])
    aliases = (
        ("partial", "incomplete", "pending", "blocked", "failed", "error")
        if partial
        else ("complete", "completed", "ok", "success", "done")
    )
    for a in aliases:
        for v in choices:
            if string(v).lower() == a:
                out["status"] = v
                return
    if choices and partial:
        out.pop("status", None)
    else:
        out["status"] = aliases[0]


def project_to_contract(contract, base, extra, overrides, notes):
    data = {**base, **obj(extra)}

    def project(v):
        if isinstance(v, str) and v.startswith("$."):
            x = data
            for key in v[2:].split("."):
                if isinstance(x, list) and key.isdigit() and int(key) < len(x):
                    x = x[int(key)]
                elif key in obj(x):
                    x = x[key]
                else:
                    notes.append("missing projection " + v)
                    return None
            return copy.deepcopy(x)
        if isinstance(v, list):
            return [project(x) for x in v]
        if isinstance(v, dict):
            return {k: project(x) for k, x in v.items()}
        return v

    out = copy.deepcopy(base) if not closed(contract) else {}
    for k in properties(contract):
        if k in data and data[k] is not None:
            out[k] = copy.deepcopy(data[k])
    if "summary" in out:
        spec = field(contract, "summary")
        types = [spec.get("type")] + [
            obj(t).get("type") for t in arr(spec.get("anyOf")) + arr(spec.get("oneOf"))
        ]
        if "string" in types and not isinstance(out["summary"], str):
            out["summary"] = json.dumps(out["summary"], ensure_ascii=False)
        elif "array" in types and not isinstance(out["summary"], list):
            item = obj(spec.get("items")).get("type")
            out["summary"] = [
                json.dumps(out["summary"], ensure_ascii=False) if item == "string" else out["summary"]
            ]
        elif "object" in types and not isinstance(out["summary"], dict):
            out["summary"] = {"text": out["summary"]}
    out.update(project(obj(overrides)))
    set_status_alias(out, contract)
    return out
