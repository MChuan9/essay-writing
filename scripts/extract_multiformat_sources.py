#!/usr/bin/env python3
"""Best-effort multiformat source extraction for manuscript preparation skills."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET

TEXT_EXTS = {'.md', '.txt', '.csv', '.tsv'}
OOXML_EXTS = {'.docx', '.pptx', '.xlsx', '.vsdx'}
LEGACY_OFFICE_EXTS = {'.doc', '.ppt', '.xls'}
PDF_EXTS = {'.pdf'}
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.tif', '.tiff', '.bmp'}
SCIENTIFIC_EXTS = {'.opju', '.prism'}
RDF_EXTS = {'.rdf'}
SUPPORTED_EXTS = TEXT_EXTS | OOXML_EXTS | LEGACY_OFFICE_EXTS | PDF_EXTS | IMAGE_EXTS | SCIENTIFIC_EXTS | RDF_EXTS
WORD_TAGS = {'t', 'instrText', 'delText'}
DRAWING_TEXT_TAGS = {'t', 'text'}
VISIO_TEXT_TAGS = {'Text', 'cp', 'Value', 't'}
XLSX_SKIP_FILES = {'calcChain.xml'}
PRINTABLE_RE = re.compile(rb'[ -~\t]{4,}')


def normalize_space(value: str) -> str:
    return re.sub(r'\s+', ' ', value).strip()


def local_name(tag: str) -> str:
    if '}' in tag:
        return tag.rsplit('}', 1)[1]
    if ':' in tag:
        return tag.rsplit(':', 1)[1]
    return tag


def discover_files(paths: Iterable[str]) -> list[Path]:
    results: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.exists():
            raise FileNotFoundError(f'Path not found: {path}')
        candidates = [path] if path.is_file() else [p for p in path.rglob('*') if p.is_file()]
        for candidate in sorted(candidates):
            if candidate.suffix.lower() not in SUPPORTED_EXTS:
                continue
            key = str(candidate.resolve())
            if key in seen:
                continue
            results.append(candidate.resolve())
            seen.add(key)
    return results


def read_text_file(path: Path) -> tuple[str, str]:
    for encoding in ('utf-8', 'utf-8-sig', 'gb18030', 'latin-1'):
        try:
            return path.read_text(encoding=encoding), f'text:{encoding}'
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding='utf-8', errors='replace'), 'text:utf-8-replace'


def collect_xml_text(xml_bytes: bytes, wanted_tags: set[str] | None = None) -> list[str]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []
    collected: list[str] = []
    for element in root.iter():
        if element.text and element.text.strip():
            name = local_name(element.tag)
            if wanted_tags is None or name in wanted_tags:
                text = normalize_space(element.text)
                if text and text not in collected:
                    collected.append(text)
    return collected


def extract_zip_xml(path: Path) -> tuple[str, str]:
    texts: list[str] = []
    suffix = path.suffix.lower()
    with zipfile.ZipFile(path) as zf:
        names = sorted(zf.namelist())
        for name in names:
            lower = name.lower()
            if suffix == '.docx' and not lower.startswith('word/'):
                continue
            if suffix == '.pptx' and not lower.startswith('ppt/'):
                continue
            if suffix == '.xlsx' and (not lower.startswith('xl/') or lower.endswith(tuple(XLSX_SKIP_FILES))):
                continue
            if suffix == '.vsdx' and not lower.startswith('visio/'):
                continue
            if not lower.endswith('.xml') and not lower.endswith('.rels'):
                continue
            data = zf.read(name)
            if suffix == '.docx':
                extracted = collect_xml_text(data, WORD_TAGS)
            elif suffix == '.pptx':
                extracted = collect_xml_text(data, DRAWING_TEXT_TAGS)
            elif suffix == '.vsdx':
                extracted = collect_xml_text(data, VISIO_TEXT_TAGS)
            else:
                extracted = collect_xml_text(data)
            for item in extracted:
                if item not in texts:
                    texts.append(item)
    return '\n'.join(texts), f'zip-xml:{suffix}'


def try_pdf_text(path: Path) -> tuple[str, str] | None:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        PdfReader = None
    if PdfReader is not None:
        try:
            reader = PdfReader(str(path))
            text = '\n'.join(page.extract_text() or '' for page in reader.pages)
            return text, 'pdf:pypdf'
        except Exception:
            pass
    tool = shutil.which('pdftotext')
    if tool:
        try:
            proc = subprocess.run([tool, '-layout', str(path), '-'], capture_output=True, text=True, check=True)
            return proc.stdout, 'pdf:pdftotext'
        except Exception:
            pass
    return None


def try_image_ocr(path: Path) -> tuple[str, str] | None:
    tool = shutil.which('tesseract')
    if not tool:
        return None
    try:
        proc = subprocess.run([tool, str(path), 'stdout', '--psm', '6'], capture_output=True, text=True, check=True)
        return proc.stdout, 'image:tesseract'
    except Exception:
        return None


def printable_strings(path: Path) -> tuple[str, str]:
    data = path.read_bytes()
    chunks = PRINTABLE_RE.findall(data)
    text = '\n'.join(normalize_space(chunk.decode('latin-1', errors='ignore')) for chunk in chunks)
    return text, 'binary:strings'


def try_libreoffice_convert(path: Path) -> tuple[str, str] | None:
    soffice = shutil.which('soffice')
    if not soffice:
        return None
    target_ext = {'.doc': 'docx', '.ppt': 'pptx', '.xls': 'xlsx'}.get(path.suffix.lower())
    if not target_ext:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            subprocess.run([soffice, '--headless', '--convert-to', target_ext, '--outdir', tmp, str(path)], capture_output=True, text=True, check=True)
        except Exception:
            return None
        converted = Path(tmp) / f'{path.stem}.{target_ext}'
        if not converted.exists():
            return None
        if converted.suffix.lower() in OOXML_EXTS:
            text, method = extract_zip_xml(converted)
        else:
            text, method = read_text_file(converted)
        return text, f'libreoffice->{method}'


def extract_file(path: Path) -> dict[str, object]:
    suffix = path.suffix.lower()
    text = ''
    method = 'unknown'
    notes: list[str] = []

    if suffix in TEXT_EXTS:
        text, method = read_text_file(path)
    elif suffix in OOXML_EXTS:
        text, method = extract_zip_xml(path)
    elif suffix in LEGACY_OFFICE_EXTS:
        converted = try_libreoffice_convert(path)
        if converted is not None:
            text, method = converted
        else:
            text, method = printable_strings(path)
            notes.append('LibreOffice conversion unavailable; fell back to printable strings.')
    elif suffix in PDF_EXTS:
        extracted = try_pdf_text(path)
        if extracted is not None:
            text, method = extracted
        else:
            text, method = printable_strings(path)
            notes.append('Direct PDF extraction unavailable; fell back to printable strings.')
    elif suffix in IMAGE_EXTS:
        extracted = try_image_ocr(path)
        if extracted is not None:
            text, method = extracted
        else:
            text = ''
            method = 'image:metadata-only'
            notes.append('OCR engine unavailable; inspect with a vision-capable tool if image content is important.')
    elif suffix in SCIENTIFIC_EXTS:
        if zipfile.is_zipfile(path):
            try:
                text, method = extract_zip_xml(path)
            except Exception:
                text, method = printable_strings(path)
                notes.append('Archive parsing failed; fell back to printable strings.')
        else:
            try:
                text, method = read_text_file(path)
            except Exception:
                text, method = printable_strings(path)
        notes.append('Scientific project file parsed best-effort; verify critical data against exported figures or tables when available.')
    elif suffix in RDF_EXTS:
        text, method = read_text_file(path)
        notes.append('Use the dedicated RDF extraction script for structured RDF interpretation.')
    else:
        text, method = printable_strings(path)

    text = normalize_space(text)
    preview = text[:4000]
    return {
        'source_file': str(path),
        'extension': suffix,
        'method': method,
        'chars_extracted': len(text),
        'preview': preview,
        'notes': notes,
    }


def to_markdown(records: list[dict[str, object]]) -> str:
    lines = ['# Multiformat Source Extraction Summary', '']
    lines.append(f'- Files scanned: {len(records)}')
    lines.append('')
    for record in records:
        lines.append(f"## File: `{record['source_file']}`")
        lines.append(f"- Extension: `{record['extension']}`")
        lines.append(f"- Method: `{record['method']}`")
        lines.append(f"- Characters extracted: {record['chars_extracted']}")
        notes = record.get('notes') or []
        if notes:
            lines.append('- Notes:')
            for note in notes:
                lines.append(f'  - {note}')
        preview = record.get('preview') or ''
        if preview:
            lines.append('- Preview:')
            lines.append('')
            lines.append(preview)
            lines.append('')
        else:
            lines.append('- Preview:')
            lines.append('')
            lines.append('[No text extracted]')
            lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def main() -> int:
    parser = argparse.ArgumentParser(description='Extract best-effort readable summaries from multiformat source files.')
    parser.add_argument('paths', nargs='+', help='Files or directories to scan recursively')
    parser.add_argument('--format', choices=['markdown', 'json'], default='markdown')
    parser.add_argument('--output', help='Optional output file path')
    args = parser.parse_args()

    files = discover_files(args.paths)
    records = [extract_file(path) for path in files]
    rendered = json.dumps(records, indent=2, ensure_ascii=False) if args.format == 'json' else to_markdown(records)

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding='utf-8')
    else:
        print(rendered, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())