"""Preflight and postflight checks for Telegram file conversions.

These checks are deterministic and use the project's existing libraries; no AI
API or paid service is required.
"""
from pathlib import Path
import zipfile

from PIL import Image
from pypdf import PdfReader


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
PDF_OPERATIONS = {"pdf_word", "pdf_images", "pdf_split", "pdf_compress", "pdf_text", "pdf_excel", "pdf_ocr_word", "pdf_summary"}
IMAGE_OPERATIONS = {"img_ocr", "img_embed", "image_convert"}
MAX_OUTPUT_BYTES = 45 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_DOCX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_DOCX_MEMBERS = 2_000


def _check_size(path: Path, maximum: int) -> int:
    if not path.is_file():
        raise ValueError("لم يتم العثور على الملف المطلوب.")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("الملف فارغ ولا يمكن معالجته.")
    if size > maximum:
        raise ValueError("حجم الملف يتجاوز الحد المسموح.")
    return size


def _check_image(path: Path) -> None:
    try:
        with Image.open(path) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("أبعاد الصورة كبيرة جداً لمعالجتها بأمان.")
            image.verify()
        with Image.open(path) as image:
            image.load()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("ملف الصورة تالف أو أن محتواه لا يطابق صيغته.") from exc


def _check_pdf(path: Path, max_pages: int | None = None) -> int:
    try:
        reader = PdfReader(str(path), strict=True)
        if reader.is_encrypted:
            raise ValueError("ملفات PDF المحمية بكلمة مرور غير مدعومة.")
        pages = len(reader.pages)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("ملف PDF تالف أو غير صالح.") from exc
    if pages < 1:
        raise ValueError("ملف PDF لا يحتوي على صفحات.")
    if max_pages is not None and pages > max_pages:
        raise ValueError(f"عدد صفحات PDF يتجاوز الحد المسموح ({max_pages} صفحة).")
    return pages


def _check_docx(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_DOCX_MEMBERS:
                raise ValueError("ملف Word يحتوي على عدد مكونات غير مسموح.")
            expanded_size = sum(member.file_size for member in members)
            if expanded_size > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise ValueError("محتوى ملف Word المضغوط أكبر من الحد الآمن.")
            if any(member.flag_bits & 0x1 for member in members):
                raise ValueError("ملفات Word المشفرة غير مدعومة.")
            if "word/document.xml" not in archive.namelist():
                raise ValueError("ملف Word تالف أو ليس مستند DOCX صالحاً.")
            bad_member = archive.testzip()
            if bad_member is not None:
                raise ValueError("ملف Word تالف أو ليس مستند DOCX صالحاً.")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("ملف Word تالف أو ليس مستند DOCX صالحاً.") from exc


def validate_input(path, operation: str, max_bytes: int, max_pdf_pages: int) -> None:
    path = Path(path)
    _check_size(path, max_bytes)
    suffix = path.suffix.lower()

    if operation in IMAGE_OPERATIONS:
        if suffix not in IMAGE_SUFFIXES:
            raise ValueError("صيغة الصورة غير مناسبة لهذه الخدمة.")
        _check_image(path)
        return

    if operation in PDF_OPERATIONS:
        if suffix != ".pdf":
            raise ValueError("هذه الخدمة تتطلب ملف PDF.")
        _check_pdf(path, max_pdf_pages)
        return

    if operation == "word_pdf":
        if suffix != ".docx":
            raise ValueError("هذه الخدمة تتطلب مستند Word بصيغة DOCX.")
        _check_docx(path)
        return

    raise ValueError("الخدمة غير معروفة.")


def validate_output(path, max_bytes: int = MAX_OUTPUT_BYTES) -> None:
    path = Path(path)
    _check_size(path, max_bytes)
    suffix = path.suffix.lower()

    if suffix == ".pdf":
        _check_pdf(path)
    elif suffix == ".docx":
        _check_docx(path)
    elif suffix in IMAGE_SUFFIXES:
        _check_image(path)
    elif suffix == ".xlsx":
        try:
            from openpyxl import load_workbook
            workbook = load_workbook(path, read_only=True)
            if not workbook.sheetnames:
                raise ValueError("ملف Excel الناتج لا يحتوي على أوراق.")
            workbook.close()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("ملف Excel الناتج غير صالح.") from exc
    elif suffix == ".txt":
        try:
            if not path.read_text(encoding="utf-8").strip():
                raise ValueError("النص المستخرج فارغ.")
        except UnicodeError as exc:
            raise ValueError("تعذر التحقق من ترميز الملف النصي الناتج.") from exc
    else:
        raise ValueError("صيغة الملف الناتج غير مدعومة للتحقق.")


def install_quality_guards(bot_module) -> None:
    """Wrap conversion and delivery functions once before the worker starts."""
    if getattr(bot_module, "_quality_guards_installed", False):
        return

    original_process_single = bot_module.process_single
    original_send_output = bot_module.send_output

    def checked_process_single(operation, source, workdir, context):
        validate_input(
            source,
            operation,
            bot_module.MAX_FILE_BYTES,
            bot_module.MAX_PDF_PAGES,
        )
        return original_process_single(operation, source, workdir, context)

    async def checked_send_output(message, path):
        validate_output(path, bot_module.MAX_OUTPUT_BYTES)
        return await original_send_output(message, path)

    bot_module.process_single = checked_process_single
    bot_module.send_output = checked_send_output
    bot_module._quality_guards_installed = True
