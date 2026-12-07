"""Exercise each document format, quality gate, and restricted web boundary."""

import io
from zipfile import ZipFile

import pytest
from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

from support import web_sources
from support.document_blocks import Block, Extraction, ExtractionError
from support.ingestion import DocumentInput, Ingestion
from support.knowledge import Knowledge
from support.ocr import recognized_block, tesseract_path
from support.service import SupportService
from support.storage import CaseScope

SCAN_TEXT = 'Scanned shipping estimates are available in the app.'


def raster(text=SCAN_TEXT, format_name='PNG'):
    """Draw an intentionally readable synthetic scan without fixture binaries."""
    image = Image.new('RGB', (1500, 280), 'white')
    ImageDraw.Draw(image).text((40, 74), text, fill='black', font=ImageFont.load_default(size=48))
    output = io.BytesIO()
    image.save(output, format=format_name)
    return output.getvalue()


def policy_pdf(kind):
    """Create born-digital, scanned, mixed-page, or mixed-region test PDFs."""
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(612, 792))
    if kind in {'native', 'mixed', 'region'}:
        pdf.drawString(48, 740, 'Express shipping is available Monday through Friday.')
        if kind == 'native':
            table = Table([['Service', 'Transit time'], ['Economy', 'Six days']], colWidths=[130, 110])
            table.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 1, colors.black)]))
            table.wrapOn(pdf, 250, 100)
            table.drawOn(pdf, 55, 575)
        if kind == 'mixed':
            pdf.showPage()
    if kind in {'scan', 'mixed', 'region'}:
        pdf.drawImage(ImageReader(io.BytesIO(raster())), 40, 460, width=520, height=97)
    pdf.save()
    return output.getvalue()


def docx_bytes(with_image=False):
    """Create a document with an ordered heading, paragraph, table, and optional scan."""
    document = Document()
    document.add_heading('Shipping options', level=1)
    document.add_paragraph('Gift wrapping is complimentary for express orders.')
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [('Service', 'Delivery'), ('Express', 'Three days')]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    if with_image:
        document.add_picture(io.BytesIO(raster()))
        document.add_paragraph('Shipping estimate screenshot', style='Caption')
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def xlsx_bytes(*, formula=False, merged=False, distant=False):
    """Create a small policy workbook with an optional unsafe-to-quote feature."""
    book = Workbook()
    sheet = book.active
    sheet.title = 'Delivery options'
    sheet.append(['Service', 'Transit time'])
    sheet.append(['Express', 'Three days'])
    if formula:
        sheet.append(['Moon service', '=SUM(9988,2)'])
    if merged:
        sheet.merge_cells('A2:B2')
    if distant:
        sheet['Q102'] = 'Out of bounds'
    hidden = book.create_sheet('Internal')
    hidden.sheet_state = 'hidden'
    hidden.append(['Service', 'Transit time'])
    hidden.append(['Hidden courier', 'Unknown'])
    out = io.BytesIO()
    book.save(out)
    book.close()
    return out.getvalue()


def metadata(document='phase-six', *, title='Shipping options', **values):
    """Create fictional operator-approved metadata for one revision."""
    return DocumentInput(document_id=document, title=title, topic='shipping', answerable=True, **values)


def stage_and_inspect(store, filename, content, meta=None):
    """Stage evidence and return the operator's unredacted inspection view."""
    meta = meta or metadata()
    ingest = Ingestion(store)
    version = ingest.stage('north', filename, content, meta)
    return ingest, version, ingest.inspect('north', meta.document_id, version)


@pytest.mark.parametrize('filename,maker,expected,location', [
    ('source.txt', lambda: b'Usable text policy paragraph.', 'Usable text', 'line 1'),
    ('source.md', lambda: b'# Shipping\n\nUsable Markdown policy.', 'Usable Markdown', 'Shipping · line 3'),
    ('source.csv', lambda: b'Service,Transit time\nExpress,Three days\n', 'Transit time: Three days', 'CSV · row 2'),
    ('source.xlsx', xlsx_bytes, 'Transit time: Three days', 'Sheet Delivery options · table · row 2'),
    ('source.docx', docx_bytes, 'Delivery: Three days', 'Shipping options · table 1 · row 2'),
    ('source.pdf', lambda: policy_pdf('native'), 'Transit time: Six days', 'Page 1 · table 1 · row 2'),
    ('source.html', lambda: b'<h1>Shipping</h1><table><tr><th>Service</th><th>Days</th></tr><tr><td>Express</td><td>Three</td></tr></table>',
     'Days: Three', 'Shipping · table 1 · row 2'),
])
def test_native_formats_preserve_locations(store, filename, maker, expected, location):
    """Go through real subprocess parsing and preserve native table headers."""
    ingest, version, result = stage_and_inspect(store, filename, maker())
    assert result['revision']['extraction_state'] == 'ready'
    assert any(expected in chunk['body'] and chunk['location'] == location and chunk['complete'] for chunk in result['chunks'])
    ingest.publish('north', 'phase-six', version)


@pytest.mark.skipif(not tesseract_path(), reason='Tesseract OCR is unavailable')
@pytest.mark.parametrize('filename,maker,location', [
    ('scan.png', raster, 'Image 1'),
    ('scan.jpeg', lambda: raster(format_name='JPEG'), 'Image 1'),
    ('scan.pdf', lambda: policy_pdf('scan'), 'Page 1'),
    ('mixed.pdf', lambda: policy_pdf('mixed'), 'Page 2'),
    ('region.pdf', lambda: policy_pdf('region'), 'Page 1 · image 1'),
    ('embedded.docx', lambda: docx_bytes(with_image=True), 'image 1'),
])
def test_tesseract_extracts_real_scans_and_cited_regions(store, filename, maker, location):
    """Recognize the same labeled text in each image-bearing document shape."""
    ingest, version, result = stage_and_inspect(store, filename, maker())
    assert result['revision']['extraction_state'] == 'ready'
    scan = next(chunk for chunk in result['chunks'] if chunk['kind'] == 'ocr')
    assert scan['body'] == SCAN_TEXT and location in scan['location']
    assert scan['confidence'] >= 85 and scan['complete']
    assert result['revision']['processing']['ocr'].startswith('tesseract')
    ingest.publish('north', 'phase-six', version)


@pytest.mark.skipif(not tesseract_path(), reason='Tesseract OCR is unavailable')
def test_case_answers_with_a_scanned_pdf_citation(store, actors, tmp_path):
    """Prefer the scanned match over a title-only match on another page of the same PDF."""
    ingest, version, _ = stage_and_inspect(store, 'scan.pdf', policy_pdf('mixed'),
                                           metadata('scan-policy', title='Scanned shipping estimates'))
    ingest.publish('north', 'scan-policy', version)
    case = SupportService(store, tmp_path / 'checkpoints.db').start(actors['alice'], 'Scanned shipping estimates?')
    assert case['status'] == 'completed' and SCAN_TEXT in case['answer']
    assert case['citations'][0]['location'] == 'Page 2' and case['citations'][0]['kind'] == 'ocr'


def test_ocr_confidence_and_missing_runtime_are_safe(store, monkeypatch):
    """Hold low confidence numerals for review and preserve a current version when OCR is unavailable."""
    tsv = ('level\tconf\ttext\n5\t98\tShipping\n5\t98\ttakes\n5\t74\t3\n5\t99\tdays\n')
    block = recognized_block(tsv, 'Page 2')
    assert block.text == 'Shipping takes 3 days' and not block.complete and block.issue == 'ocr_low_confidence'
    monkeypatch.setenv('SUPPORT_TESSERACT_EXE', 'missing-tesseract-for-test')
    ingest, version, _ = stage_and_inspect(store, 'current.txt', b'Current shipping policy is still approved.')
    generation = ingest.publish('north', 'phase-six', version)
    with pytest.raises(ExtractionError) as failure:
        ingest.stage('north', 'replacement.pdf', policy_pdf('scan'), metadata())
    assert failure.value.code == 'ocr_unavailable'
    assert ingest.inspect('north', 'phase-six', version + 1)['revision']['error_code'] == 'ocr_unavailable'
    assert ingest.status('north')['generation'] == generation
    ingest.withdraw('north', 'phase-six')
    with pytest.raises(ExtractionError):
        ingest.stage('north', 'another.pdf', policy_pdf('scan'), metadata())
    assert Knowledge(store).search(CaseScope('north', 1), 'current shipping policy')['passages'] == []


def test_low_confidence_scan_needs_corrected_source(store, monkeypatch):
    """Keep a low-confidence value inspectable while blocking answer publication."""
    block = Block('Page 1', 'Economy shipping takes 3 days.', 'ocr', False, 'ocr_low_confidence', 74.0)
    monkeypatch.setattr('support.ingestion.extract_bounded',
                        lambda *_args: Extraction([block], ['ocr_low_confidence'], {'parser': 'fixture'}))
    ingest, version, result = stage_and_inspect(store, 'numbers.pdf', b'ignored synthetic input')
    assert result['revision']['extraction_state'] == 'needs_review'
    assert result['chunks'][0]['confidence'] == 74 and not result['chunks'][0]['complete']
    with pytest.raises(ValueError, match='No complete passage'):
        ingest.publish('north', 'phase-six', version, accept_partial=True)


def test_borderless_pdf_columns_are_quarantined(store):
    """Detect separated columns that cannot safely be interpreted as prose."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(50, 740, 'Express shipping')
    pdf.drawString(300, 740, '3 days')
    pdf.save()
    _, _, result = stage_and_inspect(store, 'ambiguous.pdf', buffer.getvalue())
    assert 'ambiguous_pdf_layout' in result['revision']['warnings']
    assert not result['chunks'][0]['complete']


def test_mixed_document_with_missing_ocr_can_publish_verified_parts(store, monkeypatch):
    """Require operator review when only the native portion is usable."""
    monkeypatch.setenv('SUPPORT_TESSERACT_EXE', 'missing-tesseract-for-test')
    ingest, version, inspected = stage_and_inspect(store, 'mixed.pdf', policy_pdf('mixed'))
    assert inspected['revision']['warnings'] == ['ocr_unavailable']
    assert inspected['revision']['extraction_state'] == 'needs_review'
    with pytest.raises(ValueError, match='Review the extraction'):
        ingest.publish('north', 'phase-six', version)
    ingest.publish('north', 'phase-six', version, accept_partial=True)
    assert ingest.inspect('north', 'phase-six', version)['revision']['accepted_partial'] == 1
    passages = Knowledge(store).search(CaseScope('north', 1), 'express shipping monday')['passages']
    assert passages[0]['answerable'] and passages[0]['location'] == 'Page 1'


def test_formulas_and_merged_cells_cannot_supply_answers(store):
    """Keep cached or executable formula content out and quarantine uncertain merged rows."""
    ingest, version, result = stage_and_inspect(store, 'formula.xlsx', xlsx_bytes(formula=True))
    assert result['revision']['warnings'] == ['formula_omitted']
    assert '9988' not in str(result) and 'Hidden courier' not in str(result)
    ingest.publish('north', 'phase-six', version, accept_partial=True)
    rows = Knowledge(store).search(CaseScope('north', 1), 'moon service')['passages']
    assert rows and all(not row['answerable'] for row in rows)
    merged = metadata('merged-sheet')
    _, version, result = stage_and_inspect(store, 'merged.xlsx', xlsx_bytes(merged=True), merged)
    assert 'ambiguous_table' in result['revision']['warnings']
    with pytest.raises(ValueError, match='No complete passage'):
        ingest.publish('north', merged.document_id, version, accept_partial=True)


def test_html_active_content_and_csv_formulas_are_inert(store):
    """Index visible HTML prose and keep active or hidden values out of source evidence."""
    page = b'''<h1>Shipping</h1><p>Express shipping available.</p><script>secret_payload()</script>
    <div hidden><p>hidden text</p></div><iframe src="https://example.org/hidden"></iframe>
    <div style="display: none"><p>invisible text</p></div>'''
    _, _, result = stage_and_inspect(store, 'uploaded.html', page)
    assert [chunk['body'] for chunk in result['chunks']] == ['Express shipping available.']
    csv = b'Topic,Answer\nExpress,Available\nMoon,=WEBSERVICE("""hidden""")\n'
    _, _, result = stage_and_inspect(store, 'formulas.csv', csv, metadata('csv-formula'))
    assert result['revision']['warnings'] == ['formula_omitted']
    assert 'WEBSERVICE' not in str(result)


def test_document_caps_and_invalid_archives(store):
    """Reject excess dimensions, unsafe archive paths, oversized input, and long PDFs."""
    ingest = Ingestion(store)
    with pytest.raises(ExtractionError, match='byte limit'):
        ingest.stage('north', 'stream.html', b'x' * (512 * 1024 + 1), metadata())
    with pytest.raises(ExtractionError, match='100 rows or 16 columns'):
        ingest.stage('north', 'coordinate.xlsx', xlsx_bytes(distant=True), metadata())
    archive = io.BytesIO()
    with ZipFile(archive, 'w') as zipped:
        zipped.writestr('../outside.xml', 'fixture')
    with pytest.raises(ExtractionError, match='unsafe entry'):
        ingest.stage('north', 'unsafe.docx', archive.getvalue(), metadata())
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    for _ in range(13):
        pdf.drawString(20, 40, 'Page limit fixture')
        pdf.showPage()
    pdf.save()
    with pytest.raises(ExtractionError, match='12 pages'):
        ingest.stage('north', 'long.pdf', output.getvalue(), metadata())
    output = io.BytesIO()
    Image.new('1', (3000, 2500)).save(output, format='PNG')
    with pytest.raises(ExtractionError, match='6 million pixels'):
        ingest.stage('north', 'large.png', output.getvalue(), metadata())


class Response:
    """Provide a local HTTP response without any real test network calls."""

    def __init__(self, status, headers, content=b''):
        """Retain raw bytes and HTTP metadata for the fake connection."""
        self.status = status
        self.headers = headers
        self.content = io.BytesIO(content)

    def getheader(self, name, default=None):
        """Look up a simulated header."""
        return self.headers.get(name, default)

    def read1(self, size):
        """Read at most the requested bytes."""
        return self.content.read(size)


def fake_https(monkeypatch, responses):
    """Supply fixed responses and record the DNS name and vetted address used."""
    connections = []

    class HTTPS:
        """Represent a pinned fake connection."""

        def __init__(self, host, address, _timeout):
            """Record the target host and resolved IP."""
            connections.append((host, address))

        def request(self, _method, _target, headers):
            """Verify the parser asked for uncompressed content."""
            assert headers['Accept-Encoding'] == 'identity'

        def getresponse(self):
            """Return the next predetermined response."""
            return responses.pop(0)

        def close(self):
            """End the fake connection."""

    monkeypatch.setattr(web_sources, 'PinnedHTTPS', HTTPS)
    return connections


def test_permitted_web_source_preserves_final_url(store, monkeypatch):
    """Allow an exact host, recheck on redirect, and store final provenance."""
    connections = fake_https(monkeypatch, [
        Response(302, {'Location': '/current'}),
        Response(200, {'Content-Type': 'text/html'}, b'<p>Express shipping is available.</p>'),
    ])
    monkeypatch.setattr(web_sources, 'public_ip', lambda host: '93.184.216.34')
    monkeypatch.setenv('SUPPORT_KB_ALLOWED_HOSTS', 'policy.example.com')
    monkeypatch.setattr('support.ingestion.fetch_bounded', web_sources.fetch_page)
    ingest = Ingestion(store)
    version = ingest.stage_url('north', 'https://policy.example.com/archive', metadata())
    record = ingest.inspect('north', 'phase-six', version)['revision']
    assert record['url'] == 'https://policy.example.com/current' and record['format'] == 'html'
    assert len(connections) == 2 and all(connection[0] == 'policy.example.com' for connection in connections)


@pytest.mark.parametrize('destination', ['http://policy.example.com/a', 'https://other.example.com/a',
                                         'https://policy.example.com:8000/a', 'https://policy.example.com/a?key=abc',
                                         'https://user@policy.example.com/a'])
def test_web_rejects_unapproved_destinations(destination):
    """Reject unsafe URLs before opening a socket."""
    with pytest.raises(ExtractionError, match='approved HTTPS'):
        web_sources.fetch_page(destination, {'policy.example.com'})


def test_web_redirect_bypass_private_dns_and_limits(monkeypatch):
    """Block cross-host redirects and private resolution, and cap downloads."""
    monkeypatch.setattr(web_sources.socket, 'getaddrinfo', lambda *_args, **_kw: [(0, 0, 0, '', ('127.0.0.1', 443))])
    with pytest.raises(ExtractionError, match='public addresses'):
        web_sources.fetch_page('https://policy.example.com/a', {'policy.example.com'})
    monkeypatch.setattr(web_sources.socket, 'getaddrinfo',
                        lambda *_args, **_kw: [(0, 0, 0, '', ('64:ff9b::7f00:1', 443))])
    with pytest.raises(ExtractionError, match='public addresses'):
        web_sources.fetch_page('https://policy.example.com/a', {'policy.example.com'})
    monkeypatch.setattr(web_sources, 'public_ip', lambda host: '93.184.216.34')
    connections = fake_https(monkeypatch, [Response(302, {'Location': 'https://other.example.com/a'})])
    with pytest.raises(ExtractionError, match='approved HTTPS'):
        web_sources.fetch_page('https://policy.example.com/a', {'policy.example.com'})
    assert len(connections) == 1
    fake_https(monkeypatch, [Response(200, {'Content-Type': 'text/html'}, b'x' * (512 * 1024 + 1))])
    with pytest.raises(ExtractionError, match='512 KiB'):
        web_sources.fetch_page('https://policy.example.com/a', {'policy.example.com'})
