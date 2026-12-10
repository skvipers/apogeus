import base64
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from apogeus.media import pdf_reader as pdf


def _stream(raw, filters=""):
    return f"<< /Length {len(raw)} {filters} >>\nstream\n".encode() + raw + b"\nendstream"


def _document(pages, reportlab=True):
    """Generate classic xref, a CMap, compressed contents and a metadata-only incremental update."""
    cmap = b"2 beginbfchar\n<01> <0414>\n<02> <0430>\nendbfchar"
    ids = list(range(5, 5 + len(pages)))
    content_start = 5 + len(pages)
    cmap_id = content_start + len(pages)
    font_id = cmap_id + 1
    kids = " ".join(f"{n} 0 R" for n in ids)
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Count {len(ids)} /Kids [{kids}] >>".encode(),
            f"<< /F+0 {font_id} 0 R /F1 4 0 R >>".encode(),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    for idx in range(len(pages)):
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font 3 0 R >> "
                    f"/Contents {content_start + idx} 0 R >>".encode())
    for raw in pages:
        encoded = base64.a85encode(zlib.compress(raw)) + b"~>"
        objs.append(_stream(encoded, "/Filter [ /ASCII85Decode /FlateDecode ]"))
    objs.extend([_stream(zlib.compress(cmap), "/Filter /FlateDecode"),
                 f"<< /Type /Font /Subtype /TrueType /ToUnicode {cmap_id} 0 R >>".encode()])
    data = bytearray(b"%PDF-1.4\n% ReportLab Generated PDF document\n" if reportlab else b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objs, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    prev = len(data)
    data.extend(f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode())
    for pos in offsets:
        data.extend(f"{pos:010} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{prev}\n%%EOF\n".encode())
    pos = len(data)
    data.extend(b"1 1 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    final = len(data)
    data.extend(f"xref\n1 1\n{pos:010} 00001 n \ntrailer\n<< /Size {len(objs)+1} /Root 1 1 R "
                f"/Prev {prev} >>\nstartxref\n{final}\n%%EOF\n".encode())
    return bytes(data)


class PdfReaderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "файл с пробелами.pdf"

    def test_builtin_cyrillic_pagination_and_incremental_xref(self):
        self.path.write_bytes(_document([b"BT /F1 10 Tf (Alpha) Tj ET",
                                         br"BT /F+0 9 Tf (\001\002) Tj /F1 8 Tf (Version \(2\)) Tj ET",
                                         b""]))
        with patch.object(pdf.subprocess, "Popen", side_effect=AssertionError("unexpected process")):
            self.assertEqual(pdf.read_pdf(self.path, page=2), "Страница 2\nДа\nVersion (2)")
            self.assertEqual(pdf.read_pdf(self.path, page=1, offset=2), "Страница 1\npha")
            hit = pdf.read_pdf(self.path, query="да  VERSION")
            self.assertIn("Страница 2 · Да Version (2)", hit)
            self.assertIn("OCR не выполнялся", hit)
            self.assertIn("текстовый слой пуст", pdf.read_pdf(self.path, page=3))
            self.assertIn("за пределами", pdf.read_pdf(self.path, page=4))

    def test_limits_and_continuation(self):
        raw = b"BT /F1 12 Tf (" + b"txt " * 1500 + b") Tj ET"
        self.path.write_bytes(_document([raw] * 4))
        part = pdf.read_pdf(self.path)
        self.assertIn(str(pdf.CHUNK), part)
        self.assertLess(len(part), pdf.CHUNK + 100)
        with patch.object(pdf, "MAX_SCAN", 2):
            self.assertIn("Продолжение поиска со страницы 3", pdf.read_pdf(self.path, query="missing"))
            self.assertNotIn("Продолжение", pdf.read_pdf(self.path, query="missing", page=3))
        with patch.object(pdf, "MAX_HITS", 1):
            self.assertIn("Продолжение поиска со страницы 2", pdf.read_pdf(self.path, query="txt"))
        with patch.object(pdf, "MAX_INPUT", 40), self.assertRaises(ValueError):
            pdf.read_pdf(self.path)

    def test_incoming_context_has_physical_pages_and_an_exact_continuation(self):
        pages = [b"BT /F1 9 Tf (begin) Tj ET", b"", b"BT /F1 9 Tf (0123456789) Tj ET"]
        self.path.write_bytes(_document(pages))
        full = pdf.document_context(self.path)
        self.assertIn("Страница 3\n0123456789", full.text)
        self.assertIn("стр. 2", full.limitation)
        partial = pdf.document_context(self.path, limit=len(full.text) - 3)
        self.assertEqual(partial.text, full.text[:-3])
        self.assertIn("странице 3 со смещения 7", partial.limitation)
        self.assertEqual(pdf.read_pdf(self.path, page=3, offset=7), "Страница 3\n789")
        with patch.object(pdf, "MAX_SCAN", 2):
            limited = pdf.document_context(self.path)
        self.assertIn("со страницы 3", limited.limitation)
        self.assertNotIn("0123456789", limited.text)

    def test_incoming_context_external_stops_at_same_page_boundary_and_reports_scans(self):
        self.path.write_bytes(_document([b""], reportlab=False))
        with patch.object(pdf, "MAX_SCAN", 2), patch.object(pdf, "_external", return_value=["a", "", "third"]) as run:
            with self.assertRaises(pdf.PDFBackendRequired):
                pdf.document_context(self.path)
            run.assert_not_called()
            excerpt = pdf.document_context(self.path, helper="approved-helper")
            run.assert_called_once_with(self.path.read_bytes(), "approved-helper", 1, 3)
        self.assertEqual(excerpt.text, "Страница 1\na")
        self.assertIn("стр. 2", excerpt.limitation)
        self.assertIn("со страницы 3", excerpt.limitation)
        with patch.object(pdf, "_external", return_value=["", "  "]):
            scan = pdf.document_context(self.path, helper="approved-helper")
        self.assertFalse(scan.text)
        self.assertIn("OCR", scan.limitation)

    def test_unsupported_never_spawns_without_permission_and_simple_fallback_has_no_page_number(self):
        self.path.write_bytes(_document([b"BT /F1 12 Tf [(abc)] TJ ET"]))
        with patch.object(pdf, "find_pdftotext", side_effect=AssertionError("unapproved backend")):
            with self.assertRaises(pdf.PDFBackendRequired):
                pdf.read_pdf(self.path)
        raw = zlib.compress(br"BT /F1 9 Tf (Simple \(text\)) Tj [(A) 10 (B)] TJ ET")
        self.path.write_bytes(b"%PDF-1.4\n" + _stream(raw))
        self.assertEqual(pdf.read_pdf(self.path), "Текст PDF без подтверждённых номеров страниц.\nSimple (text)AB")
        with self.assertRaises(pdf.PDFBackendRequired):
            pdf.read_pdf(self.path, page=2)
        with patch.object(pdf, "MAX_STREAM", 200):
            self.assertEqual(pdf.legacy_pdf_text(_stream(zlib.compress(b"x" * 10000))), "")

    @unittest.skipUnless(pdf.find_pdftotext(), "requires local pdftotext")
    def test_authorized_external_helper_reads_physical_page(self):
        self.path.write_bytes(_document([b"BT /F1 12 Tf 12 30 Td (first) Tj ET",
                                         b"BT /F1 12 Tf 12 30 Td (second) Tj ET"], reportlab=False))
        self.assertEqual(pdf.read_pdf(self.path, page=2, allow_external=True), "Страница 2\nsecond")
        with patch.object(pdf, "MAX_DECODED", 1), self.assertRaisesRegex(ValueError, "лимит"):
            pdf.read_pdf(self.path, allow_external=True)
