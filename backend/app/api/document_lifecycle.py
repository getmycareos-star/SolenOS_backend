"""Persist source-verified text extraction and local OCR against uploaded evidence."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from datetime import datetime, timezone

from aspose.email_foss.msg import MapiMessage
import pypdfium2 as pdfium
import pytesseract
from PIL import Image, ImageOps, UnidentifiedImageError

from fastapi import APIRouter, Depends, HTTPException, Request
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services.document_binary_storage import read_document_binary
from app.services.caregiver_permissions import require_caregiver_permission
from app.models.anonymous_session import AnonymousSession
from app.models.care import Evidence
from app.models.capture_analysis import CaptureAnalysis
from app.models.collaboration import EvidenceUpload
from app.services.document_candidate_schema import classify_document

router = APIRouter(prefix="/documents", tags=["document lifecycle"])
MAX_EXTRACTED_CHARS = 1_000_000
MAX_PDF_PAGES = 100
MIN_NATIVE_PDF_TEXT_CHARS = 40
MAX_IMAGE_PIXELS = 20_000_000
MAX_DOCUMENT_PAGE_EXTRACTION_ATTEMPTS = 7
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def _identity(request: Request, db: Session) -> tuple[str, str]:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if person_id and caregiver_id:
        require_caregiver_permission(db, str(person_id), str(caregiver_id), "view_documents")
        return str(person_id), str(caregiver_id)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS care session is required")
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Care session is invalid or expired")
    require_caregiver_permission(db, str(session.person_id), str(session.caregiver_id), "view_documents")
    return str(session.person_id), str(session.caregiver_id)


def _verified_content(upload: EvidenceUpload, expected_person_id: str) -> bytes:
    """Verify the persisted original before both first extraction and cached retries."""
    try:
        return read_document_binary(upload, expected_person_id=expected_person_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Stored evidence failed its integrity check") from exc


def _ocr_image(image: Image.Image) -> str:
    """Run local OCR and retain token confidence as a non-probabilistic quality heuristic."""
    normalized = None
    try:
        normalized = ImageOps.exif_transpose(image).convert("RGB")
        data = pytesseract.image_to_data(
            normalized,
            lang="eng",
            config="--psm 6 -c preserve_interword_spaces=1",
            output_type=pytesseract.Output.DICT,
        )
        lines: dict[tuple[int, int, int], list[str]] = {}
        confidences = []
        for index, token in enumerate(data.get("text", [])):
            token = str(token or "").strip()
            if not token:
                continue
            key = (int(data["block_num"][index]), int(data["par_num"][index]), int(data["line_num"][index]))
            lines.setdefault(key, []).append(token)
            try:
                confidence = float(data["conf"][index])
                if confidence >= 0:
                    confidences.append(confidence)
            except (TypeError, ValueError, IndexError):
                continue
        image.info["solenos_ocr_quality"] = {
            "mean_token_confidence": round(sum(confidences) / len(confidences)) if confidences else None,
            "low_confidence_token_count": sum(1 for value in confidences if value < 50),
            "token_count": len(confidences),
            "method": "tesseract_word_confidence_heuristic",
            "is_probability": False,
        }
        return "\n".join(" ".join(tokens) for tokens in lines.values()).strip()
    except pytesseract.TesseractNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail="The local OCR engine is not installed; the original document remains preserved.",
        ) from exc
    except pytesseract.TesseractError as exc:
        raise HTTPException(status_code=422, detail="OCR could not read this document image") from exc
    finally:
        if normalized is not None:
            normalized.close()


def _ocr_quality_marker(image: Image.Image) -> str | None:
    quality = image.info.get("solenos_ocr_quality")
    if not isinstance(quality, dict) or not quality.get("token_count"):
        return None
    return (
        f"[OCR quality: mean_token_confidence={quality.get('mean_token_confidence')}; "
        f"low_confidence_tokens={quality.get('low_confidence_token_count')}; "
        f"token_count={quality.get('token_count')}; "
        "metric=tesseract_engine_heuristic_not_probability]"
    )


def _page_parsing_text(source_text: str) -> str:
    """Normalize stored escaped and physical line endings for OCR page parsing only."""
    text = source_text or ""
    return (
        text.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\r", "\n")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def _page_count(source_text: str) -> int:
    """Return the highest persisted page number, or zero when no page markers exist."""
    source_text = _page_parsing_text(source_text)
    page_numbers = [
        int(match.group(1))
        for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", source_text or "")
    ]
    return max(page_numbers, default=0)


def _unreadable_page_numbers(source_text: str) -> list[int]:
    source_text = _page_parsing_text(source_text)
    return [
        int(match.group(1))
        for match in re.finditer(
            r"(?m)^\[Page\s+(\d+)\s+OCR\]\n\[No readable text detected on this page\]",
            source_text or "",
        )
    ]


def _unprocessed_page_numbers(source_text: str) -> list[int]:
    source_text = _page_parsing_text(source_text)
    return [
        int(match.group(1))
        for match in re.finditer(
            r"(?m)^\[Page\s+(\d+)\s+OCR\]\n\[Page not processed:",
            source_text or "",
        )
    ]


def _retryable_page_numbers(source_text: str) -> list[int]:
    """Return pages that failed transient processing, not pages blocked by limits."""
    source_text = _page_parsing_text(source_text)
    return [
        int(match.group(1))
        for match in re.finditer(
            r"(?m)^\[Page\s+(\d+)\s+OCR\]\n\[Page not processed: (?:OCR engine error|OCR processing error)\]",
            source_text or "",
        )
    ]


def _blocked_page_numbers(source_text: str) -> list[int]:
    """Return pages that cannot be retried without changing the source or limits."""
    source_text = _page_parsing_text(source_text)
    return [
        int(match.group(1))
        for match in re.finditer(
            r"(?m)^\[Page\s+(\d+)\s+OCR\]\n\[Page not processed: (?:exceeds the 20-megapixel OCR limit|OCR page limit exceeded|image exceeds the OCR processing limit)\]",
            source_text or "",
        )
    ]


def _ocr_quality_by_page(source_text: str) -> list[dict]:
    source_text = _page_parsing_text(source_text)
    results = []
    markers = list(re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", source_text or ""))
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(source_text)
        section = source_text[marker.end():end]
        match = re.search(
            r"\[OCR quality: mean_token_confidence=(\d+|None); low_confidence_tokens=(\d+); token_count=(\d+); metric=tesseract_engine_heuristic_not_probability\]",
            section,
        )
        if match:
            results.append({
                "page_number": int(marker.group(1)),
                "mean_token_confidence": int(match.group(1)) if match.group(1) != "None" else None,
                "low_confidence_token_count": int(match.group(2)),
                "token_count": int(match.group(3)),
                "method": "tesseract_word_confidence_heuristic",
                "is_probability": False,
                "handwriting_warning": "Handwriting may be misread even when OCR engine confidence is high.",
            })
    return results


class _HTMLText(HTMLParser):
    """Minimal HTML-to-text converter for email bodies; scripts/styles are discarded."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style", "head"}:
            self.hidden += 1
        elif tag.lower() in {"p", "div", "br", "li", "tr"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style", "head"} and self.hidden:
            self.hidden -= 1
        elif tag.lower() in {"p", "div", "li", "tr"} and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def text(self):
        return re.sub(r"\n{3,}", "\n\n", "".join(self.parts)).strip()


def _extract_docx(content: bytes) -> str:
    """Read Word paragraphs, tables, headers and footers with bounded ZIP expansion."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            wanted = ["word/document.xml", *sorted(
                name for name in names
                if re.fullmatch(r"word/(?:header|footer)\d+\.xml", name)
            )]
            parts = {}
            for name in wanted:
                info = archive.getinfo(name)
                if info.file_size > 8 * 1024 * 1024 or (info.file_size > 0 and info.compress_size == 0):
                    raise HTTPException(status_code=413, detail="Word document content exceeds extraction limits")
                if info.file_size and info.file_size / max(info.compress_size, 1) > 100:
                    raise HTTPException(status_code=413, detail="Word document compression ratio exceeds safety limits")
                parts[name] = ET.fromstring(archive.read(info))
    except HTTPException:
        raise
    except (KeyError, zipfile.BadZipFile, ET.ParseError, OSError) as exc:
        raise HTTPException(status_code=422, detail="The saved Word document could not be read") from exc

    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraph_tag = f"{{{ns['w']}}}p"
    table_tag = f"{{{ns['w']}}}tbl"

    def paragraph_text(paragraph):
        return "".join(node.text or "" for node in paragraph.findall(".//w:t", ns)).strip()

    blocks = []
    body = parts["word/document.xml"].find("w:body", ns)
    if body is None:
        raise HTTPException(status_code=422, detail="The saved Word document has no readable document body")
    for child in list(body):
        if child.tag == paragraph_tag:
            value = paragraph_text(child)
            if value:
                blocks.append(value)
        elif child.tag == table_tag:
            for row in child.findall("./w:tr", ns):
                cells = []
                for cell in row.findall("./w:tc", ns):
                    values = [value for value in (paragraph_text(p) for p in cell.findall(".//w:p", ns)) if value]
                    cells.append(" ".join(values))
                if any(cells):
                    blocks.append(" | ".join(cells))
    for name in wanted[1:]:
        for paragraph in parts[name].findall(".//w:p", ns):
            value = paragraph_text(paragraph)
            if value:
                blocks.append(value)
    return "\n".join(blocks).strip()


def _extract_legacy_doc(content: bytes) -> str:
    """Extract legacy binary Word documents using a bounded local antiword process."""
    executable = shutil.which("antiword")
    if not executable:
        raise HTTPException(
            status_code=503,
            detail="Legacy Word extraction is not installed on this server. The original remains saved; export as DOCX or PDF.",
        )
    path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="solenos-doc-", suffix=".doc", delete=False) as source:
            source.write(content)
            path = source.name
        result = subprocess.run(
            [executable, "-w", "0", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=422, detail="The legacy Word document took too long to extract") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Legacy Word extraction could not start") from exc
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    if result.returncode != 0:
        raise HTTPException(status_code=422, detail="The saved legacy Word document could not be read")
    if len(result.stdout) > MAX_EXTRACTED_CHARS * 4:
        raise HTTPException(status_code=413, detail="Legacy Word extraction exceeds the 100,000-character processing limit")
    try:
        extracted = result.stdout.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        extracted = result.stdout.decode("cp1252", errors="replace").strip()
    if not extracted:
        raise HTTPException(status_code=422, detail="No readable text was found in the legacy Word document")
    return extracted


def _extract_rtf(content: bytes) -> str:
    """Conservatively decode common RTF text controls without executing embedded objects."""
    try:
        source = content.decode("latin-1")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="The saved RTF document could not be decoded") from exc
    output = []
    stack = []
    skip = False
    index = 0
    while index < len(source):
        char = source[index]
        if char == "{":
            stack.append(skip)
            index += 1
            continue
        if char == "}":
            skip = stack.pop() if stack else False
            index += 1
            continue
        if char == "\\":
            if index + 1 >= len(source):
                break
            nxt = source[index + 1]
            if nxt in "{}\\":
                if not skip:
                    output.append(nxt)
                index += 2
                continue
            if nxt == "'":
                token = source[index + 2:index + 4]
                try:
                    if not skip and len(token) == 2:
                        output.append(bytes([int(token, 16)]).decode("cp1252"))
                except (ValueError, UnicodeDecodeError):
                    pass
                index += 4
                continue
            match = re.match(r"\\([a-zA-Z]+)(-?\d+)? ?", source[index:])
            if match:
                word, number = match.group(1), match.group(2)
                if word in {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer"}:
                    skip = True
                elif not skip and word in {"par", "line"}:
                    output.append("\n")
                elif not skip and word == "tab":
                    output.append("\t")
                elif not skip and word == "u" and number:
                    try:
                        output.append(chr(int(number) % 65536))
                    except ValueError:
                        pass
                index += len(match.group(0))
                continue
            index += 2
            continue
        if not skip and char not in "\r\n":
            output.append(char)
        index += 1
    normalized = re.sub(r"[ \t]+", " ", "".join(output))
    return re.sub(r" *\n *", "\n", normalized).strip()


def _bounded_extraction(text: str, method: str) -> tuple[str, str]:
    if len(text) > MAX_EXTRACTED_CHARS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Extraction exceeds the {MAX_EXTRACTED_CHARS}-character processing limit. "
                "The original remains saved; this document needs a supported smaller section or page range."
            ),
        )
    return text, method


def _scan_adjusted_image(image: Image.Image, evidence: Evidence | None) -> tuple[Image.Image, bool]:
    """Create an in-memory OCR derivative; never mutate or replace the persisted original."""
    if evidence is None:
        return image, False
    try:
        metadata = evidence.extra_metadata if isinstance(evidence.extra_metadata, dict) else json.loads(evidence.extra_metadata or "{}")
    except (TypeError, ValueError):
        return image, False
    if not isinstance(metadata, dict):
        return image, False
    capture = metadata.get("capture") if isinstance(metadata.get("capture"), dict) else {}
    if capture.get("method") != "scan":
        return image, False
    scan = metadata.get("scan_processing") if isinstance(metadata.get("scan_processing"), dict) else {}
    rotation = scan.get("rotation_degrees", 0)
    try:
        rotation = float(rotation or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Saved scan rotation metadata is invalid")
    if not (-360 <= rotation <= 360):
        raise HTTPException(status_code=422, detail="Saved scan rotation is outside the supported range")
    crop = scan.get("crop_insets_percent") if isinstance(scan.get("crop_insets_percent"), dict) else {}
    insets = {}
    for side in ("top", "right", "bottom", "left"):
        try:
            value = float(crop.get(side, 0) or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Saved scan crop metadata is invalid")
        if not (0 <= value <= 80):
            raise HTTPException(status_code=422, detail="Saved scan crop metadata is outside the supported range")
        insets[side] = value
    if insets["left"] + insets["right"] >= 80 or insets["top"] + insets["bottom"] >= 80:
        raise HTTPException(status_code=422, detail="Saved scan crop leaves too little page area")
    adjusted = ImageOps.exif_transpose(image).convert("RGB")
    if rotation:
        # Browser canvas uses positive clockwise angles; Pillow's positive angle is counter-clockwise.
        rotated = adjusted.rotate(-rotation, expand=True, fillcolor="white")
        adjusted.close()
        adjusted = rotated
    width, height = adjusted.size
    left = round(width * insets["left"] / 100)
    right = round(width * (100 - insets["right"]) / 100)
    top = round(height * insets["top"] / 100)
    bottom = round(height * (100 - insets["bottom"]) / 100)
    if left or top or right < width or bottom < height:
        adjusted = adjusted.crop((left, top, right, bottom))
    if adjusted.width * adjusted.height > MAX_IMAGE_PIXELS:
        adjusted.thumbnail((int(MAX_IMAGE_PIXELS ** 0.5), int(MAX_IMAGE_PIXELS ** 0.5)))
    return adjusted, True


def _extract(
    upload: EvidenceUpload,
    content: bytes | None = None,
    evidence: Evidence | None = None,
    *,
    retry_only_pages: set[int] | None = None,
    previous_source_text: str | None = None,
) -> tuple[str, str]:
    if content is None:
        if evidence is None or not evidence.person_id:
            raise HTTPException(status_code=500, detail="Document extraction has no verified care-recipient scope")
        content = _verified_content(upload, str(evidence.person_id))
    mime = (upload.mime_type or "").split(";", 1)[0].lower()
    filename = (upload.filename or "").lower()
    if mime == "application/pdf" or filename.endswith(".pdf"):
        try:
            reader = PdfReader(io.BytesIO(content), strict=True)
            if len(reader.pages) > MAX_PDF_PAGES:
                raise HTTPException(status_code=413, detail="PDFs are limited to 100 pages")
            native_pages = []
            for page in reader.pages:
                try:
                    try:
                        page_text = page.extract_text(extraction_mode="layout") or ""
                    except TypeError:
                        # Older pypdf versions do not expose layout extraction.
                        page_text = page.extract_text() or ""
                except Exception:
                    # A damaged text layer on one page must not prevent OCR
                    # from recovering that page or discard readable pages.
                    page_text = ""
                native_pages.append(page_text.strip())
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail="The saved PDF could not be read") from exc

        # Sparse hidden text layers do not establish that a scanned page is readable.
        ocr_page_indexes = [
            index for index, value in enumerate(native_pages)
            if len(value.strip()) < MIN_NATIVE_PDF_TEXT_CHARS
        ]
        previous_page_blocks = {}
        if retry_only_pages is not None and previous_source_text:
            markers = list(re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]\s*$", previous_source_text))
            for marker_index, marker in enumerate(markers):
                block_end = markers[marker_index + 1].start() if marker_index + 1 < len(markers) else len(previous_source_text)
                previous_page_blocks[int(marker.group(1))] = previous_source_text[marker.start():block_end].strip()

        if native_pages and not ocr_page_indexes:
            page_texts = []
            for index, native_text in enumerate(native_pages):
                page_number = index + 1
                previous_block = previous_page_blocks.get(page_number)
                if retry_only_pages is not None and page_number not in retry_only_pages and previous_block:
                    page_texts.append(previous_block)
                else:
                    page_texts.append(f"[Page {page_number}]\n{native_text}")
            return _bounded_extraction("\n\n".join(page_texts), "server_pdf_text")

        rendered = None
        page_texts = []
        try:
            rendered = pdfium.PdfDocument(content)
            for index, native_text in enumerate(native_pages):
                page_number = index + 1
                if retry_only_pages is not None and page_number not in retry_only_pages:
                    previous_block = previous_page_blocks.get(page_number)
                    if previous_block:
                        page_texts.append(previous_block)
                        continue
                if len(native_text.strip()) >= MIN_NATIVE_PDF_TEXT_CHARS:
                    page_texts.append(f"[Page {page_number}]\n{native_text}")
                    continue
                page = None
                bitmap = None
                image = None
                try:
                    page = rendered[index]
                    width, height = page.get_size()
                    if width * height * 4 > MAX_IMAGE_PIXELS:
                        page_texts.append(
                            f"[Page {page_number} OCR]\n[Page not processed: exceeds the 20-megapixel OCR limit]"
                        )
                        continue
                    bitmap = page.render(scale=2)
                    image = bitmap.to_pil()
                    ocr_text = _ocr_image(image)
                    if ocr_text:
                        quality_marker = _ocr_quality_marker(image)
                        combined_text = "\n".join(value for value in (quality_marker, native_text.strip(), ocr_text) if value)
                        page_texts.append(f"[Page {page_number} OCR]\n{combined_text}")
                    elif native_text.strip():
                        page_texts.append(f"[Page {page_number}]\n{native_text.strip()}")
                    else:
                        page_texts.append(f"[Page {page_number} OCR]\n[No readable text detected on this page]")
                except HTTPException as exc:
                    if exc.status_code == 503:
                        # An unavailable OCR engine is not evidence that the page is unreadable.
                        raise
                    if exc.status_code == 413:
                        page_texts.append(f"[Page {page_number} OCR]\n[Page not processed: OCR page limit exceeded]")
                    else:
                        # OCR execution failed. Keep the page retryable; do not
                        # misreport an engine error as a successful empty OCR result.
                        page_texts.append(f"[Page {page_number} OCR]\n[Page not processed: OCR engine error]")
                except Exception:
                    # Rendering or OCR exceptions are processing failures, not
                    # evidence that the page contains no readable information.
                    page_texts.append(f"[Page {page_number} OCR]\n[Page not processed: OCR processing error]")
                finally:
                    if image is not None:
                        image.close()
                    if bitmap is not None:
                        bitmap.close()
                    if page is not None:
                        page.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail="The saved PDF page could not be rendered for OCR") from exc
        finally:
            if rendered is not None:
                rendered.close()
        extracted = "\n\n".join(page_texts).strip()
        if not extracted:
            raise HTTPException(
                status_code=422,
                detail="No readable text was found after OCR. The original document remains preserved.",
            )
        method = "server_pdf_text_plus_tesseract_ocr" if any(native_pages) else "server_tesseract_ocr_pdf"
        return _bounded_extraction(extracted, method)
    if mime.startswith("image/") or filename.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp")):
        try:
            with Image.open(io.BytesIO(content)) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise HTTPException(status_code=413, detail="Images are limited to 20 megapixels for OCR")
                adjusted, used_scan_adjustments = _scan_adjusted_image(image, evidence)
                try:
                    try:
                        extracted = _ocr_image(adjusted)
                        quality_marker = _ocr_quality_marker(adjusted)
                    except HTTPException as exc:
                        if exc.status_code == 503:
                            raise
                        if exc.status_code == 413:
                            extracted = ""
                            quality_marker = None
                            image_processing_failure = "image exceeds the OCR processing limit"
                        else:
                            extracted = ""
                            quality_marker = None
                            image_processing_failure = "OCR engine error"
                    except Exception:
                        extracted = ""
                        quality_marker = None
                        image_processing_failure = "OCR processing error"
                    else:
                        image_processing_failure = None
                finally:
                    if used_scan_adjustments:
                        adjusted.close()
        except HTTPException:
            raise
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise HTTPException(status_code=422, detail="The saved image could not be decoded for OCR") from exc
        if image_processing_failure:
            return _bounded_extraction(
                f"[Image OCR]\n[Page 1 OCR]\n[Page not processed: {image_processing_failure}]",
                "server_tesseract_ocr_image_scan_adjusted" if used_scan_adjustments else "server_tesseract_ocr_image",
            )
        if not extracted:
            return _bounded_extraction(
                "[Image OCR]\n[Page 1 OCR]\n[No readable text detected on this page]",
                "server_tesseract_ocr_image_scan_adjusted" if used_scan_adjustments else "server_tesseract_ocr_image",
            )
        page_content = "\n".join(value for value in (quality_marker, extracted) if value)
        return _bounded_extraction(f"[Image OCR]\n[Page 1 OCR]\n{page_content}", "server_tesseract_ocr_image_scan_adjusted" if used_scan_adjustments else "server_tesseract_ocr_image")

    if mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document" or filename.endswith(".docx"):
        extracted = _extract_docx(content)
        if not extracted:
            raise HTTPException(status_code=422, detail="No readable text was found in the Word document")
        return _bounded_extraction(extracted, "server_docx_xml")

    if mime in {"application/rtf", "text/rtf"} or filename.endswith(".rtf"):
        extracted = _extract_rtf(content)
        if not extracted:
            raise HTTPException(status_code=422, detail="No readable text was found in the RTF document")
        return _bounded_extraction(extracted, "server_rtf_text")

    if mime == "message/rfc822" or filename.endswith(".eml"):
        try:
            message = BytesParser(policy=policy.default).parsebytes(content)
            body = message.get_body(preferencelist=("plain",))
            if body is not None:
                extracted = body.get_content()
            else:
                html_body = message.get_body(preferencelist=("html",))
                parser = _HTMLText()
                if html_body is not None:
                    parser.feed(html_body.get_content())
                extracted = parser.text()
            headers = "\n".join(
                f"{name}: {message.get(name)}" for name in ("From", "To", "Date", "Subject") if message.get(name)
            )
            extracted = (headers + "\n\n" + str(extracted or "")).strip()
        except Exception as exc:
            raise HTTPException(status_code=422, detail="The saved email could not be read") from exc
        if not extracted:
            raise HTTPException(status_code=422, detail="The email contains no readable message body")
        return _bounded_extraction(extracted, "server_email_text")

    if mime == "application/vnd.ms-outlook" or filename.endswith(".msg"):
        temp_path = None
        try:
            # Parse a bounded temporary copy of the already-verified original.
            # The uploaded original remains the immutable evidence source.
            with tempfile.NamedTemporaryFile(suffix=".msg", delete=False) as temporary:
                temporary.write(content)
                temp_path = temporary.name
            with MapiMessage.from_file(temp_path, strict=False) as message:
                body = str(message.body or "").strip()
                if not body:
                    html_body = str(message.body_html or "")
                    parser = _HTMLText()
                    if html_body:
                        parser.feed(html_body)
                    body = parser.text()
                header_values = (
                    ("From", getattr(message, "sender_email_address", None)),
                    ("Subject", message.subject),
                    ("Message-ID", getattr(message, "internet_message_id", None)),
                )
                headers = "\n".join(
                    f"{name}: {value}" for name, value in header_values if value
                )
                extracted = (headers + "\n\n" + body).strip()
        except Exception as exc:
            raise HTTPException(status_code=422, detail="The saved Outlook message could not be read") from exc
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        if not extracted:
            raise HTTPException(status_code=422, detail="The Outlook message contains no readable content")
        return _bounded_extraction(extracted, "server_outlook_msg")

    if mime == "application/msword" or filename.endswith(".doc"):
        extracted = _extract_legacy_doc(content)
        return _bounded_extraction(extracted, "server_antiword_doc")

    if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/yaml"} or filename.endswith(
        (".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml", ".log")
    ):
        try:
            extracted = content.decode("utf-8-sig").strip()
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=415, detail="Saved text document is not UTF-8") from exc
        if not extracted:
            raise HTTPException(status_code=422, detail="The saved document contains no readable text")
        return _bounded_extraction(extracted, "server_utf8_text")

    raise HTTPException(
        status_code=415,
        detail="Supported formats are UTF-8 text, text-based or scanned PDF, and common image files.",
    )



def _normalized_extraction_text(value: str) -> str:
    """Compare legacy unlabelled extractions with the newer page-labelled format."""
    without_labels = re.sub(
        r"(?m)^\[(?:Page\s+\d+(?:\s+OCR)?|Image OCR|No readable text detected on this page)\]\s*\n?",
        "",
        value or "",
    )
    return re.sub(r"\s+", " ", without_labels).strip()


def _verify_persisted_extraction(
    analysis: CaptureAnalysis,
    upload: EvidenceUpload,
    db: Session,
    content: bytes | None = None,
) -> bytes:
    """Verify binary and extracted-text integrity without re-running OCR on every read."""
    content = _verified_content(upload, analysis.person_id) if content is None else content
    binary_digest = hashlib.sha256(content).hexdigest()
    metadata = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    if metadata.get("kind") != "document_extraction_v1" or metadata.get("binary_sha256") != binary_digest:
        raise HTTPException(status_code=409, detail="The extraction no longer matches the preserved original document")

    source_text = (analysis.source_text or "").strip()
    source_digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    stored_digest = metadata.get("source_text_sha256")
    if stored_digest:
        if stored_digest != source_digest:
            raise HTTPException(status_code=409, detail="The persisted extraction text changed after extraction")
    else:
        # Backfill the digest for older persisted rows exactly once. Re-run OCR
        # only for this legacy case, then persist the integrity marker.
        original_text, _ = _extract(upload, content)
        if _normalized_extraction_text(original_text) != _normalized_extraction_text(source_text):
            raise HTTPException(status_code=409, detail="Persisted extraction text does not match the original uploaded document")
        metadata = dict(metadata)
        metadata["source_text_sha256"] = source_digest
        analysis.candidates = metadata
        db.add(analysis)
        db.flush()
    return content


def _response(analysis: CaptureAnalysis, upload: EvidenceUpload | None = None) -> dict:
    details = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    intelligence = details.get("document_intelligence")
    intelligence = intelligence if isinstance(intelligence, dict) else {}
    stored_observations = intelligence.get("observations")
    stored_observations = stored_observations if isinstance(stored_observations, list) else []
    source_text = analysis.source_text or ""
    page_text = _page_parsing_text(source_text)
    observed_pages = {
        int(match.group(1))
        for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", page_text)
    }
    is_paginated_pdf = (
        str(details.get("mime_type") or "").split(";", 1)[0].strip().casefold() == "application/pdf"
        or str(details.get("filename") or "").casefold().endswith(".pdf")
    )
    raw_page_count = details.get("page_count")
    page_count_verified = True
    if is_paginated_pdf:
        stored_count_is_verified = (
            upload is not None
            and details.get("page_count_source") == "original_binary"
            and isinstance(raw_page_count, int)
            and not isinstance(raw_page_count, bool)
            and 1 <= raw_page_count <= MAX_PDF_PAGES
        )
        if stored_count_is_verified:
            page_count = raw_page_count
        elif upload is not None:
            try:
                page_count = len(PdfReader(io.BytesIO(read_document_binary(upload, expected_person_id=analysis.person_id)), strict=True).pages)
                page_count_verified = 1 <= page_count <= MAX_PDF_PAGES
            except Exception:
                page_count = max(observed_pages, default=1)
                page_count_verified = False
        else:
            page_count = (
                raw_page_count
                if isinstance(raw_page_count, int) and not isinstance(raw_page_count, bool) and 1 <= raw_page_count <= MAX_PDF_PAGES
                else max(observed_pages, default=1)
            )
            page_count_verified = False
    else:
        page_count = max(len(observed_pages), 1)
    missing_page_numbers = set(range(1, page_count + 1)) - observed_pages if is_paginated_pdf else set()
    recorded_unprocessed_pages = details.get("unprocessed_page_numbers")
    persisted_unprocessed_pages = {
        page for page in recorded_unprocessed_pages
        if isinstance(recorded_unprocessed_pages, list)
        and isinstance(page, int)
        and not isinstance(page, bool)
        and page > 0
    } if isinstance(recorded_unprocessed_pages, list) else set()
    unprocessed_pages = sorted(
        set(_unprocessed_page_numbers(source_text))
        | persisted_unprocessed_pages
        | missing_page_numbers
    )
    unreadable_pages = _unreadable_page_numbers(page_text)
    # OCR may have processed a page even when it could not read its contents.
    # Keep attempted-page coverage separate from readability status.
    processed_pages = sorted(observed_pages - set(unprocessed_pages))
    extraction_complete = (
        analysis.extraction_status == "available"
        and page_count_verified
        and not unprocessed_pages
        and not unreadable_pages
    )
    # Expose one durable, caregiver-readable outcome per source page. The
    # existing number arrays remain for API compatibility; this projection
    # makes status precedence explicit for clients and prevents a retryable
    # failure from being displayed as an ordinary unprocessed page.
    retryable_pages = {
        page for page in _retryable_page_numbers(analysis.source_text or "")
        if page not in set(details.get("retry_exhausted_page_numbers") or [])
    }
    retry_exhausted_pages = {
        page for page in (details.get("retry_exhausted_page_numbers") or [])
        if isinstance(page, int) and not isinstance(page, bool) and page > 0
    }
    blocked_pages = set(_blocked_page_numbers(analysis.source_text or ""))
    if is_paginated_pdf:
        source_page_numbers = set(range(1, page_count + 1))
    else:
        # A clearer replacement scan can retain its original packet page
        # number even though the uploaded replacement file is a single image.
        source_page_numbers = observed_pages or {1}
    source_page_numbers |= (
        set(unprocessed_pages) | set(unreadable_pages) | retryable_pages
        | retry_exhausted_pages | blocked_pages
    )
    retry_attempts = details.get("page_retry_attempts")
    retry_attempts = retry_attempts if isinstance(retry_attempts, dict) else {}
    page_states = []
    for source_page_number in sorted(source_page_numbers):
        if source_page_number in blocked_pages:
            page_status = "blocked"
        elif source_page_number in unreadable_pages:
            page_status = "unreadable"
        elif source_page_number in retry_exhausted_pages:
            page_status = "retry_exhausted"
        elif source_page_number in retryable_pages:
            page_status = "retryable"
        elif source_page_number in unprocessed_pages:
            page_status = "unprocessed"
        else:
            page_status = "processed"
        raw_attempt_count = retry_attempts.get(str(source_page_number))
        attempt_count = (
            raw_attempt_count
            if isinstance(raw_attempt_count, int) and not isinstance(raw_attempt_count, bool) and raw_attempt_count > 0
            else 1
        )
        page_states.append({
            "source_page_number": source_page_number,
            "status": page_status,
            "attempt_count": attempt_count,
        })
    # Match the document-intelligence response contract: candidates from an
    # earlier successful pass are hidden while the current OCR is incomplete.
    observations = stored_observations if extraction_complete else []
    return {
        "analysis_id": analysis.id,
        "source_evidence_id": analysis.source_evidence_id,
        "extraction_status": analysis.extraction_status,
        "extraction_method": details.get("extraction_method"),
        "page_count": page_count,
        "page_count_verified": page_count_verified,
        "page_states": page_states,
        "processed_page_numbers": processed_pages,
        # The persisted extraction text is authoritative for page-level
        # readability. Recompute these lists on every response so a successful
        # retry cannot retain stale failure markers from an earlier attempt.
        "unreadable_page_numbers": unreadable_pages,
        "unprocessed_page_numbers": unprocessed_pages,
        "retryable_page_numbers": [
            page for page in _retryable_page_numbers(analysis.source_text or "")
            if page not in set(details.get("retry_exhausted_page_numbers") or [])
        ],
        "retry_exhausted_page_numbers": details.get("retry_exhausted_page_numbers") or [],
        "page_retry_attempts": details.get("page_retry_attempts") or {},
        "extraction_attempt_count": int(details.get("extraction_attempt_count") or 1),
        "blocked_page_numbers": _blocked_page_numbers(analysis.source_text or ""),
        "ocr_quality_by_page": _ocr_quality_by_page(analysis.source_text or ""),
        "model_provenance": intelligence.get("model_provenance"),
        "processing_history": intelligence.get("processing_history", []),
        "source_text_sha256": hashlib.sha256((analysis.source_text or "").strip().encode("utf-8")).hexdigest(),
        "extracted_char_count": len(analysis.source_text or ""),
        "candidate_count": len(observations),
        "interpretation_blocked": not extraction_complete,
        "intelligence_status": intelligence.get("status") or "not_run",
        "review_required": extraction_complete and any(
            isinstance(item, dict) and item.get("review_status") in {"pending_review", "corrected_pending_approval"}
            for item in observations
        ),
        # Accepted observations from an earlier complete extraction remain
        # in the LCR even when a later OCR retry is partial. This flag reports
        # persisted history, not whether the current extraction can be reviewed.
        "written_to_lcr": any(
            isinstance(item, dict) and item.get("review_status") == "accepted_by_caregiver"
            for item in stored_observations
        ),
    }


def _apply_capture_page_number(source_text: str, evidence: Evidence) -> str:
    try:
        capture_metadata = evidence.extra_metadata if isinstance(evidence.extra_metadata, dict) else json.loads(evidence.extra_metadata or "{}")
    except (TypeError, ValueError):
        capture_metadata = {}
    capture_metadata = capture_metadata if isinstance(capture_metadata, dict) else {}
    capture = capture_metadata.get("capture") if isinstance(capture_metadata.get("capture"), dict) else {}
    page_number = capture.get("page_number")
    if capture.get("method") == "scan" and isinstance(page_number, int) and not isinstance(page_number, bool):
        return source_text.replace("[Page 1 OCR]", f"[Page {page_number} OCR]", 1)
    return source_text


def _extraction_metadata(upload: EvidenceUpload, source_text: str, method: str, expected_person_id: str | None = None) -> tuple[str, dict]:
    # Page markers carry source page numbers. Counting markers misreports a
    # sparse/retried extraction (for example pages 1 and 3) as a two-page file.
    # Derive the document extent from the highest observed page number and only
    # report pages with an actual extraction marker as processed.
    page_text = _page_parsing_text(source_text)
    observed_pages = sorted({
        int(match.group(1))
        for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", page_text)
    })
    is_paginated_pdf = (
        (upload.mime_type or "").split(";", 1)[0].strip().casefold() == "application/pdf"
        or (upload.filename or "").casefold().endswith(".pdf")
    )
    # A PDF is one paginated source. Its page count must come from the
    # immutable original binary, not the highest page marker in extracted text:
    # a truncated/interrupted extraction can omit trailing pages entirely and
    # otherwise look complete. Standalone scans may retain their source packet
    # page number without containing the preceding pages.
    if is_paginated_pdf:
        try:
            original_bytes = read_document_binary(upload, expected_person_id=expected_person_id)
            total_pages = len(PdfReader(io.BytesIO(original_bytes), strict=True).pages)
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail="The saved PDF page count could not be verified against the original file.",
            ) from exc
        if total_pages < 1 or total_pages > MAX_PDF_PAGES:
            raise HTTPException(status_code=422, detail="The saved PDF page count is outside the supported range")
    else:
        total_pages = max(len(observed_pages), 1)
    unreadable_pages = _unreadable_page_numbers(source_text)
    missing_page_numbers = (
        sorted(set(range(1, total_pages + 1)) - set(observed_pages))
        if is_paginated_pdf else []
    )
    unprocessed_pages = sorted(set(_unprocessed_page_numbers(page_text)) | set(missing_page_numbers))
    processed_pages = sorted(set(observed_pages) - set(unprocessed_pages))
    extraction_status = "partial" if unreadable_pages or unprocessed_pages else "available"
    return extraction_status, {
        "kind": "document_extraction_v1",
        "filename": upload.filename,
        "mime_type": upload.mime_type,
        "binary_sha256": upload.sha256,
        "source_text_sha256": hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest(),
        "extraction_method": method,
        **classify_document(upload.filename or "", source_text),
        "page_count": total_pages,
        "page_count_source": "original_binary" if is_paginated_pdf else "extracted_page_markers",
        "processed_page_numbers": processed_pages,
        "unreadable_page_numbers": unreadable_pages,
        "unprocessed_page_numbers": unprocessed_pages,
        "extraction_attempt_count": 1,
        "page_retry_attempts": {str(page): 1 for page in _retryable_page_numbers(source_text)},
        "retry_exhausted_page_numbers": [],
        "observations": [],
        "open_questions": [],
    }


def _lock_active_document_source(db: Session, evidence_id: str, person_id: str, caregiver_id: str):
    """Lock the source only for the short persistence phase, never during OCR."""
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.type == "document",
    ).populate_existing().with_for_update().first()
    if evidence is None or evidence.evidence_status == "deleted_by_caregiver":
        raise HTTPException(status_code=404, detail="Saved document not found in this caregiver's care record")
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    upload = db.query(EvidenceUpload).filter(
        EvidenceUpload.evidence_id == evidence_id,
        EvidenceUpload.person_id == person_id,
    ).populate_existing().first()
    if upload is None:
        raise HTTPException(status_code=404, detail="Original document bytes are unavailable")
    return evidence, upload


@router.post("/{evidence_id}/extract", status_code=201)
def extract_saved_document(evidence_id: str, request: Request, db: Session = Depends(get_db)):
    """Extract from the persisted original bytes and bind the result to its evidence ID."""
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    evidence = db.query(Evidence).filter(
        Evidence.id == evidence_id,
        Evidence.person_id == person_id,
        Evidence.type == "document",
    ).first()
    if evidence is None or evidence.evidence_status == "deleted_by_caregiver":
        raise HTTPException(status_code=404, detail="Saved document not found in this care record")
    upload = db.query(EvidenceUpload).filter(
        EvidenceUpload.evidence_id == evidence_id,
        EvidenceUpload.person_id == person_id,
    ).first()
    if upload is None:
        raise HTTPException(status_code=404, detail="Original document bytes are unavailable")

    # Verify the immutable original on every request, including idempotent retries.
    # A cached analysis must never hide later byte corruption or source replacement.
    content = _verified_content(upload, person_id)
    existing = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).order_by(CaptureAnalysis.created_at.desc()).all()
    for row in existing:
        # Copy the JSON document before mutating it. SQLAlchemy does not track
        # in-place edits to JSON columns; reassigning the same mutated dict can
        # leave source_text_sha256 stale after a successful partial-extraction retry.
        metadata = dict(row.candidates) if isinstance(row.candidates, dict) else {}
        if metadata.get("kind") != "document_extraction_v1":
            continue
        _verify_persisted_extraction(row, upload, db, content)
        exhausted_before_retry = {int(page) for page in (metadata.get("retry_exhausted_page_numbers") or [])}
        failed_pages = set(_retryable_page_numbers(row.source_text or "")) - exhausted_before_retry
        original_page_count = None
        is_paginated_pdf = (
            (upload.mime_type or "").split(";", 1)[0].strip().casefold() == "application/pdf"
            or (upload.filename or "").casefold().endswith(".pdf")
        )
        if is_paginated_pdf:
            try:
                original_page_count = len(PdfReader(io.BytesIO(content), strict=True).pages)
            except Exception as exc:
                raise HTTPException(status_code=422, detail="The saved PDF page count could not be verified against the original file.") from exc
            if original_page_count < 1 or original_page_count > MAX_PDF_PAGES:
                raise HTTPException(status_code=422, detail="The saved PDF page count is outside the supported range")
            observed_pages = {
                int(match.group(1))
                for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", row.source_text or "")
            }
            failed_pages.update(set(range(1, original_page_count + 1)) - observed_pages)
        if failed_pages:
            # Retry only pages whose processing did not complete. Preserve
            # successful and successfully-processed-but-unreadable page results.
            # Always derive the retry from the immutable original bytes.
            retry_text, retry_method = _extract(
                upload,
                content,
                evidence,
                retry_only_pages=failed_pages,
                previous_source_text=row.source_text or "",
            )
            retry_text = _apply_capture_page_number(retry_text, evidence)
            # OCR ran without an evidence-row lock. Reacquire the source and
            # analysis rows only now, and reject stale work if deletion or a
            # concurrent retry changed either record while extraction ran.
            evidence, current_upload = _lock_active_document_source(db, evidence_id, person_id, caregiver_id)
            if current_upload.sha256 != upload.sha256:
                db.rollback()
                raise HTTPException(status_code=409, detail="The original document changed during extraction")
            current_row = db.query(CaptureAnalysis).filter(
                CaptureAnalysis.id == row.id,
                CaptureAnalysis.person_id == person_id,
                CaptureAnalysis.source_evidence_id == evidence_id,
            ).populate_existing().with_for_update().first()
            if current_row is None:
                db.rollback()
                raise HTTPException(status_code=409, detail="The document extraction changed while retrying")
            if dict(current_row.candidates) != metadata or current_row.source_text != (row.source_text or ""):
                # A newer retry may have committed a replacement analysis when
                # the previous analysis already carried intelligence or review
                # history. Returning the superseded row would make the stale
                # request appear current even though it correctly avoided a write.
                current_metadata = (
                    dict(current_row.candidates)
                    if isinstance(current_row.candidates, dict) else {}
                )
                replacement_id = current_metadata.get("superseded_by_analysis_id")
                if replacement_id:
                    replacement = db.query(CaptureAnalysis).filter(
                        CaptureAnalysis.id == str(replacement_id),
                        CaptureAnalysis.person_id == person_id,
                        CaptureAnalysis.source_evidence_id == evidence_id,
                    ).first()
                    if replacement is not None:
                        db.commit()
                        db.refresh(replacement)
                        return _response(replacement, upload)
                db.commit()
                db.refresh(current_row)
                return _response(current_row, upload)
            row = current_row
            metadata = dict(row.candidates) if isinstance(row.candidates, dict) else {}
            attempt_count = int(metadata.get("extraction_attempt_count") or 1) + 1
            page_retry_attempts = dict(metadata.get("page_retry_attempts") or {})
            retry_timestamp = datetime.now(timezone.utc).isoformat()
            for page in failed_pages:
                page_retry_attempts[str(page)] = int(page_retry_attempts.get(str(page)) or 1) + 1
            current_retryable_pages = set(_retryable_page_numbers(retry_text))
            retry_observed_pages = {
                int(match.group(1))
                for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", retry_text)
            }
            remaining_missing_pages = (
                set(range(1, original_page_count + 1)) - retry_observed_pages
                if isinstance(original_page_count, int) else set()
            )
            retry_failure_pages = current_retryable_pages | remaining_missing_pages
            retry_exhausted_pages = sorted(
                page for page in retry_failure_pages
                if int(page_retry_attempts.get(str(page)) or 1) >= MAX_DOCUMENT_PAGE_EXTRACTION_ATTEMPTS
            )
            if retry_text.strip() != (row.source_text or "").strip() or retry_method != metadata.get("extraction_method"):
                retry_status, retry_metadata = _extraction_metadata(upload, retry_text, retry_method, expected_person_id=person_id)
                retry_metadata["extraction_attempt_count"] = attempt_count
                retry_metadata["page_retry_attempts"] = page_retry_attempts
                retry_metadata["retry_exhausted_page_numbers"] = retry_exhausted_pages
                retry_metadata["last_extraction_attempt_at"] = retry_timestamp
                retry_metadata["page_retry_history"] = list(metadata.get("page_retry_history") or []) + [
                    {"page_number": page, "attempt": page_retry_attempts[str(page)], "attempted_at": retry_timestamp,
                     "result": "retryable_failure" if page in retry_failure_pages else "processed"}
                    for page in sorted(failed_pages)
                ]
                has_intelligence = isinstance(metadata.get("document_intelligence"), dict)
                has_review_history = bool(row.review_history)
                if has_intelligence or has_review_history:
                    retry_metadata["retry_of_analysis_id"] = row.id
                    retry_metadata["retry_requested_by_caregiver_id"] = caregiver_id
                    replacement = CaptureAnalysis(
                        person_id=person_id,
                        caregiver_id=row.caregiver_id,
                        source_event_id=None,
                        source_evidence_id=evidence_id,
                        source_text=retry_text,
                        extraction_status=retry_status,
                        candidates=retry_metadata,
                        review_history=[],
                    )
                    db.add(replacement)
                    db.flush()
                    metadata["superseded_by_analysis_id"] = replacement.id
                    row.candidates = metadata
                    db.commit()
                    db.refresh(replacement)
                    return _response(replacement, upload)
                row.source_text = retry_text
                row.extraction_status = retry_status
                metadata.update(retry_metadata)
                row.candidates = metadata
                db.commit()
                db.refresh(row)
                return _response(row, upload)
            # A failed retry can produce the exact same page marker. Persist the
            # attempt anyway so the durable worker can apply bounded backoff
            # instead of looping every few seconds forever.
            metadata["extraction_attempt_count"] = attempt_count
            metadata["page_retry_attempts"] = page_retry_attempts
            metadata["retry_exhausted_page_numbers"] = retry_exhausted_pages
            metadata["last_extraction_attempt_at"] = retry_timestamp
            metadata["page_retry_history"] = list(metadata.get("page_retry_history") or []) + [
                {"page_number": page, "attempt": page_retry_attempts[str(page)], "attempted_at": retry_timestamp,
                 "result": "retryable_failure" if page in retry_failure_pages else "processed"}
                for page in sorted(failed_pages)
            ]
            row.candidates = metadata
            db.commit()
            db.refresh(row)
            return _response(row, upload)
        evidence, current_upload = _lock_active_document_source(db, evidence_id, person_id, caregiver_id)
        if current_upload.sha256 != upload.sha256:
            db.rollback()
            raise HTTPException(status_code=409, detail="The original document changed during extraction")
        current_row = db.query(CaptureAnalysis).filter(
            CaptureAnalysis.id == row.id,
            CaptureAnalysis.person_id == person_id,
            CaptureAnalysis.source_evidence_id == evidence_id,
        ).populate_existing().with_for_update().first()
        if current_row is None:
            db.rollback()
            raise HTTPException(status_code=404, detail="Document extraction no longer exists")
        db.commit()
        db.refresh(current_row)
        return _response(current_row, upload)

    source_text, method = _extract(upload, content, evidence)
    source_text = _apply_capture_page_number(source_text, evidence)
    evidence, current_upload = _lock_active_document_source(db, evidence_id, person_id, caregiver_id)
    if current_upload.sha256 != upload.sha256:
        db.rollback()
        raise HTTPException(status_code=409, detail="The original document changed during extraction")
    existing_after_extract = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
        CaptureAnalysis.source_evidence_id == evidence_id,
    ).order_by(CaptureAnalysis.created_at.desc()).with_for_update().all()
    for current_row in existing_after_extract:
        current_metadata = dict(current_row.candidates) if isinstance(current_row.candidates, dict) else {}
        if current_metadata.get("kind") == "document_extraction_v1":
            db.rollback()
            return _response(current_row, upload)
    extraction_status, extraction_metadata = _extraction_metadata(current_upload, source_text, method, expected_person_id=person_id)
    analysis = CaptureAnalysis(
        person_id=person_id,
        caregiver_id=caregiver_id,
        source_event_id=None,
        source_evidence_id=evidence_id,
        source_text=source_text,
        extraction_status=extraction_status,
        candidates=extraction_metadata,
        review_history=[],
    )
    db.add(analysis)
    db.commit()
    db.refresh(analysis)
    return _response(analysis, upload)


@router.get("/analyses/{analysis_id}")
def get_document_extraction(analysis_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
    ).first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="Document extraction not found")
    details = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    if details.get("kind") != "document_extraction_v1":
        raise HTTPException(status_code=404, detail="Document extraction not found")
    evidence = db.query(Evidence).filter(
        Evidence.id == analysis.source_evidence_id,
        Evidence.person_id == person_id,
        Evidence.type == "document",
    ).first()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Document extraction not found")
    upload = db.query(EvidenceUpload).filter(
        EvidenceUpload.evidence_id == analysis.source_evidence_id,
        EvidenceUpload.person_id == person_id,
    ).first()
    if upload is None:
        raise HTTPException(status_code=404, detail="Original document is unavailable")
    content = _verify_persisted_extraction(analysis, upload, db)
    db.commit()
    db.refresh(analysis)
    details = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    intelligence = details.get("document_intelligence")
    if isinstance(intelligence, dict) and intelligence.get("source_text_sha256"):
        current_text_hash = hashlib.sha256((analysis.source_text or "").strip().encode("utf-8")).hexdigest()
        if intelligence["source_text_sha256"] != current_text_hash:
            raise HTTPException(status_code=409, detail="The persisted extraction text changed after document understanding")
    return {
        **_response(analysis, upload),
        "extracted_text": analysis.source_text,
        "document": {
            "filename": details.get("filename"),
            "mime_type": details.get("mime_type"),
            "binary_sha256": details.get("binary_sha256"),
        },
    }
