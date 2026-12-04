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
        [InlineKeyboardButton("تقسيم PDF إلى ملفات صفحات", callback_data="pdf_split")],
        [InlineKeyboardButton("ضغط PDF", callback_data="pdf_compress")],
        [InlineKeyboardButton("استخراج النص من PDF", callback_data="pdf_text")],
        [InlineKeyboardButton("رجوع", callback_data="home")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "مرحباً بك في المحوّل الذكي 📁\nاختر الخدمة التي تريدها من القائمة:\n\n" + PROCESSING_NOTICE,
        reply_markup=main_keyboard(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"أرسل الملف بعد اختيار الخدمة. الحد الأقصى للملف {MAX_FILE_MB} ميغابايت، "
        f"وحد PDF الافتراضي {MAX_PDF_PAGES} صفحة.\n"
        + PROCESSING_NOTICE + "\n"
        + "نحذف الملفات المؤقتة بعد المعالجة ولا نحتفظ بنسخ من ملفاتك."
    )


async def choose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    key = q.data
    if key == "home":
        context.user_data.clear()
        await q.edit_message_text("اختر الخدمة:", reply_markup=main_keyboard())
        return
    if key == "help":
        await q.edit_message_text(
            f"الحد الأقصى للملف {MAX_FILE_MB} ميغابايت، وPDF حتى {MAX_PDF_PAGES} صفحة.\n"
            + PROCESSING_NOTICE + "\n"
            + "تُحذف الملفات المؤقتة بعد المعالجة.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="home")]])
        )
        return
    if key == "image_word":
        await q.edit_message_text("اختر طريقة تحويل الصورة إلى Word:", reply_markup=image_word_keyboard())
        return
    if key == "pdf_tools":
        await q.edit_message_text("اختر أداة PDF:", reply_markup=pdf_tools_keyboard())
        return

    if key in ("img_ocr", "img_embed"):
        context.user_data["operation"] = key
        prompt = "أرسل صورة واضحة لاستخراج النص منها ووضعه في مستند Word." if key == "img_ocr" else "أرسل الصورة لإدراجها كما هي داخل مستند Word."
    elif key == "text_doc":
        context.user_data["operation"] = key
        prompt = "أرسل النص الذي تريد تحويله، ثم اختر Word أو PDF من الأزرار."
    elif key in ("images_pdf", "pdf_merge"):
        context.user_data["operation"] = key
        context.user_data["queued_files"] = []
        prompt = "أرسل الملفات بالترتيب، ثم اضغط «إنهاء» بعد إرسالها."
    elif key == "image_convert":
        context.user_data["operation"] = key
        await q.edit_message_text(
            "اختر الصيغة التي تريد تحويل الصورة إليها:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("PNG", callback_data="fmt_png"),
                 InlineKeyboardButton("JPG", callback_data="fmt_jpg"),
                 InlineKeyboardButton("WEBP", callback_data="fmt_webp")],
                [InlineKeyboardButton("رجوع", callback_data="home")],
            ])
        )
        return
    elif key in ("pdf_word", "word_pdf", "pdf_images", "pdf_split", "pdf_compress", "pdf_text"):
        context.user_data["operation"] = key
        prompt = {
            "pdf_word": "أرسل ملف PDF لتحويله إلى Word.",
            "word_pdf": "أرسل ملف Word بصيغة DOCX لتحويله إلى PDF.",
            "pdf_images": "أرسل ملف PDF لتحويل صفحاته إلى صور.",
            "pdf_split": "أرسل ملف PDF لتقسيمه إلى ملفات منفصلة لكل صفحة.",
            "pdf_compress": "أرسل ملف PDF لضغطه.",
            "pdf_text": "أرسل ملف PDF لاستخراج النص منه.",
        }[key]
    else:
        await q.edit_message_text("هذا الخيار غير متاح حالياً.", reply_markup=main_keyboard())
        return

    await q.edit_message_text(prompt + "\n\n" + PROCESSING_NOTICE, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("إنهاء / رجوع للقائمة", callback_data="home")]
    ]))


async def finish_queue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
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
        imgs = [Image.open(p).convert("RGB") for p in paths]
        imgs[0].save(out, save_all=True, append_images=imgs[1:])
        return out
    if op == "pdf_merge":
        writer = PdfWriter()
        for p in paths:
            reader = PdfReader(str(p))
            if len(reader.pages) > MAX_PDF_PAGES:
                raise ValueError("أحد ملفات PDF يتجاوز الحد المسموح للصفحات.")
            for page in reader.pages:
                writer.add_page(page)
        with out.open("wb") as f:
            writer.write(f)
        return out
    raise ValueError("عملية الملفات المتعددة غير معروفة.")


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    op = context.user_data.get("operation")
    if op != "text_doc":
        return
    context.user_data["pending_text"] = update.message.text
    await update.message.reply_text(
        "اختر صيغة المستند:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Word", callback_data="text_as_docx"),
             InlineKeyboardButton("PDF", callback_data="text_as_pdf")],
            [InlineKeyboardButton("إلغاء", callback_data="home")],
        ])
    )


async def text_format(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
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
                    p = doc.add_paragraph(line)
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
    font_path = "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf"
    if Path(font_path).exists():
        pdfmetrics.registerFont(TTFont("NotoArabic", font_path))
        font_name = "NotoArabic"
    else:
        font_name = "Helvetica"
    styles = getSampleStyleSheet()
    style = ParagraphStyle(
        "Arabic", parent=styles["Normal"], fontName=font_name,
        fontSize=12, leading=20, alignment=TA_RIGHT,
    )
    story = []
    for line in text.splitlines():
        shaped = line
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
    suffix = Path(doc.file_name).suffix.lower() if doc and doc.file_name else ".jpg"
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
        data = await tg_file.download_as_bytearray()
        queue = context.user_data.setdefault("queued_files", [])
        queue.append({"name": f"file_{len(queue)+1}{suffix}", "data": bytes(data)})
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
                doc.add_paragraph(line)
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


async def send_output(message, path):
    path = Path(path)
    with path.open("rb") as f:
        await message.reply_document(document=f, filename=path.name)


async def image_format_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["target_format"] = q.data.replace("fmt_", "").upper()
    await q.edit_message_text("تم اختيار الصيغة. أرسل الصورة الآن.")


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
