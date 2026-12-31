"""Minimal, strict ``multipart/form-data`` parser (one file part, a few text fields)."""

from __future__ import annotations

import email.message


class MultipartError(ValueError):
    """The multipart body is malformed or truncated."""


def form_boundary(content_type: str | None) -> str:
    if not content_type:
        raise MultipartError("Content-Type header is required")
    header = email.message.Message()
    header["Content-Type"] = content_type
    if header.get_content_type() != "multipart/form-data":
        raise MultipartError("expected multipart/form-data")
    boundary = header.get_param("boundary")
    if not isinstance(boundary, str) or not boundary:
        raise MultipartError("multipart body has no boundary")
    return boundary


def _disposition(head: bytes) -> tuple[str | None, str | None]:
    header = email.message.Message()
    found = False
    for line in head.split(b"\r\n"):
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"content-disposition":
            header["Content-Disposition"] = value.strip().decode("latin-1")
            found = True
    disposition = header.get("Content-Disposition")
    if not found or disposition.split(";", 1)[0].strip().lower() != "form-data":
        raise MultipartError("part without a form-data Content-Disposition header")
    name = header.get_param("name", header="content-disposition")
    filename = header.get_filename()
    if name is not None and not isinstance(name, str):
        name = None
    if filename is not None and not isinstance(filename, str):
        filename = None
    return name, filename


def parse_multipart(body: bytes, content_type: str | None) -> tuple[dict[str, str], list[dict]]:
    """Return ``(text fields, files)``; files are ``{"name", "filename", "data"}``.

    Only the wire format browsers produce is accepted: CRLF line ends, a leading
    boundary and a closing ``--boundary--``. Anything else is rejected, so a
    truncated upload never silently produces a broken image.
    """
    boundary = form_boundary(content_type)
    delimiter = b"--" + boundary.encode("latin-1")
    if not body.startswith(delimiter):
        raise MultipartError("body does not start with the multipart boundary")
    chunks = body.split(b"\r\n" + delimiter)

    fields: dict[str, str] = {}
    files: list[dict] = []
    closed = False
    for index, chunk in enumerate(chunks):
        if index == 0:
            chunk = chunk[len(delimiter):]
        elif chunk.startswith(b"--"):
            closed = True
            break
        chunk = chunk.lstrip(b" \t")  # transport padding after the boundary
        if chunk[:2] != b"\r\n":
            raise MultipartError("malformed boundary line")
        chunk = chunk[2:]
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            raise MultipartError("part without a header block")
        name, filename = _disposition(head)
        if not name:
            raise MultipartError("part without a field name")
        if filename is None:
            try:
                fields[name] = data.decode("utf-8")
            except UnicodeDecodeError:
                raise MultipartError(f"field {name!r} is not valid UTF-8") from None
        else:
            files.append({"name": name, "filename": filename, "data": data})
    if not closed:
        raise MultipartError("truncated multipart body (no closing boundary)")
    return fields, files
