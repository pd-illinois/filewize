"""Fail-closed, same-item Fraud working-report body edits; no document creation.

Activation prerequisites (NOT live verified here): a configured case-workspace
destination, hired-agent delegated Graph authentication/permissions, and durable
authorization/effect ports. Caller DTOs are never grants. Authorization must verify
current case/version/manager/request, explicit instructions, the complete edit
digest, destination, and exclusion of taxpayer uploads and original evidence.

The Graph port must disable automatic write retries and redirects. This adapter
never follows download URLs. Unsupported packages or Graph redirects fail closed.
Only bounded plain text inside one existing run is changed; rich/complex target
paragraphs are rejected. All other XML bytes and all other ZIP member payloads
remain identical. ZIP containers are rebuilt, not promised byte-identical.

The mandatory effect port atomically deduplicates request IDs/digests, durably
records prepared hashes before PUT, and retains unresolved attempts for trusted
reconciliation. It must never reacquire pending/uncertain/completed requests.
There is deliberately no in-memory production fallback or retry/reconciliation
implementation. A failed completion acknowledgment is uncertain, not success.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import posixpath
import re
import stat
import zipfile
from dataclasses import asdict, dataclass
from typing import Literal, Protocol
from uuid import UUID
from xml.parsers import expat
from xml.sax.saxutils import escape

import httpx
from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAIN_TYPE = DOCX_MIME + ".main+xml"
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_MEMBERS = 512
_TOKEN = re.compile(r"[A-Za-z0-9_!-]{1,200}\Z")
_PART = re.compile(
    r"(?:\[Content_Types\]\.xml|_rels/\.rels|"
    r"docProps/(?:core|app|custom)\.xml|"
    r"word/(?:document|styles|numbering|settings|fontTable|webSettings|"
    r"footnotes|endnotes|comments|header[0-9]+|footer[0-9]+)\.xml|"
    r"word/theme/theme[0-9]+\.xml|"
    r"word/media/[A-Za-z0-9_.-]+\.(?:png|jpg|jpeg|gif|bmp|tif|tiff)|"
    r"word/_rels/[A-Za-z0-9_.-]+\.xml\.rels)\Z"
)
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


class WorkingReportError(Exception):
    """Rejected locally or by a trusted port; no success is implied."""


class WorkingReportConflict(WorkingReportError):
    """The expected ETag is stale; obtain fresh authority and a new request."""


class WorkingReportUncertain(WorkingReportError):
    """A PUT may have happened. Reconcile durably; never blindly retry."""


class _PutPreconditionFailed(Exception):
    """Only an actual PUT 412 is a definite write conflict."""


@dataclass(frozen=True, slots=True)
class ReportDestination:
    site_id: str
    drive_id: str
    item_id: str
    document_name: str


@dataclass(frozen=True, slots=True)
class RunTextEdit:
    """Zero-based direct body paragraph/run; exact paragraph and unique run text."""

    paragraph_index: int
    run_index: int
    expected_paragraph_text: str
    old_text: str
    new_text: str


@dataclass(frozen=True, slots=True)
class WorkingReportRequest:
    case_id: UUID
    case_version: int
    manager_id: UUID
    request_id: UUID
    destination: ReportDestination
    expected_etag: str
    instruction: str
    edits: tuple[RunTextEdit, ...]


@dataclass(frozen=True, slots=True)
class WorkingReportGrant:
    """Returned ONLY by trusted authorization, never deserialized from a caller."""

    case_id: UUID
    case_version: int
    manager_id: UUID
    request_id: UUID
    destination: ReportDestination
    request_digest: str
    editor_tenant_id: UUID
    editor_object_id: UUID


@dataclass(frozen=True, slots=True)
class WorkingReportResult:
    request_id: UUID
    destination: ReportDestination
    before_etag: str
    after_etag: str
    before_sha256: str
    after_sha256: str
    editor_tenant_id: UUID
    editor_object_id: UUID
    graph_editor_id: str | None


class GraphPort(Protocol):
    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict | None = None,
        json: dict | None = None,
        content: bytes | None = None,
    ) -> httpx.Response: ...


class WorkingReportAuthorization(Protocol):
    async def __call__(
        self,
        request: WorkingReportRequest,
        *,
        phase: Literal["read", "write", "readback"],
        request_digest: str,
    ) -> WorkingReportGrant: ...


class WorkingReportEffects(Protocol):
    """All methods must acknowledge durable writes or raise; no silent fallback."""

    async def begin(self, request_id: UUID, request_digest: str) -> None:
        """Atomically acquire once, or raise on duplicate/pending/uncertain IDs."""
        ...

    async def prepare(
        self,
        request_id: UUID,
        *,
        before_etag: str,
        before_sha256: str,
        after_sha256: str,
    ) -> None: ...

    async def record(
        self,
        request_id: UUID,
        *,
        outcome: Literal["verified", "conflict", "uncertain"],
        result: WorkingReportResult | None = None,
    ) -> None: ...


def _uuid(value: object) -> None:
    if not isinstance(value, UUID) or value.int == 0:
        raise WorkingReportError("invalid_identifier")


def _etag(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'"[^"\x00-\x20\x7f]{1,256}"', value):
        raise WorkingReportError("missing_or_invalid_expected_etag")
    return value


def working_report_digest(request: WorkingReportRequest) -> str:
    """Canonical SHA-256 intent hash only; not validation or authorization.

    Hash UTF-8 bytes of json.dumps(asdict(request), default=str, sort_keys=True,
    ensure_ascii=True) with default JSON separators (", ", ": "). All request
    fields and edit order are included; UUIDs use str(UUID). No normalization,
    trimming, or compact separators may be substituted by another implementation.
    """
    return hashlib.sha256(
        json.dumps(asdict(request), default=str, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()


def _validate_request(request: WorkingReportRequest, configured: ReportDestination) -> str:
    if not isinstance(request, WorkingReportRequest) or request.destination != configured:
        raise WorkingReportError("unconfigured_destination")
    for value in (request.case_id, request.manager_id, request.request_id):
        _uuid(value)
    if type(request.case_version) is not int or request.case_version < 1:
        raise WorkingReportError("invalid_case_version")
    for value in (configured.drive_id, configured.item_id):
        if not isinstance(value, str) or not _TOKEN.fullmatch(value):
            raise WorkingReportError("invalid_destination_identifier")
    site = configured.site_id
    if not isinstance(site, str):
        raise WorkingReportError("invalid_site_identifier")
    try:
        components = site.split(",")
        if len(components) == 1:
            _uuid(UUID(site))
        elif len(components) == 3 and re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", components[0]
        ):
            _uuid(UUID(components[1]))
            _uuid(UUID(components[2]))
        else:
            raise ValueError
    except (ValueError, WorkingReportError):
        raise WorkingReportError("invalid_site_identifier") from None
    name = configured.document_name
    if (
        not isinstance(name, str)
        or len(name) > 200
        or not name.lower().endswith(".docx")
        or re.search(r"[/\\:\x00-\x1f]", name)
    ):
        raise WorkingReportError("invalid_document_name")
    _etag(request.expected_etag)
    if (
        not isinstance(request.instruction, str)
        or not request.instruction.strip()
        or len(request.instruction) > 8192
        or type(request.edits) is not tuple
        or not 1 <= len(request.edits) <= 32
    ):
        raise WorkingReportError("explicit_bounded_instruction_required")
    targets = set()
    total = 0
    for edit in request.edits:
        if not isinstance(edit, RunTextEdit):
            raise WorkingReportError("invalid_edit")
        if any(
            type(index) is not int or not 0 <= index <= 100_000
            for index in (edit.paragraph_index, edit.run_index)
        ):
            raise WorkingReportError("invalid_edit_index")
        target = (edit.paragraph_index, edit.run_index)
        if target in targets:
            raise WorkingReportError("overlapping_edit")
        targets.add(target)
        for value, maximum in (
            (edit.expected_paragraph_text, 32768),
            (edit.old_text, 8192),
            (edit.new_text, 8192),
        ):
            if (
                not isinstance(value, str)
                or len(value) > maximum
                or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)
            ):
                raise WorkingReportError("unsupported_text")
        if not edit.old_text or edit.old_text == edit.new_text:
            raise WorkingReportError("nonempty_change_required")
        total += len(edit.new_text)
    if total > 65536:
        raise WorkingReportError("edit_limit_exceeded")
    return working_report_digest(request)


def _check_grant(request: WorkingReportRequest, digest: str, grant: WorkingReportGrant) -> None:
    if not isinstance(grant, WorkingReportGrant) or (
        grant.case_id,
        grant.case_version,
        grant.manager_id,
        grant.request_id,
        grant.destination,
        grant.request_digest,
    ) != (
        request.case_id,
        request.case_version,
        request.manager_id,
        request.request_id,
        request.destination,
        digest,
    ):
        raise WorkingReportError("authorization_context_mismatch")
    _uuid(grant.editor_tenant_id)
    _uuid(grant.editor_object_id)


def _xml(payload: bytes) -> etree._Element:
    try:
        text = payload.decode("utf-8")
        if (
            "\x00" in text
            or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I)
            or re.search(r"encoding\s*=\s*['\"](?!utf-8['\"])[^'\"]+", text[:200], re.I)
        ):
            raise WorkingReportError("unsupported_xml")
        root = etree.fromstring(
            payload,
            parser=etree.XMLParser(
                resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False
            ),
        )
        if root.getroottree().docinfo.doctype or root.xpath("//processing-instruction()"):
            raise WorkingReportError("unsupported_xml")
        return root
    except (UnicodeError, etree.XMLSyntaxError):
        raise WorkingReportError("invalid_or_unsafe_xml") from None


def _read_package(content: bytes) -> tuple[zipfile.ZipFile, dict[str, bytes]]:
    if not isinstance(content, bytes) or len(content) > MAX_ARCHIVE_BYTES:
        raise WorkingReportError("archive_size_exceeded")
    archive = None
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
        infos = archive.infolist()
        names = [entry.filename for entry in infos]
        if (
            not 3 <= len(infos) <= MAX_MEMBERS
            or len({name.casefold() for name in names}) != len(names)
            or sum(entry.file_size for entry in infos) > MAX_UNCOMPRESSED_BYTES
        ):
            raise WorkingReportError("invalid_archive_bounds")
        parts = {}
        for entry in infos:
            if (
                not _PART.fullmatch(entry.filename)
                or entry.flag_bits & 1
                or stat.S_ISLNK(entry.external_attr >> 16)
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or entry.file_size > MAX_MEMBER_BYTES
                or entry.file_size > max(1, entry.compress_size) * 200
            ):
                raise WorkingReportError("unsupported_package_member")
            parts[entry.filename] = archive.read(entry)
        _validate_package(parts)
        return archive, parts
    except (zipfile.BadZipFile, RuntimeError, EOFError, OSError, WorkingReportError) as exc:
        if archive is not None:
            archive.close()
        if isinstance(exc, WorkingReportError):
            raise
        raise WorkingReportError("invalid_docx_archive") from None


def _validate_package(parts: dict[str, bytes]) -> None:
    if not {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= parts.keys():
        raise WorkingReportError("missing_docx_parts")
    roots = {
        name: _xml(payload) for name, payload in parts.items() if name.endswith((".xml", ".rels"))
    }
    types = roots["[Content_Types].xml"]
    allowed_types = {
        "application/xml",
        "application/vnd.openxmlformats-package.relationships+xml",
        "application/vnd.openxmlformats-package.core-properties+xml",
        "application/vnd.openxmlformats-officedocument.extended-properties+xml",
        "application/vnd.openxmlformats-officedocument.custom-properties+xml",
        "application/vnd.openxmlformats-officedocument.theme+xml",
        MAIN_TYPE,
        *(
            f"application/vnd.openxmlformats-officedocument.wordprocessingml.{kind}+xml"
            for kind in (
                "styles",
                "numbering",
                "settings",
                "fontTable",
                "webSettings",
                "footnotes",
                "endnotes",
                "comments",
                "header",
                "footer",
            )
        ),
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/bmp",
        "image/tiff",
    }
    if types.tag != f"{{{CT}}}Types" or any(
        node.tag not in (f"{{{CT}}}Default", f"{{{CT}}}Override")
        or node.get("ContentType") not in allowed_types
        for node in types
    ):
        raise WorkingReportError("unsupported_content_type")
    main = [
        node
        for node in types
        if node.tag == f"{{{CT}}}Override" and node.get("PartName") == "/word/document.xml"
    ]
    if len(main) != 1 or main[0].get("ContentType") != MAIN_TYPE:
        raise WorkingReportError("not_standard_docx")
    root_document = False
    allowed_relations = {
        "officeDocument",
        "styles",
        "numbering",
        "settings",
        "fontTable",
        "webSettings",
        "footnotes",
        "endnotes",
        "comments",
        "header",
        "footer",
        "theme",
        "image",
        "hyperlink",
        "extended-properties",
        "custom-properties",
    }
    for name, root in roots.items():
        if not name.endswith(".rels"):
            continue
        if root.tag != f"{{{REL}}}Relationships":
            raise WorkingReportError("invalid_relationships")
        seen = set()
        for node in root:
            kind = node.get("Type", "")
            target = node.get("Target", "")
            identifier = node.get("Id")
            if (
                node.tag != f"{{{REL}}}Relationship"
                or not identifier
                or identifier in seen
                or not (
                    kind in {OFFICE_REL + suffix for suffix in allowed_relations}
                    or kind == REL + "/metadata/core-properties"
                )
                or not target
                or "\\" in target
                or "%" in target
            ):
                raise WorkingReportError("unsupported_relationship")
            seen.add(identifier)
            if node.get("TargetMode") == "External":
                if kind != OFFICE_REL + "hyperlink":
                    raise WorkingReportError("unsupported_external_relationship")
                continue
            if node.get("TargetMode") is not None or ":" in target:
                raise WorkingReportError("invalid_relationship_target")
            base = "" if name == "_rels/.rels" else name.split("/_rels/")[0]
            resolved = posixpath.normpath(posixpath.join(base, target.lstrip("/")))
            if target.startswith("/"):
                resolved = target.lstrip("/")
            if resolved not in parts:
                raise WorkingReportError("missing_relationship_target")
            if name == "_rels/.rels" and kind == OFFICE_REL + "officeDocument":
                if resolved != "word/document.xml" or root_document:
                    raise WorkingReportError("invalid_main_document_relationship")
                root_document = True
    if not root_document:
        raise WorkingReportError("missing_main_document_relationship")


def _text_spans(xml: bytes) -> list[tuple[int, int]]:
    """Expat byte offsets let us retain every non-target document XML byte."""
    parser = expat.ParserCreate(namespace_separator="|")
    spans = []
    start = None

    def opened(name, _attributes):
        nonlocal start
        if name == W + "|t":
            tag = re.match(rb"""<(?:[^>"']|"[^"]*"|'[^']*')*>""", xml[parser.CurrentByteIndex :])
            if tag is None:
                raise WorkingReportError("unsupported_text_serialization")
            start = parser.CurrentByteIndex + tag.end()

    def closed(name):
        nonlocal start
        if name == W + "|t":
            end = parser.CurrentByteIndex
            if start is None or end < start or b"<" in xml[start:end]:
                raise WorkingReportError("unsupported_text_serialization")
            spans.append((start, end))
            start = None

    parser.StartElementHandler = opened
    parser.EndElementHandler = closed
    parser.Parse(xml, True)
    return spans


def edit_working_report(content: bytes, edits: tuple[RunTextEdit, ...]) -> bytes:
    """Offline transformation; callers must use the authorized adapter for effects."""
    archive, parts = _read_package(content)
    try:
        xml = parts["word/document.xml"]
        root = _xml(xml)
        if root.tag != f"{{{W}}}document":
            raise WorkingReportError("invalid_document_root")
        bodies = root.findall(f"{{{W}}}body")
        if len(bodies) != 1:
            raise WorkingReportError("invalid_document_body")
        paragraphs = bodies[0].findall(f"{{{W}}}p")
        texts = list(root.iter(f"{{{W}}}t"))
        spans = _text_spans(xml)
        if len(texts) != len(spans):
            raise WorkingReportError("unsupported_text_serialization")
        locations = dict(zip(texts, spans, strict=True))
        replacements = []
        seen = set()
        for edit in edits:
            try:
                paragraph = paragraphs[edit.paragraph_index]
                runs = paragraph.findall(f"{{{W}}}r")
                run = runs[edit.run_index]
            except IndexError:
                raise WorkingReportError("edit_target_missing") from None
            if any(
                child.tag
                not in {
                    f"{{{W}}}pPr",
                    f"{{{W}}}r",
                    f"{{{W}}}bookmarkStart",
                    f"{{{W}}}bookmarkEnd",
                }
                for child in paragraph
            ) or any(
                child.tag not in {f"{{{W}}}rPr", f"{{{W}}}t"} for item in runs for child in item
            ):
                raise WorkingReportError("unsupported_complex_paragraph")
            paragraph_text = "".join(
                node.text or "" for item in runs for node in item.findall(f"{{{W}}}t")
            )
            nodes = run.findall(f"{{{W}}}t")
            if (
                paragraph_text != edit.expected_paragraph_text
                or len(nodes) != 1
                or len(nodes[0]) != 0
                or (nodes[0].text or "").count(edit.old_text) != 1
            ):
                raise WorkingReportError("ambiguous_or_nonmatching_edit")
            node = nodes[0]
            changed = (node.text or "").replace(edit.old_text, edit.new_text, 1)
            if changed[:1].isspace() or changed[-1:].isspace():
                if node.get(_XML_SPACE) != "preserve":
                    raise WorkingReportError("whitespace_would_require_structure_change")
            start, end = locations[node]
            if start in seen:
                raise WorkingReportError("overlapping_edit")
            seen.add(start)
            replacements.append((start, end, escape(changed).encode("utf-8")))
        for start, end, replacement in sorted(replacements, reverse=True):
            xml = xml[:start] + replacement + xml[end:]
        _xml(xml)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as rebuilt:
            rebuilt.comment = archive.comment
            for info in archive.infolist():
                rebuilt.writestr(
                    info, xml if info.filename == "word/document.xml" else parts[info.filename]
                )
        result = output.getvalue()
        if len(result) > MAX_ARCHIVE_BYTES:
            raise WorkingReportError("result_archive_size_exceeded")
        return result
    finally:
        archive.close()


def _metadata(response: httpx.Response, destination: ReportDestination) -> dict:
    if response.status_code != 200:
        raise WorkingReportError("metadata_read_failed")
    try:
        value = response.json()
        if (
            not isinstance(value, dict)
            or value.get("id") != destination.item_id
            or value.get("name") != destination.document_name
            or value.get("parentReference", {}).get("driveId") != destination.drive_id
            or value.get("parentReference", {}).get("siteId") != destination.site_id
            or value.get("file", {}).get("mimeType") != DOCX_MIME
            or any(key in value for key in ("remoteItem", "deleted", "folder"))
        ):
            raise WorkingReportError("wrong_working_report_document")
        _etag(value.get("eTag"))
        return value
    except (ValueError, AttributeError, TypeError):
        raise WorkingReportError("invalid_metadata") from None


class WorkingReportAdapter:
    def __init__(
        self,
        graph: GraphPort,
        *,
        destination: ReportDestination,
        authorize: WorkingReportAuthorization,
        effects: WorkingReportEffects,
    ):
        self._graph = graph
        self._destination = destination
        self._authorize = authorize
        self._effects = effects

    async def edit(self, request: WorkingReportRequest) -> WorkingReportResult:
        digest = _validate_request(request, self._destination)
        grant = await self._authorize(request, phase="read", request_digest=digest)
        _check_grant(request, digest, grant)
        await self._effects.begin(request.request_id, digest)
        destination = request.destination
        path = f"/v1.0/drives/{destination.drive_id}/items/{destination.item_id}"
        headers = {"client-request-id": str(request.request_id), "return-client-request-id": "true"}
        metadata = _metadata(await self._graph.request("GET", path, headers=headers), destination)
        if metadata["eTag"] != request.expected_etag:
            raise WorkingReportConflict("stale_expected_etag")
        read_headers = {**headers, "If-Match": request.expected_etag}
        response = await self._graph.request("GET", path + "/content", headers=read_headers)
        if response.status_code == 412:
            raise WorkingReportConflict("content_changed_before_read")
        if response.status_code != 200:
            raise WorkingReportError("content_read_failed")
        before = response.content
        after = edit_working_report(before, request.edits)
        before_hash = hashlib.sha256(before).hexdigest()
        after_hash = hashlib.sha256(after).hexdigest()
        await self._effects.prepare(
            request.request_id,
            before_etag=request.expected_etag,
            before_sha256=before_hash,
            after_sha256=after_hash,
        )
        write_headers = {**read_headers, "Content-Type": DOCX_MIME}
        current = await self._authorize(request, phase="write", request_digest=digest)
        _check_grant(request, digest, current)
        if current != grant:
            raise WorkingReportError("editor_authority_changed")
        try:
            response = await self._graph.request(
                "PUT", path + "/content", headers=write_headers, content=after
            )
            if response.status_code == 412:
                raise _PutPreconditionFailed
            written = _metadata(response, destination)
            after_etag = written["eTag"]
            if after_etag == request.expected_etag:
                raise WorkingReportUncertain("write_etag_not_advanced")
            readback_grant = await self._authorize(request, phase="readback", request_digest=digest)
            _check_grant(request, digest, readback_grant)
            if readback_grant != grant:
                raise WorkingReportUncertain("readback_authority_changed")
            checked = _metadata(
                await self._graph.request("GET", path, headers=headers), destination
            )
            if checked["eTag"] != after_etag:
                raise WorkingReportUncertain("readback_etag_changed")
            verified = await self._graph.request(
                "GET", path + "/content", headers={**headers, "If-Match": after_etag}
            )
            final = _metadata(await self._graph.request("GET", path, headers=headers), destination)
            if (
                verified.status_code != 200
                or verified.content != after
                or final["eTag"] != after_etag
            ):
                raise WorkingReportUncertain("same_item_readback_not_verified")
            graph_editor = final.get("lastModifiedBy", {})
            editor_id = graph_editor.get("user", graph_editor.get("application", {})).get("id")
            if editor_id is not None and (not isinstance(editor_id, str) or len(editor_id) > 200):
                raise WorkingReportUncertain("invalid_editor_metadata")
            result = WorkingReportResult(
                request_id=request.request_id,
                destination=destination,
                before_etag=request.expected_etag,
                after_etag=after_etag,
                before_sha256=before_hash,
                after_sha256=after_hash,
                editor_tenant_id=grant.editor_tenant_id,
                editor_object_id=grant.editor_object_id,
                graph_editor_id=editor_id,
            )
            await self._effects.record(request.request_id, outcome="verified", result=result)
            return result
        except _PutPreconditionFailed:
            try:
                await self._effects.record(request.request_id, outcome="conflict")
            except (Exception, asyncio.CancelledError):
                raise WorkingReportConflict("write_conflict_ledger_unacknowledged") from None
            raise WorkingReportConflict("write_precondition_failed") from None
        except (Exception, asyncio.CancelledError) as exc:
            try:
                await asyncio.shield(self._effects.record(request.request_id, outcome="uncertain"))
            except (Exception, asyncio.CancelledError):
                raise WorkingReportUncertain("uncertain_and_ledger_unacknowledged") from None
            raise WorkingReportUncertain("write_outcome_requires_reconciliation") from exc
