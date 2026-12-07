"""Extract policy evidence from local text, office documents, HTML, images, and PDFs."""

import csv
import io
import math
import re
from pathlib import PurePosixPath
from zipfile import ZipFile

from .document_blocks import (
    MAX_BLOCKS, MAX_COLUMNS, MAX_ROWS, PARSER_VERSION, Block, Extraction, ExtractionError,
    input_limit, location_label, split_block, table_blocks, utf8_text,
)

MAX_ARCHIVE_ENTRIES = 256
MAX_EXPANDED_BYTES = 24 * 1024 * 1024
MAX_PAGES = 12


def plain_blocks(content: bytes, markdown: bool) -> list[Block]:
    """Read paragraphs in order and preserve Markdown headings and line references."""
    text = utf8_text(content)
    blocks = []
    paragraph = []
    start = 1
    heading = ''

    def flush(end: int):
        """Finish the active paragraph when a heading or empty line appears."""
        if paragraph:
            lines = f'lines {start}–{end}' if start != end else f'line {start}'
            blocks.append(Block(location_label(heading, lines), ' '.join(paragraph)))
            paragraph.clear()

    lines = text.splitlines()
    for number, line in enumerate(lines, 1):
        label = re.fullmatch(r'#{1,6}\s+(.+)', line.strip()) if markdown else None
        if label or not line.strip():
            flush(number - 1)
            if label:
                heading = label.group(1)
        else:
            if not paragraph:
                start = number
            paragraph.append(line.strip())
    flush(len(lines))
    return blocks


def validate_office_archive(content: bytes) -> None:
    """Check ZIP paths, member count, expansion, and compressed Office payloads."""
    with ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        names = {entry.filename for entry in entries}
        if (len(entries) > MAX_ARCHIVE_ENTRIES or len(names) != len(entries)
                or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES):
            raise ExtractionError('archive_limit', 'The Office archive exceeds its expansion or entry limit.')
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if (path.is_absolute() or '..' in path.parts or '\\' in entry.filename or entry.flag_bits & 1
                    or entry.file_size > input_limit('docx')
                    or entry.file_size > 500 * max(entry.compress_size, 1)):
                raise ExtractionError('archive_limit', 'The Office archive contains an unsafe entry.')
        if any(name.lower().endswith('vbaproject.bin') for name in names):
            raise ExtractionError('active_content', 'Macro-enabled Office documents are unsupported.')


def csv_blocks(content: bytes) -> list[Block]:
    """Read small comma-delimited FAQ rows and leave spreadsheet formulas inert."""
    rows = []
    formula_rows = {}
    for number, row in enumerate(csv.reader(io.StringIO(utf8_text(content)), strict=True), 1):
        if number > MAX_ROWS or len(row) > MAX_COLUMNS:
            raise ExtractionError('table_limit', 'A CSV exceeds 100 rows or 16 columns.')
        if not any(cell.strip() for cell in row):
            continue
        if any(cell.lstrip().startswith(('=', '@', '+')) or re.match(r'^\s*-[^0-9 .]', cell) for cell in row):
            formula_rows[number] = 'formula_omitted'
            row = ['[formula row omitted]'] * len(row)
        rows.append((number, row))
    if rows and rows[0][0] in formula_rows:
        raise ExtractionError('formula_omitted', 'The CSV header contains a formula-like value.')
    return table_blocks(rows, 'CSV', row_issues=formula_rows, kind='csv')


def xlsx_merged_sheets(content: bytes) -> set[str]:
    """Find merged ranges and reject large or corrupt sheet coordinates before loading."""
    from defusedxml.ElementTree import fromstring
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string

    merged = set()
    with ZipFile(io.BytesIO(content)) as archive:
        for name in archive.namelist():
            if not name.startswith('xl/worksheets/') or '/_rels/' in name or not name.endswith('.xml'):
                continue
            sheet = fromstring(archive.read(name))
            max_row = max_col = 0
            for cell in sheet.findall('.//{*}c'):
                col, row = coordinate_from_string(cell.attrib.get('r', 'A1'))
                max_row = max(max_row, row)
                max_col = max(max_col, column_index_from_string(col))
            row_nodes = sheet.findall('.//{*}row')
            if (max_row > MAX_ROWS or max_col > MAX_COLUMNS or len(row_nodes) > MAX_ROWS
                    or any(not 1 <= int(node.get('r', '1')) <= MAX_ROWS for node in row_nodes)):
                raise ExtractionError('table_limit', 'An XLSX sheet exceeds 100 rows or 16 columns.')
            if sheet.find('.//{*}mergeCell') is not None:
                merged.add('/' + name)
    return merged


def xlsx_blocks(content: bytes) -> list[Block]:
    """Extract visible sheets without formulas, cached formula values, or external links."""
    from openpyxl import load_workbook

    validate_office_archive(content)
    merged = xlsx_merged_sheets(content)
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
    blocks = []
    try:
        if len(book.worksheets) > 8:
            raise ExtractionError('table_limit', 'Use at most eight sheets in one workbook.')
        for sheet in book.worksheets:
            if sheet.sheet_state != 'visible':
                continue
            sheet.reset_dimensions()
            rows = []
            formula_rows = {}
            for number, cells in enumerate(sheet.iter_rows(max_col=MAX_COLUMNS, max_row=MAX_ROWS), 1):
                used = [index for index, cell in enumerate(cells) if cell.value is not None]
                if not used:
                    continue
                cells = cells[:used[-1] + 1]
                if any(cell.data_type == 'f' for cell in cells):
                    formula_rows[number] = 'formula_omitted'
                rows.append((number, [None if cell.data_type == 'f' else cell.value for cell in cells]))
            if rows and rows[0][0] in formula_rows:
                raise ExtractionError('formula_omitted', 'An XLSX header contains a formula.')
            label = location_label(f'Sheet {sheet.title}', 'table')
            issue = 'ambiguous_table' if sheet._worksheet_path in merged or '/' + sheet._worksheet_path in merged else None
            blocks.extend(table_blocks(rows, label, issue=issue, row_issues=formula_rows, kind='xlsx'))
            for number in formula_rows:
                if not any(block.location == f'{label} · row {number}' for block in blocks):
                    blocks.append(Block(f'{label} · row {number}', '', 'xlsx', False, 'formula_omitted'))
    finally:
        book.close()
    return blocks


def html_blocks(content: bytes) -> list[Block]:
    """Extract visible headings, paragraphs, and tables without running or loading anything."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(utf8_text(content), 'html.parser')
    for element in soup.select('script,style,iframe,object,embed,form,template,noscript,svg,head,[hidden],[aria-hidden="true"]'):
        element.decompose()
    for element in soup.select('[style]'):
        if re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', element['style'], re.I):
            element.decompose()
    blocks = []
    heading = ''
    paragraphs = tables = 0
    for node in soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'li', 'table']):
        if node.find_parent('table') or (node.name in {'p', 'li'} and node.find_parent('li')):
            continue
        if node.name.startswith('h'):
            heading = node.get_text(' ', strip=True)
        elif node.name == 'table':
            tables += 1
            rows = []
            for number, row in enumerate(node.find_all('tr'), 1):
                cells = row.find_all(['th', 'td'], recursive=False)
                rows.append((number, [cell.get_text(' ', strip=True) for cell in cells]))
            complex_table = node.find('table') or node.find(attrs={'rowspan': True}) or node.find(attrs={'colspan': True})
            blocks.extend(table_blocks(rows, location_label(heading, f'table {tables}'),
                                       issue='ambiguous_table' if complex_table else None))
        else:
            paragraphs += 1
            blocks.append(Block(location_label(heading, f'paragraph {paragraphs}'), node.get_text(' ', strip=True)))
    if not blocks:
        body = (soup.body or soup).get_text(' ', strip=True)
        if body:
            blocks.append(Block('HTML body', body, complete=False, issue='unstructured_html'))
    return blocks


def docx_blocks(content: bytes, ocr) -> list[Block]:
    """Read document-order paragraphs and tables and OCR embedded PNG/JPEG images."""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table

    validate_office_archive(content)
    document = Document(io.BytesIO(content))
    blocks = []
    heading = ''
    tables = 0
    for number, item in enumerate(document.iter_inner_content(), 1):
        if isinstance(item, Table):
            tables += 1
            detail = f'table {tables}'
            label = location_label(heading, detail)
            if len(item.rows) > MAX_ROWS or len(item.columns) > MAX_COLUMNS:
                raise ExtractionError('table_limit', 'A DOCX table exceeds 100 rows or 16 columns.')
            merged = item._element.xpath('.//w:gridSpan | .//w:vMerge | .//w:tbl')
            rows = [(index, [cell.text for cell in row.cells]) for index, row in enumerate(item.rows, 1)]
            blocks.extend(table_blocks(rows, label, issue='ambiguous_table' if merged else None))
        else:
            style = item.style.name if item.style else ''
            if style.startswith('Heading'):
                heading = item.text
            detail = f'paragraph {number}'
            label = location_label(heading, detail)
            if item.text.strip() and not style.startswith('Heading'):
                blocks.append(Block(label, item.text, 'caption' if style == 'Caption' else 'text'))
        for index, image in enumerate(item._element.xpath('.//a:blip'), 1):
            image_label = location_label(heading, f'{detail} · image {index}')
            relationship = image.get(qn('r:embed'))
            part = document.part.related_parts.get(relationship)
            if part is None or part.content_type not in {'image/png', 'image/jpeg'}:
                blocks.append(Block(image_label, '', 'ocr', False, 'unsupported_embedded_image'))
            else:
                blocks.append(ocr.scan_bytes(part.blob, image_label))
    return blocks


def pdf_ocr_region(page, box, ocr, label: str) -> Block:
    """Render one PDF region at up to 180 DPI within the same OCR pixel limit."""
    from .ocr import MAX_PIXELS, MAX_REGIONS

    if ocr.binary is None or ocr.regions >= MAX_REGIONS:
        return Block(label, '', 'ocr', False, 'ocr_unavailable' if ocr.binary is None else 'ocr_region_limit')
    width, height = page.width, page.height
    dpi = min(180, math.floor(72 * math.sqrt((MAX_PIXELS - 40_000) / (width * height))))
    if dpi < 72:
        raise ExtractionError('image_limit', 'A PDF page is too large to render safely.')
    region = page.crop(box) if box else page
    return ocr.scan(region.to_image(resolution=dpi).original, label)


def pdf_blocks(content: bytes, ocr) -> list[Block]:
    """Extract ruled tables, native page text, and OCR for full scans or image regions."""
    import pdfplumber

    blocks = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        if len(pdf.pages) > MAX_PAGES:
            raise ExtractionError('page_limit', 'A PDF may contain at most 12 pages.')
        for index, page in enumerate(pdf.pages, 1):
            label = f'Page {index}'
            if len(page.chars) > 20_000 or any(len(page.objects.get(kind, [])) > 2_000 for kind in ('rect', 'line', 'curve', 'image')):
                raise ExtractionError('page_limit', 'A PDF page exceeds its character or object limits.')
            tables = page.find_tables()
            if len(tables) > 12:
                raise ExtractionError('table_limit', 'A PDF page contains too many table regions.')
            for table_index, table in enumerate(tables, 1):
                rows = list(enumerate(table.extract(), 1))
                blocks.extend(table_blocks(rows, f'{label} · table {table_index}'))

            def outside_table(character):
                """Exclude table characters from the free-text evidence path."""
                if character['object_type'] != 'char':
                    return True
                x = (character['x0'] + character['x1']) / 2
                y = (character['top'] + character['bottom']) / 2
                return all(not (left <= x <= right and top <= y <= bottom)
                           for left, top, right, bottom in (table.bbox for table in tables))

            native = page.filter(outside_table)
            lines = native.extract_text_lines(strip=True, return_chars=True)
            paragraph = []
            last_bottom = None
            ambiguous = False
            for line in lines:
                if last_bottom is not None and line['top'] - last_bottom > 9:
                    blocks.append(Block(label, ' '.join(paragraph), complete=not ambiguous,
                                        issue='ambiguous_pdf_layout' if ambiguous else None))
                    paragraph = []
                    ambiguous = False
                paragraph.append(line['text'])
                characters = [character for character in line['chars'] if character['text'].strip()]
                ambiguous = ambiguous or any(right['x0'] - left['x1'] > 36
                                             for left, right in zip(characters, characters[1:]))
                last_bottom = line['bottom']
            if paragraph:
                blocks.append(Block(label, ' '.join(paragraph), complete=not ambiguous,
                                    issue='ambiguous_pdf_layout' if ambiguous else None))
            if not page.chars and page.images:
                blocks.append(pdf_ocr_region(page, None, ocr, label))
            elif page.chars:
                for image_index, image in enumerate(page.images, 1):
                    left, top, right, bottom = page.bbox
                    box = (max(left, image['x0']), max(top, image['top']),
                           min(right, image['x1']), min(bottom, image['bottom']))
                    if box[2] - box[0] < 90 or box[3] - box[1] < 30 or page.crop(box).chars:
                        continue
                    blocks.append(pdf_ocr_region(page, box, ocr, f'{label} · image {image_index}'))
            page.close()
    return blocks


def extract(content: bytes, format_name: str) -> Extraction:
    """Dispatch a validated input and bound the text retained from all its blocks."""
    if len(content) > input_limit(format_name):
        raise ExtractionError('file_limit', 'The document exceeds the byte limit for its format.')
    processing = {'parser': PARSER_VERSION, 'format': format_name}
    if format_name in {'text', 'markdown'}:
        blocks = plain_blocks(content, format_name == 'markdown')
    elif format_name in {'csv', 'xlsx', 'html'}:
        blocks = {'csv': csv_blocks, 'xlsx': xlsx_blocks, 'html': html_blocks}[format_name](content)
    else:
        from .ocr import OCR

        ocr = OCR()
        if format_name == 'docx':
            blocks = docx_blocks(content, ocr)
        elif format_name == 'pdf':
            blocks = pdf_blocks(content, ocr)
        else:
            blocks = [ocr.scan_bytes(content, 'Image 1', format_name.upper())]
        if any(block.kind == 'ocr' for block in blocks):
            processing.update(ocr=ocr.engine, ocr_language=ocr.language)
    warnings = sorted({block.issue for block in blocks if block.issue})
    chunks = [piece for block in blocks for piece in split_block(block)]
    if not chunks:
        reason = warnings[0] if warnings else 'no_text'
        raise ExtractionError(reason, 'No usable text was extracted. Inspect the source and OCR setup.')
    if len(chunks) > MAX_BLOCKS:
        raise ExtractionError('chunk_limit', 'A document may produce at most 100 passages.')
    return Extraction(chunks, warnings, processing)
