import asyncio
import logging
import os
import tempfile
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
MAX_QUEUE_FILES = 10
MAX_QUEUE_TOTAL_BYTES = MAX_FILE_BYTES
MAX_OUTPUT_BYTES = 45 * 1024 * 1024
PROCESSING_NOTICE = "⏳ تنبيه: قد يستغرق وصول نتيجة كل طلب نحو 5 دقائق أو أكثر؛ المدة غير ثابتة وتعتمد على ضغط التشغيل وحجم الملف."

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("al-muhawwil")


def main_keyboard():
    rows = [
        [InlineKeyboardButton("🖼 صورة إلى Word", callback_data="image_word")],
        [InlineKeyboardButton("📝 نص إلى Word أو PDF", callback_data="text_doc")],
        [InlineKeyboardButton("📚 صور متعددة إلى PDF", callback_data="images_pdf")],
        [InlineKeyboardButton("📄 PDF إلى Word", callback_data="pdf_word"),
         InlineKeyboardButton("Word إلى PDF", callback_data="word_pdf")],
        [InlineKeyboardButton("🧩 PDF إلى صور", callback_data="pdf_images")],
        [InlineKeyboardButton("🔄 تحويل صيغة صورة", callback_data="image_convert")],
        [InlineKeyboardButton("🛠 أدوات PDF", callback_data="pdf_tools")],
        [InlineKeyboardButton("ℹ️ المساعدة", callback_data="help")],
    ]
    return InlineKeyboardMarkup(rows)


def image_word_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("استخراج النص (OCR)", callback_data="img_ocr")],
        [InlineKeyboardButton("إدراج الصورة كما هي", callback_data="img_embed")],
        [InlineKeyboardButton("رجوع", callback_data="home")],
    ])


def pdf_tools_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("دمج ملفات PDF", callback_data="pdf_merge")],
        [InlineKeyboardButton("تقسيم ملف PDF إلى صفحات منفصلة", callback_data="pdf_split")],
        [InlineKeyboardButton("ضغط PDF", callback_data="pdf_compress")],
        [InlineKeyboardButton("استخراج النص من PDF", callback_data="pdf_text")],
        [InlineKeyboardButton("رجوع", callback_data="home")],
    ])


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

    # Supabase edits the visible menu immediately. The worker only updates
    # the user's saved selection so file processing remains on GitHub.
    if key == "home":
        context.user_data.clear()
        return
    if key in ("help", "image_word", "pdf_tools"):
        return
    if key == "image_convert":
        context.user_data["operation"] = key
        return
    if key in ("img_ocr", "img_embed", "text_doc"):
        context.user_data["operation"] = key
        return
    if key in ("images_pdf", "pdf_merge"):
        context.user_data["operation"] = key
        context.user_data["queued_files"] = []
        return
    if key in ("pdf_word", "word_pdf", "pdf_images", "pdf_split", "pdf_compress", "pdf_text"):
        context.user_data["operation"] = key
        return


async def finish_queue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    op = context.user_data.get("operation")
    files = context.user_data.get("queued_files", [])
    if not files:
        await q.edit_message_text("لم يصلني أي ملف. اختر الخدمة من جديد.", reply_markup=main_keyboard())
        return
    try:
        with tempfile.TemporaryDirectory(prefix="muhawwil_") as td:
            paths = [Path(td) / item["name"] for item in files]
            for item, path in zip(files, paths):
                path.write_bytes(item["data"])
            output = process_queue(op, paths, Path(td))
            await send_output(q.message, output)
    except Exception as exc:
        log.exception("Queue processing failed")
        await q.message.reply_text(f"تعذر إكمال العملية: {safe_error(exc)}")
    finally:
        context.user_data.clear()
        await q.message.reply_text("يمكنك اختيار خدمة أخرى:", reply_markup=main_keyboard())


def process_queue(op, paths, workdir):
    out = workdir / "النتيجة.pdf"
    if op == "images_pdf":
        if not paths or len(paths) > MAX_QUEUE_FILES:
            raise ValueError(f"يمكنك دمج ما يصل إلى {MAX_QUEUE_FILES} صور في العملية الواحدة.")
        imgs = []
        for path in paths:
            with Image.open(path) as image:
                imgs.append(image.convert("RGB"))
        imgs[0].save(out, save_all=True, append_images=imgs[1:])
        for image in imgs:
            image.close()
        return out
    if op == "pdf_merge":
        writer = PdfWriter()
        total_pages = 0
        for p in paths:
            reader = PdfReader(str(p))
            total_pages += len(reader.pages)
            if total_pages > MAX_PDF_PAGES:
                raise ValueError(f"لا يمكن أن يتجاوز الملف المدمج {MAX_PDF_PAGES} صفحة إجمالاً.")
            for page in reader.pages:
                writer.add_page(page)
        with out.open("wb") as f:
            writer.write(f)
        return out
    raise ValueError("عملية الملفات المتعددة غير معروفة.")


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    op = context.user_data.get("operation")
    if op != "text_doc":
        if not op:
            await update.message.reply_text("ابدأ بالضغط على /start ثم اختر الخدمة المناسبة.")
        else:
            await update.message.reply_text("الخدمة المحددة تتطلب إرسال ملف أو صورة، وليس نصاً. أرسل الملف المطلوب أو اختر خدمة أخرى من /start.")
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
    if not op:
        await update.message.reply_text("ابدأ أولاً بالضغط على /start ثم اختر الخدمة.")
        return
    if op == "text_doc":
        await update.message.reply_text("أرسل النص مباشرة في رسالة، ثم اختر Word أو PDF من الأزرار التي ستظهر لك.")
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
        "images_pdf": {".png", ".jpg", ".jpeg", ".webp"},
        "pdf_merge": {".pdf"},
    }
    if op in allowed and suffix not in allowed[op]:
        await update.message.reply_text("صيغة الملف غير مناسبة لهذه الخدمة.")
        return

    if op in ("images_pdf", "pdf_merge"):
        queue = context.user_data.setdefault("queued_files", [])
        if len(queue) >= MAX_QUEUE_FILES:
            await update.message.reply_text(f"وصلت إلى الحد الأقصى وهو {MAX_QUEUE_FILES} ملفات في الطلب الواحد. اضغط «إنهاء وتجهيز الملف».")
            return
        data = bytes(await tg_file.download_as_bytearray())
        queued_size = sum(len(item.get("data", b"")) for item in queue)
        if queued_size + len(data) > MAX_QUEUE_TOTAL_BYTES:
            await update.message.reply_text(f"إجمالي حجم الملفات لا يمكن أن يتجاوز {MAX_FILE_MB} ميغابايت في الطلب الواحد.")
            return
        queue.append({"name": f"file_{len(queue)+1}{suffix}", "data": data})
        await update.message.reply_text(
            f"تم استلام الملف رقم {len(queue)}. أرسل ملفاً آخر أو اضغط إنهاء.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إنهاء وتجهيز الملف", callback_data="finish_queue")]])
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
        if pdf.page_count > MAX_PDF_PAGES:
            raise ValueError("عدد صفحات PDF يتجاوز الحد المسموح.")
        outputs = []
        for i, page in enumerate(pdf):
            pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
            target = workdir / f"صفحة_{i+1}.png"
            pix.save(target)
            outputs.append(target)
        pdf.close()
        return outputs

    if op == "image_convert":
        fmt = context.user_data.get("target_format", "PNG")
        out = workdir / f"الصورة.{fmt.lower()}"
        image = Image.open(source)
        if fmt == "JPG":
            image = image.convert("RGB")
        image.save(out, format=fmt)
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


async def after_file_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Reserved for future conversational flows.
    return


def build_application(persistence=None):
    if not TOKEN or TOKEN == "ضع_رمز_البوت_هنا":
        raise SystemExit("يرجى ضبط BOT_TOKEN في متغيرات البيئة قبل التشغيل.")
    builder = Application.builder().token(TOKEN)
    if persistence is not None:
        builder = builder.persistence(persistence)
    app = builder.build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(choose, pattern=r"^(home|help|image_word|text_doc|images_pdf|pdf_word|word_pdf|pdf_images|image_convert|pdf_tools|img_ocr|img_embed|pdf_merge|pdf_split|pdf_compress|pdf_text)$"))
    app.add_handler(CallbackQueryHandler(finish_queue, pattern=r"^finish_queue$"))
    app.add_handler(CallbackQueryHandler(text_format, pattern=r"^text_as_(docx|pdf)$"))
    app.add_handler(CallbackQueryHandler(image_format_choice, pattern=r"^fmt_(png|jpg|webp)$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, receive_file))
    return app


def main():
    app = build_application()
    log.info("البوت يعمل بنظام Polling المحلي")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
