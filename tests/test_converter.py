import tempfile
import unittest
from types import SimpleNamespace

from PIL import Image
from pathlib import Path

from docx import Document
from pypdf import PdfReader, PdfWriter

from bot import add_document_paragraph, check_pages, create_arabic_pdf, process_queue, process_single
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

    def test_pdf_merge_enforces_total_page_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = []
            for name, count in (("first.pdf", 16), ("second.pdf", 15)):
                writer = PdfWriter()
                for _ in range(count):
                    writer.add_blank_page(width=72, height=72)
                path = root / name
                with path.open("wb") as file:
                    writer.write(file)
                paths.append(path)
            with self.assertRaisesRegex(ValueError, "إجمالاً"):
                process_queue("pdf_merge", paths, root)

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


if __name__ == "__main__":
    unittest.main()
