"""One file per disposable sandbox. stdin bytes -> bounded JSON, never HTML."""

import io
import json
import re
import resource
import subprocess
import sys
import zipfile
from xml.etree import ElementTree as XML

MIB = 1024 * 1024
MAX_INPUT = 20 * MIB
MAX_REPLY = 4 * MIB
MAX_PIXELS = 12_000_000


def deskew(image):
    import cv2
    import numpy as np

    h, w = image.shape
    ratio = min(1, 800 / max(h, w))
    thumb = cv2.resize(image, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
    mask = cv2.threshold(thumb, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]

    def rotate(src, angle, border):
        y, x = src.shape
        matrix = cv2.getRotationMatrix2D((x / 2, y / 2), angle, 1)
        return cv2.warpAffine(src, matrix, (x, y), borderValue=border)

    scores = {a: np.var(rotate(mask, a, 0).sum(axis=1)) for a in range(-10, 11)}
    best = max(scores, key=scores.get)
    return rotate(image, best, 255) if scores[best] > 1.15 * scores[0] else image


def ocr(image):
    import cv2

    if image is None or image.size > MAX_PIXELS:
        raise ValueError
    if min(image.shape) < 80 or image.size < 40000:
        return ""
    cv2.setNumThreads(1)
    ok, png = cv2.imencode(".png", deskew(image))
    if not ok:
        raise ValueError
    return subprocess.run(
        [
            "/usr/bin/tesseract",
            "stdin",
            "stdout",
            "--tessdata-dir",
            "/languages",
            "-l",
            "eng+fra+ara",
        ],
        input=png.tobytes(),
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout.decode()


def pdf(data):
    import pypdfium2 as p

    with p.PdfDocument(data) as book:
        if len(book) > 150:
            raise ValueError
        for i, page in enumerate(book):
            try:
                text = page.get_textpage().get_text_bounded()
                used = False
                if sum(c.isalnum() for c in text) < 20:
                    w, h = page.get_size()
                    if min(w, h) <= 0 or max(w, h) > 6000:
                        raise ValueError
                    scale = min(2, (MAX_PIXELS * 0.95 / (w * h)) ** 0.5)
                    bitmap = page.render(scale=scale, grayscale=True)
                    recognized = ocr(
                        bitmap.to_numpy().reshape(bitmap.height, bitmap.width)
                    )
                    if recognized.strip():
                        used = True
                        if text.strip() not in recognized:
                            text += "\n" + recognized
                        else:
                            text = recognized
                yield f"Page {i + 1}", text, used
            finally:
                page.close()


def xml(book, name):
    raw = book.read(name)
    if b"<!" in raw or b"\0" in raw:
        raise ValueError
    return XML.fromstring(raw)


def office(data, kind):
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        entries = book.infolist()
        if (
            len(entries) > 2000
            or len(set(book.namelist())) != len(entries)
            or sum(i.file_size for i in entries) > 64 * MIB
        ):
            raise ValueError
        for i in entries:
            if (
                i.flag_bits & 1
                or i.filename.startswith("/")
                or ".." in i.filename.split("/")
                or "\\" in i.filename
                or i.filename.lower().endswith(("vbaproject.bin", ".exe"))
                or i.file_size > max(256 * 1024, 250 * i.compress_size)
            ):
                raise ValueError
        if (
            "[Content_Types].xml" not in book.namelist()
            or b"macroenabled" in book.read("[Content_Types].xml").lower()
        ):
            raise ValueError
        if kind == "pptx":
            # Relationship order, not lexical ZIP order (slide10 vs slide2).
            rels = {
                r.get("Id"): r.get("Target", "")
                for r in xml(book, "ppt/_rels/presentation.xml.rels")
                if not r.get("TargetMode")
            }
            for n, slide in enumerate(
                xml(book, "ppt/presentation.xml").findall(".//{*}sldId"), 1
            ):
                target = rels[next(v for k, v in slide.items() if k.endswith("}id"))]
                if not re.fullmatch(r"slides/slide\d+\.xml", target):
                    raise ValueError
                root = xml(book, "ppt/" + target)
                yield (
                    f"Slide {n}",
                    " ".join(t.text or "" for t in root.iterfind(".//{*}t")),
                    False,
                )
        elif kind == "docx":
            import kreuzberg as k

            if "word/document.xml" not in book.namelist():
                raise ValueError
            cfg = k.ExtractionConfig(use_cache=False, disable_ocr=True)
            result = k.extract_bytes_sync(
                data,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                config=cfg,
            )
            yield "Document", result.content, False
        elif kind == "xlsx":
            from python_calamine import CalamineWorkbook

            with CalamineWorkbook.from_filelike(io.BytesIO(data)) as workbook:
                for name in workbook.sheet_names:
                    sheet = workbook.get_sheet_by_name(name)
                    if sheet.start is None:
                        continue
                    if sheet.width * sheet.height > 500000:
                        raise ValueError
                    for n, row in enumerate(sheet.to_python(), sheet.start[0] + 1):
                        yield (
                            f"{name[:100]} · Row {n}",
                            " | ".join(str(cell) for cell in row if cell != ""),
                            False,
                        )


def extract(data, kind):
    if kind == "check" and not data:
        import importlib
        from pathlib import Path

        for mod in ("cv2", "kreuzberg", "pypdfium2", "python_calamine"):
            importlib.import_module(mod)
        if any(
            Path(p).exists()
            for p in (
                "/var/lib/mailrag",
                "/run/mailrag",
                "/run/mailrag-embed",
                "/opt/mailrag",
                "/home",
                "/etc/mailrag",
            )
        ):
            raise RuntimeError("Unexpected sandbox path")
        langs = (
            subprocess.check_output(
                ["/usr/bin/tesseract", "--tessdata-dir", "/languages", "--list-langs"],
                timeout=5,
            )
            .decode()
            .splitlines()
        )
        if not {"eng", "fra", "ara"}.issubset(langs):
            raise ValueError
        yield "Check", "Ready", False
    elif kind == "txt":
        if b"\0" in data:
            raise ValueError
        yield "Text", data.decode("utf-8-sig"), False
    elif kind == "pdf" and data.startswith(b"%PDF-"):
        yield from pdf(data)
    elif kind in ("png", "jpg") and data.startswith(
        (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")
    ):
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
        yield "Image", ocr(image), True
    elif kind in ("docx", "pptx", "xlsx") and data.startswith(b"PK\x03\x04"):
        yield from office(data, kind)
    else:
        raise ValueError


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (65, 70))
    resource.setrlimit(resource.RLIMIT_AS, (1536 * MIB, 1536 * MIB))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_REPLY, MAX_REPLY))
    sys.path.insert(0, "/packages")
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise ValueError
    sections = []
    length = 0
    for label, text, used in extract(data, sys.argv[1]):
        text = text.replace("\x00", "").strip()
        length += len(text)
        if length > 1_000_000 or len(sections) >= 10000:
            raise ValueError
        if text:
            sections.append((label, text, used))
    reply = json.dumps(sections, ensure_ascii=False).encode()
    if len(reply) > MAX_REPLY:
        raise ValueError
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
