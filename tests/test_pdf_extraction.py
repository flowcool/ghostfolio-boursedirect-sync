import re
from shutil import which

import pytest

from ghostfolio_boursedirect_sync import notices


def synthetic_pdf():
    # A single page with two columns. Compute offsets from the serialized objects.
    stream = b"BT /F1 14 Tf 20 100 Td (Synthetic PDF) Tj 160 0 Td (Right column) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 150] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    xref_offset = len(pdf)
    size = len(objects) + 1
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f\r\n" % size)
    for offset in offsets:
        pdf.extend(b"%010d 00000 n\r\n" % offset)
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref_offset))
    return bytes(pdf)


@pytest.mark.skipif(which("pdftotext") is None, reason="PDF extraction requires pdftotext from poppler-utils")
def test_extract_text_preserves_pdf_columns():
    lines = notices.extract_text(synthetic_pdf()).splitlines()

    assert re.fullmatch(r"Synthetic PDF {2,}Right column", lines[0])
