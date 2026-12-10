"""Temporary PDFs in the Qt glyph-run dialect. No owner document or external reader required."""
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from apogeus.media import pdf_reader as pdf


_CMAP = (b"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n2 beginbfrange\n"
         b"<0001> <0004> [<0414> <0430> <0020> <D83DDE00>]\n<0005> <0006> <0031>\nendbfrange\n")


def _qt_document(pages, *, cmap=_CMAP, encoding=b"Identity-H", producer="Qt 4.8.7", length_adjust=0):
    kids = " ".join(f"{7+3*i} 0 R" for i in range(len(pages))).encode()
    objects = [
        b"<< /Creator (\xfe\xff" + "wkhtmltopdf 0.12.6".encode("utf-16-be") + b")\n/Producer (\xfe\xff"
        + producer.encode("utf-16-be") + b") >>",
        b"<< /Type /Catalog /Pages 3 0 R >>", b"<< /Type /Pages /Count %d /Kids [" % len(pages) + kids + b"] >>",
        b"<< /Font << /F1 5 0 R >> >>", b"<< /Subtype /Type0 /Encoding /" + encoding + b" /ToUnicode 6 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"endstream",
    ]
    for i, contents in enumerate(pages):
        compressed = zlib.compress(contents)
        objects.extend([b"<< /Type /Page /Parent 3 0 R /Resources 4 0 R /Contents %d 0 R >>" % (8+3*i),
                        b"<< /Filter /FlateDecode /Length %d 0 R >>\nstream\n" % (9+3*i) + compressed + b"\nendstream",
                        str(len(compressed) + length_adjust).encode()])
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{n} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    for pos in offsets:
        data.extend(f"{pos:010} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(objects)+1} /Root 2 0 R /Info 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(data)


def _run(x, y, glyphs):
    return (b"BT\n/F1 18 Tf 1 0 0 -1 0 0 Tm\n" + b"\n".join(
        f"{x if i == 0 else 8} {y if i == 0 else 0} Td <{gid:04X}> Tj".encode() for i, gid in enumerate(glyphs))
            + b"\nET\n")


class QtPdfTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "qt.pdf"

    def test_reads_page_text_in_order_with_whitespace_and_font_map(self):
        first = (_run(8, -20, [1]) + _run(16, -20, [2, 3]) + _run(32, -20, [4])
                 + _run(8, -40, [5, 6]))
        self.path.write_bytes(_qt_document([b"q\n1 0 0 -1 0 100 cm\n" + first + b"Q\n",
                                            _run(8, -50, [2, 5])]))
        with patch.object(pdf.subprocess, "Popen", side_effect=AssertionError("unexpected external reader")):
            self.assertEqual(pdf.read_pdf(self.path), "Страница 1\nДа 😀\n12")
            self.assertEqual(pdf.read_pdf(self.path, page=2), "Страница 2\nа1")
            self.assertIn("Страница 1 · Да 😀 12", pdf.read_pdf(self.path, query="да 😀 12"))

    def test_unsupported_or_corrupt_qt_profile_needs_external_reader(self):
        page = _run(8, -20, [1])
        for data in (
            _qt_document([page], encoding=b"Identity-V"),
            _qt_document([page], producer="Other"),
            _qt_document([page], length_adjust=-2),
            _qt_document([page], cmap=_CMAP.replace(b"<0004> [", b"<0009> [")),
            _qt_document([page], cmap=_CMAP.replace(b"<0006> <0031>", b"<FFFF> <0031>")),
            _qt_document([_run(8, -20, [15])]),
            _qt_document([page + b"/Form1 Do\n"]),
            _qt_document([b"0 1 -1 0 0 0 cm\n" + page]),
        ):
            with self.subTest(sample=len(data)):
                self.path.write_bytes(data)
                with self.assertRaises(pdf.PDFBackendRequired):
                    pdf.read_pdf(self.path)
