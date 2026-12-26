"""Reads scanned PDF pages with Tesseract, on your own server: nothing is sent anywhere."""

from __future__ import annotations

import threading

import pypdfium2 as pdfium
import pytesseract

from app.ingestion.parsers import OcrUnavailable

DPI = 200
MAX_PIXELS = 40_000_000  # a page can claim to be the size of a football pitch
PAGE_TIMEOUT_SECONDS = 60


class TesseractOcr:
    def __init__(self, languages: str = "eng", max_pages: int = 300) -> None:
        self._languages = languages
        self._max_pages = max_pages
        self._lock = threading.Lock()  # pdfium is not thread-safe

    def read_pages(self, pdf: bytes, pages: list[int]) -> dict[int, str]:
        if len(pages) > self._max_pages:
            raise ValueError(f"Too many scanned pages ({len(pages)}; the limit is {self._max_pages})")
        out: dict[int, str] = {}
        with self._lock:
            document = pdfium.PdfDocument(pdf)
            try:
                for index in pages:
                    page = document[index]
                    width, height = page.get_size()
                    scale = min(DPI / 72, (MAX_PIXELS / max(1.0, width * height)) ** 0.5)
                    image = page.render(scale=scale).to_pil()
                    out[index] = self._read(image)
            finally:
                document.close()
        return out

    def _read(self, image) -> str:
        try:
            return pytesseract.image_to_string(
                image, lang=self._languages, timeout=PAGE_TIMEOUT_SECONDS
            )
        except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError) as exc:
            raise OcrUnavailable(f"OCR failed: {str(exc)[:200]}") from exc
        except RuntimeError:  # pytesseract's timeout: skip this page, keep the others
            return ""
