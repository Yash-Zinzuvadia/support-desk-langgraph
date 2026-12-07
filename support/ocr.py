"""Extract located image text with Tesseract under explicit quality and time limits."""

import csv
import io
import os
import re
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageOps

from .document_blocks import Block, ExtractionError

MAX_PIXELS = 6_000_000
MAX_REGIONS = 8
OCR_SECONDS = 6
MIN_WORD_CONFIDENCE = 70
MIN_NUMBER_CONFIDENCE = 85


def image_size(width: int, height: int) -> None:
    """Reject empty or overly large images before decoding or rendering."""
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise ExtractionError('image_limit', 'An OCR image exceeds 6 million pixels.')


def tesseract_path() -> str | None:
    """Find the operator's OCR binary or the usual Windows installation."""
    configured = os.getenv('SUPPORT_TESSERACT_EXE')
    if configured:
        return shutil.which(configured)
    found = shutil.which('tesseract')
    if found or os.name != 'nt':
        return found
    standard = Path(os.getenv('ProgramFiles', 'C:/Program Files')) / 'Tesseract-OCR' / 'tesseract.exe'
    return str(standard) if standard.is_file() else None


def recognized_block(tsv: str, location: str) -> Block:
    """Read word confidence and require stronger evidence for any numbers."""
    words = []
    scores = []
    previous = None
    layout_ambiguous = False
    for row in csv.DictReader(io.StringIO(tsv), delimiter='\t', quoting=csv.QUOTE_NONE):
        text = (row.get('text') or '').strip()
        if row.get('level') == '5' and text:
            words.append(text)
            scores.append(float(row['conf']))
            if row.get('left') and row.get('width') and row.get('height'):
                line = (row.get('block_num'), row.get('par_num'), row.get('line_num'))
                left, width, height = (int(row[key]) for key in ('left', 'width', 'height'))
                if previous and previous[0] == line and left - previous[1] > max(32, 3 * height):
                    layout_ambiguous = True
                previous = (line, left + width)
    if not words:
        return Block(location, '', 'ocr', False, 'ocr_no_text')
    confidence = round(sum(scores) / len(scores), 1)
    low = (len(words) < 3 or any(score < MIN_WORD_CONFIDENCE for score in scores)
           or any(any(char.isdigit() for char in word) and score < MIN_NUMBER_CONFIDENCE
                  for word, score in zip(words, scores)))
    issue = 'ocr_low_confidence' if low else 'ocr_ambiguous_layout' if layout_ambiguous else None
    return Block(location, ' '.join(words), 'ocr', issue is None, issue, confidence)


class OCR:
    """Run a bounded local recognition process for one document's image regions."""

    def __init__(self):
        """Track the selected engine, language, and number of recognition attempts."""
        self.binary = tesseract_path()
        self.language = os.getenv('SUPPORT_OCR_LANGUAGE', 'eng')
        if not re.fullmatch(r'[a-z0-9_]{3,12}(?:\+[a-z0-9_]{3,12})?', self.language):
            raise ExtractionError('ocr_language', 'Configure one or two supported Tesseract language IDs.')
        self.engine = None
        self.regions = 0

    def scan_bytes(self, content: bytes, location: str, expected: str | None = None) -> Block:
        """Decode trusted image formats under the pixel cap and honor EXIF rotation."""
        with Image.open(io.BytesIO(content), formats=('PNG', 'JPEG')) as image:
            if expected and image.format != expected:
                raise ExtractionError('image_format', 'The image bytes do not match the filename format.')
            if getattr(image, 'is_animated', False):
                raise ExtractionError('image_format', 'Use a single-frame PNG or JPEG.')
            image_size(*image.size)
            return self.scan(ImageOps.exif_transpose(image), location)

    def scan(self, image: Image.Image, location: str) -> Block:
        """Decode one region and return a warning block when OCR cannot finish safely."""
        if self.binary is None:
            return Block(location, '', 'ocr', False, 'ocr_unavailable')
        if self.regions >= MAX_REGIONS:
            return Block(location, '', 'ocr', False, 'ocr_region_limit')
        self.regions += 1
        image_size(*image.size)
        png = io.BytesIO()
        image.convert('RGB').save(png, format='PNG')
        try:
            if self.engine is None:
                version = subprocess.run([self.binary, '--version'], capture_output=True, timeout=2, check=True)
                self.engine = version.stdout.decode(errors='replace').splitlines()[0][:80]
            result = subprocess.run(
                [self.binary, 'stdin', 'stdout', '-l', self.language, '--psm', '6', 'tsv'],
                input=png.getvalue(), capture_output=True, timeout=OCR_SECONDS, check=True,
                env={**os.environ, 'OMP_THREAD_LIMIT': '1'},
            )
            return recognized_block(result.stdout.decode('utf-8', errors='replace'), location)
        except subprocess.TimeoutExpired:
            return Block(location, '', 'ocr', False, 'ocr_timeout')
        except (OSError, subprocess.CalledProcessError, ValueError, KeyError, IndexError):
            return Block(location, '', 'ocr', False, 'ocr_failed')
