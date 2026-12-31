"""Content-based upload validation for structured document containers."""
import io
import zipfile

import pytest
from fastapi import HTTPException
from pypdf import PdfWriter
from PIL import Image

from app.api.collaboration import _validate_document_container


def _docx(entries=None):
    entries = entries or {
        "[Content_Types].xml": b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        "word/document.xml": b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>',
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return output.getvalue()


def _pdf(encrypted=False):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    if encrypted:
        writer.encrypt("secret")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _image(format_name):
    output = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(output, format=format_name)
    return output.getvalue()


def test_upload_validation_accepts_decodable_image_and_rejects_format_mismatch():
    png = _image("PNG")
    _validate_document_container("image/png", png)
    with pytest.raises(HTTPException):
        _validate_document_container("image/jpeg", png)
    with pytest.raises(HTTPException):
        _validate_document_container("image/png", b"\\x89PNG\\r\\n\\x1a\\ntruncated")


def test_upload_validation_accepts_well_formed_json_xml_docx_and_pdf():
    _validate_document_container("application/json", b'{"medication":"example"}')
    _validate_document_container("application/xml", b"<record><item>example</item></record>")
    _validate_document_container(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        _docx(),
    )
    _validate_document_container("application/pdf", _pdf())


@pytest.mark.parametrize(
    ("mime_type", "payload"),
    [
        ("application/json", b'{"broken":'),
        ("application/xml", b"<record>"),
        ("application/xml", b'<!DOCTYPE record [<!ENTITY x "expanded">]><record>&x;</record>'),
        ("application/xml", '<!DOCTYPE record [<!ENTITY x "expanded">]><record>&x;</record>'.encode("utf-16")),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK\\x03\\x04not-a-zip"),
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            _docx({"word/document.xml": b"<w:document/>"}),
        ),
    ],
)
def test_upload_validation_rejects_malformed_or_unsafe_containers(mime_type, payload):
    with pytest.raises(HTTPException):
        _validate_document_container(mime_type, payload)


def test_upload_validation_rejects_word_archive_traversal_paths():
    payload = _docx({
        "[Content_Types].xml": b"<Types/>",
        "word/document.xml": b"<document/>",
        r"word\..\outside.xml": b"<outside/>",
    })
    with pytest.raises(HTTPException):
        _validate_document_container(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            payload,
        )


def test_upload_validation_rejects_password_protected_pdf():
    with pytest.raises(HTTPException) as exc:
        _validate_document_container("application/pdf", _pdf(encrypted=True))
    assert exc.value.status_code == 415


def test_upload_validation_rejects_docx_archive_expansion_ratio():
    payload = _docx({
        "[Content_Types].xml": b'<Types/>',
        "word/document.xml": b"<document>" + (b"A" * 200_000) + b"</document>",
    })
    with pytest.raises(HTTPException) as exc:
        _validate_document_container(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            payload,
        )
    assert exc.value.status_code == 413
