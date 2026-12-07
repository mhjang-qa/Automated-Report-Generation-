import http.cookiejar
import json
import os
import re
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pymupdf

import app
from pdf_analysis import MAX_PDF_BYTES, PdfAnalysisError, pdf_summary_items
from pdf_source import MAX_PDF_PAGES, PdfInputError, extract_pdf
from ticket_sources import normalize_notion, normalize_pdf, pdf_chunks


def sample_pdf(*texts, table=False, encrypted=False):
    with pymupdf.open() as document:
        for text in texts:
            page = document.new_page()
            if text:
                page.insert_text((72, 72), "결제 정책", fontname="korea", fontsize=18)
                page.insert_textbox((72, 100, 525, 785), text, fontname="korea", fontsize=11)
        if table:
            page = document[0]
            for y in (440, 465, 490, 515):
                page.draw_line((72, y), (525, y))
            for x in (72, 300, 525):
                page.draw_line((x, 440), (x, 515))
            for position, value in (
                ((77, 457), "조건"), ((305, 457), "Result"),
                ((77, 482), "PIN errors < 5"), ((305, 482), "Retry"),
                ((77, 507), "PIN errors >= 5"), ((305, 507), "Access blocked"),
            ):
                page.insert_text(position, value, fontname="korea")
        if encrypted:
            return document.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="test")
        return document.tobytes()


def scanned_pdf():
    with pymupdf.open(stream=sample_pdf("Text painted as pixels"), filetype="pdf") as donor, pymupdf.open() as result:
        page = result.new_page()
        page.insert_image(page.rect, pixmap=donor[0].get_pixmap())
        return result.tobytes()


def empty_document():
    body = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, entry in enumerate((
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [] /Count 0 >>",
    ), 1):
        offsets.append(len(body))
        body.extend(f"{number} 0 obj\n".encode() + entry + b"\nendobj\n")
    xref = len(body)
    body.extend(b"xref\n0 3\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010d} 00000 n \n".encode())
    body.extend(f"trailer\n<< /Size 3 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(body)


def summary_fixture(page):
    evidence = "" if page is None else f" [PDF · p.{page}]"
    return f"""<aside>

**작업 내용 요약**

**목적**

- 티켓 내 명시 없음

**현상**

- 티켓 내 명시 없음

**개선 사항**

- [정책] 결제 PIN 5회 오류 시 차단한다.{evidence}

**검증 포인트**

- PIN 오류 경계를 검증한다.{evidence}

**배경**

- 티켓 내 명시 없음

</aside>"""


class PdfSourceTests(unittest.TestCase):
    def test_single_page_english(self):
        pages = extract_pdf(sample_pdf("1. Payment requires a valid PIN."))
        self.assertEqual(len(pages), 1)
        self.assertIn("1. Payment requires a valid PIN.", pages[0])

    def test_multi_page_korean_mixed_and_table(self):
        steps = []
        pages = extract_pdf(
            sample_pdf("1. 결제 승인 후 PIN validation을 수행한다.", "암호 확인", "", table=True),
            lambda done, total: steps.append((done, total)),
        )
        self.assertEqual(steps, [(0, 3), (1, 3), (2, 3), (3, 3)])
        self.assertIn("## 결제 정책", pages[0])
        self.assertIn("1. 결제 승인 후 PIN validation을 수행한다.", pages[0])
        self.assertIn("[Table]\n조건 | Result\nPIN errors < 5 | Retry\nPIN errors >= 5 | Access blocked", pages[0])
        self.assertIn("암호 확인", pages[1])
        self.assertEqual(pages[2], "")
        source = normalize_pdf("결제.pdf", pages)
        self.assertEqual([section.page for section in source.sections], [1, 2, 3])
        self.assertEqual(source.metadata["unreadable_page_count"], 1)
        self.assertEqual(next(pdf_chunks(source, 1000))[1], {1, 2})

    def test_invalid_empty_encrypted_scanned_and_page_limit(self):
        cases = (
            (b"", "빈 PDF"),
            (b"not a pdf", "유효한 PDF"),
            (b"%PDF-1.7\ncorrupt", "손상"),
            (empty_document(), "페이지가 없습니다"),
            (sample_pdf("secret contents", encrypted=True), "암호화"),
            (sample_pdf(""), "스캔 이미지"),
            (scanned_pdf(), "스캔 이미지"),
            (sample_pdf(*([""] * (MAX_PDF_PAGES + 1))), "최대 300페이지"),
        )
        for data, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(PdfInputError, message):
                extract_pdf(data)

    def test_long_sections_preserve_content_and_page_markers(self):
        paragraph = " ".join(f"QA-{i:04d}" for i in range(1300))
        source = normalize_pdf("large.pdf", [f"## 시작\n\n{paragraph}", "## 종료\n\n마지막 항목"])
        chunks = list(pdf_chunks(source, 1000))
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(text) <= 1000 for text, _ in chunks))
        self.assertEqual(
            re.findall(r"QA-\d{4}", "\n".join(text for text, _ in chunks)),
            re.findall(r"QA-\d{4}", paragraph),
        )
        self.assertIn("[PDF · p.2]\n## 종료", chunks[-1][0])

    def test_many_short_pages_are_split(self):
        chunks = list(pdf_chunks(normalize_pdf("large.pdf", ["Short page"] * 36), 12000))
        self.assertEqual([len(pages) for _, pages in chunks], [12, 12, 12])

    def test_markdown_variants_keep_verified_page_references(self):
        response = summary_fixture(1).replace(
            "**작업 내용 요약**", "# 작업 내용 요약",
        ).replace(
            "**개선 사항**", "### 3. **개선 사항:**",
        ).replace(
            "**검증 포인트**", "### QA 검증 포인트",
        ).replace(
            "- 티켓 내 명시 없음", "문서 내 명시 없음.",
        ).replace(
            "- [정책] 결제 PIN 5회 오류 시 차단한다. [PDF · p.1]",
            "1. **[정책]** 결제 PIN 5회 오류 시\n   차단한다.\n   출처: **[PDF: pp. 1–2]**, [p.3].",
        ).replace(
            "- PIN 오류 경계를 검증한다. [PDF · p.1]",
            "• PIN 오류 경계를 검증한다. [PDF p. 1, p. 2]",
        )
        items = pdf_summary_items("```markdown\n" + response + "\n```", {1, 2, 3})
        self.assertEqual(items["개선 사항"], [("**[정책]** 결제 PIN 5회 오류 시 차단한다.", {1, 2, 3})])
        self.assertEqual(items["검증 포인트"], [("PIN 오류 경계를 검증한다.", {1, 2})])

    def test_page_range_must_have_evidence_for_every_page(self):
        response = summary_fixture(1).replace("[PDF · p.1]", "[PDF: pp. 1–3]")
        with self.assertRaises(PdfAnalysisError) as failure:
            pdf_summary_items(response, {1, 3})
        self.assertEqual(failure.exception.reason, "page_outside_chunk")

    def test_bad_model_format_is_retried_once_for_the_same_pages(self):
        source = normalize_pdf("policy.pdf", ["결제 PIN 정책"])
        with patch("app.gemini_request", side_effect=[summary_fixture(9), summary_fixture(1)]) as model:
            result = app.analyze_source(source, "test-retry", lambda *_: None)
        self.assertEqual(model.call_count, 2)
        retry_prompt = model.call_args.args[0]
        self.assertIn("인용할 수 있는 페이지 표기는 [PDF · p.1]뿐이다", retry_prompt)
        self.assertTrue(retry_prompt.endswith("[PDF · p.1]\n결제 PIN 정책"))
        self.assertIn("[PDF · p.1]", result["summary"])
        self.assertNotIn("[PDF · p.9]", result["summary"])

    def test_repeated_bad_model_format_does_not_return_a_summary(self):
        source = normalize_pdf("policy.pdf", ["결제 PIN 정책"])
        with patch("app.gemini_request", return_value=summary_fixture(9)) as model:
            with self.assertRaisesRegex(PdfAnalysisError, "PDF 1페이지"):
                app.analyze_source(source, "test-retry-failed", lambda *_: None)
        self.assertEqual(model.call_count, 2)

    def test_out_of_chunk_citations_cannot_be_displayed(self):
        for summary in (summary_fixture(14), summary_fixture(1).replace("결제 PIN", "결제 [PDF · p.14] PIN")):
            with self.assertRaisesRegex(PdfAnalysisError, "근거 페이지"):
                pdf_summary_items(summary, {1})


class TicketHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.AppHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, path, data=None, headers=None, opener=None):
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers or {})
        with (opener or urllib.request.build_opener()).open(request, timeout=4) as response:
            return response.status, json.load(response)

    def upload(self, data, name="결제 정책.pdf", mime="application/pdf", opener=None):
        return self.request(app.PDF_ANALYSIS_PATH, data, {
            "Content-Type": mime, "X-PDF-Filename": urllib.parse.quote(name),
        }, opener)

    def poll(self, job_id, opener=None):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _, job = self.request(f"{app.PDF_ANALYSIS_PATH}/{job_id}", opener=opener)
            if job["status"] != "running":
                return job
            time.sleep(0.05)
        self.fail("PDF job did not finish")

    def test_pdf_http_chunks_dedup_and_session_ownership(self):
        text = " ".join(f"정책 조건이나 시험 항목 {i}." for i in range(32))
        binary = sample_pdf(text, text)
        ready = threading.Event()
        resume = threading.Event()

        def gemini(prompt, **_):
            match = re.search(r"\[PDF · p\.([0-9]+)\]", prompt.split("[티켓 내용]", 1)[1])
            ready.set()
            if not resume.wait(5):
                raise RuntimeError("Test did not release the analysis")
            summary = summary_fixture(int(match[1]))
            return summary if match[1] == "1" else summary.replace("차단한다.", "차단합니다.")

        with patch.dict(os.environ, {"APP_LOGIN_PASSWORD": "local-test", "SUMMARY_CONTENT_LIMIT": "1000"}):
            with patch("app.gemini_request", side_effect=gemini) as model:
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                self.request("/api/login", b'{"password":"local-test"}', {"Content-Type": "application/json"}, opener)
                try:
                    status, started = self.upload(binary, opener=opener)
                    self.assertEqual(status, 202)
                    self.assertEqual(started["status"], "running")
                    self.assertTrue(ready.wait(4))
                    path = f"{app.PDF_ANALYSIS_PATH}/{started['jobId']}"
                    _, running = self.request(path, opener=opener)
                    self.assertEqual(running["pageCount"], 2)
                    self.assertIn("QA 요구사항 분석 중", running["message"])
                    with self.assertRaises(urllib.error.HTTPError) as unauthorized:
                        self.request(path)
                    self.assertEqual(unauthorized.exception.code, 401)
                    other = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                    self.request("/api/login", b'{"password":"local-test"}', {"Content-Type": "application/json"}, other)
                    with self.assertRaises(urllib.error.HTTPError) as forbidden:
                        self.request(path, opener=other)
                    self.assertEqual(forbidden.exception.code, 404)
                finally:
                    resume.set()
                result = self.poll(started["jobId"], opener)["result"]
        self.assertGreaterEqual(model.call_count, 2)
        self.assertEqual((result["title"], result["sourceType"], result["pageCount"]), ("결제 정책.pdf", "pdf", 2))
        self.assertEqual(result["sourceContent"], "")
        self.assertEqual(result["summary"].count("[정책]"), 1)
        self.assertIn("[PDF · p.1] [PDF · p.2]", result["summary"])

    def test_single_page_pdf_analysis(self):
        with (
            patch.dict(os.environ, {"APP_LOGIN_PASSWORD": ""}),
            patch("app.gemini_request", return_value=summary_fixture(1)) as model,
        ):
            _, started = self.upload(sample_pdf("Payment requires a PIN."))
            result = self.poll(started["jobId"])["result"]
        self.assertEqual(result["pageCount"], 1)
        self.assertIn("[PDF · p.1]", result["summary"])
        model.assert_called_once()

    def test_pdf_validation_and_analysis_failure(self):
        with patch.dict(os.environ, {"APP_LOGIN_PASSWORD": ""}):
            cases = (
                (b"txt", "file.txt", "application/pdf", 400),
                (b"txt", "file.pdf", "text/plain", 415),
                (b"pdf", "../file.pdf", "application/pdf", 400),
                (b"", "file.pdf", "application/pdf", 400),
            )
            for data, name, mime, status in cases:
                with self.subTest(name=name, mime=mime), self.assertRaises(urllib.error.HTTPError) as response:
                    self.upload(data, name, mime)
                self.assertEqual(response.exception.code, status)
            with self.assertRaises(urllib.error.HTTPError) as response:
                self.request(app.PDF_ANALYSIS_PATH, b"x", {
                    "Content-Length": str(MAX_PDF_BYTES + 1),
                    "Content-Type": "application/pdf",
                    "X-PDF-Filename": "file.pdf",
                })
            self.assertEqual(response.exception.code, 413)
            for payload, message in ((b"%PDF-1.7\ncorrupt", "손상"), (scanned_pdf(), "스캔 이미지")):
                _, started = self.upload(payload)
                failed = self.poll(started["jobId"])
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["errorStatus"], 422)
                self.assertIn(message, failed["message"])
            with patch("app.gemini_request", side_effect=app.UserFacingError("Gemini test error", 502)):
                _, started = self.upload(sample_pdf("A valid PDF"))
                failure = self.poll(started["jobId"])
                self.assertEqual((failure["status"], failure["errorStatus"]), ("failed", 502))
                self.assertNotIn("result", failure)
            self.assertEqual(self.request("/api/health")[0], 200)

    def test_pdf_register_and_upload_tc_to_the_same_page(self):
        page_id = "12345678-1234-1234-1234-123456789abc"
        page_url = "https://www.notion.so/" + page_id
        reports = {}
        tc = (
            "| TC-ID | Priority | Type | Screen | Preconditions | Test Case | Description | Expected Result | AOS | iOS | Comment |\n"
            "|---|---|---|---|---|---|---|---|---|---|---|\n"
            "| TC-1 | P1 | Boundary | 결제 | 로그인 | PIN 오류 | 5회 오류 | 차단 | | | |"
        )
        json_headers = {"Content-Type": "application/json"}

        def notion(method, path, payload=None):
            if (method, path) == ("POST", "/pages"):
                reports["page"] = payload
                return {"id": page_id, "url": page_url}
            if (method, path) == ("GET", f"/blocks/{page_id}/children?page_size=100"):
                return {"results": reports["page"]["children"]}
            if (method, path) == ("PATCH", f"/blocks/{page_id}/children"):
                reports["tc"] = payload
                return {}
            if (method, path) == ("PATCH", f"/pages/{page_id}"):
                reports["checkbox"] = payload["properties"]["TC 생성 여부"]["checkbox"]
                return {}
            if (method, path) == ("GET", f"/pages/{page_id}"):
                return {"url": page_url}
            self.fail(f"Unexpected Notion call: {method} {path}")

        pdf_payload = json.dumps({"title": "결제 명세.pdf", "pageCount": 6, "summary": summary_fixture(1)}).encode()
        endpoint = f"{app.PDF_ANALYSIS_PATH}/register"
        with (
            patch.dict(os.environ, {"APP_LOGIN_PASSWORD": "local-test"}),
            patch("app.ensure_target_database", return_value=("target", "이름", {})),
            patch("app.notion_request", side_effect=notion),
        ):
            with self.assertRaises(urllib.error.HTTPError) as unauthorized:
                self.request(endpoint, pdf_payload, json_headers)
            self.assertEqual(unauthorized.exception.code, 401)
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            self.request("/api/login", b'{"password":"local-test"}', json_headers, opener)
            _, registered = self.request(endpoint, pdf_payload, json_headers, opener)
            self.assertEqual(registered["page_id"], page_id)
            self.assertNotIn("원본 노션 링크", reports["page"]["properties"])
            self.assertIn("원본 PDF · 결제 명세.pdf · 6페이지", json.dumps(reports["page"]["children"], ensure_ascii=False))
            status, uploaded = self.request("/api/upload-tc", json.dumps({
                "pageId": registered["page_id"], "title": "결제 명세.pdf",
                "summary": summary_fixture(1), "tcMarkdown": tc,
            }).encode(), json_headers, opener)
            self.assertEqual((status, uploaded["url"]), (200, page_url))
            self.assertTrue(reports["checkbox"])
            self.assertIn("TC-1", json.dumps(reports["tc"], ensure_ascii=False))
            self.assertIn("[PDF · p.1]", json.dumps(reports["tc"], ensure_ascii=False))

            with self.assertRaises(urllib.error.HTTPError) as missing_notion_url:
                self.request("/api/register-summary", pdf_payload, json_headers, opener)
            self.assertEqual(missing_notion_url.exception.code, 400)
            self.request("/api/register-summary", json.dumps({
                "sourceUrl": page_url, "title": "기존 티켓", "summary": summary_fixture(None),
            }).encode(), json_headers, opener)
            self.assertEqual(reports["page"]["properties"]["원본 노션 링크"], {"url": page_url})

    def test_notion_api_keeps_prompt_and_result_contract(self):
        page_id = "a" * 32
        url = f"https://www.notion.so/{page_id}"
        ticket = {
            "title": "Notion QA", "page_id": page_id,
            "content": "QA policy\n\n[댓글/논의]\n- 최신 변경", "images": [{"url": "placeholder"}],
        }
        normalized = normalize_notion(ticket, url)
        self.assertEqual(normalized.content, ticket["content"])
        with (
            patch("app.fetch_ticket", return_value=ticket) as fetch,
            patch("app.prepare_gemini_images", return_value=[{"caption": "test"}]) as images,
            patch("app.gemini_request", return_value=summary_fixture(None)) as model,
        ):
            status, result = self.request("/api/analyze", json.dumps({"url": url}).encode(), {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(set(result), {"ok", "requestId", "sourceUrl", "sourcePageId", "title", "sourceContent", "summary"})
        self.assertEqual(result["sourceContent"], ticket["content"])
        self.assertEqual(result["sourceUrl"], url)
        fetch.assert_called_once_with(url, request_id=result["requestId"])
        images.assert_called_once_with(ticket["images"], result["requestId"])
        self.assertEqual(model.call_args.kwargs["images"], [{"caption": "test"}])
        prompt = model.call_args.args[0]
        self.assertIn("기획서가 부족한 노션 티켓을 읽고", prompt)
        self.assertIn("문서 본문보다 우선해서 반영한다.", prompt)
        self.assertNotIn("[PDF 분석 규칙]", prompt)
        self.assertTrue(prompt.endswith(ticket["content"]))


if __name__ == "__main__":
    unittest.main()
