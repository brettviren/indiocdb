# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Plain text from files (section 6.1).

``extract`` runs in a process of its own with limits on time and memory: these files are untrusted, and
one bad PDF must not stop a job.  That process is this module run as a program.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .units import Unit, pages, sections, whole

PDF = "application/pdf"
_OOXML = "application/vnd.openxmlformats-officedocument."
PPTX, DOCX = _OOXML + "presentationml.presentation", _OOXML + "wordprocessingml.document"
XLSX = _OOXML + "spreadsheetml.sheet"
ODT, ODP = "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.presentation"
PPT, DOC = "application/vnd.ms-powerpoint", "application/msword"
IMAGES = ("image/png", "image/jpeg", "image/tiff", "image/gif", "image/bmp", "image/webp")

SUFFIXES = {
    ".pdf": PDF, ".pptx": PPTX, ".docx": DOCX, ".xlsx": XLSX, ".odt": ODT, ".odp": ODP, ".ppt": PPT, ".doc": DOC,
    ".html": "text/html", ".htm": "text/html", ".tex": "text/x-tex", ".org": "text/x-org", ".rst": "text/x-rst",
    ".md": "text/markdown", ".markdown": "text/markdown", ".txt": "text/plain", ".csv": "text/plain",
    ".log": "text/plain", ".json": "text/plain", ".toml": "text/plain", ".yaml": "text/plain", ".py": "text/plain",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp",
}
_PANDOC = {DOCX: "docx", ODT: "odt", "text/html": "html-native_divs-native_spans", "text/x-tex": "latex",
           "text/x-org": "org", "text/x-rst": "rst"}

#: A page with fewer characters than this is taken for a scan.
SCANNED = 20
#: No more pages of one file than this are read by OCR.
OCR_PAGES = 100
#: A text file is read no further than this.
TEXT_BYTES = 4 * 1024**2
TIMEOUT = 600
MEMORY = 6 * 1024**3


@dataclass
class Extracted:
    units: list[Unit] = field(default_factory=list)
    tool: str = "none"
    fidelity: str = "extracted"  # exact, extracted, ocr


class ExtractError(Exception):
    """A file's text could not be had."""


# -- what a file is -------------------------------------------------------------------------


def sniff(path: Path, name: str | None = None) -> str | None:
    """A file's media type, from its content, then its name; None if nothing is known of it."""
    with open(path, "rb") as f:
        start = f.read(8192)
    by_name = SUFFIXES.get(Path(name or path.name).suffix.lower())
    if b"%PDF-" in start[:1024]:
        return PDF
    if start.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
                if "mimetype" in names:
                    return z.read("mimetype")[:200].decode("ascii", "replace").strip()
        except (zipfile.BadZipFile, OSError):
            return None
        for member, kind in (("ppt/presentation.xml", PPTX), ("word/document.xml", DOCX), ("xl/workbook.xml", XLSX)):
            if member in names:
                return kind
        return "application/zip"
    if start.startswith(b"\xd0\xcf\x11\xe0"):  # the old Office container
        return by_name if by_name in (PPT, DOC) else None
    for magic, kind in ((b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
                        (b"II*\0", "image/tiff"), (b"MM\0*", "image/tiff"), (b"BM", "image/bmp")):
        if start.startswith(magic) and (kind != "image/bmp" or by_name == kind):
            return kind
    if start[:4] == b"RIFF" and start[8:12] == b"WEBP":
        return "image/webp"
    if b"\0" in start:
        return None
    if re.match(rb"\s*(<!doctype html|<html)", start, re.IGNORECASE):
        return "text/html"
    if by_name and by_name.startswith("text/"):
        return by_name
    try:
        start[:-4].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return "text/plain"


# -- the tools --------------------------------------------------------------------------------


def _run(argv: list[str], **options) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", check=False, **options)
    except OSError as exc:
        raise ExtractError(f"cannot run {argv[0]}: {exc}") from None
    if done.returncode:
        said = done.stderr.strip().splitlines() or [f"exit status {done.returncode}"]
        raise ExtractError(f"{argv[0]}: {said[-1]}")
    return done.stdout


def _version(argv: list[str], pattern: str = r"(\d[\w.]*)") -> str:
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    m = re.search(pattern, done.stdout or done.stderr)
    return m[1] if m else ""


def _installed(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def _ocr(image: Path) -> str:
    return _run(["tesseract", str(image), "-", "-l", "eng"]).strip()


def _tesseract() -> str:
    return "tesseract " + _version(["tesseract", "--version"])


def _pdf(path: Path) -> Extracted:
    bodies, landscape, picture, tool = _pdf_pymupdf(path) if _installed("pymupdf") else _pdf_poppler(path)
    empty = [i for i, body in enumerate(bodies) if len(body.strip()) < SCANNED]
    read = 0
    if empty and shutil.which("tesseract"):
        with tempfile.TemporaryDirectory() as scratch:
            for i in empty[:OCR_PAGES]:
                image = picture(i, Path(scratch))
                text = _ocr(image) if image else ""
                if len(text) > len(bodies[i].strip()):
                    bodies[i], read = text, read + 1
    if read:
        tool += " + " + _tesseract()
    kind = "slide" if landscape else "page"
    return Extracted(pages("\f".join(b.replace("\f", " ") for b in bodies) + "\f", kind), tool,
                     "ocr" if read and read * 2 > len(bodies) else "extracted")


def _pdf_pymupdf(path: Path):
    import pymupdf
    pymupdf.TOOLS.mupdf_display_errors(False)
    doc = pymupdf.open(path, filetype="pdf")
    if doc.needs_pass:
        raise ExtractError("the PDF wants a password")
    bodies = [page.get_text(sort=True) for page in doc]
    landscape = bool(doc.page_count) and doc[0].rect.width > doc[0].rect.height

    def picture(i: int, folder: Path) -> Path:
        image = folder / f"{i}.png"
        doc[i].get_pixmap(dpi=200).save(image)
        return image
    return bodies, landscape, picture, f"pymupdf {pymupdf.VersionBind}"


def _pdf_poppler(path: Path):
    if not shutil.which("pdftotext"):
        raise ExtractError("no program to read PDF files: install poppler-utils, or indiocdb[pdf]")
    text = _run(["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"])
    bodies = text.split("\f")
    if len(bodies) > 1:
        bodies.pop()  # a form feed ends every page
    told = _run(["pdfinfo", str(path)]) if shutil.which("pdfinfo") else ""
    m = re.search(r"Page size:\s*([\d.]+) x ([\d.]+)", told)

    def picture(i: int, folder: Path) -> Path | None:
        if not shutil.which("pdftoppm"):
            return None
        _run(["pdftoppm", "-r", "200", "-f", str(i + 1), "-l", str(i + 1), "-singlefile", "-png", str(path),
              str(folder / str(i))])
        return folder / f"{i}.png"
    return (bodies, bool(m) and float(m[1]) > float(m[2]), picture,
            "pdftotext " + _version(["pdftotext", "-v"]))


def _pptx(path: Path) -> Extracted:
    if not _installed("pptx"):
        return _office(path)
    from importlib.metadata import version

    from pptx import Presentation
    out = []

    def walk(shapes):
        for shape in shapes:
            if getattr(shape, "shapes", None) is not None:  # a group
                yield from walk(shape.shapes)
            else:
                yield shape

    for number, slide in enumerate(Presentation(str(path)).slides, 1):
        title = slide.shapes.title
        heading = " ".join(title.text_frame.text.split()) if title is not None and title.has_text_frame else ""
        lines = [heading] if heading else []
        for shape in walk(slide.shapes):
            if title is not None and shape.shape_id == title.shape_id:
                continue
            if shape.has_text_frame:
                lines += [("  " * p.level) + t for p in shape.text_frame.paragraphs
                          if (t := "".join(r.text for r in p.runs).strip())]
            elif getattr(shape, "has_table", False):
                lines += [" | ".join(c.text.strip() for c in row.cells) for row in shape.table.rows]
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            lines += ["", "Notes: " + notes] if notes else []
        if body := "\n".join(lines).strip():
            out.append(Unit("slide", f"slide {number}", body, page=number, heading=heading or None))
    return Extracted(out, "python-pptx " + version("python-pptx"))


def _office(path: Path) -> Extracted:
    """Old and OpenDocument presentations and documents, through PDF."""
    program = shutil.which("soffice") or shutil.which("libreoffice")
    if not program:
        return Extracted()
    with tempfile.TemporaryDirectory() as scratch:
        _run([program, f"-env:UserInstallation=file://{scratch}/profile", "--headless", "--norestore",
              "--convert-to", "pdf", "--outdir", scratch, str(path)])
        made = next(Path(scratch).glob("*.pdf"), None)
        if made is None:
            raise ExtractError("LibreOffice could not convert the file")
        out = _pdf(made)
    out.tool = "libreoffice + " + out.tool
    return out


def _markup(kind: str) -> Callable[[Path], Extracted]:
    def run(path: Path) -> Extracted:
        if not shutil.which("pandoc"):
            return Extracted()
        text = _run(["pandoc", "--sandbox", "-f", _PANDOC[kind], "-t", "gfm-raw_html", "--wrap=none", str(path)])
        return Extracted(sections(text), "pandoc " + _version(["pandoc", "--version"]))
    return run


def _text(path: Path) -> str:
    with open(path, "rb") as f:
        return f.read(TEXT_BYTES).decode("utf-8", "replace")


def _image(path: Path) -> Extracted:
    if not shutil.which("tesseract"):
        return Extracted()
    text = _ocr(path)
    return Extracted([whole(text, "image")] if text else [], _tesseract(), "ocr")


def tool_for(kind: str | None) -> Callable[[Path], Extracted] | None:
    if kind == PDF:
        return _pdf
    if kind == PPTX:
        return _pptx
    if kind in (PPT, DOC, ODP):
        return _office
    if kind in _PANDOC:
        return _markup(kind)
    if kind == "text/markdown":
        return lambda path: Extracted(sections(_text(path)), "text", "exact")
    if kind == "text/plain":
        return lambda path: Extracted([whole(text)] if (text := _text(path).strip()) else [], "text", "exact")
    if kind in IMAGES:
        return _image
    return None


# -- in a process of its own -----------------------------------------------------------------------


def extract(path: Path, media_type: str | None, timeout: float = TIMEOUT) -> Extracted:
    """The text of a file; no units if there is no tool for its kind."""
    if tool_for(media_type) is None:
        return Extracted()
    # an annexed file's own name is a long key: give the tools a plain one
    argv = [sys.executable, "-m", "indiocdb.text.extract", str(Path(path).resolve()), media_type]
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as p:
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ExtractError(f"took longer than {timeout:.0f} s") from None
        finally:
            try:
                os.killpg(p.pid, signal.SIGKILL)  # and whatever it started
            except (ProcessLookupError, PermissionError):
                pass
    if p.returncode:
        said = err.decode("utf-8", "replace").strip().splitlines() or [f"ended with status {p.returncode}"]
        raise ExtractError(said[-1][:300])
    data = json.loads(out)
    return Extracted([Unit(**u) for u in data["units"]], data["tool"], data["fidelity"])


def main(argv: list[str]) -> int:
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    path, kind = Path(argv[0]), argv[1]
    try:
        out = tool_for(kind)(path)
    except ExtractError as exc:
        print(exc, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - a library's own complaint about a damaged file
        print(f"{type(exc).__name__}: {exc}".replace("\n", " "), file=sys.stderr)
        return 1
    # no unpaired surrogates or NULs, which SQLite would not take
    text = json.dumps({"units": [asdict(u) for u in out.units], "tool": out.tool, "fidelity": out.fidelity})
    sys.stdout.write(text.replace("\\u0000", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
