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
from .cancellation import ProcessingCancelled

EXTRACTION_SCOPE = 'bottom-right-quarter-v1'
STAMP_WIDTH = float(os.getenv('AGENT_STAMP_WIDTH', '0.5'))
STAMP_HEIGHT = float(os.getenv('AGENT_STAMP_HEIGHT', '0.5'))
if not 0 < STAMP_WIDTH <= 1 or not 0 < STAMP_HEIGHT <= 1:
    raise ValueError('Invalid stamp proportions')


def stamp_box(page):
    x0, top, x1, bottom = page.bbox
    return (x1 - (x1-x0)*STAMP_WIDTH, bottom - (bottom-top)*STAMP_HEIGHT, x1, bottom)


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


def ocr_tiles(path, index, check_cancel=lambda: None):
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
            # Crop in displayed-page coordinates, including /Rotate.
            for dy in range(0, int(height*STAMP_HEIGHT) + 1, 660):
                top = height*(1-STAMP_HEIGHT) + dy
                for dx in range(0, int(width*STAMP_WIDTH) + 1, 660):
                    check_cancel()
                    left = width*(1-STAMP_WIDTH) + dx
                    if top >= height or left >= width:
                        continue
                    right, bottom = min(left + 720, width), min(top + 720, height)
                    bitmap = page.render(scale=3, crop=(left, height-bottom, width-right, top))
                    try:
                        image = bitmap.to_pil()
                        try:
                            text = pytesseract.image_to_string(image, lang='rus+eng', timeout=120)
                            check_cancel()
                        finally:
                            image.close()
                    finally:
                        bitmap.close()
                    if text.strip():
                        yield text, [left, top, right, bottom]
        finally:
            page.close()


def pages(path, start_page=1, use_ocr=True, check_cancel=lambda: None):
    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        for number in range(start_page, total + 1):
            check_cancel()
            page = pdf.pages[number - 1]
            warnings, parts = [], []
            try:
                bbox = stamp_box(page)
                region = page.crop(bbox)
                text = region.extract_text(layout=True,
                    char_dir='rtl' if page.rotation == 180 else 'ltr', char_dir_render='ltr',
                    char_dir_rotated='btt' if page.rotation == 270 else 'ttb') or ''
                if text.strip():
                    parts.extend({'text': t, 'extraction_method': 'text', 'bbox': list(bbox), 'page_size': [page.width,page.height], 'rotation': page.rotation, 'words': region.extract_words(), 'extraction_scope': EXTRACTION_SCOPE} for t in chunks(text))
                check_cancel()
                for index, table in enumerate(region.extract_tables()):
                    lines = [' | '.join(str(c or '') for c in row) for row in table]
                    if lines:
                        parts.extend({'text': t, 'extraction_method': 'table', 'table_label': f'Таблица в штампе на странице {number}, №{index+1}', 'bbox': list(bbox), 'page_size': [page.width,page.height], 'rotation': page.rotation, 'words': region.extract_words(), 'extraction_scope': EXTRACTION_SCOPE}
                                     for t in chunks('\n'.join(lines)))
                needs_ocr = not text.strip() or bool(region.images)
                if needs_ocr:
                    if use_ocr:
                        try:
                            for ocr_text, ocr_bbox in ocr_tiles(path, number - 1, check_cancel):
                                parts.extend({'text': t, 'extraction_method': 'ocr', 'bbox': ocr_bbox, 'extraction_scope': EXTRACTION_SCOPE} for t in chunks(ocr_text))
                        except ProcessingCancelled:
                            raise
                        except Exception as exc:
                            warnings.append(str(exc) if isinstance(exc, ExtractionError) else 'Ошибка OCR страницы; проверьте Tesseract и языки rus+eng.')
                    else:
                        warnings.append('OCR отключён: графические текстовые области не обработаны.')
                if not parts:
                    warnings.append('В правой нижней четверти страницы текст не найден. Другие области не анализировались.')
            except ProcessingCancelled:
                raise
            except Exception:
                parts = []
                warnings.append('Ошибка извлечения страницы')
            finally:
                page.close()
            # Deduplicate exact blocks on the same page, preserve distinct OCR regions.
            unique = {p['text']: p for p in parts}
            check_cancel()
            yield number, total, list(unique.values()), warnings
