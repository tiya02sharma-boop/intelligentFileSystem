"""Text preprocessing and token-aware chunking for all-MiniLM-L6-v2."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import List


# all-MiniLM-L6-v2 has a 256-wordpiece token limit (~170-190 words safely fits).
DEFAULT_CHUNK_WORDS = 170
DEFAULT_OVERLAP_WORDS = 30
MAX_CHUNKS_PER_DOC = 12


def clean_text(text: str) -> str:
    """Normalize Unicode and collapse unnecessary whitespace without aggressive stemming or stop-word removal."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    # Remove non-printable control characters except newlines/tabs
    normalized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", " ", normalized)
    # Collapse repeated punctuation/formatting artifacts like '_____' or '-----'
    normalized = re.sub(r"([_\-=*~#])\1{3,}", " ", normalized)
    # Collapse all whitespace sequences to single spaces
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def tokenize_filename(filename: str, file_path: str = "") -> str:
    """Extract readable words from filename, extension, and parent directory."""
    p = Path(filename)
    stem = p.stem
    # Split camelCase, snake_case, kebab-case, and digits
    stem = re.sub(r"([a-z])([A-Z])", r"\1 \2", stem)
    stem = re.sub(r"[_\-.]+", " ", stem)
    ext = p.suffix.lstrip(".").lower()
    parent_tokens = ""
    if file_path:
        parent = Path(file_path).parent.name
        if parent and parent not in ("/", "."):
            parent_tokens = re.sub(r"[_\-.]+", " ", parent)
    parts = [stem.strip(), ext, parent_tokens.strip()]
    return clean_text(" ".join(x for x in parts if x))


def chunk_text(
    text: str,
    chunk_words: int = DEFAULT_CHUNK_WORDS,
    overlap_words: int = DEFAULT_OVERLAP_WORDS,
    max_chunks: int = MAX_CHUNKS_PER_DOC,
) -> List[str]:
    """Split cleaned text into overlapping chunks respecting the embedding model's token limit."""
    cleaned = clean_text(text)
    if not cleaned:
        return []
    words = cleaned.split(" ")
    if len(words) <= chunk_words:
        return [cleaned]

    chunks: List[str] = []
    step = max(1, chunk_words - overlap_words)
    for start in range(0, len(words), step):
        slice_words = words[start : start + chunk_words]
        if not slice_words:
            break
        chunks.append(" ".join(slice_words))
        if len(chunks) >= max_chunks or start + chunk_words >= len(words):
            break
    return chunks
