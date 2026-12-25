import asyncio
import io

import httpx
import pytest

from app.errors import ApiError
from app.services import pdf_text, publicbrowse


class Stream(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


def test_pdf_browser_limits_body_and_dispatches_read_only_parser(monkeypatch):
    data = b"%PDF-1.7\nfixture"
    seen = []

    async def resolve(_):
        return ("93.184.215.14",)

    async def extract(body, limit):
        seen.append((body, limit))
        return {"title": "Fixture", "markdown": "Visible text", "truncated": False}

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    monkeypatch.setattr(pdf_text, "available", lambda: True)
    monkeypatch.setattr(pdf_text, "extract", extract)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, headers={"Content-Type": "application/pdf"}, stream=Stream(data)))
    browser = publicbrowse.PublicBrowser("test", transport=transport)
    got = asyncio.run(browser.fetch("https://example.org/paper.pdf", max_chars=1200))
    assert got["content_type"] == "application/pdf" and got["markdown"] == "Visible text"
    assert seen == [(data, 1200)]
    monkeypatch.setattr(pdf_text, "MAX_BYTES", 5)
    with pytest.raises(ApiError) as failure:
        asyncio.run(browser.fetch("https://example.org/paper.pdf", max_chars=1200))
    assert failure.value.code == "browse_pdf_unreadable" and len(seen) == 1


@pytest.mark.skipif(not pdf_text.available(), reason="optional public-pdf gateway dependency")
def test_pdf_worker_reads_visible_text_and_rejects_bad_data():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 100 Td (Public document text) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({"/Title": "PDF fixture"})
    buf = io.BytesIO()
    writer.write(buf)
    got = asyncio.run(pdf_text.extract(buf.getvalue(), 12))
    assert got == {"title": "PDF fixture", "markdown": "Public docum", "truncated": True}
    with pytest.raises(ApiError):
        asyncio.run(pdf_text.extract(b"%PDF-1.7 not a document", 1200))
