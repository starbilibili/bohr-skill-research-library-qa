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


def _serialize_json(obj, compact=False):
    if compact:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def parse_json_arg(raw):
    text = str(raw or "").strip()
    if text.startswith("{") or text.startswith("["):
        return json.loads(text)
    return load(raw)


def load(path):
    return json.loads(Path(path).read_text("utf-8-sig"))


def write(path, obj, compact=False):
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
        f.write(obj if isinstance(obj, str) else _serialize_json(obj, compact=compact))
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


def _clean_doi(raw):
    s = str(raw or "").strip()
    s = re.sub(r"\s*\[(?:doi|pii|pmc)\]\s*$", "", s, flags=re.I)
    m = re.search(r"(10\.\d{4,9}/[-._;()/:A-Z0-9]+)", s, re.I)
    return m[1].rstrip(".,;)") if m else s


def identifiers(text, meta):
    front = re.split(
        r"(?im)(?:^|\f)\s*(?:\d+\.?\s*)?(?:[# ]*(?:references\b|参考文献|bibliography\b|works cited))", text
    )[0]
    for field, pattern in [
        ("doi", r"\b(10\.\d{4,9}/[-._;()/:A-Z0-9]+)"),
        ("arxiv", r"\barxiv\s*:?\s*(\d{4}\.\d{4,5}(?:v\d+)?|[a-z.-]+/\d{7}(?:v\d+)?)"),
        ("pmid", r"\bpmid\s*[:#]?\s*(\d{5,10})\b"),
        ("pmcid", r"\b(PMC\d{4,10})\b"),
        ("issn", r"\bissn\s*[:#]?\s*(\d{4}-[\dX]{4})\b"),
        ("isbn", r"\bisbn(?:1[03])?\s*[:#]?\s*([\dXx-]{10,17})\b"),
    ]:
        hit = re.search(pattern, front, re.I)
        if hit and not meta.get(field):
            val = hit[1].rstrip(".,;)")
            meta[field] = val.upper() if field == "pmcid" else val


def local(tag):
    return tag.split("}")[-1]


def xmlmeta(root):
    meta = {}
    authors = []
    affiliations = []
    keywords = []
    grants = []
    conflicts = []
    journal_title = ""
    article_title = ""
    pub_parts = []

    def txt(node):
        return " ".join(" ".join(node.itertext()).split())

    for el in root.iter():
        raw_tag = local(el.tag).lower()
        if raw_tag in ("articletitle", "article-title") and not article_title:
            v = txt(el)
            if v:
                article_title = v
        elif raw_tag in ("journal-title", "isoabbreviation") and not journal_title:
            v = txt(el)
            if v:
                journal_title = v
        elif raw_tag == "journal":
            for ch in el:
                if local(ch.tag).lower() == "title" and not journal_title:
                    journal_title = txt(ch)
        elif raw_tag == "author":
            ln = next((txt(c) for c in el if local(c.tag).lower() in ("lastname", "surname") and txt(c)), "")
            fn = next((txt(c) for c in el if local(c.tag).lower() in ("forename", "given-names", "initials") and txt(c)), "")
            cn = next((txt(c) for c in el if local(c.tag).lower() in ("collectivename", "name") and txt(c)), "")
            name = " ".join(p for p in (fn, ln) if p) or cn
            if name:
                authors.append(name)
            elif not list(el):
                v = txt(el)
                if v:
                    authors.append(v)
        elif raw_tag == "contrib" and el.attrib.get("contrib-type", "author") == "author":
            for sub in el.iter():
                if local(sub.tag).lower() in ("name", "string-name"):
                    sn = next((txt(c) for c in sub if local(c.tag).lower() == "surname" and txt(c)), "")
                    gn = next((txt(c) for c in sub if local(c.tag).lower() == "given-names" and txt(c)), "")
                    name = " ".join(p for p in (gn, sn) if p) or txt(sub)
                    if name:
                        authors.append(name)
                    break
        elif raw_tag in ("affiliation", "aff") and txt(el):
            affiliations.append(txt(el))
        elif raw_tag in ("pmid", "issn", "isbn", "elocation-id") and txt(el):
            meta.setdefault("doi" if raw_tag == "elocation-id" and "10." in txt(el) else raw_tag, txt(el))
        elif raw_tag in ("articleid", "article-id"):
            idtype = (el.attrib.get("IdType") or el.attrib.get("pub-id-type") or "").lower()
            v = txt(el)
            if v:
                if idtype == "doi":
                    meta.setdefault("doi", _clean_doi(v))
                elif idtype == "pmc":
                    meta.setdefault("pmcid", v if v.upper().startswith("PMC") else "PMC" + v)
                elif idtype == "pmid":
                    meta.setdefault("pmid", v)
        elif raw_tag in ("pubdate", "pub-date"):
            y = next((txt(c) for c in el if local(c.tag).lower() == "year" and txt(c)), "")
            m = next((txt(c) for c in el if local(c.tag).lower() == "month" and txt(c)), "")
            d = next((txt(c) for c in el if local(c.tag).lower() == "day" and txt(c)), "")
            if y and re.match(r"\d{4}", y):
                meta.setdefault("year", y[:4])
                pub_parts.append("-".join(p for p in (y, m, d) if p))
        elif raw_tag in ("grantid", "funding-source", "award-id") and txt(el):
            grants.append(txt(el))
        elif raw_tag in ("conflictofintereststatement", "coistatement") and txt(el):
            conflicts.append(txt(el))
        elif raw_tag == "fn" and "conflict" in (el.attrib.get("fn-type") or "").lower() and txt(el):
            conflicts.append(txt(el))
        elif raw_tag in ("keyword", "kwd") and txt(el):
            keywords.append(txt(el))
        else:
            key = {
                "creator": "author",
                "creators": "author",
                "date": "date",
                "creationdate": "created",
                "publicationyear": "year",
                "identifier": "identifier",
                "subject": "subject",
            }.get(raw_tag, raw_tag)
            if key in ("title", "author", "year", "doi", "created", "date", "subject", "identifier", "keywords", "publisher"):
                if key == "title" and journal_title and txt(el) == journal_title:
                    continue
                v = txt(el)
                if v:
                    meta.setdefault(key, v)

    if article_title:
        meta["title"] = article_title
    if journal_title:
        meta.setdefault("venue", journal_title)
    if authors:
        meta["authors"] = list(dict.fromkeys(authors))
    if affiliations:
        meta["affiliation"] = "; ".join(dict.fromkeys(affiliations))
    if keywords and "keywords" not in meta:
        meta["keywords"] = list(dict.fromkeys(keywords))
    if grants:
        meta["funding"] = "; ".join(dict.fromkeys(grants))
    if conflicts:
        meta["competing_interests"] = "; ".join(dict.fromkeys(conflicts))
    if pub_parts and "published_date" not in meta:
        meta["published_date"] = pub_parts[0]
    if meta.get("date") and not meta.get("published_date"):
        meta["published_date"] = meta["date"]
    if meta.get("year"):
        meta["year"] = str(meta["year"]).strip()[:4]
    elif meta.get("published_date") and re.match(r"\d{4}", meta["published_date"]):
        meta["year"] = meta["published_date"][:4]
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
        "DA": "published_date",
        "JO": "venue",
        "JF": "venue",
        "T2": "venue",
        "DO": "doi",
        "SN": "issn",
        "AD": "affiliation",
        "AB": "abstract",
        "N2": "abstract",
        "AN": "pmid",
        "C2": "pmcid",
        "UR": "url",
        "L1": "file",
        "ID": "alias",
    }
    record = {}
    for line in text.splitlines():
        match = re.match(r"([A-Z0-9]{2})\s+-\s*(.*)", line)
        if not match:
            continue
        tag, value = match.groups()
        value = value.strip()
        if tag in ("TY", "ER"):
            if record:
                if record.get("doi"):
                    record["doi"] = _clean_doi(record["doi"])
                if record.get("year") and not record.get("published_date"):
                    record["published_date"] = record["year"]
                if record.get("year"):
                    record["year"] = str(record["year"])[:4]
                yield str(record.get("alias", "")), record
            record = {}
        elif tag in key_map and value:
            key = key_map[tag]
            if key in ("authors", "affiliation"):
                record.setdefault(key, []).append(value)
            else:
                record.setdefault(key, value)
    if record:
        if record.get("doi"):
            record["doi"] = _clean_doi(record["doi"])
        if record.get("year") and not record.get("published_date"):
            record["published_date"] = record["year"]
        if record.get("year"):
            record["year"] = str(record["year"])[:4]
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
            "@": "issn",
            "+": "affiliation",
            "X": "abstract",
            "U": "url",
            ">": "file",
            "F": "alias",
        }
    else:
        pattern = r"^([A-Z0-9]{2,4})\s*-\s*(.+)"
        mapping = {
            "PMID": "pmid",
            "TI": "title",
            "AU": "authors",
            "FAU": "full_authors",
            "DP": "published_date",
            "JT": "venue",
            "AID": "aid",
            "LID": "lid",
            "IS": "issn",
            "PMC": "pmcid",
            "AD": "affiliation",
            "AB": "abstract",
            "GR": "funding",
            "COIS": "competing_interests",
            "OT": "keywords",
        }
    record = {}
    for line in [*text.splitlines(), ""]:
        match = re.match(pattern, line)
        if not line.strip() or match and match[1] in ("0", "PMID"):
            if record:
                if "full_authors" in record:
                    record["authors"] = record.pop("full_authors")
                if record.get("pmid") and not record.get("alias"):
                    record["alias"] = record["pmid"]
                if record.get("published_date") and not record.get("year"):
                    ym = re.search(r"((?:19|20)\d{2})", str(record["published_date"]))
                    if ym:
                        record["year"] = ym[1]
                if record.get("doi"):
                    record["doi"] = _clean_doi(record["doi"])
                yield str(record.get("alias", "")), record
                record = {}
        if match and match[1] in mapping:
            name, value = mapping[match[1]], match[2].strip()
            if name in ("authors", "full_authors", "keywords", "affiliation", "funding"):
                record.setdefault(name, []).append(value)
            elif name in ("aid", "lid"):
                if re.search(r"10\.\d{4,9}/", value):
                    record.setdefault("doi", _clean_doi(value))
                elif re.search(r"\bPMC\d+", value, re.I):
                    record.setdefault("pmcid", re.search(r"(PMC\d+)", value, re.I)[1].upper())
            elif name != "doi" or re.search(r"10\.\d{4,9}/", value):
                record.setdefault(name, _clean_doi(value) if name == "doi" else value)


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
    return json.dumps(list(rows), ensure_ascii=False, indent=2, allow_nan=False, default=str) + "\n"


def readlines(path):
    text = Path(path).read_text("utf-8-sig").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    return [json.loads(x) for x in text.splitlines() if x.strip()]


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
        path = self.work / "tool_trace_log.json"
        with (self.work / ".trace.lock").open("a+b") as lock:
            if os.name == "posix":
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            rows = readlines(path) if path.is_file() else []
            rows.append(json.loads(json.dumps(row, ensure_ascii=False, default=str)))
            write(path, rows)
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
        if name != "stdlib" or not locked:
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
                except subprocess.TimeoutExpired:
                    issues.append(name + "_timeout")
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


CSL_TYPES = {
    "article", "article-journal", "article-magazine", "article-newspaper",
    "paper-conference", "chapter", "book", "report", "thesis", "manuscript", "webpage",
}


def is_csl_json(val):
    items = val if isinstance(val, list) else [val] if isinstance(val, dict) else []
    if not items or not all(isinstance(x, dict) for x in items):
        return False
    hits = 0
    for x in items[:5]:
        if x.get("type") in CSL_TYPES or any(k in x for k in ("issued", "container-title", "DOI", "ISSN", "PMID", "PMCID")):
            hits += 1
        elif isinstance(x.get("author"), list) and x["author"] and isinstance(x["author"][0], dict) and ("family" in x["author"][0] or "literal" in x["author"][0]):
            hits += 1
    return hits > 0


def csl_records(val):
    items = val if isinstance(val, list) else [val] if isinstance(val, dict) else []
    out = []
    for x in items:
        if not isinstance(x, dict):
            continue
        rec = {}
        if x.get("id") or x.get("citation-key"):
            rec["alias"] = str(x.get("citation-key") or x.get("id"))
        if x.get("title"):
            rec["title"] = str(x["title"]).strip()
        if x.get("container-title"):
            rec["venue"] = str(x["container-title"]).strip()
        auths = []
        for a in arr(x.get("author")):
            if isinstance(a, dict):
                nm = a.get("literal") or " ".join(p for p in (a.get("given"), a.get("family")) if p)
                if nm:
                    auths.append(nm.strip())
            elif isinstance(a, str) and a.strip():
                auths.append(a.strip())
        if auths:
            rec["authors"] = auths
        issued = obj(x.get("issued"))
        dps = arr(issued.get("date-parts"))
        if dps and isinstance(dps[0], list) and dps[0]:
            parts = [str(p) for p in dps[0] if p is not None]
            if parts:
                rec["year"] = parts[0][:4]
                rec["published_date"] = "-".join(parts)
        elif issued.get("raw"):
            ym = re.search(r"((?:19|20)\d{2})", str(issued["raw"]))
            if ym:
                rec["year"] = ym[1]
            rec["published_date"] = str(issued["raw"])
        for ck, rk in (("DOI", "doi"), ("doi", "doi"), ("ISSN", "issn"), ("ISBN", "isbn"), ("PMID", "pmid"), ("PMCID", "pmcid"), ("abstract", "abstract"), ("URL", "url")):
            if x.get(ck):
                rec.setdefault(rk, _clean_doi(x[ck]) if rk == "doi" else str(x[ck]).strip())
        if rec:
            out.append(rec)
    return out


class Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = 0
        self.in_title = False
        self.title_parts = []
        self.meta = {}
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "meta":
            ad = {k.lower(): (v or "") for k, v in attrs}
            name = (ad.get("name") or ad.get("property") or "").lower()
            val = ad.get("content", "").strip()
            if name and val:
                mapped = {
                    "author": "authors",
                    "citation_author": "authors",
                    "dc.creator": "authors",
                    "citation_title": "title",
                    "dc.title": "title",
                    "citation_doi": "doi",
                    "citation_arxiv_id": "arxiv",
                    "citation_pmid": "pmid",
                    "citation_issn": "issn",
                    "citation_isbn": "isbn",
                    "citation_publication_date": "published_date",
                    "citation_date": "published_date",
                    "dc.date": "published_date",
                    "citation_journal_title": "venue",
                    "citation_author_institution": "affiliation",
                }.get(name)
                if mapped == "authors":
                    self.meta.setdefault("authors", []).append(val)
                elif mapped:
                    self.meta.setdefault(mapped, _clean_doi(val) if mapped == "doi" else val)
        if tag in ("p", "li", "tr", "br", "h1", "h2", "h3", "div"):
            self.items.append("\n\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
        elif not self.skip:
            self.items.append(data)


def _tex_meta(text):
    meta = {}
    front = re.split(r"(?m)^\\(?:section|bibliography)\b|\\begin\{thebibliography\}", text, maxsplit=1)[0]
    for cmd, key in (("title", "title"), ("author", "authors"), ("date", "published_date"), ("thanks", "funding")):
        m = re.search(rf"\\{cmd}\*?\s*\{{([^{{}}]+(?:\{{[^{{}}]*\}}[^{{}}]*)*)\}}", front)
        if m:
            val = re.sub(r"\\(?:and|thanks\{[^}]*\}|textbf|emph)\s*", ", ", m[1])
            val = re.sub(r"[{}]", "", val)
            val = re.sub(r"\s+", " ", val).strip(" ,")
            if val:
                meta[key] = val
    if meta.get("published_date"):
        ym = re.search(r"((?:19|20)\d{2})", meta["published_date"])
        if ym:
            meta["year"] = ym[1]
    identifiers(front, meta)
    return meta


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
            meta = parser.meta
            if parser.title_parts and not meta.get("title"):
                tval = " ".join(" ".join(parser.title_parts).split())
                if tval:
                    meta["title"] = tval
            if meta.get("published_date") and not meta.get("year"):
                ym = re.search(r"((?:19|20)\d{2})", str(meta["published_date"]))
                if ym:
                    meta["year"] = ym[1]
            text = "".join(parser.items)
        elif ext == ".xml":
            tree = ET.fromstring(text)
            meta = xmlmeta(tree)
            text = "\n\n".join(x.strip() for x in tree.itertext() if x.strip())
        elif ext == ".bib":
            rows = list(bib_entries(text))
            for r in rows:
                if r.get("doi"):
                    r["doi"] = _clean_doi(r["doi"])
                if r.get("eprint") and not r.get("arxiv"):
                    r["arxiv"] = r["eprint"]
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
            if is_csl_json(v):
                rows = csl_records(v)
                if rows:
                    r0 = rows[0]
                    meta = {k: r0[k] for k in ("title", "year", "published_date", "authors", "doi", "issn", "isbn", "pmid", "pmcid", "venue") if r0.get(k)}
                    meta["csl_json"] = True
            else:
                rows = arr(v) or [obj(v)]
                if isinstance(v, dict):
                    meta = {k: v[k] for k in ("title", "year", "published_date", "authors", "version", "doi", "arxiv", "pmid", "pmcid", "issn", "isbn", "funding", "competing_interests", "affiliation") if v.get(k)}
        elif ext in (".md", ".markdown", ".txt", ".tex"):
            match = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?=\r?\n|$)", text, re.S)
            if match:
                try:
                    meta = obj(yaml(match[1]))
                except ValueError:
                    notes.append("invalid_frontmatter")
                text = "\n" * match[0].count("\n") + text[match.end() :]
            if ext == ".tex":
                for tk, tv in _tex_meta(text).items():
                    meta.setdefault(tk, tv)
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
        return isinstance(x, bool) or (isinstance(x, dict) and (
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
                    "allOf",
                    "$ref",
                    "$schema",
                }
            )
            or any(structured(x.get(k)) for k in WRAPS)
        ))

    def unwrap(x):
        if isinstance(x, bool) or not isinstance(x, dict) or "properties" in x:
            return x
        for k in WRAPS:
            if structured(x.get(k)):
                inner = unwrap(x[k])
                if isinstance(inner, bool):
                    return inner
                return {
                    **{
                        j: x[j]
                        for j in ("required", "additionalProperties", "$defs", "definitions")
                        if j in x
                    },
                    **inner,
                }
        return x

    raw = unwrap(raw)
    if raw is True or raw is False:
        return raw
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
        if out.get("nullable") is True:
            declared = out.get("type")
            if isinstance(declared, str):
                out["type"] = [declared, "null"]
            elif isinstance(declared, list) and "null" not in declared:
                out["type"] = declared + ["null"]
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
                if suffix == "imum" and exc is not None:
                    if isinstance(exc, bool):
                        if exc and bound is not None and sign * num <= sign * bound:
                            errs.append(path + " exclusive " + k)
                    elif sign * num <= sign * exc:
                        errs.append(path + " exclusive " + k)
        return errs

    try:
        return check(value, contract, "$")
    except (ValueError, KeyError, IndexError, TypeError, re.error, RecursionError) as exc:
        return ["contract: " + str(exc)]


def _resolve_safe(spec, root):
    try:
        return resolve_spec(spec, root)
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        return spec


def schema_types(spec, root=None):
    root = spec if root is None else root
    out = []

    def collect(s, depth):
        if depth > 16 or isinstance(s, bool):
            return
        s = obj(_resolve_safe(s, root))
        declared = s.get("type")
        out.extend([declared] if isinstance(declared, str) else arr(declared))
        if s.get("nullable") is True:
            out.append("null")
        for kind in ("anyOf", "oneOf", "allOf"):
            for sub in arr(s.get(kind)):
                collect(sub, depth + 1)

    collect(spec, 0)
    return unique(out)


def _merge_specs(specs):
    out = {}
    props = {}
    required = []
    for spec in specs:
        for k, v in obj(spec).items():
            if k == "properties":
                props.update(obj(v))
            elif k == "required":
                required.extend(arr(v))
            elif k == "additionalProperties":
                if out.get("additionalProperties") is False or v is False:
                    out["additionalProperties"] = False
                elif "additionalProperties" not in out:
                    out["additionalProperties"] = v
            else:
                out.setdefault(k, v)
    if props:
        out["properties"] = props
    if required:
        out["required"] = unique(required)
    return out


def effective_object_schemas(contract, root=None):
    root = contract if root is None else root

    def variants(s, depth):
        s = _resolve_safe(s, root)
        if s is True:
            return [{}]
        if s is False:
            return []
        s = obj(s)
        if depth > 16:
            return [s]
        base = {k: v for k, v in s.items() if k not in ("allOf", "oneOf", "anyOf")}
        merged = [base]
        for sub in arr(s.get("allOf")):
            merged = [_merge_specs([m, v]) for m in merged for v in variants(sub, depth + 1)]
        branches = arr(s.get("oneOf")) + arr(s.get("anyOf"))
        if branches:
            expanded = []
            for sub in branches:
                for v in variants(sub, depth + 1):
                    expanded.extend(_merge_specs([m, v]) for m in merged)
            return expanded
        return merged

    return variants(contract, 0)


def select_object_variant(contract, data=None):
    variants = effective_object_schemas(contract)
    if not variants:
        return {}
    data = obj(data)

    def status_choices(variant):
        spec = obj(variant.get("properties")).get("status")
        choices = []

        def collect(s, depth):
            if depth > 16 or isinstance(s, bool):
                return
            s = obj(_resolve_safe(s, contract))
            choices.extend(arr(s.get("enum")))
            if "const" in s:
                choices.append(s["const"])
            for kind in ("anyOf", "oneOf", "allOf"):
                for sub in arr(s.get(kind)):
                    collect(sub, depth + 1)

        if spec is not None:
            collect(spec, 0)
        return choices

    def score(variant):
        props = obj(variant.get("properties"))
        forbidden = (
            sum(k not in props for k in data)
            if variant.get("additionalProperties") is False
            else 0
        )
        status_fit = 0
        if "status" in data and "status" in props:
            choices = status_choices(variant)
            if not choices or data["status"] in choices:
                status_fit = 1
        return (
            sum(k in data for k in arr(variant.get("required"))),
            sum(k in data for k in props),
            -forbidden,
            status_fit,
        )

    return max(variants, key=score)


def properties(contract):
    out = {}
    for variant in effective_object_schemas(contract):
        for k, v in obj(variant.get("properties")).items():
            out.setdefault(k, v)
    return out


def closed(contract):
    variants = effective_object_schemas(contract)
    return bool(variants) and all(v.get("additionalProperties") is False for v in variants)


def field(contract, k):
    for variant in effective_object_schemas(contract):
        props = obj(variant.get("properties"))
        if k in props:
            return obj(_resolve_safe(props[k], contract))
    return {}


def set_status_alias(out, contract, partial=False, notes=None, root=None):
    root = contract if root is None else root
    variants = effective_object_schemas(contract, root)
    has_status = any("status" in obj(v.get("properties")) for v in variants)
    is_closed = bool(variants) and all(v.get("additionalProperties") is False for v in variants)
    if is_closed and not has_status:
        out.pop("status", None)
        return
    spec = {}
    for variant in variants:
        props = obj(variant.get("properties"))
        if "status" in props:
            spec = obj(_resolve_safe(props["status"], root))
            break
    choices = []

    def collect(s, depth):
        if depth > 16 or isinstance(s, bool):
            return
        s = obj(_resolve_safe(s, root))
        choices.extend(arr(s.get("enum")))
        if "const" in s:
            choices.append(s["const"])
        for kind in ("anyOf", "oneOf", "allOf"):
            for sub in arr(s.get(kind)):
                collect(sub, depth + 1)

    collect(spec, 0)
    aliases = (
        ("partial", "incomplete", "pending", "blocked", "failed", "error")
        if partial
        else ("complete", "completed", "ok", "success", "done")
    )
    for alias in aliases:
        for v in choices:
            if string(v).lower() == alias:
                out["status"] = v
                return
    required = any("status" in arr(v.get("required")) for v in variants)
    success = {"complete", "completed", "ok", "success", "done"}
    if choices:
        if partial:
            nonsuccess = [v for v in choices if string(v).lower() not in success]
            if required and nonsuccess:
                out["status"] = nonsuccess[0]
            else:
                out.pop("status", None)
                if required and notes is not None:
                    notes.append("contract_cannot_express_partial_status")
        elif required:
            out["status"] = choices[0]
        else:
            out.pop("status", None)
    elif has_status or not is_closed:
        out["status"] = aliases[0]


def build_schema_placeholder(spec, root=None, depth=0):
    root = spec if root is None else root
    s = _resolve_safe(spec, root)
    if isinstance(s, bool) or depth > 16:
        return None
    s = obj(s)
    if "const" in s:
        return copy.deepcopy(s["const"])
    if arr(s.get("enum")):
        return copy.deepcopy(arr(s["enum"])[0])
    if "default" in s:
        return copy.deepcopy(s["default"])
    for kind in ("anyOf", "oneOf"):
        if arr(s.get(kind)):
            return build_schema_placeholder(arr(s[kind])[0], root, depth + 1)
    if arr(s.get("allOf")):
        parts = [_resolve_safe(x, root) for x in arr(s["allOf"])]
        merged = _merge_specs([p for p in parts if not isinstance(p, bool)])
        merged = {**{k: v for k, v in s.items() if k != "allOf"}, **merged}
        return build_schema_placeholder(merged, root, depth + 1)
    types = schema_types(s, root)
    if "object" in types or ("properties" in s and not types):
        out = {}
        props = obj(s.get("properties"))
        for k in arr(s.get("required")):
            sub = props.get(k)
            if sub is None:
                sub = s.get("additionalProperties")
            out[k] = build_schema_placeholder(True if sub is None else sub, root, depth + 1)
        return out
    if "array" in types or ("items" in s and not types):
        count = s.get("minItems")
        count = count if isinstance(count, int) and 0 <= count <= 64 else 0
        item = s.get("items", True)
        return [build_schema_placeholder(item, root, depth + 1) for _ in range(count)]
    if "string" in types:
        minimum = s.get("minLength") or 0
        minimum = minimum if isinstance(minimum, int) and 0 <= minimum <= 256 else 0
        text = "pending"
        return text if len(text) >= minimum else text + "x" * (minimum - len(text))
    if "integer" in types or "number" in types:
        integer = "integer" in types

        def bump(bound, sign):
            if integer:
                return math.floor(bound) + 1 if sign > 0 else math.ceil(bound) - 1
            return math.nextafter(bound, math.inf if sign > 0 else -math.inf)

        lower = None
        upper = None
        minimum = s.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
            lower = bump(minimum, 1) if s.get("exclusiveMinimum") is True else (
                math.ceil(minimum) if integer else minimum
            )
        maximum = s.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
            upper = bump(maximum, -1) if s.get("exclusiveMaximum") is True else (
                math.floor(maximum) if integer else maximum
            )
        exclusive = s.get("exclusiveMinimum")
        if isinstance(exclusive, (int, float)) and not isinstance(exclusive, bool):
            bound = bump(exclusive, 1)
            lower = bound if lower is None else max(lower, bound)
        exclusive = s.get("exclusiveMaximum")
        if isinstance(exclusive, (int, float)) and not isinstance(exclusive, bool):
            bound = bump(exclusive, -1)
            upper = bound if upper is None else min(upper, bound)
        value = 0
        if lower is not None and value < lower:
            value = lower
        if upper is not None and value > upper:
            value = upper
        return int(value) if integer else value
    if "boolean" in types:
        return False
    return None


def prune_to_schema(value, spec, root):
    s = _resolve_safe(spec, root)
    if isinstance(value, dict):
        variants = effective_object_schemas(s, root)
        if not variants:
            return copy.deepcopy(value)
        props = {}
        for variant in variants:
            props.update(obj(variant.get("properties")))
        is_closed = all(v.get("additionalProperties") is False for v in variants)
        extra = next(
            (v.get("additionalProperties") for v in variants if isinstance(v.get("additionalProperties"), dict)),
            None,
        )
        out = {}
        for k, v in value.items():
            if k in props:
                out[k] = prune_to_schema(v, props[k], root)
            elif not is_closed:
                out[k] = prune_to_schema(v, extra, root) if extra is not None else copy.deepcopy(v)
        if len(variants) == 1:
            for rk in arr(variants[0].get("required")):
                if rk not in out:
                    sub = props.get(rk)
                    out[rk] = build_schema_placeholder(True if sub is None else sub, root)
        return out
    if isinstance(value, list):
        s = obj(s)
        items = s.get("items")
        out_list = (
            [prune_to_schema(x, items, root) for x in value]
            if items is not None
            else copy.deepcopy(value)
        )
        minimum = s.get("minItems")
        if (
            isinstance(minimum, int)
            and not isinstance(minimum, bool)
            and 0 < minimum <= 64
            and len(out_list) < minimum
        ):
            out_list += [
                build_schema_placeholder(True if items is None else items, root)
                for _ in range(minimum - len(out_list))
            ]
        return out_list
    return copy.deepcopy(value)


def downgrade_result(result, failures, schema, notes=None):
    out = copy.deepcopy(result)
    variant = select_object_variant(schema, out) or schema
    set_status_alias(out, variant, True, notes, root=schema)
    failures = unique(arr(failures))
    expressed = False
    vvariants = effective_object_schemas(variant, schema)
    vprops = {}
    for v in vvariants:
        vprops.update(obj(v.get("properties")))
    vclosed = bool(vvariants) and all(v.get("additionalProperties") is False for v in vvariants)

    def vspec(k):
        for v in vvariants:
            props = obj(v.get("properties"))
            if k in props:
                return obj(_resolve_safe(props[k], schema))
        return {}

    def allows(spec, key):
        variants = effective_object_schemas(spec, schema)
        if not variants:
            return False
        return any(key in obj(v.get("properties")) for v in variants) or all(
            v.get("additionalProperties") is not False for v in variants
        )

    def blocker_value(sub, existing=None):
        types = schema_types(sub, schema) if sub is not None else []
        if not types or "array" in types:
            item = obj(sub).get("items") if isinstance(sub, dict) else None
            item_types = schema_types(item, schema) if item is not None else []
            if item_types and "string" not in item_types:
                return None, False
            return unique(arr(existing) + failures), True
        if "string" in types:
            text = "; ".join(map(str, failures))
            if isinstance(existing, str) and existing:
                text = existing + "; " + text
            return text, True
        return None, False

    def record_for(item):
        resolved = obj(_resolve_safe(item, schema)) if item is not None else {}
        record = build_schema_placeholder(item, schema) if item is not None else {}
        record = record if isinstance(record, dict) else {}
        sub = obj(resolved.get("properties")).get("blocking_issues")
        if sub is None:
            sub = resolved.get("additionalProperties")
        value, ok = blocker_value(sub)
        if not ok:
            return None
        record["blocking_issues"] = value
        return record

    for k in ("uncertainty", "change_records", "blocking_issues"):
        if vclosed and k not in vprops:
            continue
        spec = vspec(k)
        types = schema_types(spec, schema)
        v = out.get(k)
        if k == "blocking_issues":
            value, ok = blocker_value(spec, v)
            if ok:
                out[k] = value
                expressed = True
        elif isinstance(v, dict):
            if allows(spec, "blocking_issues"):
                sub = obj(spec.get("properties")).get("blocking_issues")
                if sub is None:
                    sub = spec.get("additionalProperties")
                value, ok = blocker_value(sub, v.get("blocking_issues"))
                if ok:
                    v["blocking_issues"] = value
                    expressed = True
        elif isinstance(v, str):
            if not types or "string" in types:
                out[k] = v + " blocking_issues " + str(failures)
                expressed = True
        elif isinstance(v, list):
            item = spec.get("items")
            if item is None or allows(item, "blocking_issues"):
                record = record_for(item)
                if record is not None:
                    out[k] = v + [record]
                    expressed = True
        elif "object" in types and allows(spec, "blocking_issues"):
            record = record_for(spec)
            if record is not None:
                out[k] = record
                expressed = True
        elif not types or "array" in types:
            item = spec.get("items")
            if item is None or allows(item, "blocking_issues"):
                record = record_for(item)
                if record is not None:
                    out[k] = arr(v) + [record]
                    expressed = True
    if not expressed and failures and notes is not None:
        notes.append("contract_cannot_express_blockers")
    return out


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

    if contract is True:
        out = copy.deepcopy(base)
        out.update(project(obj(overrides)))
        set_status_alias(out, contract)
        return out
    variant = select_object_variant(contract, data)
    vprops = obj(variant.get("properties"))
    vclosed = variant.get("additionalProperties") is False
    out = copy.deepcopy(base) if not vclosed else {}
    for k in vprops:
        if k in data and data[k] is not None:
            out[k] = prune_to_schema(data[k], vprops[k], contract)
    for k, v in project(obj(overrides)).items():
        if vclosed and k not in vprops:
            notes.append("closed projection dropped " + k)
            continue
        out[k] = prune_to_schema(v, vprops[k], contract) if k in vprops else v
    for k in arr(variant.get("required")):
        if k in out and out[k] is not None:
            continue
        spec = _resolve_safe(vprops.get(k), contract)
        types = schema_types(spec, contract)
        if k in data and data[k] is None and ("null" in types or obj(spec).get("nullable") is True):
            out[k] = None
        elif k not in out:
            out[k] = build_schema_placeholder(spec, contract)
    if "summary" in out:
        spec = obj(_resolve_safe(vprops["summary"], contract)) if "summary" in vprops else {}
        types = schema_types(spec, contract)
        value = out["summary"]
        current = (
            "object"
            if isinstance(value, dict)
            else "array"
            if isinstance(value, list)
            else "string"
            if isinstance(value, str)
            else "null"
            if value is None
            else "boolean"
            if isinstance(value, bool)
            else "number"
        )
        if types and current not in types:
            if "string" in types:
                out["summary"] = json.dumps(value, ensure_ascii=False)
            elif "array" in types:
                item = obj(spec.get("items")).get("type")
                out["summary"] = [
                    json.dumps(value, ensure_ascii=False) if item == "string" else value
                ]
            elif "object" in types:
                out["summary"] = {"text": value}
    set_status_alias(out, variant or contract, False, notes, root=contract)
    return out


def build_partial_result(contract, base, notes=None):
    notes = [] if notes is None else notes
    out = project_to_contract(contract, base, {}, {}, notes)
    variant = select_object_variant(contract, out) or contract
    set_status_alias(out, variant, True, notes, root=contract)
    errors = validate_against_contract(out, contract, notes)
    if errors:
        placeholder = build_schema_placeholder(variant, contract)
        if isinstance(placeholder, dict):
            vprops = obj(variant.get("properties")) if isinstance(variant, dict) else {}
            vclosed = isinstance(variant, dict) and variant.get("additionalProperties") is False

            def implicated(key):
                prefix = "$." + str(key)
                return any(
                    error == prefix
                    or error.startswith(prefix + " ")
                    or error.startswith(prefix + ".")
                    or error.startswith(prefix + "[")
                    for error in errors
                )

            for k, v in placeholder.items():
                if k not in out:
                    out[k] = v
                elif implicated(k):
                    spec = obj(_resolve_safe(vprops[k], contract)) if k in vprops else {}
                    minimum = spec.get("minItems")
                    if (
                        isinstance(out[k], list)
                        and isinstance(v, list)
                        and isinstance(minimum, int)
                        and not isinstance(minimum, bool)
                        and 0 < minimum <= 64
                        and len(out[k]) < minimum
                        and not any(error.startswith("$." + str(k) + "[") for error in errors)
                    ):
                        out[k] = out[k] + v[len(out[k]):]
                    else:
                        out[k] = v
            if vclosed:
                for k in list(out):
                    if k not in vprops:
                        out.pop(k)
            set_status_alias(out, variant, True, notes, root=contract)
            retry = validate_against_contract(out, contract, notes)
            if len(retry) < len(errors):
                errors = retry
    return out, errors

# --- S18-ported prose numeric & multi-citation non-implication helpers ---
_PROSE_LABELS = {
    "files": "文件(?:数|项)?|资料|documents|files",
    "lineages": "谱系|版本族|lineages",
    "conflicts": "冲突|conflicts",
    "questions": "问题|待答问题|questions",
    "claims": "论断|陈述|claims",
    "citations": "引句|引用|citations|sources",
}
_PROSE_LABEL_KEYS = list(_PROSE_LABELS)
_PROSE_CACHE = None
_HAS_DIGIT_PROSE = re.compile(r"\d")
_ANCHOR_RE = re.compile(r"\[[A-Za-z0-9_.-]+:[^\]\s]+\]")
_SKIP_PROSE_KEYS = frozenset(
    {
        "doc_id",
        "version_id",
        "anchor",
        "quote",
        "path",
        "sha256",
        "question_id",
        "id",
        "statement_id",
        "case_id",
        "advisory_issues",
        "blocking_issues",
    }
)


def _prose_init():
    global _PROSE_CACHE
    if _PROSE_CACHE is None:
        name_parts = []
        for idx, (key, label) in enumerate(_PROSE_LABELS.items()):
            name_parts.append(f"(?P<k_{idx}>(?i:{key})|{label})")
        names = "|".join(name_parts)
        scientific = (
            r"(?im)^[ \t]*\d+\.[ \t]+|"
            r"10\.\d{4,9}/[^\s，。；]+|"
            r"(?:https?://[^\s]+|arxiv|pmc(?:id)?|pmid)\s*[:#]?\s*[\d.]+(?:v\d+)?|"
            r"(?:\bv|UTF-|SHA-|Python\s+|Gate\s+|Step\s+|(?:Section|Page|Table|Domain|Figure|Item|para|line)\s*)\d+(?:\.\d+)*(?:-\d+)?|"
            r"(?:条款|条目|规则|步骤|阶段|维度|章节|门禁|表|图)\s*\d+(?:\.\d+)*|"
            r"第\s*\d+\s*[章节页步项条]|(?:页|表|图)\s*\d+|"
            r"(?<![a-z_])(?:n|p|alpha|α|r|R2)\s*[<>=≤≥:≈]+\s*(?:\d*\.)?\d+%?|"
            r"\b\d+\s*/\s*\d+\b"
        )
        _PROSE_CACHE = (
            re.compile(r"(?<!\d)(\d{4})[-年/](\d{1,2})(?:[-月/](\d{1,2})日?|月)?(?!\d)"),
            re.compile(r"(?i)(?<!\d)(?:19|20)\d{2}\s*(?:[-–—至]|vs\.?)\s*(?:19|20)\d{2}(?!\d)"),
            re.compile(scientific),
            re.compile(r"(?<=[;；])[ \t]*\d{1,3}\.[ \t]+"),
            re.compile(r"(?:^|(?<=[;；\s]))\d{1,2}\)[ \t]+", flags=re.M),
            re.compile(r"(?i)\b(?:Q|S|D|L|P|C|F|G|E|R|W|O)\d+(?:-E\d+)?\b"),
            re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]{2,}(?:(?:-[A-Za-z0-9]+)*-\d+[A-Za-z0-9_-]*|\d+[A-Za-z0-9_-]*)(?![A-Za-z0-9_])"),
            re.compile(r"\b(?:19|20)\d{2}\b"),
            re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_.])"),
            re.compile(rf"(?:{names})[总一共数量计为有:：=是了 \t]*(?P<val>\d+)"),
            re.compile(rf"(?P<val>\d+)[ \t]*(?:篇|条|个|项|份|题)?[ \t]*(?:{names})"),
        )
    return _PROSE_CACHE


def extract_verified_numbers(rows, extra_texts=()):
    nums = set()
    for row in rows:
        txt = row.get("text", "") if isinstance(row, dict) else str(row)
        nums.update(re.findall(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_.])", txt))
    for txt in extra_texts:
        if isinstance(txt, str):
            nums.update(re.findall(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_.])", txt))
    return nums


def without_quotes(text, quotes):
    for q in quotes:
        if q and not q.strip().isdigit():
            pattern = (r"(?<!\d)" if q[0].isdigit() else "") + re.escape(q)
            text = re.sub(pattern + (r"(?!\d)" if q[-1].isdigit() else ""), " ", text)
    return text


def verify_prose_numbers(text, counts=None, quotes=(), verified=()):
    if not isinstance(text, str) or not _HAS_DIGIT_PROSE.search(text):
        return []
    counts = counts or {}
    text = without_quotes(text, quotes)
    text = _ANCHOR_RE.sub(" ", text)
    if not _HAS_DIGIT_PROSE.search(text):
        return []
    (
        _date_re, _yrange_re, _sci_re, _semi_re, _paren_re,
        _id_re, _alnum_re, _year_re, _dig_re, _fwd_re, _rev_re,
    ) = _prose_init()
    import datetime

    errors = []

    def check_date(m):
        try:
            datetime.date(int(m[1]), int(m[2]), int(m[3] or 1))
            return " "
        except ValueError:
            errors.append("invalid date " + m[0])
            return " "

    text = _date_re.sub(check_date, text)
    text = _yrange_re.sub(" ", text)
    text = _sci_re.sub(" ", text)
    text = _semi_re.sub(" ", text)
    text = _paren_re.sub(" ", text)
    text = _id_re.sub(" ", text)
    text = _alnum_re.sub(" ", text)

    def check_lbl(m):
        g = m.lastgroup
        if not g or g[0] != "k":
            g = next(k for k, v in m.groupdict().items() if v is not None and k[0] == "k")
        key = _PROSE_LABEL_KEYS[int(g[2:])]
        val = m["val"]
        if key in counts and int(val) != counts[key] and val not in verified:
            errors.append(m[0])
        elif key not in counts and counts and val not in verified:
            errors.append(m[0])
        return " "

    if counts:
        text = _fwd_re.sub(check_lbl, text)
        text = _rev_re.sub(check_lbl, text)
    text = _year_re.sub(" ", text)
    quoted = {q.strip() for q in quotes if q and q.strip().isdigit()}
    vset = {str(x) for x in verified}
    for n in _dig_re.findall(text):
        if n not in vset and n not in quoted:
            errors.append("unverified number " + n)
    return errors


def verify_prose_tree(value, counts=None, quotes=(), verified=(), key=""):
    if key in _SKIP_PROSE_KEYS or key.endswith("_quote"):
        return []
    errs = []
    if isinstance(value, dict):
        for k, v in value.items():
            errs.extend(verify_prose_tree(v, counts, quotes, verified, k))
    elif isinstance(value, list):
        for x in value:
            errs.extend(verify_prose_tree(x, counts, quotes, verified, key))
    elif isinstance(value, str):
        errs.extend(verify_prose_numbers(value, counts, quotes, verified))
    return errs
