import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from docx import Document
from pypdf import PdfReader, PdfWriter

from bot import add_document_paragraph, check_pages, create_arabic_pdf, process_single
from quality import validate_input, validate_output
from worker import pack, unpack


class ConverterTests(unittest.TestCase):
    def test_pdf_preserves_english_lines_in_mixed_document(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "mixed.pdf"
            create_arabic_pdf(
                "Hello Wael\nمرحباً بك\nThis is an English test.\nمرحباً Hello Wael، هذا اختبار English 123",
                output,
            )
            reader = PdfReader(str(output))
            self.assertEqual(len(reader.pages), 1)
            extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
            self.assertIn("Hello Wael", extracted)
            self.assertIn("This is an English test.", extracted)
            self.assertIn("English", extracted)

    def test_word_paragraph_marks_arabic_as_right_to_left(self):
        document = Document()
        paragraph = add_document_paragraph(document, "مرحباً Wael")
        xml = paragraph._p.xml
        self.assertIn("<w:bidi", xml)
        self.assertIn("<w:rtl", xml)
        self.assertEqual(paragraph.text, "مرحباً Wael")

    def test_empty_pdf_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "empty.pdf"
            with path.open("wb") as file:
                PdfWriter().write(file)
            with self.assertRaisesRegex(ValueError, "لا يحتوي على صفحات"):
                check_pages(PdfReader(str(path)))

    def test_jpg_image_conversion_uses_jpeg_encoder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.png"
            Image.new("RGBA", (12, 12), (255, 0, 0, 128)).save(source)
            context = SimpleNamespace(user_data={"target_format": "JPG"})
            output = process_single("image_convert", source, root, context)
            self.assertEqual(output.suffix, ".jpg")
            with Image.open(output) as converted:
                self.assertEqual(converted.format, "JPEG")
                self.assertEqual(converted.mode, "RGB")

    def test_persistence_round_trips_binary_data(self):
        original = {"files": [b"first", bytearray(b"second")], "nested": {"ok": True}}
        self.assertEqual(unpack(pack(original)), {"files": [b"first", b"second"], "nested": {"ok": True}})

    def test_input_rejects_mismatched_image_extension(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "fake.jpg"
            path.write_text("not an image", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ملف الصورة تالف"):
                validate_input(path, "image_convert", 1024, 30)

    def test_input_rejects_corrupt_pdf(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "broken.pdf"
            path.write_bytes(b"%PDF-not-a-real-document")
            with self.assertRaisesRegex(ValueError, "ملف PDF تالف"):
                validate_input(path, "pdf_text", 1024, 30)

    def test_input_rejects_invalid_docx(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "broken.docx"
            path.write_bytes(b"not a docx")
            with self.assertRaisesRegex(ValueError, "ملف Word تالف"):
                validate_input(path, "word_pdf", 1024, 30)

    def test_input_rejects_pdf_over_page_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "many.pdf"
            writer = PdfWriter()
            for _ in range(2):
                writer.add_blank_page(width=72, height=72)
            with path.open("wb") as file:
                writer.write(file)
            with self.assertRaisesRegex(ValueError, "يتجاوز الحد المسموح"):
                validate_input(path, "pdf_text", 1024 * 1024, 1)

    def test_output_rejects_empty_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "empty.txt"
            path.touch()
            with self.assertRaisesRegex(ValueError, "الملف فارغ"):
                validate_output(path)

    def test_output_accepts_valid_pdf_and_docx(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pdf_path = root / "valid.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=72, height=72)
            with pdf_path.open("wb") as file:
                writer.write(file)
            validate_output(pdf_path)

            docx_path = root / "valid.docx"
            Document().save(docx_path)
            validate_output(docx_path)


if __name__ == "__main__":
    unittest.main()
