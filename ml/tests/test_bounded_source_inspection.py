import io
import json
import struct
import zipfile
from email.message import Message
from unittest.mock import Mock

import pytest

from ml.data_sources.inspect_bounded_sources import (
    CAP,
    ZIP_SIZE,
    Fetcher,
    GateError,
    SameHostRedirect,
    inspect,
    parse_directory,
    parse_eocd,
    parse_zip64,
)


def response(status=206, *, length="22", content_range=None, body=b"x" * 22):
    headers = Message()
    headers["Content-Length"] = length
    headers["Content-Range"] = content_range or f"bytes {ZIP_SIZE - 22}-{ZIP_SIZE - 1}/{ZIP_SIZE}"
    headers["ETag"] = '"frozen-version"'
    value = Mock(status=status, headers=headers, read=io.BytesIO(body).read)
    value.geturl.return_value = "https://zenodo.org/approved"
    value.__enter__ = Mock(return_value=value)
    value.__exit__ = Mock(return_value=False)
    return value


@pytest.mark.parametrize(
    "changes",
    [
        {"status": 200},
        {"length": "23"},
        {"content_range": f"bytes 0-21/{ZIP_SIZE}"},
        {"content_range": "bytes 0-21/*"},
    ],
)
def test_unsupported_oversized_or_wrong_range_rejected_before_body(changes):
    reply = response(**changes)
    reply.read = Mock(side_effect=AssertionError("Must not read rejected body"))
    fetcher = Fetcher(Mock(open=Mock(return_value=reply)))
    with pytest.raises(GateError):
        fetcher.read("https://zenodo.org/source", 22, byte_range=(ZIP_SIZE - 22, ZIP_SIZE - 1))
    assert fetcher.audit[0]["body_bytes_read"] == 0


def test_range_response_is_bounded_and_validator_changes_rejected():
    first, changed = response(), response()
    changed.headers.replace_header("ETag", '"different-version"')
    opener = Mock(open=Mock(side_effect=[first, changed]))
    fetcher = Fetcher(opener)
    assert (
        fetcher.read("https://zenodo.org/source", 22, byte_range=(ZIP_SIZE - 22, ZIP_SIZE - 1))
        == b"x" * 22
    )
    with pytest.raises(GateError, match="validator changed"):
        fetcher.read("https://zenodo.org/source", 22, byte_range=(ZIP_SIZE - 22, ZIP_SIZE - 1))
    assert fetcher.audit[1]["body_bytes_read"] == 0
    assert opener.open.call_args.args[0].get_header("If-match") == '"frozen-version"'


def directory_fixture():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SD/labels.json", "{}")
        archive.writestr("SD/template/fictional.png", "not-an-image")
    raw = buffer.getvalue()
    count, size, offset = parse_eocd(raw[-22:])
    return raw[offset : offset + size], count


def test_directory_records_metadata_without_extracting_payloads():
    directory, count = directory_fixture()
    entries = parse_directory(directory, count)
    assert [r["name"] for r in entries] == ["SD/labels.json", "SD/template/fictional.png"]
    assert entries[0]["uncompressed_bytes"] == 2
    assert entries[1]["crc32"]
    assert "not-an-image" not in str(entries)


def test_encrypted_truncated_and_count_mismatches_fail_closed():
    directory, count = directory_fixture()
    encrypted = bytearray(directory)
    struct.pack_into("<H", encrypted, 8, 1)
    for data, expected, message in (
        (encrypted, count, "Encrypted"),
        (directory[:-1], count, "Truncated"),
        (directory, count + 1, "count"),
    ):
        with pytest.raises(GateError, match=message):
            parse_directory(data, expected)


def test_comment_suffix_and_unapproved_redirect_do_not_trigger_fallback():
    with pytest.raises(GateError, match="EOCD"):
        parse_eocd(b"not-a-fixed-zip-trailer")
    request = Mock(full_url="https://zenodo.org/approved")
    with pytest.raises(GateError, match="redirect"):
        SameHostRedirect().redirect_request(
            request, None, 302, "", {}, "https://unapproved.example/file"
        )


def test_zip64_trailer_is_parsed_without_accessing_large_file_offsets():
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, ZIP_SIZE - 98, 1)
    record = struct.pack("<4sQ2H2I4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, 2, 2, 123, 123456)
    assert parse_zip64(locator, record) == (2, 123, 123456)
    with pytest.raises(GateError, match="multidisk"):
        parse_zip64(struct.pack("<4sIQI", b"PK\x06\x07", 0, ZIP_SIZE - 98, 2), record)


@pytest.mark.parametrize("zip_bytes,cumulative", [(1, 1), (0, CAP)])
def test_prior_receipt_cannot_reset_cap_or_retry_zip_gate(tmp_path, zip_bytes, cumulative):
    receipt = tmp_path / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "status": "stopped_at_gate",
                "error": "pdftotext failed",
                "idnet_metadata_body_bytes": zip_bytes,
                "pdf_body_bytes": 1,
                "cumulative_pdf_body_bytes": cumulative,
                "requests": [{"status": 200}],
            }
        )
    )
    with pytest.raises(GateError):
        inspect(tmp_path / "output", "pdftotext", receipt)
    assert not (tmp_path / "output").exists()
