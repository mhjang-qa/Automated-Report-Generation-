"""Read-only PDF parser. The HTTP server runs this module in an isolated process."""
import json
import re
import sys
from collections import Counter
from contextlib import redirect_stdout

MAX_PDF_PAGES = 300
MAX_PDF_TEXT = 240_000


class PdfInputError(ValueError):
    pass


def page_content(page, headings, pymupdf):
    blocks = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]
    spans = [span for block in blocks for line in block.get("lines", ()) for span in line["spans"]]
    if not any(char.isalnum() for span in spans for char in span["text"]):
        return ""

    tables = []
    try:
        for table in page.find_tables().tables:
            rows = table.extract()
            if any(cell and cell.strip() for row in rows for cell in row):
                text = "\n".join(
                    " | ".join(" ".join((cell or "").split()).replace("|", r"\|") for cell in row)
                    for row in rows
                )
                tables.append((pymupdf.Rect(table.bbox), f"[Table]\n{text}"))
    except Exception as exc:
        print(f"PDF page {page.number + 1} table fallback: {type(exc).__name__}", file=sys.stderr)
        tables.clear()

    sizes = Counter()
    for span in spans:
        sizes[round(span["size"], 1)] += len(span["text"].strip())
    body_size = sizes.most_common(1)[0][0]

    entries = [(rect.y0, rect.x0, text) for rect, text in tables]
    for block in blocks:
        paragraph = []
        for line in block.get("lines", ()):
            spans = []
            for span in line["spans"]:
                x0, y0, x1, y1 = span["bbox"]
                center = ((x0 + x1) / 2, (y0 + y1) / 2)
                if not any(rect.contains(center) for rect, _ in tables):
                    spans.append(span)
            text = "".join(span["text"] for span in spans).strip()
            if not text:
                continue
            x, y, _, _ = line["bbox"]
            heading = text in headings or (
                len(text) <= 160 and max(span["size"] for span in spans) >= body_size * 1.2
            )
            if heading:
                if paragraph:
                    entries.append((paragraph[0][0], paragraph[0][1], "\n".join(item[2] for item in paragraph)))
                    paragraph = []
                entries.append((y, x, f"## {text}"))
            else:
                paragraph.append((y, x, text))
        if paragraph:
            entries.append((paragraph[0][0], paragraph[0][1], "\n".join(item[2] for item in paragraph)))
    return "\n\n".join(item[2] for item in sorted(entries, key=lambda item: item[:2]))


def extract_pdf(data, progress=lambda *_: None):
    import pymupdf

    if not data:
        raise PdfInputError("빈 PDF 파일입니다.")
    if not re.match(rb"%PDF-\d\.\d", data):
        raise PdfInputError("유효한 PDF 파일이 아닙니다.")
    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.is_encrypted or document.needs_pass or (document.metadata or {}).get("encryption"):
                raise PdfInputError("암호화된 PDF입니다. 암호화를 해제한 파일을 첨부해 주세요.")
            if document.page_count == 0:
                raise PdfInputError("PDF에 분석할 페이지가 없습니다.")
            if document.is_repaired:
                raise PdfInputError("PDF 파일이 손상되어 열 수 없습니다.")
            if document.page_count > MAX_PDF_PAGES:
                raise PdfInputError(f"PDF는 최대 {MAX_PDF_PAGES}페이지까지 분석할 수 있습니다.")
            headings = {}
            for _, title, page in document.get_toc():
                headings.setdefault(page, set()).add(title.strip())
            pages = []
            total_chars = 0
            progress(0, document.page_count)
            for number, page in enumerate(document, 1):
                content = page_content(page, headings.get(number, set()), pymupdf)
                total_chars += len(content)
                if total_chars > MAX_PDF_TEXT:
                    raise PdfInputError("PDF의 텍스트가 너무 많습니다. 문서를 나누어 분석해 주세요.")
                pages.append(content)
                progress(number, document.page_count)
    except pymupdf.FileDataError as exc:
        raise PdfInputError("PDF 파일이 손상되어 열 수 없습니다.") from exc
    if not any(pages):
        raise PdfInputError("텍스트를 추출할 수 없는 PDF입니다. 스캔 이미지 기반 PDF일 가능성이 있습니다.")
    return pages


def emit(payload):
    print(json.dumps(payload, ensure_ascii=True), file=sys.__stdout__, flush=True)


if __name__ == "__main__":
    try:
        with redirect_stdout(sys.stderr):
            pages = extract_pdf(sys.stdin.buffer.read(), lambda done, total: emit({"done": done, "total": total}))
        emit({"pages": pages})
    except PdfInputError as exc:
        emit({"error": str(exc)})
    except ImportError:
        emit({"error": "PDF 분석에 필요한 PyMuPDF가 설치되어 있지 않습니다.", "status": 503})
