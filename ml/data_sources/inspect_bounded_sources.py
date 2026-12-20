"""Acquire only the approved blank IRS layouts and IDNet ZIP directory metadata."""

import argparse
import hashlib
import json
import re
import shutil
import struct
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

CAP = 2 * 1024 * 1024
RECORD_URL = "https://zenodo.org/api/records/13852734"
ZIP_URL = f"{RECORD_URL}/files/SD.zip/content"
ZIP_SIZE = 4_873_473_984
ZIP_MD5 = "bf3f6cb72220771a633c4e8b29f9704d"
FORMS = (
    ("f1040--2025.pdf", r"Form\s+1040\s*\(2025\)"),
    ("fw2--2025.pdf", r"(?:Form\s+W-2.{0,400}2025|2025.{0,400}Form\s+W-2)"),
)


class GateError(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class SameHostRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if (
            new.scheme != "https"
            or new.hostname != old.hostname
            or new.port not in (None, 443)
            or new.username
            or new.password
        ):
            raise GateError("Unapproved redirect; no redirected payload requested")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Fetcher:
    def __init__(self, opener=None):
        self.opener = opener or build_opener(SameHostRedirect())
        self.audit = []
        self.validator = None

    def read(self, url, maximum, *, byte_range=None, content_type=None):
        headers = {
            "User-Agent": "Filewize-bounded-source-inspection/1.0",
            "Accept-Encoding": "identity",
        }
        if byte_range is not None:
            start, end = byte_range
            if not 0 <= start <= end < ZIP_SIZE or end - start + 1 > maximum:
                raise GateError("Requested range exceeds approved budget/archive")
            headers["Range"] = f"bytes={start}-{end}"
            if self.validator:
                headers[self.validator[0]] = self.validator[1]
        audit = {
            "requested_url": url,
            "requested_range": headers.get("Range"),
            "observed_at": datetime.now(UTC).isoformat(),
            "body_bytes_read": 0,
        }
        self.audit.append(audit)
        try:
            response = self.opener.open(Request(url, headers=headers), timeout=45)
        except HTTPError as exc:
            audit.update(status=exc.code, error="HTTP failure; body not read")
            exc.close()
            raise GateError(f"HTTP {exc.code}: {url}; no payload fallback") from exc
        with response:
            audit.update(
                status=response.status,
                final_url=response.geturl(),
                response_headers={
                    k: v
                    for k, v in response.headers.items()
                    if k.lower()
                    in {
                        "content-length",
                        "content-type",
                        "content-range",
                        "etag",
                        "last-modified",
                        "accept-ranges",
                        "content-encoding",
                    }
                },
            )
            expected_status = 206 if byte_range is not None else 200
            if response.status != expected_status:
                raise GateError(f"Expected HTTP {expected_status}; body NOT read")
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise GateError("Encoded response; byte accounting cannot be verified")
            length = response.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdecimal():
                raise GateError("Missing/invalid Content-Length; body NOT read")
            length = int(length)
            if not 0 < length <= maximum:
                raise GateError("Oversized/empty response; body NOT read")
            if content_type and response.headers.get_content_type() != content_type:
                raise GateError("Unexpected content type; body NOT read")
            if byte_range is not None:
                expected = f"bytes {start}-{end}/{ZIP_SIZE}"
                if response.headers.get("Content-Range") != expected or length != end - start + 1:
                    raise GateError("Mismatched Content-Range/length; body NOT read")
                if self.validator:
                    header = "ETag" if self.validator[0] == "If-Match" else "Last-Modified"
                    if response.headers.get(header) != self.validator[1]:
                        raise GateError("Archive validator changed; body NOT read")
                else:
                    etag = response.headers.get("ETag")
                    modified = response.headers.get("Last-Modified")
                    if etag and not etag.startswith("W/"):
                        self.validator = ("If-Match", etag)
                    elif modified:
                        self.validator = ("If-Unmodified-Since", modified)
                    else:
                        raise GateError("Archive lacks a consistency validator")
            parts = []
            remaining = length
            while remaining:
                block = response.read(min(65536, remaining))
                if not block:
                    raise GateError("Truncated HTTP response")
                audit["body_bytes_read"] += len(block)
                parts.append(block)
                remaining -= len(block)
            data = b"".join(parts)
            audit["sha256"] = digest(data)
            return data


def parse_eocd(data):
    if len(data) != 22 or data[:4] != b"PK\x05\x06":
        raise GateError("Nonzero comment/unrecognized EOCD; no wider suffix fallback")
    _, disk, directory_disk, count_disk, count, size, offset, comment = struct.unpack(
        "<4s4H2IH", data
    )
    if disk or directory_disk or count_disk != count or comment:
        raise GateError("Multidisk/commented ZIP not admitted")
    return count, size, offset


def parse_zip64(locator, record):
    if len(locator) != 20 or locator[:4] != b"PK\x06\x07":
        raise GateError("Invalid ZIP64 locator")
    _, disk, offset, disks = struct.unpack("<4sIQI", locator)
    if disk or disks != 1 or offset + 56 > ZIP_SIZE - 42:
        raise GateError("Invalid/multidisk ZIP64 layout")
    if len(record) != 56 or record[:4] != b"PK\x06\x06":
        raise GateError("Invalid ZIP64 EOCD")
    _, size, _, _, disk, directory_disk, count_disk, count, cd_size, cd_offset = struct.unpack(
        "<4sQ2H2I4Q", record
    )
    if size != 44 or disk or directory_disk or count_disk != count:
        raise GateError("Unsupported ZIP64 EOCD extension/multidisk layout")
    return count, cd_size, cd_offset


def parse_directory(data, count):
    entries, position = [], 0
    while position < len(data):
        if position + 46 > len(data) or data[position : position + 4] != b"PK\x01\x02":
            raise GateError("Truncated/invalid central directory")
        fields = struct.unpack_from("<4s6H3I5H2I", data, position)
        flags, method = fields[3:5]
        crc, compressed, expanded = fields[7:10]
        name_len, extra_len, comment_len, disk = fields[10:14]
        offset = fields[16]
        end = position + 46 + name_len + extra_len + comment_len
        if end > len(data):
            raise GateError("Truncated central-directory member")
        if flags & 0x2041:
            raise GateError("Encrypted/masked ZIP member; stop before any file payload")
        raw_name = data[position + 46 : position + 46 + name_len]
        name = raw_name.decode("utf-8" if flags & 0x800 else "cp437")
        extra = data[position + 46 + name_len : position + 46 + name_len + extra_len]
        zip64 = None
        while extra:
            if len(extra) < 4:
                raise GateError("Truncated extra-field header")
            tag, length = struct.unpack_from("<HH", extra)
            if length > len(extra) - 4:
                raise GateError("Truncated extra field")
            if tag == 1:
                if zip64 is not None:
                    raise GateError("Duplicate ZIP64 extra")
                zip64 = extra[4 : 4 + length]
            extra = extra[4 + length :]
        values = [expanded, compressed, offset, disk]
        for i, width in enumerate((8, 8, 8, 4)):
            if values[i] == (0xFFFFFFFF if width == 8 else 0xFFFF):
                if zip64 is None or len(zip64) < width:
                    raise GateError("Missing ZIP64 member value")
                values[i] = int.from_bytes(zip64[:width], "little")
                zip64 = zip64[width:]
        expanded, compressed, offset, disk = values
        if disk or offset >= ZIP_SIZE:
            raise GateError("Multidisk/out-of-archive member")
        if not name or "\x00" in name:
            raise GateError("Invalid directory filename")
        entries.append(
            {
                "name": name,
                "compressed_bytes": compressed,
                "uncompressed_bytes": expanded,
                "local_header_offset": offset,
                "crc32": f"{crc:08x}",
                "compression_method": method,
                "flags": flags,
                "directory": name.endswith("/"),
            }
        )
        position = end
    if len(entries) != count or len({e["name"] for e in entries}) != count:
        raise GateError("Directory count/unique-name mismatch")
    return entries


def inspect(output, pdftotext, prior_inspection=None):
    prior_pdf_bytes = 0
    prior = None
    if prior_inspection:
        prior = json.loads(prior_inspection.read_bytes())
        if (
            prior["status"] != "stopped_at_gate"
            or prior["idnet_metadata_body_bytes"]
            or "pdftotext" not in prior.get("error", "")
            or any(r["status"] != 200 for r in prior["requests"])
        ):
            raise GateError("Only a local PDF-extractor failure can consume this receipt")
        prior_pdf_bytes = prior.get("cumulative_pdf_body_bytes", prior["pdf_body_bytes"])
        if not 0 <= prior_pdf_bytes < CAP:
            raise GateError("Prior PDF acquisition exhausts the combined cap")
    output.mkdir(parents=True, exist_ok=False)
    fetcher = Fetcher()
    result = {
        "status": "in_progress",
        "pdf_body_cap": CAP,
        "idnet_metadata_body_cap": CAP,
        "zip_images_read": 0,
        "archive_checksum_verified": False,
        "annotations_or_underlying_template_rights_verified": False,
        "script_sha256": digest(Path(__file__).read_bytes()),
        "pdfs": [],
        "prior_pdf_body_bytes": prior_pdf_bytes,
        "prior_inspection_sha256": digest(prior_inspection.read_bytes()) if prior else None,
    }
    try:
        pdf_remaining = CAP - prior_pdf_bytes
        for name, pattern in FORMS:
            url = f"https://www.irs.gov/pub/irs-prior/{name}"
            data = fetcher.read(url, pdf_remaining, content_type="application/pdf")
            pdf_remaining -= len(data)
            if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
                raise GateError("PDF signature/EOF missing")
            pdf_path = output / name
            pdf_path.write_bytes(data)
            extracted = subprocess.run(
                [pdftotext, "-layout", "-enc", "UTF-8", str(pdf_path), "-"],
                capture_output=True,
                check=True,
                timeout=60,
            ).stdout.decode("utf-8")
            match = re.search(pattern, extracted, re.DOTALL)
            if not match or "Treasury" not in extracted:
                raise GateError("Actual form content/year could not be verified")
            result["pdfs"].append(
                {
                    "filename": name,
                    "source_url": url,
                    "bytes": len(data),
                    "sha256": digest(data),
                    "tax_year": 2025,
                    "page_count_from_extraction": extracted.count("\f"),
                    "matched_content": re.sub(r"\s+", " ", match.group())[:450],
                    "rights": "IRS employee-created content policy; credit IRS; no endorsement",
                    "rights_url": "https://www.irs.gov/about-irs/use-of-content-from-irsgov",
                    "purpose": "Unfilled official layout reference, not fraud/OCR ground truth",
                }
            )
        metadata = fetcher.read(RECORD_URL, 65536, content_type="application/json")
        (output / "idnet-record.json").write_bytes(metadata)
        record = json.loads(metadata)
        item = next(f for f in record["files"] if f["key"] == "SD.zip")
        if (
            record["id"] != 13852734
            or record["revision"] != 6
            or record["metadata"]["license"]["id"] != "cc-zero"
            or item["size"] != ZIP_SIZE
            or item["checksum"] != f"md5:{ZIP_MD5}"
            or item["links"]["self"] != ZIP_URL
        ):
            raise GateError("Pinned author release/size/checksum/license metadata changed")
        remaining = CAP - len(metadata)
        ranges = []

        def part(start, end, filename):
            nonlocal remaining
            data = fetcher.read(ZIP_URL, remaining, byte_range=(start, end))
            remaining -= len(data)
            (output / filename).write_bytes(data)
            ranges.append(
                {
                    "filename": filename,
                    "start": start,
                    "end": end,
                    "bytes": len(data),
                    "sha256": digest(data),
                }
            )
            result["zip_ranges"] = ranges
            result["idnet_metadata_body_bytes"] = CAP - remaining
            return data

        tail = part(ZIP_SIZE - 22, ZIP_SIZE - 1, "idnet-eocd.bin")
        count, size, offset = parse_eocd(tail)
        directory_limit = ZIP_SIZE - 22
        if count == 0xFFFF or size == 0xFFFFFFFF or offset == 0xFFFFFFFF:
            locator = part(ZIP_SIZE - 42, ZIP_SIZE - 23, "idnet-zip64-locator.bin")
            if locator[:4] != b"PK\x06\x07":
                raise GateError("Invalid ZIP64 locator; no speculative range")
            zip64_offset = struct.unpack_from("<Q", locator, 8)[0]
            if not 0 <= zip64_offset <= ZIP_SIZE - 98:
                raise GateError("Out-of-bounds ZIP64 offset")
            eocd64 = part(zip64_offset, zip64_offset + 55, "idnet-zip64-eocd.bin")
            count, size, offset = parse_zip64(locator, eocd64)
            directory_limit = zip64_offset
        result["directory"] = {"entries_declared": count, "size": size, "offset": offset}
        if not count or not size or offset < 0 or offset + size != directory_limit:
            raise GateError("Unsupported central-directory extent/layout")
        if size > remaining:
            raise GateError("Directory exceeds remaining2MiB metadata budget; no partial fallback")
        directory = part(offset, offset + size - 1, "idnet-central-directory.bin")
        entries = parse_directory(directory, count)
        if any(e["local_header_offset"] >= offset for e in entries):
            raise GateError("Member header overlaps central directory")
        save_json(output / "idnet-directory.json", entries)
        result["directory"].update(
            {
                "entries_verified": len(entries),
                "extensions": dict(Counter(Path(e["name"]).suffix.lower() for e in entries)),
                "total_compressed_member_bytes": sum(e["compressed_bytes"] for e in entries),
            }
        )
        result["status"] = "completed"
    except (GateError, URLError, OSError, subprocess.SubprocessError) as exc:
        result.update(status="stopped_at_gate", error=str(exc))
        raise
    finally:
        result["requests"] = fetcher.audit
        result["pdf_body_bytes"] = sum(
            r["body_bytes_read"]
            for r in fetcher.audit
            if urlsplit(r["requested_url"]).hostname == "www.irs.gov"
        )
        result["idnet_metadata_body_bytes"] = sum(
            r["body_bytes_read"]
            for r in fetcher.audit
            if urlsplit(r["requested_url"]).hostname == "zenodo.org"
        )
        result["cumulative_pdf_body_bytes"] = prior_pdf_bytes + result["pdf_body_bytes"]
        result["artifact_sha256"] = {
            p.name: digest(p.read_bytes()) for p in sorted(output.iterdir()) if p.is_file()
        }
        save_json(output / "inspection.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pdftotext", default=shutil.which("pdftotext"))
    parser.add_argument("--prior-inspection", type=Path)
    args = parser.parse_args()
    if not args.pdftotext:
        parser.error("Existing pdftotext executable required; no automatic installation")
    result = inspect(args.output, args.pdftotext, args.prior_inspection)
    print(json.dumps({k: result[k] for k in ("status", "pdf_body_bytes", "directory")}, indent=2))


if __name__ == "__main__":
    main()
