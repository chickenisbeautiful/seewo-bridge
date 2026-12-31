import unittest

import support  # noqa: F401
from seewo_bridge.multipart import MultipartError, form_boundary, parse_multipart
from seewo_bridge.seewo import build_upload_multipart

BOUNDARY = "----WebKitFormBoundaryABC123"
CTYPE = f"multipart/form-data; boundary={BOUNDARY}"


def part(headers: dict, data: bytes, boundary: bytes = BOUNDARY.encode()) -> bytes:
    head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    return b"--" + boundary + b"\r\n" + head.encode("utf-8") + b"\r\n" + data + b"\r\n"


def closing(boundary: bytes = BOUNDARY.encode()) -> bytes:
    return b"--" + boundary + b"--\r\n"


def browser_body(extra: bytes = b"") -> bytes:
    """What a browser sends for <form> with fields type, allowSend and a file part."""
    body = part({"Content-Disposition": 'form-data; name="type"'}, b"card")
    body += part({"Content-Disposition": 'form-data; name="allowSend"'}, b"true")
    body += part(
        {"Content-Disposition": 'form-data; name="file"; filename="my photo.png"', "Content-Type": "image/png"},
        b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4 + b"\r\n--not-a-boundary\r\n",
    )
    return body + closing() + extra


class MultipartTests(unittest.TestCase):
    def test_parses_browser_body(self):
        fields, files = parse_multipart(browser_body(), CTYPE)
        self.assertEqual(fields, {"type": "card", "allowSend": "true"})
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["name"], "file")
        self.assertEqual(files[0]["filename"], "my photo.png")
        self.assertTrue(files[0]["data"].startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(files[0]["data"].endswith(b"\r\n--not-a-boundary\r\n"))  # data is returned untouched

    def test_tolerates_epilogue_after_closing_boundary(self):
        _, files = parse_multipart(browser_body(b"\r\n-- agent epilogue --\r\n"), CTYPE)
        self.assertEqual(len(files), 1)

    def test_tolerates_transport_padding_after_boundary(self):
        body = (b"--" + BOUNDARY.encode() + b"  \t\r\n" + b'Content-Disposition: form-data; name="a"\r\n\r\nb\r\n') + closing()
        self.assertEqual(parse_multipart(body, CTYPE)[0], {"a": "b"})

    def test_requires_crlf_before_closing_boundary(self):
        body = (b"--" + BOUNDARY.encode() + b"\r\n" + b'Content-Disposition: form-data; name="a"\r\n\r\nvalue') + closing()
        with self.assertRaises(MultipartError):
            parse_multipart(body, CTYPE)

    def test_rejects(self):
        with self.assertRaises(MultipartError):  # truncated upload: closing boundary is cut
            parse_multipart(browser_body()[:-12], CTYPE)
        with self.assertRaises(MultipartError):  # not multipart
            parse_multipart(browser_body(), "application/json")
        with self.assertRaises(MultipartError):  # no boundary parameter
            parse_multipart(browser_body(), "multipart/form-data")
        with self.assertRaises(MultipartError):  # no content type
            parse_multipart(browser_body(), None)
        with self.assertRaises(MultipartError):  # wrong leading bytes
            parse_multipart(b"garbage" + browser_body(), CTYPE)
        with self.assertRaises(MultipartError):  # part without Content-Disposition
            parse_multipart((b"--" + BOUNDARY.encode() + b"\r\nContent-Type: text/plain\r\n\r\nx\r\n") + closing(), CTYPE)
        with self.assertRaises(MultipartError):  # part without a field name
            parse_multipart((b"--" + BOUNDARY.encode() + b"\r\n" + b"Content-Disposition: form-data\r\n\r\nx\r\n") + closing(), CTYPE)
        with self.assertRaises(MultipartError):  # non-UTF-8 field
            parse_multipart((b"--" + BOUNDARY.encode() + b"\r\n" + b'Content-Disposition: form-data; name="a"\r\n\r\n\xff\xfe') + closing(), CTYPE)

    def test_form_boundary_accepts_quoted_boundary(self):
        self.assertEqual(form_boundary('multipart/form-data; boundary="a b c"'), "a b c")

    def test_upload_body_layout(self):
        fields = [{"name": "OSSAccessKeyId", "value": "LTAn"}, {"key": "policy", "value": "eyJ"}, {"name": "ignored-by-test", "value": 5}]
        body, content_type = build_upload_multipart(fields, b"\xff\xd8" + bytes(9), "photo-1.jpg", "image/jpeg")
        self.assertTrue(content_type.startswith("multipart/form-data; boundary=----SeewoBridge"))
        self.assertNotIn('"', content_type)  # boundary must not be quoted for the storage service
        boundary = content_type.split("boundary=", 1)[1].encode()
        text = body.decode("latin-1")
        self.assertTrue(text.startswith("--" + boundary.decode() + "\r\n"))
        self.assertIn('Content-Disposition: form-data; name="OSSAccessKeyId"\r\n\r\nLTAn\r\n', text)
        self.assertIn('Content-Disposition: form-data; name="policy"\r\n\r\neyJ\r\n', text)
        self.assertIn("Content-Disposition: form-data; name=\"file\"; filename=\"photo-1.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n", text)
        self.assertNotIn("Content-Length", text)
        self.assertNotIn("filename*", text)
        self.assertTrue(body.endswith(b"\r\n--" + boundary + b"--\r\n"))
        parsed_fields, files = parse_multipart(body, content_type)
        self.assertEqual(parsed_fields, {"OSSAccessKeyId": "LTAn", "policy": "eyJ", "ignored-by-test": "5"})
        self.assertEqual(files[0]["data"], b"\xff\xd8" + bytes(9))


if __name__ == "__main__":
    unittest.main()
