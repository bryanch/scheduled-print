"""Lightweight RFC 8010 / RFC 8011 Internet Printing Protocol (IPP) client.

Supports direct driverless network printing (IPP / AirPrint / Mopria) over HTTP
and HTTPS without requiring a local CUPS daemon or vendor drivers.
"""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx

from scheduled_print.config import PrinterConfig
from scheduled_print.models import MarkerSupply, PrinterInfo, PrintResult

logger = logging.getLogger(__name__)

# IPP Operation IDs (RFC 8011)
OP_PRINT_JOB = 0x0002
OP_GET_PRINTER_ATTRIBUTES = 0x000B

# IPP Delimiter Tags (RFC 8010)
TAG_OPERATION_ATTRIBUTES = 0x01
TAG_JOB_ATTRIBUTES = 0x02
TAG_END_OF_ATTRIBUTES = 0x03
TAG_PRINTER_ATTRIBUTES = 0x04
TAG_UNSUPPORTED_ATTRIBUTES = 0x05

# IPP Value Tags (RFC 8010)
TAG_INTEGER = 0x21
TAG_BOOLEAN = 0x22
TAG_ENUM = 0x23
TAG_OCTET_STRING = 0x30
TAG_DATETIME = 0x31
TAG_RESOLUTION = 0x32
TAG_RANGE_OF_INTEGER = 0x33
TAG_BEG_COLLECTION = 0x34
TAG_TEXT_WITH_LANG = 0x35
TAG_NAME_WITH_LANG = 0x36
TAG_END_COLLECTION = 0x37
TAG_TEXT_WITHOUT_LANG = 0x41
TAG_NAME_WITHOUT_LANG = 0x42
TAG_KEYWORD = 0x44
TAG_URI = 0x45
TAG_URI_SCHEME = 0x46
TAG_CHARSET = 0x47
TAG_NATURAL_LANGUAGE = 0x48
TAG_MIME_MEDIA_TYPE = 0x49
TAG_MEMBER_ATTR_NAME = 0x4A

_STRING_VALUE_TAGS = {
    TAG_TEXT_WITHOUT_LANG,
    TAG_NAME_WITHOUT_LANG,
    TAG_KEYWORD,
    TAG_URI,
    TAG_URI_SCHEME,
    TAG_CHARSET,
    TAG_NATURAL_LANGUAGE,
    TAG_MIME_MEDIA_TYPE,
}

_PRINTER_STATE_NAMES = {
    3: "idle",
    4: "processing",
    5: "stopped",
}

_JOB_STATE_NAMES = {
    3: "pending",
    4: "pending-held",
    5: "processing",
    6: "processing-stopped",
    7: "canceled",
    8: "aborted",
    9: "completed",
}

_STATUS_NAMES = {
    0x0000: "successful-ok",
    0x0001: "successful-ok-ignored-or-substituted-attributes",
    0x0002: "successful-ok-conflicting-attributes",
    0x0400: "client-error-bad-request",
    0x0401: "client-error-forbidden",
    0x0402: "client-error-not-authenticated",
    0x0403: "client-error-not-authorized",
    0x0404: "client-error-not-possible",
    0x0405: "client-error-timeout",
    0x0406: "client-error-not-found",
    0x040A: "client-error-document-format-not-supported",
    0x040B: "client-error-attributes-or-values-not-supported",
    0x0500: "server-error-internal-error",
    0x0501: "server-error-operation-not-supported",
    0x0502: "server-error-service-unavailable",
    0x0503: "server-error-version-not-supported",
    0x0504: "server-error-device-error",
    0x0505: "server-error-temporary-error",
    0x0506: "server-error-not-accepting-jobs",
    0x0507: "server-error-busy",
}

MEDIA_KEYWORDS: dict[str, str] = {
    "letter": "na_letter_8.5x11in",
    "a4": "iso_a4_210x297mm",
}

PREFERRED_FORMATS = [
    "application/pdf",
    "image/pwg-raster",
    "image/jpeg",
]


class IPPError(RuntimeError):
    """Raised when an IPP printer returns an error status or invalid response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class IPPResponse:
    """Decoded IPP binary response."""

    version: tuple[int, int]
    status_code: int
    request_id: int
    groups: dict[int, dict[str, list[Any]]]

    @property
    def is_success(self) -> bool:
        return 0x0000 <= self.status_code <= 0x00FF

    @property
    def status_name(self) -> str:
        return _STATUS_NAMES.get(self.status_code, f"0x{self.status_code:04x}")

    def get_attr(self, name: str, group_tag: int | None = None) -> list[Any]:
        if group_tag is not None:
            return list(self.groups.get(group_tag, {}).get(name, []))
        for attrs in self.groups.values():
            if name in attrs:
                return list(attrs[name])
        return []

    def get_first(self, name: str, group_tag: int | None = None, default: Any = None) -> Any:
        values = self.get_attr(name, group_tag=group_tag)
        return values[0] if values else default


def to_http_url(uri: str) -> str:
    """Convert ipp:// or ipps:// URI into an HTTP(S) transport URL with default port 631."""
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if scheme == "ipp":
        http_scheme = "http"
    elif scheme == "ipps":
        http_scheme = "https"
    elif scheme in ("http", "https"):
        return uri
    else:
        raise ValueError(f"Unsupported printer URI scheme: {parts.scheme!r}")

    netloc = parts.netloc
    if parts.port is None:
        host = parts.hostname or ""
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        auth = ""
        if parts.username:
            auth = parts.username
            if parts.password:
                auth += f":{parts.password}"
            auth += "@"
        netloc = f"{auth}{host}:631"

    path = parts.path or "/ipp/print"
    return urlunsplit((http_scheme, netloc, path, parts.query, ""))


def to_ipp_printer_uri(uri: str) -> str:
    """Normalize printer-uri attribute value to ipp:// or ipps:// per RFC 8011."""
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if scheme == "http":
        ipp_scheme = "ipp"
    elif scheme == "https":
        ipp_scheme = "ipps"
    else:
        ipp_scheme = scheme
    path = parts.path or "/ipp/print"
    return urlunsplit((ipp_scheme, parts.netloc, path, parts.query, ""))


def _encode_attr(tag: int, name: str, value: Any) -> bytes:
    """Encode a single IPP attribute (or additional value when name == '')."""
    name_bytes = name.encode("utf-8")
    if tag in (TAG_INTEGER, TAG_ENUM):
        val_bytes = struct.pack(">i", int(value))
    elif tag == TAG_BOOLEAN:
        val_bytes = struct.pack(">B", 1 if value else 0)
    elif isinstance(value, bytes):
        val_bytes = value
    else:
        val_bytes = str(value).encode("utf-8")

    return (
        struct.pack(">BH", tag, len(name_bytes))
        + name_bytes
        + struct.pack(">H", len(val_bytes))
        + val_bytes
    )


def encode_ipp_request(
    operation_id: int,
    operation_attributes: list[tuple[int, str, Any]],
    job_attributes: list[tuple[int, str, Any]] | None = None,
    document_data: bytes = b"",
    version: tuple[int, int] = (2, 0),
    request_id: int = 1,
) -> bytes:
    """Serialize an IPP request packet according to RFC 8010."""
    buf = bytearray()
    buf += struct.pack(">BBHI", version[0], version[1], operation_id, request_id)

    buf.append(TAG_OPERATION_ATTRIBUTES)
    for tag, name, value in operation_attributes:
        if isinstance(value, list):
            for idx, item in enumerate(value):
                buf += _encode_attr(tag, name if idx == 0 else "", item)
        else:
            buf += _encode_attr(tag, name, value)

    if job_attributes:
        buf.append(TAG_JOB_ATTRIBUTES)
        for tag, name, value in job_attributes:
            if isinstance(value, list):
                for idx, item in enumerate(value):
                    buf += _encode_attr(tag, name if idx == 0 else "", item)
            else:
                buf += _encode_attr(tag, name, value)

    buf.append(TAG_END_OF_ATTRIBUTES)
    if document_data:
        buf += document_data
    return bytes(buf)


def _decode_value(tag: int, raw: bytes) -> Any:
    if tag in (TAG_INTEGER, TAG_ENUM) and len(raw) == 4:
        return struct.unpack(">i", raw)[0]
    if tag == TAG_BOOLEAN and len(raw) == 1:
        return raw[0] != 0
    if tag in _STRING_VALUE_TAGS:
        return raw.decode("utf-8", errors="replace")
    if tag in (TAG_TEXT_WITH_LANG, TAG_NAME_WITH_LANG) and len(raw) >= 4:
        lang_len = struct.unpack(">H", raw[0:2])[0]
        text_offset = 2 + lang_len
        if text_offset + 2 <= len(raw):
            text_len = struct.unpack(">H", raw[text_offset : text_offset + 2])[0]
            text_start = text_offset + 2
            return raw[text_start : text_start + text_len].decode("utf-8", errors="replace")
    if tag == TAG_RANGE_OF_INTEGER and len(raw) == 8:
        return struct.unpack(">ii", raw)
    return raw


def decode_ipp_response(data: bytes) -> IPPResponse:
    """Decode an RFC 8010 IPP binary response."""
    if len(data) < 8:
        raise IPPError(f"Truncated IPP response ({len(data)} bytes).")

    major, minor, status_code, request_id = struct.unpack(">BBHI", data[:8])
    pos = 8
    groups: dict[int, dict[str, list[Any]]] = {}
    current_group: int | None = None
    current_attr_name: str | None = None
    collection_depth = 0

    while pos < len(data):
        tag = data[pos]
        pos += 1

        if tag == TAG_END_OF_ATTRIBUTES:
            break

        # Delimiter tags are 0x00..0x0F (except 0x03 handled above).
        if tag < 0x10:
            current_group = tag
            groups.setdefault(current_group, {})
            current_attr_name = None
            collection_depth = 0
            continue

        if pos + 2 > len(data):
            raise IPPError("Malformed IPP attribute: truncated name length.")
        name_len = struct.unpack(">H", data[pos : pos + 2])[0]
        pos += 2

        if pos + name_len > len(data):
            raise IPPError("Malformed IPP attribute: truncated name.")
        name = data[pos : pos + name_len].decode("utf-8", errors="replace")
        pos += name_len

        if pos + 2 > len(data):
            raise IPPError("Malformed IPP attribute: truncated value length.")
        val_len = struct.unpack(">H", data[pos : pos + 2])[0]
        pos += 2

        if pos + val_len > len(data):
            raise IPPError("Malformed IPP attribute: truncated value.")
        raw_val = data[pos : pos + val_len]
        pos += val_len

        if tag == TAG_BEG_COLLECTION:
            if collection_depth == 0 and name:
                current_attr_name = name
            collection_depth += 1
            continue
        if tag == TAG_END_COLLECTION:
            collection_depth = max(0, collection_depth - 1)
            continue
        if collection_depth > 0:
            # Skip nested collection members so they never overwrite top-level keys.
            continue

        if name:
            current_attr_name = name

        if current_group is not None and current_attr_name:
            decoded = _decode_value(tag, raw_val)
            groups[current_group].setdefault(current_attr_name, []).append(decoded)

    return IPPResponse(
        version=(major, minor),
        status_code=status_code,
        request_id=request_id,
        groups=groups,
    )


def negotiate_document_format(
    configured_format: str,
    supported_formats: list[str],
) -> str:
    """Pick the best mutually supported IPP document format."""
    if configured_format != "auto":
        return configured_format

    normalized = {fmt.lower(): fmt for fmt in supported_formats}
    for candidate in PREFERRED_FORMATS:
        if candidate in normalized:
            return candidate

    logger.warning(
        "Printer did not advertise PDF, PWG Raster, or JPEG (reported: %s); "
        "falling back to application/pdf.",
        ", ".join(supported_formats) or "none",
    )
    return "application/pdf"


class IPPClient:
    """Direct driverless IPP / AirPrint client over HTTP(S)."""

    def __init__(
        self,
        config: PrinterConfig,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not config.uri.strip():
            raise ValueError(
                "Printer URI is not configured. Configure it in the Web UI or config.yaml."
            )
        self.config = config
        self.http_url = to_http_url(config.uri)
        self.printer_uri = to_ipp_printer_uri(config.uri)
        self._external_client = http_client
        self._request_counter = 0

    def _next_request_id(self) -> int:
        self._request_counter += 1
        return self._request_counter

    def _send_ipp(
        self,
        operation_id: int,
        operation_attributes: list[tuple[int, str, Any]],
        job_attributes: list[tuple[int, str, Any]] | None = None,
        document_data: bytes = b"",
    ) -> IPPResponse:
        auth = None
        if self.config.username:
            auth = httpx.BasicAuth(self.config.username, self.config.password or "")

        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(
            verify=self.config.verify_tls,
            timeout=self.config.timeout_seconds,
            auth=auth,
        )

        try:
            for version in ((2, 0), (1, 1)):
                payload = encode_ipp_request(
                    operation_id=operation_id,
                    operation_attributes=operation_attributes,
                    job_attributes=job_attributes,
                    document_data=document_data,
                    version=version,
                    request_id=self._next_request_id(),
                )
                response = client.post(
                    self.http_url,
                    content=payload,
                    headers={"Content-Type": "application/ipp"},
                    timeout=self.config.timeout_seconds,
                )
                response.raise_for_status()
                ipp_resp = decode_ipp_response(response.content)
                if ipp_resp.status_code == 0x0503 and version == (2, 0):
                    logger.info("Printer requested older IPP version; retrying with IPP 1.1")
                    continue
                return ipp_resp
            raise IPPError("Printer rejected both IPP 2.0 and IPP 1.1.", status_code=0x0503)
        finally:
            if owns_client:
                client.close()

    def get_printer_attributes(self) -> PrinterInfo:
        """Query printer status, supported formats, color capability, and ink levels."""
        requested = [
            "printer-name",
            "printer-make-and-model",
            "printer-state",
            "printer-state-reasons",
            "document-format-supported",
            "color-supported",
            "print-color-mode-supported",
            "media-supported",
            "marker-names",
            "marker-levels",
            "marker-colors",
            "ipp-versions-supported",
        ]
        op_attrs: list[tuple[int, str, Any]] = [
            (TAG_CHARSET, "attributes-charset", "utf-8"),
            (TAG_NATURAL_LANGUAGE, "attributes-natural-language", "en"),
            (TAG_URI, "printer-uri", self.printer_uri),
            (TAG_NAME_WITHOUT_LANG, "requesting-user-name", "scheduled-print"),
            (TAG_KEYWORD, "requested-attributes", requested),
        ]

        resp = self._send_ipp(OP_GET_PRINTER_ATTRIBUTES, op_attrs)
        if not resp.is_success:
            msg = resp.get_first("status-message", TAG_OPERATION_ATTRIBUTES, "")
            raise IPPError(
                f"Get-Printer-Attributes failed: {resp.status_name}"
                + (f" ({msg})" if msg else ""),
                status_code=resp.status_code,
            )

        state_code = resp.get_first("printer-state", TAG_PRINTER_ATTRIBUTES)
        state_name = _PRINTER_STATE_NAMES.get(state_code, str(state_code or "unknown"))

        marker_names = resp.get_attr("marker-names", TAG_PRINTER_ATTRIBUTES)
        marker_levels = resp.get_attr("marker-levels", TAG_PRINTER_ATTRIBUTES)
        marker_colors = resp.get_attr("marker-colors", TAG_PRINTER_ATTRIBUTES)
        markers: list[MarkerSupply] = []
        for idx, name in enumerate(marker_names):
            level = marker_levels[idx] if idx < len(marker_levels) else None
            color = marker_colors[idx] if idx < len(marker_colors) else None
            markers.append(
                MarkerSupply(
                    name=str(name),
                    level=level if isinstance(level, int) else None,
                    color=str(color) if color is not None else None,
                )
            )

        return PrinterInfo(
            uri=self.config.uri,
            name=resp.get_first("printer-name", TAG_PRINTER_ATTRIBUTES),
            make_and_model=resp.get_first("printer-make-and-model", TAG_PRINTER_ATTRIBUTES),
            state=state_name,
            state_reasons=[str(r) for r in resp.get_attr("printer-state-reasons", TAG_PRINTER_ATTRIBUTES)],
            document_formats=[
                str(f) for f in resp.get_attr("document-format-supported", TAG_PRINTER_ATTRIBUTES)
            ],
            color_supported=resp.get_first("color-supported", TAG_PRINTER_ATTRIBUTES),
            color_modes_supported=[
                str(m) for m in resp.get_attr("print-color-mode-supported", TAG_PRINTER_ATTRIBUTES)
            ],
            media_supported=[
                str(m) for m in resp.get_attr("media-supported", TAG_PRINTER_ATTRIBUTES)
            ],
            markers=markers,
            ipp_versions=[
                str(v) for v in resp.get_attr("ipp-versions-supported", TAG_PRINTER_ATTRIBUTES)
            ],
        )

    def print_job(
        self,
        document_bytes: bytes,
        document_format: str,
        job_name: str,
        paper_size: Literal["letter", "a4"] = "letter",
        color_mode: Literal["color", "auto", "monochrome"] = "color",
    ) -> PrintResult:
        """Submit a single-page print job to the printer via IPP Print-Job."""
        op_attrs: list[tuple[int, str, Any]] = [
            (TAG_CHARSET, "attributes-charset", "utf-8"),
            (TAG_NATURAL_LANGUAGE, "attributes-natural-language", "en"),
            (TAG_URI, "printer-uri", self.printer_uri),
            (TAG_NAME_WITHOUT_LANG, "requesting-user-name", "scheduled-print"),
            (TAG_NAME_WITHOUT_LANG, "job-name", job_name),
            (TAG_MIME_MEDIA_TYPE, "document-format", document_format),
        ]

        job_attrs: list[tuple[int, str, Any]] = [
            (TAG_INTEGER, "copies", 1),
            (TAG_KEYWORD, "media", MEDIA_KEYWORDS[paper_size]),
            (TAG_KEYWORD, "print-color-mode", color_mode),
            (TAG_KEYWORD, "sides", "one-sided"),
        ]

        resp = self._send_ipp(
            operation_id=OP_PRINT_JOB,
            operation_attributes=op_attrs,
            job_attributes=job_attrs,
            document_data=document_bytes,
        )

        status_msg = str(
            resp.get_first("status-message", TAG_OPERATION_ATTRIBUTES, resp.status_name)
        )
        if not resp.is_success:
            raise IPPError(
                f"Print-Job failed: {resp.status_name} ({status_msg})",
                status_code=resp.status_code,
            )

        job_state_code = resp.get_first("job-state", TAG_JOB_ATTRIBUTES)
        job_state = (
            _JOB_STATE_NAMES.get(job_state_code, str(job_state_code))
            if job_state_code is not None
            else None
        )

        return PrintResult(
            job_id=resp.get_first("job-id", TAG_JOB_ATTRIBUTES),
            job_uri=resp.get_first("job-uri", TAG_JOB_ATTRIBUTES),
            job_state=job_state,
            status_code=resp.status_code,
            status_message=status_msg,
            document_format=document_format,
            bytes_sent=len(document_bytes),
        )
