"""Page-aware PDF/DOCX preparation; no graphical topology interpretation."""
import os
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
import pdfplumber
import pypdfium2 as pdfium
import pytesseract


class ExtractionError(RuntimeError):
    pass


_ocr_tempdirs = []


@lru_cache(maxsize=4)
def compatible_tessdata(path):
    """Some Windows Tesseract distributions cannot open Unicode data paths."""
    if os.name != 'nt' or str(path).isascii():
        return str(path)
    temp = tempfile.TemporaryDirectory(prefix='checklist-tessdata-')
    _ocr_tempdirs.append(temp)
    for lang in ('rus', 'eng'):
        shutil.copy2(Path(path) / (lang + '.traineddata'), Path(temp.name) / (lang + '.traineddata'))
    return temp.name


def binary(env, defaults):
    configured = os.getenv(env)
    for candidate in ([configured] if configured else []) + defaults:
        if candidate and (Path(candidate).is_file() or shutil.which(candidate)):
            return str(candidate)
    return None


def tools_status():
    return {
        'tesseract': binary('TESSERACT_BIN', [str(Path(__file__).resolve().parents[1] / 'tools' / 'tesseract' / 'tesseract.exe'), 'tesseract', r'C:\Program Files\Tesseract-OCR\tesseract.exe']),
        'libreoffice': binary('LIBREOFFICE_BIN', ['soffice', 'libreoffice', r'C:\Program Files\LibreOffice\program\soffice.exe'])}


def convert_docx(source, destination):
    executable = tools_status()['libreoffice']
    if not executable:
        raise ExtractionError('Для DOCX требуется LibreOffice. Укажите LIBREOFFICE_BIN.')
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='lo-', dir=destination) as profile:
        try:
            result = subprocess.run([executable, '-env:UserInstallation=' + Path(profile).as_uri(), '--headless',
                '--convert-to', 'pdf', '--outdir', str(destination), str(source)], capture_output=True, timeout=240)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ExtractionError('Не удалось преобразовать DOCX в PDF.') from exc
    output = destination / (source.stem + '.pdf')
    if result.returncode or not output.exists():
        raise ExtractionError('LibreOffice не создал PDF для просмотра DOCX.')
    return output


def chunks(text, maximum=2200):
    # Repeat the opening lines to keep headings/units for split tables.
    lines = text.splitlines()
    header = '\n'.join(lines[:2])[:350]
    body = ''
    for line in lines:
        for start in range(0, max(1, len(line)), maximum - 400):
            part = line[start:start + maximum - 400]
            if len(body) + len(part) > maximum:
                if body.strip():
                    yield body.strip()
                body = header + '\n'
            body += part + '\n'
    if body.strip():
        yield body.strip()


def ocr_tiles(path, index):
    executable = tools_status()['tesseract']
    if not executable:
        raise ExtractionError('Для сканов/смешанных страниц требуется Tesseract (rus+eng). Укажите TESSERACT_BIN.')
    pytesseract.pytesseract.tesseract_cmd = executable
    tessdata = Path(executable).resolve().parent / 'tessdata'
    # pytesseract uses non-POSIX shlex on Windows; quoted --tessdata-dir
    # can reach Tesseract with literal quotes. The process-local env handles spaces.
    if tessdata.is_dir():
        os.environ['TESSDATA_PREFIX'] = compatible_tessdata(tessdata)
    with pdfium.PdfDocument(str(path)) as pdf:
        page = pdf[index]
        try:
            width, height = page.get_size()
            for top in range(0, int(height) + 1, 660):
                for left in range(0, int(width) + 1, 660):
                    if top >= height or left >= width:
                        continue
                    right, bottom = min(left + 720, width), min(top + 720, height)
                    bitmap = page.render(scale=3, crop=(left, height-bottom, width-right, top))
                    try:
                        image = bitmap.to_pil()
                        try:
                            text = pytesseract.image_to_string(image, lang='rus+eng', timeout=120)
                        finally:
                            image.close()
                    finally:
                        bitmap.close()
                    if text.strip():
                        yield text, [left, top, right, bottom]
        finally:
            page.close()


def pages(path, start_page=1, use_ocr=True):
    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        for number in range(start_page, total + 1):
            page = pdf.pages[number - 1]
            warnings, parts = [], []
            try:
                text = page.extract_text(layout=True) or ''
                if text.strip():
                    parts.extend({'text': t, 'extraction_method': 'text', 'bbox': None} for t in chunks(text))
                for index, table in enumerate(page.extract_tables()):
                    lines = [' | '.join(str(c or '') for c in row) for row in table]
                    if lines:
                        parts.extend({'text': t, 'extraction_method': 'table', 'table_label': f'Таблица на странице {number}, №{index+1}', 'bbox': None}
                                     for t in chunks('\n'.join(lines)))
                needs_ocr = not text.strip() or bool(page.images)
                if needs_ocr:
                    if use_ocr:
                        try:
                            for ocr_text, bbox in ocr_tiles(path, number - 1):
                                parts.extend({'text': t, 'extraction_method': 'ocr', 'bbox': bbox} for t in chunks(ocr_text))
                        except Exception as exc:
                            warnings.append(str(exc) if isinstance(exc, ExtractionError) else 'Ошибка OCR страницы; проверьте Tesseract и языки rus+eng.')
                    else:
                        warnings.append('OCR отключён: графические текстовые области не обработаны.')
                if not parts:
                    warnings.append('Текст страницы не извлечён.')
            finally:
                page.close()
            # Deduplicate exact blocks on the same page, preserve distinct OCR regions.
            unique = {p['text']: p for p in parts}
            yield number, total, list(unique.values()), warnings
