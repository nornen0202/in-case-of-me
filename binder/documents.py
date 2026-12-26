"""Turns binder files into chunks of text that can be searched and quoted."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

MAX_CHUNK_CHARS = 1200


@dataclass(frozen=True)
class Document:
    name: str
    title: str
    text: str


@dataclass(frozen=True)
class Chunk:
    id: str
    document: str
    title: str
    section: str
    text: str


def read_document(name: str, data: bytes) -> Document:
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf":
        text = "\n\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    elif suffix in (".md", ".txt"):
        text = data.decode("utf-8")
    else:
        raise ValueError(f"unsupported file type: {name}")
    heading = re.search(r"^# (.+)$", text, re.MULTILINE)
    return Document(name, heading.group(1).strip() if heading else Path(name).stem, text)


def read_folder(folder: Path) -> list[Document]:
    return [read_document(p.name, p.read_bytes()) for p in sorted(folder.iterdir()) if p.is_file()]


def split(document: Document) -> list[Chunk]:
    """One chunk per section. Long sections are cut between paragraphs, never inside one."""
    chunks: list[Chunk] = []
    for part in re.split(r"(?m)^(?=#{1,3} )", document.text):
        if not part.strip():
            continue
        first, _, rest = part.partition("\n")
        section = first.lstrip("# ").strip() if first.startswith("#") else ""
        if section and not rest.strip():
            continue  # a heading with nothing under it
        for text in _pack(part.strip()):
            chunks.append(
                Chunk(f"{document.name}#{len(chunks) + 1}", document.name, document.title, section, text)
            )
    return chunks


def _pack(text: str) -> list[str]:
    pieces: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text):
        if pieces and len(pieces[-1]) + len(paragraph) + 2 <= MAX_CHUNK_CHARS:
            pieces[-1] += "\n\n" + paragraph
        else:
            pieces.append(paragraph)
    return pieces
