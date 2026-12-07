"""Shared evidence blocks and input limits for the document extractors."""

from dataclasses import dataclass
from pathlib import Path

PARSER_VERSION = 'blocks-v1'
MAX_TEXT_BYTES = 64 * 1024
MAX_HTML_BYTES = 512 * 1024
MAX_BINARY_BYTES = 8 * 1024 * 1024
MAX_CHUNK_BYTES = 620
MAX_BLOCKS = 100
MAX_ROWS = 100
MAX_COLUMNS = 16
FORMATS = {
    '.txt': 'text', '.md': 'markdown', '.markdown': 'markdown',
    '.html': 'html', '.htm': 'html', '.pdf': 'pdf', '.docx': 'docx',
    '.png': 'png', '.jpg': 'jpeg', '.jpeg': 'jpeg', '.csv': 'csv', '.xlsx': 'xlsx',
}


class ExtractionError(ValueError):
    """Carry a stable extraction failure code and an operator-safe message."""

    def __init__(self, code: str, message: str):
        """Record a diagnostic code without including document content."""
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Block:
    """A located paragraph, table row, caption, or recognized image region."""

    location: str
    text: str
    kind: str = 'text'
    complete: bool = True
    issue: str | None = None
    confidence: float | None = None


@dataclass(frozen=True)
class Extraction:
    """Carry readable blocks, extraction warnings, and reproducibility metadata."""

    blocks: list[Block]
    warnings: list[str]
    processing: dict


def file_format(filename: str) -> str:
    """Map known file suffixes to explicit parsers."""
    format_name = FORMATS.get(Path(filename).suffix.lower())
    if format_name is None:
        raise ExtractionError('unsupported_format', 'Use UTF-8 TXT, Markdown, HTML, PDF, DOCX, PNG, JPEG, CSV, or XLSX.')
    return format_name


def input_limit(format_name: str) -> int:
    """Choose the maximum bytes read for this document type."""
    if format_name == 'html':
        return MAX_HTML_BYTES
    if format_name in {'text', 'markdown', 'csv'}:
        return MAX_TEXT_BYTES
    return MAX_BINARY_BYTES


def utf8_text(content: bytes) -> str:
    """Decode a strict UTF-8 text source and reject binary control characters."""
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise ExtractionError('invalid_encoding', 'The file must be valid UTF-8.') from None
    if any(ord(char) < 32 and char not in '\n\r\t' for char in text):
        raise ExtractionError('invalid_encoding', 'The file contains binary control characters.')
    return text


def location_label(label: str, detail: str) -> str:
    """Keep a readable location within the retrieval tool's metadata budget."""
    prefix = label.encode('utf-8')[:72].decode('utf-8', errors='ignore')
    return f'{prefix} · {detail}' if prefix else detail


def split_block(block: Block) -> list[Block]:
    """Keep small complete evidence or split long text into discovery-only excerpts."""
    words = block.text.split()
    if not words:
        return []
    if any(len(word.encode()) > MAX_CHUNK_BYTES for word in words):
        raise ExtractionError('word_limit', 'A word exceeds the chunk size limit.')
    text = ' '.join(words)
    if len(text.encode()) <= MAX_CHUNK_BYTES:
        return [Block(block.location, text, block.kind, block.complete, block.issue, block.confidence)]
    chunks = []
    part = ''
    for word in words:
        candidate = f'{part} {word}' if part else word
        if len(candidate.encode()) > MAX_CHUNK_BYTES:
            chunks.append(Block(block.location, part, block.kind, False, block.issue, block.confidence))
            part = word
        else:
            part = candidate
    chunks.append(Block(block.location, part, block.kind, False, block.issue, block.confidence))
    return chunks


def table_blocks(rows: list, location: str, *, issue: str | None = None, row_issues=None, kind='table') -> list[Block]:
    """Keep headers with their values and quarantine rows with uncertain alignment."""
    if not rows:
        return []
    if len(rows) > MAX_ROWS or any(len(row) > MAX_COLUMNS for _, row in rows):
        raise ExtractionError('table_limit', 'A table exceeds 100 rows or 16 columns.')
    header = [' '.join(str(value).split()) if value is not None else '' for value in rows[0][1]]
    valid_headers = (bool(header) and all(value and any(char.isalpha() for char in value) for value in header)
                     and len(set(value.casefold() for value in header)) == len(header))
    blocks = []
    for number, values in rows[1:]:
        values = [' '.join(str(value).split()) if value is not None else '' for value in values]
        if not any(values):
            continue
        reason = issue or (row_issues or {}).get(number)
        if not reason and (not valid_headers or len(values) != len(header) or not all(values)):
            reason = 'ambiguous_table'
        pairs = [f'{name}: {value}' for name, value in zip(header, values)]
        body = ' | '.join(pairs) if reason is None else ' | '.join(values)
        blocks.append(Block(f'{location} · row {number}', body, kind, reason is None, reason))
    return blocks
