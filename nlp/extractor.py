"""Modular local file content extraction with size, memory, and safety guards."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import fitz  # PyMuPDF
import openpyxl
import pandas as pd
from docx import Document
from PIL import Image
from pptx import Presentation

try:
    import pytesseract
    HAS_PYTESSERACT = True
except Exception:
    HAS_PYTESSERACT = False


MAX_FILE_BYTES = 20 * 1024 * 1024  # 20 MB cap for deep content extraction
MAX_EXTRACTED_CHARS = 80_000       # Memory cap for extracted text

CODE_EXTENSIONS = {
    ".py": "Python",
    ".cpp": "C++",
    ".cc": "C++",
    ".cxx": "C++",
    ".c": "C",
    ".h": "C/C++ Header",
    ".hpp": "C++ Header",
    ".java": "Java",
    ".js": "JavaScript",
    ".ts": "TypeScript",
    ".jsx": "React JavaScript",
    ".tsx": "React TypeScript",
    ".html": "HTML",
    ".css": "CSS",
    ".sql": "SQL",
    ".sh": "Shell Script",
    ".go": "Go",
    ".rs": "Rust",
    ".json": "JSON",
    ".yaml": "YAML",
    ".yml": "YAML",
}

TEXT_EXTENSIONS = {".txt", ".md", ".log", ".rst", ".csv", ".tsv", ".ini", ".cfg", ".env", ".xml"}


@dataclass
class ExtractionResult:
    text: str
    method: str
    success: bool = True
    error: str = ""
    is_empty: bool = False


def is_path_authorized(target_path: str, authorized_roots: List[str]) -> bool:
    """Verify target_path resides inside one of the authorized root directories (no symlink escape)."""
    if not authorized_roots:
        return False
    try:
        resolved = Path(target_path).resolve(strict=True)
        for root in authorized_roots:
            root_resolved = Path(root).resolve(strict=True)
            if resolved == root_resolved or root_resolved in resolved.parents:
                return True
    except Exception:
        return False
    return False


def _truncate(text: str) -> str:
    return text[:MAX_EXTRACTED_CHARS] if len(text) > MAX_EXTRACTED_CHARS else text


def extract_pdf(path: Path) -> ExtractionResult:
    try:
        with fitz.open(str(path)) as doc:
            if doc.is_encrypted:
                return ExtractionResult("", "pymupdf", success=False, error="Password-protected PDF")
            parts: List[str] = []
            total = 0
            for page in doc:
                txt = page.get_text("text") or ""
                if txt:
                    parts.append(txt)
                    total += len(txt)
                if total >= MAX_EXTRACTED_CHARS:
                    break
            joined = _truncate("\n".join(parts))
            return ExtractionResult(joined, "pymupdf", success=True, is_empty=not joined.strip())
    except Exception as exc:
        return ExtractionResult("", "pymupdf", success=False, error=f"Corrupted or unreadable PDF: {exc}")


def extract_docx(path: Path) -> ExtractionResult:
    try:
        doc = Document(str(path))
        parts: List[str] = []
        for p in doc.paragraphs:
            if p.text.strip():
                parts.append(p.text)
        for table in doc.tables:
            for row in table.rows[:50]:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        joined = _truncate("\n".join(parts))
        return ExtractionResult(joined, "python-docx", success=True, is_empty=not joined.strip())
    except Exception as exc:
        return ExtractionResult("", "python-docx", success=False, error=f"Corrupted or unreadable DOCX: {exc}")


def extract_pptx(path: Path) -> ExtractionResult:
    try:
        prs = Presentation(str(path))
        parts: List[str] = []
        for idx, slide in enumerate(prs.slides, start=1):
            slide_bits: List[str] = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        slide_bits.append(t)
                if shape.has_table:
                    for row in shape.table.rows[:20]:
                        cells = [c.text.strip() for c in row.cells if c.text.strip()]
                        if cells:
                            slide_bits.append(" | ".join(cells))
            if slide_bits:
                parts.append(f"Slide {idx}: " + " ".join(slide_bits))
        joined = _truncate("\n".join(parts))
        return ExtractionResult(joined, "python-pptx", success=True, is_empty=not joined.strip())
    except Exception as exc:
        return ExtractionResult("", "python-pptx", success=False, error=f"Corrupted or unreadable PPTX: {exc}")


def extract_txt(path: Path) -> ExtractionResult:
    try:
        raw = path.read_bytes()[:MAX_EXTRACTED_CHARS * 2]
        if b"\x00" in raw:
            return ExtractionResult("", "text", success=False, error="Binary data detected in text file")
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                txt = raw.decode(enc)
                txt = _truncate(txt)
                return ExtractionResult(txt, "text", success=True, is_empty=not txt.strip())
            except UnicodeDecodeError:
                continue
        return ExtractionResult("", "text", success=False, error="Unable to decode text encoding")
    except Exception as exc:
        return ExtractionResult("", "text", success=False, error=f"Unreadable text file: {exc}")


def extract_csv(path: Path) -> ExtractionResult:
    try:
        df = pd.read_csv(str(path), nrows=25)
        cols = [str(c) for c in df.columns.tolist()]
        lines = [f"CSV Columns: {', '.join(cols)}"]
        for _, row in df.head(15).iterrows():
            vals = [f"{c}: {row[c]}" for c in df.columns[:10]]
            lines.append(" | ".join(vals))
        joined = _truncate("\n".join(lines))
        return ExtractionResult(joined, "pandas-csv", success=True, is_empty=len(cols) == 0 and df.empty)
    except Exception as exc:
        return ExtractionResult("", "pandas-csv", success=False, error=f"Corrupted or unreadable CSV: {exc}")


def extract_xlsx(path: Path) -> ExtractionResult:
    try:
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        parts: List[str] = []
        for sheet_name in wb.sheetnames[:5]:
            ws = wb[sheet_name]
            parts.append(f"Worksheet: {sheet_name}")
            row_count = 0
            for row in ws.iter_rows(max_row=25, max_col=15, values_only=True):
                cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                if cells:
                    parts.append(" | ".join(cells))
                    row_count += 1
                if row_count >= 20:
                    break
        wb.close()
        joined = _truncate("\n".join(parts))
        return ExtractionResult(joined, "openpyxl", success=True, is_empty=not joined.strip())
    except Exception as exc:
        return ExtractionResult("", "openpyxl", success=False, error=f"Corrupted or unreadable XLSX: {exc}")


def extract_image_ocr(path: Path) -> ExtractionResult:
    if not HAS_PYTESSERACT or shutil.which("tesseract") is None:
        return ExtractionResult(
            "",
            "ocr-unavailable",
            success=True,
            is_empty=True,
            error="Tesseract OCR binary not installed; using filename/metadata fallback",
        )
    try:
        with Image.open(str(path)) as img:
            img.verify()
        with Image.open(str(path)) as img:
            txt = pytesseract.image_to_string(img)
        joined = _truncate(txt)
        return ExtractionResult(joined, "tesseract-ocr", success=True, is_empty=not joined.strip())
    except Exception as exc:
        return ExtractionResult("", "tesseract-ocr", success=False, error=f"Corrupted or unreadable image: {exc}")


def extract_source_code(path: Path, lang: str) -> ExtractionResult:
    res = extract_txt(path)
    if not res.success:
        return res
    raw = res.text
    comments: List[str] = []
    # Extract line comments, block comments, and Python docstrings without executing code
    for m in re.finditer(r"(?:#|//)(.+)", raw):
        comments.append(m.group(1).strip())
    for m in re.finditer(r"/\*([\s\S]*?)\*/", raw):
        comments.append(m.group(1).strip())
    for m in re.finditer(r'"""([\s\S]*?)"""', raw):
        comments.append(m.group(1).strip())
    snippet = raw[:4000]
    combined = f"Programming Language: {lang}\n"
    if comments:
        combined += "Comments: " + " ".join(comments[:40]) + "\n"
    combined += "Code Content:\n" + snippet
    return ExtractionResult(_truncate(combined), f"source-code ({lang})", success=True, is_empty=not raw.strip())


def extract_content(
    file_path: str,
    authorized_roots: Optional[List[str]] = None,
    enforce_auth: bool = True,
) -> ExtractionResult:
    """Extract text safely from a local file without executing macros or scripts."""
    if enforce_auth and not is_path_authorized(file_path, authorized_roots or []):
        return ExtractionResult("", "auth-blocked", success=False, error="Unauthorized file path")

    path = Path(file_path)
    if not path.exists() or not path.is_file():
        return ExtractionResult("", "missing", success=False, error="File does not exist")

    try:
        size = path.stat().st_size
    except OSError as exc:
        return ExtractionResult("", "stat-error", success=False, error=str(exc))

    if size == 0:
        return ExtractionResult("", "empty", success=True, is_empty=True)

    if size > MAX_FILE_BYTES:
        return ExtractionResult(
            "",
            "size-limit",
            success=True,
            is_empty=True,
            error=f"File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB extraction limit; using metadata",
        )

    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf(path)
    if ext == ".docx":
        return extract_docx(path)
    if ext == ".pptx":
        return extract_pptx(path)
    if ext == ".csv":
        return extract_csv(path)
    if ext in (".xlsx", ".xlsm"):
        return extract_xlsx(path)
    if ext in (".png", ".jpg", ".jpeg"):
        return extract_image_ocr(path)
    if ext in CODE_EXTENSIONS:
        return extract_source_code(path, CODE_EXTENSIONS[ext])
    if ext in TEXT_EXTENSIONS:
        return extract_txt(path)

    return ExtractionResult("", "metadata-fallback", success=True, is_empty=True)
