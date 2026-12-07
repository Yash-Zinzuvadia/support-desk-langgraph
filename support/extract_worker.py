"""Isolate binary parsing, OCR, and web fetching from application transactions."""

import base64
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from .document_blocks import Block, Extraction, ExtractionError, input_limit
from .document_extract import extract

EXTRACT_SECONDS = 45


def run_worker(operation: str, data: bytes, timeout: float) -> dict:
    """Run one bounded helper and return a sanitized error to the operator."""
    try:
        result = subprocess.run(
            [sys.executable, '-B', '-m', 'support.extract_worker', operation], input=data, capture_output=True,
            timeout=timeout, cwd=Path(__file__).resolve().parents[1],
            env={key: value for key, value in os.environ.items() if key.upper() not in {'GEMINI_API_KEY', 'GOOGLE_API_KEY'}},
        )
    except subprocess.TimeoutExpired:
        code = 'web_timeout' if operation == 'web' else 'extraction_timeout'
        raise ExtractionError(code, 'The document operation exceeded its time limit.') from None
    if result.returncode or len(result.stdout) > 800_000:
        raise ExtractionError('extraction_failed', 'The document processor did not complete.')
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise ExtractionError('extraction_failed', 'The document processor produced no usable result.') from None
    if 'error' in payload:
        raise ExtractionError(payload['error'], payload['message'])
    return payload


def extract_bounded(data: bytes, format_name: str) -> Extraction:
    """Parse simple seed text inline and isolate all richer formats."""
    if format_name in {'text', 'markdown'}:
        return extract(data, format_name)
    payload = run_worker(format_name, data, EXTRACT_SECONDS)
    return Extraction([Block(**block) for block in payload['blocks']], payload['warnings'], payload['processing'])


def fetch_bounded(url: str, hosts: set[str]) -> tuple[str, bytes]:
    """Apply an absolute timeout across DNS, redirects, TLS, and response reads."""
    payload = run_worker('web', json.dumps({'url': url, 'hosts': sorted(hosts)}).encode(), 15)
    return payload['url'], base64.b64decode(payload['content'], validate=True)


def main():
    """Process one request without access to application records or model credentials."""
    operation = sys.argv[1]
    try:
        if operation == 'web':
            from .web_sources import fetch_page

            spec = json.loads(sys.stdin.buffer.read(8_192))
            url, content = fetch_page(spec['url'], set(spec['hosts']))
            result = {'url': url, 'content': base64.b64encode(content).decode('ascii')}
        else:
            content = sys.stdin.buffer.read(input_limit(operation) + 1)
            result = asdict(extract(content, operation))
    except ExtractionError as error:
        result = {'error': error.code, 'message': str(error)}
    except Exception:
        result = {'error': 'malformed_document', 'message': 'The document is malformed or unsupported by its parser.'}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode())


if __name__ == '__main__':
    main()
