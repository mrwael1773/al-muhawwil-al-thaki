import logging
import os
import tempfile
import warnings
from pathlib import Path

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)
from PIL import Image
from docx import Document
from docx.shared import Inches
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from pypdf import PdfReader, PdfWriter
import fitz
import pytesseract
from pdf2docx import Converter
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_RIGHT
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from xml.sax.saxutils import escape

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "20"))
MAX_PDF_PAGES = int(os.getenv("MAX_PDF_PAGES", "30"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_OUTPUT_BYTES = 45 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_BATCH_FILES = 5
MAX_BATCH_BYTES = 50 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
warnings.simplefilter("error", Image.DecompressionBombWarning)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("al-muhawwil")


def append_batch_file(queue, file_item):
    if len(queue) >= MAX_BATCH_FILES:
        raise ValueError("وصلت للحد الأقصى: 5 ملفات.")
    total_bytes = sum(int(item.get("file_size") or 0) for item in queue)
    if total_bytes + int(file_item.get("file_size") or 0) > MAX_BATCH_BYTES:
        raise ValueError("إجمالي حجم الملفات لا يمكن أن يتجاوز 50 ميغابايت.")
    queue.append(dict(file_item))
    return len(queue)


def main_keyboard():
    rows = [
        [InlineKeyboardButton("🖼 صورة إلى Word", callback_data="image_word")],
        [InlineKeyboardButton("📝 نص إلى Word أو PDF", callback_data="text_doc")],
        [InlineKeyboardButton("📄 PDF إلى Word", callback_data="pdf_word"),
         InlineKeyboardButton("Word إلى PDF", callback_data="word_pdf")],
        [InlineKeyboardButton("🧩 PDF إلى صور", callback_data="pdf_images")],
        [InlineKeyboardButton("🔄 تحويل صيغة صورة", callback_data="image_convert")],
        [InlineKeyboardButton("🛠 أدوات PDF", callback_data="pdf_tools")],
        [InlineKeyboardButton("📊 PDF إلى Excel", callback_data="pdf_excel")],
        [InlineKeyboardButton("🖨 PDF مصوّر إلى Word", callback_data="pdf_ocr_word")],
        [InlineKeyboardButton("🧠 تلخيص PDF", callback_data="pdf_summary")],
        [InlineKeyboardButton("📦 تحويل عدة ملفات", callback_data="batch_start")],
        [InlineKeyboardButton("ℹ️ المساعدة", callback_data="help")],
    ]
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    # The webhook sends /start immediately; this handler only resets saved state.
    return


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # The webhook answers /help immediately to avoid a delayed duplicate.
    return


async def choose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    key = q.data
    if key.startswith("batch_"):
        return

    # Supabase edits the visible menu immediately. The worker only updates
    # the user's saved selection so file processing remains on GitHub.
    if key in ("home", "help", "image_word", "pdf_tools"):
        context.user_data.clear()
        return
    if key == "image_convert":
        context.user_data.clear()
        context.user_data["operation"] = key
        return
    if key in ("img_ocr", "img_embed", "text_doc"):
        context.user_data.clear()
        context.user_data["operation"] = key
        return
    if key in ("pdf_word", "word_pdf", "pdf_images", "pdf_split", "pdf_compress", "pdf_text", "pdf_excel", "pdf_ocr_word", "pdf_summary"):
        context.user_data.clear()
        context.user_data["operation"] = key
        return


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    op = context.user_data.get("operation")
    if op != "text_doc":
        # The webhook already sends the immediate, state-aware guidance.
        return
    context.user_data["pending_text"] = update.message.text
    # Supabase already displayed the format buttons immediately.


async def text_format(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    text = context.user_data.get("pending_text", "")
    if not text:
        await q.edit_message_text("أرسل النص أولاً.", reply_markup=main_keyboard())
        return
    try:
        with tempfile.TemporaryDirectory(prefix="muhawwil_") as td:
            base = Path(td)
            if q.data == "text_as_docx":
                doc = Document()
                for line in text.splitlines():
                    p = add_document_paragraph(doc, line)
                    p.paragraph_format.space_after = 0
                out = base / "المستند.docx"
                doc.save(out)
            else:
                out = base / "المستند.pdf"
                create_arabic_pdf(text, out)
            await send_output(q.message, out)
    except Exception as exc:
        log.exception("Text conversion failed")
        await q.message.reply_text(f"تعذر إنشاء المستند: {safe_error(exc)}")
    finally:
        context.user_data.clear()
        await q.message.reply_text("اختر خدمة أخرى:", reply_markup=main_keyboard())


def create_arabic_pdf(text, output):
    # DejaVu Sans contains both Arabic and Latin glyphs, avoiding missing
    # English words in mixed Arabic/English documents.
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    if not Path(font_path).exists():
        raise RuntimeError("تعذر العثور على الخط الداعم للعربية والإنجليزية.")
    font_name = "WaelUnicode"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, font_path))

    styles = getSampleStyleSheet()
    style = ParagraphStyle(
        "ArabicEnglish", parent=styles["Normal"], fontName=font_name,
        fontSize=12, leading=20, alignment=TA_RIGHT,
    )
    story = []
    for line in text.splitlines():
        shaped = line
        # Apply Arabic shaping and bidirectional ordering only when Arabic
        # characters are present; keep English-only lines in their natural order.
        if any("\u0600" <= char <= "\u06ff" for char in line):
            try:
                import arabic_reshaper
                from bidi.algorithm import get_display
                shaped = get_display(arabic_reshaper.reshape(line))
            except Exception:
                pass
        story.extend([Paragraph(escape(shaped) or " ", style), Spacer(1, 5)])
    SimpleDocTemplate(str(output), pagesize=A4, rightMargin=45, leftMargin=45).build(story)


async def receive_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    op = context.user_data.get("operation")
    if not op or op == "text_doc":
        # The webhook already tells the user what input is required.
        return
    doc = update.message.document
    photo = update.message.photo[-1] if update.message.photo else None
    media = doc or photo
    if not media:
        await update.message.reply_text("أرسل ملفاً أو صورة مدعومة.")
        return
    size = getattr(media, "file_size", 0) or 0
    if size > MAX_FILE_BYTES:
        await update.message.reply_text(f"حجم الملف أكبر من الحد ({MAX_FILE_MB} ميغابايت).")
        return

    tg_file = await media.get_file()
    suffix = Path(doc.file_name).suffix.lower() if doc and doc.file_name else (".jpg" if photo else "")
    if doc and not suffix:
        await update.message.reply_text("لم أتمكن من تحديد صيغة الملف. أعد إرساله باسم يتضمن امتداده، مثل .pdf أو .docx.")
        return
    allowed = {
        "img_ocr": {".png", ".jpg", ".jpeg", ".webp"},
        "img_embed": {".png", ".jpg", ".jpeg", ".webp"},
        "pdf_word": {".pdf"}, "word_pdf": {".docx"},
        "pdf_images": {".pdf"}, "image_convert": {".png", ".jpg", ".jpeg", ".webp"},
        "pdf_split": {".pdf"}, "pdf_compress": {".pdf"}, "pdf_text": {".pdf"},
        "pdf_excel": {".pdf"}, "pdf_ocr_word": {".pdf"}, "pdf_summary": {".pdf"},
    }
    if op in allowed and suffix not in allowed[op]:
        await update.message.reply_text("صيغة الملف غير مناسبة لهذه الخدمة.")
        return

    if context.user_data.get("batch_mode"):
        queue = context.user_data.setdefault("queued_files", [])
        try:
            count = append_batch_file(queue, {
                "file_id": media.file_id,
                "file_name": (doc.file_name if doc and doc.file_name else f"image_{len(queue) + 1}{suffix}"),
                "file_size": size,
                "suffix": suffix,
            })
        except ValueError as exc:
            await update.message.reply_text(f"{exc} اضغط «إنهاء التحويل» لمعالجة الملفات التي أرسلتها.")
            return
        await update.message.reply_text(
            f"تمت إضافة الملف ({count}/5). أرسل ملفاً آخر أو اضغط «إنهاء التحويل»."
        )
        return

    try:
        with tempfile.TemporaryDirectory(prefix="muhawwil_") as td:
            base = Path(td)
            source = base / ("input" + suffix)
            await tg_file.download_to_drive(custom_path=str(source))
            if source.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"حجم الملف أكبر من الحد ({MAX_FILE_MB} ميغابايت).")
            outputs = process_single(op, source, base, context)
            if isinstance(outputs, list):
                for item in outputs:
                    await send_output(update.message, item)
            else:
                await send_output(update.message, outputs)
    except Exception as exc:
        log.exception("File processing failed")
        await update.message.reply_text(f"تعذر تحويل الملف: {safe_error(exc)}")
    finally:
        context.user_data.clear()
        await update.message.reply_text("انتهت العملية. اختر خدمة أخرى:", reply_markup=main_keyboard())


async def finish_batch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    # The Supabase webhook already acknowledged this callback immediately.
    queue = list(context.user_data.get("queued_files") or [])
    operation = context.user_data.get("operation")
    if not context.user_data.get("batch_mode") or not operation:
        await query.message.reply_text("لم يتم إعداد تحويل جماعي. اختر الخدمة أولاً من القائمة.")
        return
    if not queue:
        await query.message.reply_text("لم ترسل أي ملفات بعد.")
        return

    await query.message.reply_text(f"بدأ تحويل {len(queue)} ملفات. قد يستغرق ذلك بعض الوقت.")
    succeeded = 0
    failed = 0
    try:
        for index, item in enumerate(queue, start=1):
            try:
                with tempfile.TemporaryDirectory(prefix="muhawwil_batch_") as td:
                    base = Path(td)
                    suffix = item.get("suffix") or Path(item.get("file_name", "")).suffix.lower()
                    source = base / f"input_{index}{suffix}"
                    telegram_file = await context.bot.get_file(item["file_id"])
                    await telegram_file.download_to_drive(custom_path=str(source))
                    if source.stat().st_size > MAX_FILE_BYTES:
                        raise ValueError(f"حجم الملف أكبر من الحد ({MAX_FILE_MB} ميغابايت).")
                    outputs = process_single(operation, source, base, context)
                    if isinstance(outputs, list):
                        for output in outputs:
                            await send_output(query.message, output)
                    else:
                        await send_output(query.message, outputs)
                    succeeded += 1
            except Exception as exc:
                failed += 1
                log.exception("Batch item %s failed", index)
                await query.message.reply_text(
                    f"تعذر تحويل الملف رقم {index} ({item.get('file_name', 'بدون اسم')}): {safe_error(exc)}"
                )
        await query.message.reply_text(
            f"اكتمل التحويل الجماعي. نجح: {succeeded}، تعذر: {failed}.",
            reply_markup=main_keyboard(),
        )
    finally:
        context.user_data.clear()


def process_single(op, source, workdir, context):
    if op in ("img_ocr", "img_embed"):
        out = workdir / "المستند.docx"
        doc = Document()
        if op == "img_embed":
            doc.add_picture(str(source), width=Inches(6.0))
        else:
            text = pytesseract.image_to_string(Image.open(source), lang="ara+eng")
            if not text.strip():
                raise ValueError("لم أتمكن من قراءة نص واضح من الصورة.")
            for line in text.splitlines():
                add_document_paragraph(doc, line)
        doc.save(out)
        return out

    if op == "pdf_ocr_word":
        pdf = fitz.open(source)
        try:
            if pdf.page_count == 0 or pdf.page_count > MAX_PDF_PAGES:
                raise ValueError(f"الحد الأقصى هو {MAX_PDF_PAGES} صفحة.")
            doc = Document()
            extracted_any = False
            for page_number, page in enumerate(pdf, start=1):
                pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                if pix.width * pix.height > MAX_IMAGE_PIXELS:
                    raise ValueError("أبعاد إحدى صفحات PDF كبيرة جداً لمعالجة OCR.")
                image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                try:
                    extracted = pytesseract.image_to_string(image, lang="ara+eng")
                finally:
                    image.close()
                if extracted.strip():
                    extracted_any = True
                    heading = doc.add_paragraph(f"الصفحة {page_number}")
                    heading.runs[0].bold = True
                    for line in extracted.splitlines():
                        if line.strip():
                            add_document_paragraph(doc, line)
            out = workdir / "مستند_من_PDF_مصوّر.docx"
            if not extracted_any:
                raise ValueError("لم أتمكن من استخراج نص واضح من صفحات PDF.")
            doc.save(out)
            return out
        finally:
            pdf.close()

    if op == "pdf_summary":
        reader = PdfReader(str(source))
        check_pages(reader)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if not text.strip():
            raise ValueError("هذا الملف مصوّر ولا يحتوي على نص قابل للاستخراج. استخدم خدمة PDF المصوّر إلى Word أولاً.")
        sentences = [part.strip() for part in __import__("re").split(r"(?<=[.!؟])\s+|\n+", text) if len(part.strip()) >= 35]
        if not sentences:
            raise ValueError("النص قصير جداً أو لا يحتوي على جمل كافية للتلخيص.")
        words = __import__("re").findall(r"[\w\u0600-\u06FF]+", text.lower())
        stop = {"في", "من", "على", "إلى", "عن", "أن", "إن", "هو", "هي", "هذا", "هذه", "كان", "مع", "ما", "لا", "و", "the", "and", "for", "with", "that"}
        freq = {}
        for word in words:
            if len(word) > 2 and word not in stop:
                freq[word] = freq.get(word, 0) + 1
        scored = []
        for index, sentence in enumerate(sentences):
            tokens = __import__("re").findall(r"[\w\u0600-\u06FF]+", sentence.lower())
            score = sum(freq.get(token, 0) for token in tokens) / max(len(tokens), 1)
            scored.append((score, index, sentence))
        chosen = sorted(sorted(scored, reverse=True)[:max(3, min(8, len(sentences)//4 or 3))], key=lambda item: item[1])
        summary = "ملخص آلي أولي (استخراج أهم الجمل، وليس تلخيصاً توليدياً):\n\n" + "\n".join("• " + item[2] for item in chosen)
        out = workdir / "ملخص_المستند.txt"
        out.write_text(summary, encoding="utf-8")
        return out

    if op == "pdf_excel":
        import pdfplumber
        from openpyxl import Workbook
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "الجداول"
        found = 0
        with pdfplumber.open(str(source)) as pdf:
            if not pdf.pages or len(pdf.pages) > MAX_PDF_PAGES:
                raise ValueError(f"الحد الأقصى هو {MAX_PDF_PAGES} صفحة.")
            for page_number, page in enumerate(pdf.pages, start=1):
                for table in page.extract_tables() or []:
                    if not table:
                        continue
                    sheet.append([f"الصفحة {page_number}"])
                    for row in table:
                        sheet.append([cell or "" for cell in row])
                    sheet.append([])
                    found += 1
        if not found:
            raise ValueError("لم أعثر على جداول واضحة في الملف. قد يحتاج الملف المصوّر إلى OCR أولاً.")
        out = workdir / "جداول_PDF.xlsx"
        workbook.save(out)
        return out

    if op == "pdf_word":
        reader = PdfReader(str(source))
        check_pages(reader)
        out = workdir / "المستند.docx"
        converter = Converter(str(source))
        try:
            converter.convert(str(out))
        finally:
            converter.close()
        return out

    if op == "word_pdf":
        out = workdir / "المستند.pdf"
        # LibreOffice is used for faithful document rendering.
        import subprocess
        result = subprocess.run(
            ["libreoffice", "--headless", "--convert-to", "pdf", "--outdir", str(workdir), str(source)],
            capture_output=True, text=True, timeout=90,
        )
        expected = workdir / (source.stem + ".pdf")
        if result.returncode != 0 or not expected.exists():
            raise RuntimeError("تعذر تحويل Word. تحقق من توفر LibreOffice.")
        expected.rename(out)
        return out

    if op == "pdf_images":
        pdf = fitz.open(source)
        if pdf.page_count == 0:
            pdf.close()
            raise ValueError("ملف PDF لا يحتوي على صفحات.")
        if pdf.page_count > MAX_PDF_PAGES:
            pdf.close()
            raise ValueError("عدد صفحات PDF يتجاوز الحد المسموح.")
        outputs = []
        for i, page in enumerate(pdf):
            rendered_pixels = page.rect.width * page.rect.height * 2.25
            if rendered_pixels > MAX_IMAGE_PIXELS:
                pdf.close()
                raise ValueError("أبعاد إحدى صفحات PDF كبيرة جداً لتحويلها إلى صورة.")
            pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
            target = workdir / f"صفحة_{i+1}.png"
            pix.save(target)
            outputs.append(target)
        pdf.close()
        return outputs

    if op == "image_convert":
        fmt = context.user_data.get("target_format", "PNG")
        if fmt not in ("PNG", "JPG", "WEBP"):
            raise ValueError("صيغة الصورة المطلوبة غير مدعومة.")
        out = workdir / f"الصورة.{fmt.lower()}"
        save_format = "JPEG" if fmt == "JPG" else fmt
        with Image.open(source) as opened_image:
            image = opened_image.convert("RGB") if fmt == "JPG" else opened_image.copy()
            try:
                image.save(out, format=save_format)
            finally:
                image.close()
        return out

    if op in ("pdf_split", "pdf_compress", "pdf_text"):
        reader = PdfReader(str(source))
        check_pages(reader)
        if op == "pdf_split":
            outputs = []
            for i, page in enumerate(reader.pages):
                writer = PdfWriter()
                writer.add_page(page)
                target = workdir / f"الصفحة_{i+1}.pdf"
                with target.open("wb") as f:
                    writer.write(f)
                outputs.append(target)
            return outputs
        if op == "pdf_compress":
            pdf = fitz.open(source)
            out = workdir / "ملف_مضغوط.pdf"
            pdf.save(out, garbage=4, deflate=True, deflate_images=True, deflate_fonts=True)
            pdf.close()
            return out
        text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
        if not text.strip():
            raise ValueError("لم يُعثر على نص قابل للاستخراج؛ قد يكون الملف ممسوحاً ضوئياً.")
        out = workdir / "النص_المستخرج.txt"
        out.write_text(text, encoding="utf-8")
        return out

    raise ValueError("الخدمة غير معروفة.")


def check_pages(reader):
    if len(reader.pages) == 0:
        raise ValueError("ملف PDF لا يحتوي على صفحات.")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"الحد الأقصى هو {MAX_PDF_PAGES} صفحة.")


def safe_error(exc):
    if isinstance(exc, ValueError):
        return str(exc)
    return "قد تكون الصيغة غير مدعومة أو الملف تالفاً. جرّب ملفاً آخر."


def add_document_paragraph(document, text):
    paragraph = document.add_paragraph()
    has_arabic = any("\u0600" <= char <= "\u06ff" for char in text)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT if has_arabic else WD_ALIGN_PARAGRAPH.LEFT
    if has_arabic:
        paragraph_properties = paragraph._p.get_or_add_pPr()
        paragraph_properties.append(OxmlElement("w:bidi"))
    run = paragraph.add_run(text)
    run.font.name = "Arial"
    run_properties = run._element.get_or_add_rPr()
    fonts = run_properties.rFonts
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        run_properties.insert(0, fonts)
    for font_attr in ("ascii", "hAnsi", "cs", "eastAsia"):
        fonts.set(qn(f"w:{font_attr}"), "Arial")
    if has_arabic:
        run_properties.append(OxmlElement("w:rtl"))
    return paragraph


async def send_output(message, path):
    path = Path(path)
    if path.stat().st_size > MAX_OUTPUT_BYTES:
        raise ValueError("حجم الملف الناتج أكبر من الحد الذي يمكن إرساله عبر تيليجرام. جرّب ملفاً أصغر.")
    with path.open("rb") as f:
        await message.reply_document(document=f, filename=path.name)


async def image_format_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    context.user_data["target_format"] = q.data.replace("fmt_", "").upper()


def build_application(persistence=None):
    if not TOKEN or TOKEN == "ضع_رمز_البوت_هنا":
        raise SystemExit("يرجى ضبط BOT_TOKEN في متغيرات البيئة قبل التشغيل.")
    builder = Application.builder().token(TOKEN)
    if persistence is not None:
        builder = builder.persistence(persistence)
    app = builder.build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(choose, pattern=r"^(home|help|image_word|text_doc|pdf_word|word_pdf|pdf_images|image_convert|pdf_tools|img_ocr|img_embed|pdf_split|pdf_compress|pdf_text|pdf_excel|pdf_ocr_word|pdf_summary)$"))
    app.add_handler(CallbackQueryHandler(choose, pattern=r"^batch_(start|pdf_word|word_pdf|pdf_images|pdf_excel|pdf_ocr_word|pdf_summary|image_convert|img_ocr|img_embed)$"))
    app.add_handler(CallbackQueryHandler(finish_batch, pattern=r"^batch_finish$"))
    app.add_handler(CallbackQueryHandler(text_format, pattern=r"^text_as_(docx|pdf)$"))
    app.add_handler(CallbackQueryHandler(image_format_choice, pattern=r"^fmt_(png|jpg|webp)$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, receive_file))
    return app


if __name__ == "__main__":
    raise SystemExit("bot.py ملف لمعالجات البوت فقط. لتشغيل دفعة المعالجة استخدم: python worker.py")
