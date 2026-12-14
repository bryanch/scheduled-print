"""Unit tests for the RFC 8010/8011 IPP client."""

from __future__ import annotations

import struct

import httpx
import pytest

from scheduled_print.config import PrinterConfig
from scheduled_print.ipp_client import (
    OP_GET_PRINTER_ATTRIBUTES,
    OP_PRINT_JOB,
    TAG_BEG_COLLECTION,
    TAG_BOOLEAN,
    TAG_CHARSET,
    TAG_END_COLLECTION,
    TAG_END_OF_ATTRIBUTES,
    TAG_ENUM,
    TAG_INTEGER,
    TAG_JOB_ATTRIBUTES,
    TAG_KEYWORD,
    TAG_MEMBER_ATTR_NAME,
    TAG_MIME_MEDIA_TYPE,
    TAG_NAME_WITHOUT_LANG,
    TAG_NATURAL_LANGUAGE,
    TAG_OPERATION_ATTRIBUTES,
    TAG_PRINTER_ATTRIBUTES,
    TAG_TEXT_WITHOUT_LANG,
    TAG_URI,
    IPPClient,
    IPPError,
    _encode_attr,
    decode_ipp_response,
    encode_ipp_request,
    negotiate_document_format,
    to_http_url,
    to_ipp_printer_uri,
)


def _build_mock_ipp_response(
    status_code: int,
    groups: list[tuple[int, list[tuple[int, str, object]]]],
    version: tuple[int, int] = (2, 0),
    request_id: int = 1,
) -> bytes:
    buf = bytearray()
    buf += struct.pack(">BBHI", version[0], version[1], status_code, request_id)
    for group_tag, attrs in groups:
        buf.append(group_tag)
        for tag, name, val in attrs:
            buf += _encode_attr(tag, name, val)
    buf.append(TAG_END_OF_ATTRIBUTES)
    return bytes(buf)


def test_uri_helpers_handle_default_port_and_schemes() -> None:
    assert to_http_url("ipp://192.168.1.50/ipp/print") == "http://192.168.1.50:631/ipp/print"
    assert to_http_url("ipps://printer.local/ipp/print") == "https://printer.local:631/ipp/print"
    assert to_http_url("ipp://192.168.1.50:8631/ipp") == "http://192.168.1.50:8631/ipp"
    assert to_ipp_printer_uri("http://192.168.1.50:631/ipp/print") == "ipp://192.168.1.50:631/ipp/print"
    assert to_ipp_printer_uri("https://192.168.1.50:631/ipp/print") == "ipps://192.168.1.50:631/ipp/print"


def test_negotiate_document_format_priority() -> None:
    assert (
        negotiate_document_format("auto", ["image/jpeg", "application/pdf", "image/pwg-raster"])
        == "application/pdf"
    )
    assert (
        negotiate_document_format("auto", ["image/jpeg", "image/pwg-raster"])
        == "image/pwg-raster"
    )
    assert negotiate_document_format("auto", ["image/jpeg"]) == "image/jpeg"
    assert negotiate_document_format("image/jpeg", ["application/pdf"]) == "image/jpeg"


def test_decode_ipp_response_skips_nested_collections_safely() -> None:
    buf = bytearray(struct.pack(">BBHI", 2, 0, 0x0000, 1))
    buf.append(TAG_PRINTER_ATTRIBUTES)
    buf += _encode_attr(TAG_NAME_WITHOUT_LANG, "printer-name", "OfficeJet")
    # Nested collection attribute (e.g., media-col-default)
    buf += _encode_attr(TAG_BEG_COLLECTION, "media-col-default", b"")
    buf += _encode_attr(TAG_MEMBER_ATTR_NAME, "", "media-size")
    buf += _encode_attr(TAG_INTEGER, "", 21590)
    buf += _encode_attr(TAG_END_COLLECTION, "", b"")
    # Attribute right after collection must still decode properly
    buf += _encode_attr(TAG_BOOLEAN, "color-supported", True)
    buf.append(TAG_END_OF_ATTRIBUTES)

    resp = decode_ipp_response(bytes(buf))
    assert resp.is_success
    assert resp.get_first("printer-name") == "OfficeJet"
    assert resp.get_first("color-supported") is True


def test_get_printer_attributes_and_print_job_over_mock_transport() -> None:
    seen_ops: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["content-type"] == "application/ipp"
        op_id = struct.unpack(">H", request.content[2:4])[0]
        seen_ops.append(op_id)

        if op_id == OP_GET_PRINTER_ATTRIBUTES:
            body = _build_mock_ipp_response(
                0x0000,
                [
                    (
                        TAG_OPERATION_ATTRIBUTES,
                        [
                            (TAG_CHARSET, "attributes-charset", "utf-8"),
                            (TAG_NATURAL_LANGUAGE, "attributes-natural-language", "en"),
                        ],
                    ),
                    (
                        TAG_PRINTER_ATTRIBUTES,
                        [
                            (TAG_NAME_WITHOUT_LANG, "printer-name", "Home Inkjet"),
                            (TAG_TEXT_WITHOUT_LANG, "printer-make-and-model", "HP Envy 6000"),
                            (TAG_ENUM, "printer-state", 3),
                            (TAG_KEYWORD, "printer-state-reasons", "none"),
                            (TAG_MIME_MEDIA_TYPE, "document-format-supported", "application/pdf"),
                            (TAG_MIME_MEDIA_TYPE, "", "image/jpeg"),
                            (TAG_BOOLEAN, "color-supported", True),
                            (TAG_KEYWORD, "print-color-mode-supported", "color"),
                            (TAG_NAME_WITHOUT_LANG, "marker-names", "Black"),
                            (TAG_NAME_WITHOUT_LANG, "", "Tri-Color"),
                            (TAG_INTEGER, "marker-levels", 80),
                            (TAG_INTEGER, "", 65),
                            (TAG_NAME_WITHOUT_LANG, "marker-colors", "#000000"),
                            (TAG_NAME_WITHOUT_LANG, "", "#00FFFF#FF00FF#FFFF00"),
                        ],
                    ),
                ],
            )
            return httpx.Response(200, content=body)

        if op_id == OP_PRINT_JOB:
            assert request.content.endswith(b"%PDF-1.7-MOCK")
            body = _build_mock_ipp_response(
                0x0000,
                [
                    (
                        TAG_OPERATION_ATTRIBUTES,
                        [(TAG_TEXT_WITHOUT_LANG, "status-message", "successful-ok")],
                    ),
                    (
                        TAG_JOB_ATTRIBUTES,
                        [
                            (TAG_INTEGER, "job-id", 42),
                            (TAG_URI, "job-uri", "ipp://192.168.1.50:631/ipp/print/jobs/42"),
                            (TAG_ENUM, "job-state", 5),
                        ],
                    ),
                ],
            )
            return httpx.Response(200, content=body)

        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = IPPClient(
            PrinterConfig(uri="ipp://192.168.1.50:631/ipp/print"),
            http_client=http_client,
        )
        info = client.get_printer_attributes()
        assert info.name == "Home Inkjet"
        assert info.state == "idle"
        assert info.color_supported is True
        assert info.document_formats == ["application/pdf", "image/jpeg"]
        assert len(info.markers) == 2
        assert info.markers[1].name == "Tri-Color"
        assert info.markers[1].level == 65

        result = client.print_job(
            document_bytes=b"%PDF-1.7-MOCK",
            document_format="application/pdf",
            job_name="January 2027 Digest",
            paper_size="letter",
            color_mode="color",
        )
        assert result.job_id == 42
        assert result.job_state == "processing"
        assert result.bytes_sent == len(b"%PDF-1.7-MOCK")

    assert seen_ops == [OP_GET_PRINTER_ATTRIBUTES, OP_PRINT_JOB]


def test_ipp_version_fallback_to_1_1() -> None:
    versions_seen: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        major, minor = struct.unpack(">BB", request.content[:2])
        versions_seen.append((major, minor))
        if (major, minor) == (2, 0):
            return httpx.Response(
                200,
                content=_build_mock_ipp_response(0x0503, [], version=(1, 1)),
            )
        return httpx.Response(
            200,
            content=_build_mock_ipp_response(
                0x0000,
                [(TAG_PRINTER_ATTRIBUTES, [(TAG_NAME_WITHOUT_LANG, "printer-name", "Legacy")])],
                version=(1, 1),
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = IPPClient(
            PrinterConfig(uri="ipp://192.168.1.50:631/ipp/print"),
            http_client=http_client,
        )
        info = client.get_printer_attributes()
        assert info.name == "Legacy"
        assert versions_seen == [(2, 0), (1, 1)]


def test_print_job_raises_on_ipp_error_status() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_build_mock_ipp_response(
                0x040A,
                [
                    (
                        TAG_OPERATION_ATTRIBUTES,
                        [(TAG_TEXT_WITHOUT_LANG, "status-message", "Format unsupported")],
                    )
                ],
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = IPPClient(
            PrinterConfig(uri="ipp://192.168.1.50:631/ipp/print"),
            http_client=http_client,
        )
        with pytest.raises(IPPError, match="document-format-not-supported"):
            client.print_job(b"data", "application/pdf", "Test Job")


def test_empty_printer_uri_rejected_by_ipp_client() -> None:
    cfg = PrinterConfig()
    assert cfg.uri == ""
    assert cfg.is_configured is False
    with pytest.raises(ValueError, match="not configured"):
        IPPClient(cfg)


def test_encode_request_embeds_document_bytes() -> None:
    raw = encode_ipp_request(
        operation_id=OP_PRINT_JOB,
        operation_attributes=[(TAG_CHARSET, "attributes-charset", "utf-8")],
        document_data=b"HELLO_PRINT",
    )
    assert raw.endswith(b"HELLO_PRINT")
