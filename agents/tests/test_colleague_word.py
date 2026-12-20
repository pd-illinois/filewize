"""Synthetic, offline-only Word effects. No real documents, credentials, or Graph."""

import asyncio
import hashlib
import io
import zipfile
from dataclasses import replace
from uuid import UUID, uuid4
from xml.sax.saxutils import escape

import httpx
import pytest
from lxml import etree

from filewize_agents import colleague_word as word

SITE = (
    "synthetic.sharepoint.invalid,11111111-1111-4111-8111-111111111111,"
    "22222222-2222-4222-8222-222222222222"
)
DESTINATION = word.ReportDestination(SITE, "b!synthetic-drive", "synthetic-item", "Fraud.docx")
EDITOR = UUID("33333333-3333-4333-8333-333333333333")
TENANT = UUID("44444444-4444-4444-8444-444444444444")
DOCUMENT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:document xmlns:w="{word.W}" xmlns:r="{word.OFFICE_REL[:-1]}">'
    "<w:body><!-- <w:t>Not a text node</w:t> -->"
    '<w:p w:rsidR="12345678"><w:pPr><w:pStyle w:val="Report"/></w:pPr>'
    '<w:bookmarkStart w:id="7" w:name="finding"/>'
    '<w:r><w:rPr><w:b/><w:color w:val="19394D"/></w:rPr><w:t>Pending</w:t></w:r>'
    '<w:r><w:rPr><w:i/></w:rPr><w:t xml:space="preserve"> review</w:t></w:r>'
    '<w:bookmarkEnd w:id="7"/></w:p>'
    '<w:sectPr><w:headerReference w:type="default" r:id="header"/>'
    '<w:footerReference w:type="default" r:id="footer"/></w:sectPr>'
    "</w:body></w:document>"
).encode()


def package(*, document=DOCUMENT, extra=None, types_suffix=""):
    overrides = [
        ("document", word.MAIN_TYPE),
        ("styles", "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"),
        ("header1", "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"),
        ("footer1", "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"),
    ]
    types = (
        f'<Types xmlns="{word.CT}">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(
            f'<Override PartName="/word/{name}.xml" ContentType="{kind}"/>'
            for name, kind in overrides
        )
        + types_suffix
        + "</Types>"
    ).encode()
    parts = {
        "[Content_Types].xml": types,
        "_rels/.rels": (
            f'<Relationships xmlns="{word.REL}"><Relationship Id="main" '
            f'Type="{word.OFFICE_REL}officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        ).encode(),
        "word/document.xml": document,
        "word/styles.xml": (
            f'<w:styles xmlns:w="{word.W}"><w:style w:type="paragraph" w:styleId="Report">'
            '<w:name w:val="Synthetic report"/><w:rPr><w:sz w:val="24"/></w:rPr>'
            "</w:style></w:styles>"
        ).encode(),
        "word/header1.xml": (
            f'<w:hdr xmlns:w="{word.W}"><w:p><w:r><w:t>Unchanged header</w:t></w:r></w:p></w:hdr>'
        ).encode(),
        "word/footer1.xml": (
            f'<w:ftr xmlns:w="{word.W}"><w:p><w:r><w:t>Unchanged footer</w:t></w:r></w:p></w:ftr>'
        ).encode(),
        "word/_rels/document.xml.rels": (
            f'<Relationships xmlns="{word.REL}">'
            + "".join(
                f'<Relationship Id="{kind}" Type="{word.OFFICE_REL}{kind}" Target="{kind}1.xml"/>'
                for kind in ("header", "footer")
            )
            + f'<Relationship Id="styles" Type="{word.OFFICE_REL}styles" Target="styles.xml"/>'
            "</Relationships>"
        ).encode(),
    }
    parts.update(extra or {})
    return zip_parts(parts)


def zip_parts(parts):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.comment = b"synthetic-package-comment"
        for name, value in parts.items():
            archive.writestr(name, value)
    return output.getvalue()


def minimal_docx(text: str = "Pending review") -> bytes:
    """Smallest supported standard DOCX: three in-memory OPC ZIP members."""
    return zip_parts(
        {
            "[Content_Types].xml": (
                f'<Types xmlns="{word.CT}"><Default Extension="rels" '
                'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                f'<Override PartName="/word/document.xml" ContentType="{word.MAIN_TYPE}"/>'
                "</Types>"
            ).encode(),
            "_rels/.rels": (
                f'<Relationships xmlns="{word.REL}"><Relationship Id="main" '
                f'Type="{word.OFFICE_REL}officeDocument" Target="word/document.xml"/>'
                "</Relationships>"
            ).encode(),
            "word/document.xml": (
                f'<w:document xmlns:w="{word.W}"><w:body><w:p><w:r>'
                f"<w:t>{escape(text)}</w:t></w:r></w:p></w:body></w:document>"
            ).encode(),
        }
    )


def members(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def request(**changes):
    value = word.WorkingReportRequest(
        case_id=uuid4(),
        case_version=7,
        manager_id=uuid4(),
        request_id=uuid4(),
        destination=DESTINATION,
        expected_etag='"before,1"',
        instruction="Update the authorized Fraud working-report finding only.",
        edits=(word.RunTextEdit(0, 0, "Pending review", "Pending", "Confirmed & checked"),),
    )
    return replace(value, **changes)


class Authorization:
    """Test-only trusted-port fake; never wired as a production authority."""

    def __init__(self, events):
        self.events = events
        self.phases = []
        self.deny = None
        self.alter = None

    async def __call__(self, request, *, phase, request_digest):
        self.events.append(("authorize", phase))
        self.phases.append(phase)
        assert request_digest == word.working_report_digest(request)
        if self.deny == phase:
            raise word.WorkingReportError("not_authorized")
        grant = word.WorkingReportGrant(
            request.case_id,
            request.case_version,
            request.manager_id,
            request.request_id,
            request.destination,
            request_digest,
            TENANT,
            EDITOR,
        )
        return self.alter(grant, phase) if self.alter else grant


class Effects:
    """Offline ledger fake exercising the mandatory durable production contract."""

    def __init__(self, events):
        self.events = events
        self.ids = set()
        self.prepared = []
        self.outcomes = []
        self.fail = None

    async def begin(self, request_id, request_digest):
        self.events.append(("ledger", "begin"))
        if request_id in self.ids:
            raise word.WorkingReportError("duplicate_request_requires_reconciliation")
        if self.fail == "begin":
            raise OSError("ledger offline")
        self.ids.add(request_id)

    async def prepare(self, request_id, **hashes):
        self.events.append(("ledger", "prepare"))
        if self.fail == "prepare":
            raise OSError("ledger offline")
        self.prepared.append((request_id, hashes))

    async def record(self, request_id, *, outcome, result=None):
        self.events.append(("ledger", outcome))
        if self.fail == outcome or self.fail == "all_records":
            raise OSError("ledger offline")
        self.outcomes.append((request_id, outcome, result))


class Graph:
    def __init__(self, events, body=None):
        self.events = events
        self.body = package() if body is None else body
        self.etag = '"before,1"'
        self.calls = []
        self.put_status = 200
        self.put_error = None
        self.readback = None
        self.metadata_changes = {}
        self.readback_metadata_changes = {}
        self.content_status = 200
        self.written = False

    def metadata(self):
        value = {
            "id": DESTINATION.item_id,
            "name": DESTINATION.document_name,
            "parentReference": {
                "driveId": DESTINATION.drive_id,
                "siteId": DESTINATION.site_id,
            },
            "file": {"mimeType": word.DOCX_MIME},
            "eTag": self.etag,
            "lastModifiedBy": {"user": {"id": str(EDITOR)}},
        }
        value.update(self.metadata_changes)
        if self.written:
            value.update(self.readback_metadata_changes)
        return value

    async def request(self, method, path, *, headers=None, json=None, content=None):
        self.events.append(("graph", method))
        self.calls.append((method, path, headers, content))
        assert path.startswith("/v1.0/drives/")
        assert "https://" not in path
        if method == "PUT":
            if self.put_error:
                raise self.put_error
            if self.put_status == 200:
                self.body = content
                self.etag = '"after,2"'
                self.written = True
            return httpx.Response(self.put_status, json=self.metadata())
        assert method == "GET"
        if path.endswith("/content"):
            return httpx.Response(
                self.content_status,
                content=self.readback if self.written and self.readback is not None else self.body,
            )
        return httpx.Response(200, json=self.metadata())


def setup(*, body=None):
    events = []
    graph = Graph(events, body)
    authorization = Authorization(events)
    effects = Effects(events)
    adapter = word.WorkingReportAdapter(
        graph, destination=DESTINATION, authorize=authorization, effects=effects
    )
    return adapter, graph, authorization, effects, events


def run(adapter, command):
    return asyncio.run(adapter.edit(command))


def test_public_digest_preserves_existing_canonical_unicode_uuid_vector():
    command = request(
        case_id=UUID(int=1),
        manager_id=UUID(int=2),
        request_id=UUID(int=3),
        instruction="Confirm caf\u00e9 finding.",
    )
    assert word.working_report_digest(command) == (
        "0c13dab051f9c87c09662b33080bc54c5e8a1b0a7f8018a19d70fb92438416a1"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"case_version": 8},
        {"expected_etag": '"before,2"'},
        {"instruction": "Different authorized instruction."},
        {"destination": replace(DESTINATION, item_id="another-report")},
        {"edits": (word.RunTextEdit(0, 0, "Pending review", "Pending", "Rejected"),)},
    ],
)
def test_public_digest_binds_authority_destination_and_edit_intent(changes):
    command = request()
    assert word.working_report_digest(command) != word.working_report_digest(
        replace(command, **changes)
    )


def test_minimal_offline_docx_and_metadata_fixture_support_verified_edit():
    adapter, graph, _, _, _ = setup(body=minimal_docx())
    assert set(members(graph.body)) == {
        "[Content_Types].xml",
        "_rels/.rels",
        "word/document.xml",
    }
    metadata = graph.metadata()
    assert metadata["id"] == DESTINATION.item_id
    assert metadata["parentReference"] == {
        "driveId": DESTINATION.drive_id,
        "siteId": DESTINATION.site_id,
    }
    result = run(adapter, request())
    assert b">Confirmed &amp; checked review<" in members(graph.body)["word/document.xml"]
    assert result.after_etag == '"after,2"'


def test_actual_same_item_body_edit_preserves_formatting_package_and_audit():
    adapter, graph, auth, effects, events = setup()
    command = request()
    before = graph.body
    result = run(adapter, command)
    expected_xml = DOCUMENT.replace(b">Pending<", b">Confirmed &amp; checked<")
    before_parts, after_parts = members(before), members(graph.body)
    assert before != graph.body
    assert after_parts.pop("word/document.xml") == expected_xml
    before_parts.pop("word/document.xml")
    assert after_parts == before_parts
    with zipfile.ZipFile(io.BytesIO(graph.body)) as archive:
        assert archive.comment == b"synthetic-package-comment"
    actual = etree.fromstring(expected_xml)
    assert actual.find(f".//{{{word.W}}}b") is not None
    assert actual.find(f".//{{{word.W}}}i") is not None
    assert actual.find(f".//{{{word.W}}}bookmarkStart").get(f"{{{word.W}}}name") == "finding"
    writes = [call for call in graph.calls if call[0] == "PUT"]
    assert len(writes) == 1
    assert writes[0][1] == (
        f"/v1.0/drives/{DESTINATION.drive_id}/items/{DESTINATION.item_id}/content"
    )
    assert writes[0][2]["If-Match"] == command.expected_etag
    assert writes[0][2]["Content-Type"] == word.DOCX_MIME
    assert all(call[2]["client-request-id"] == str(command.request_id) for call in graph.calls)
    assert auth.phases == ["read", "write", "readback"]
    put_index = events.index(("graph", "PUT"))
    assert events[put_index - 1] == ("authorize", "write")
    assert events[-1] == ("ledger", "verified")
    assert result.before_etag == '"before,1"'
    assert result.after_etag == '"after,2"'
    assert result.before_sha256 == hashlib.sha256(before).hexdigest()
    assert result.after_sha256 == hashlib.sha256(graph.body).hexdigest()
    assert (result.editor_tenant_id, result.editor_object_id) == (TENANT, EDITOR)
    assert result.graph_editor_id == str(EDITOR)
    assert result.destination == DESTINATION
    assert effects.prepared[0][1]["after_sha256"] == result.after_sha256
    assert effects.outcomes == [(command.request_id, "verified", result)]


@pytest.mark.parametrize("phase", ["read", "write"])
def test_authority_denial_has_no_write(phase):
    adapter, graph, auth, effects, _ = setup()
    auth.deny = phase
    before = graph.body
    with pytest.raises(word.WorkingReportError, match="not_authorized"):
        run(adapter, request())
    assert graph.body == before
    assert not any(call[0] == "PUT" for call in graph.calls)
    if phase == "read":
        assert not graph.calls
        assert not effects.ids


@pytest.mark.parametrize(
    "field,value",
    [
        ("case_id", uuid4()),
        ("case_version", 6),
        ("manager_id", uuid4()),
        ("request_id", uuid4()),
        ("request_digest", "wrong"),
        ("destination", replace(DESTINATION, item_id="original-evidence")),
    ],
)
@pytest.mark.parametrize("phase", ["read", "write"])
def test_stale_or_mismatched_trusted_grant_never_writes(field, value, phase):
    adapter, graph, auth, _, _ = setup()
    auth.alter = lambda grant, stage: replace(grant, **{field: value}) if stage == phase else grant
    with pytest.raises(word.WorkingReportError, match="authorization_context_mismatch"):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)
    if phase == "read":
        assert not graph.calls


def test_caller_request_is_not_a_trusted_grant():
    adapter, graph, auth, _, _ = setup()
    auth.alter = lambda grant, phase: request()
    with pytest.raises(word.WorkingReportError, match="authorization_context_mismatch"):
        run(adapter, request())
    assert not graph.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"expected_etag": ""},
        {"expected_etag": "*"},
        {"expected_etag": 'W/"weak"'},
        {"expected_etag": '"bad\r\nheader"'},
        {"case_id": "not-a-uuid"},
        {"request_id": UUID(int=0)},
        {"case_version": True},
        {"instruction": ""},
        {"edits": ()},
        {"edits": (word.RunTextEdit(-1, 0, "Pending review", "Pending", "New"),)},
        {"destination": replace(DESTINATION, site_id="https://attacker.invalid")},
        {"destination": replace(DESTINATION, drive_id="../drive")},
        {"destination": replace(DESTINATION, item_id="other-item")},
        {"destination": replace(DESTINATION, document_name="Taxpayer-upload.docx")},
    ],
)
def test_malformed_or_wrong_requested_destination_rejected_before_io(changes):
    adapter, graph, auth, effects, _ = setup()
    with pytest.raises(word.WorkingReportError):
        run(adapter, request(**changes))
    assert not graph.calls and not auth.phases and not effects.ids


@pytest.mark.parametrize(
    "field,value",
    [
        ("site_id", "not-a-site"),
        ("drive_id", "a/b"),
        ("item_id", "https://evil.invalid"),
        ("document_name", "Fraud.docm"),
    ],
)
def test_even_configured_identifiers_are_validated(field, value):
    adapter, graph, auth, effects, _ = setup()
    destination = replace(DESTINATION, **{field: value})
    adapter = word.WorkingReportAdapter(
        graph, destination=destination, authorize=auth, effects=effects
    )
    with pytest.raises(word.WorkingReportError):
        run(adapter, request(destination=destination))
    assert not graph.calls and not auth.phases


@pytest.mark.parametrize(
    "metadata",
    [
        {"id": "other-item"},
        {"name": "Upload.docx"},
        {"parentReference": {"driveId": "other-drive", "siteId": SITE}},
        {"parentReference": {"driveId": DESTINATION.drive_id, "siteId": "other-site"}},
        {"remoteItem": {}},
        {"deleted": {}},
        {"folder": {}},
        {"file": {"mimeType": "application/octet-stream"}},
        {"eTag": None},
    ],
)
def test_graph_metadata_must_match_configured_existing_report(metadata):
    adapter, graph, _, _, _ = setup()
    graph.metadata_changes = metadata
    with pytest.raises(word.WorkingReportError):
        run(adapter, request())
    assert [call[0] for call in graph.calls] == ["GET"]


def test_stale_expected_etag_prevents_even_content_read():
    adapter, graph, _, _, _ = setup()
    graph.etag = '"stale,2"'
    with pytest.raises(word.WorkingReportConflict, match="stale_expected_etag"):
        run(adapter, request())
    assert len(graph.calls) == 1


@pytest.mark.parametrize(
    "edit",
    [
        word.RunTextEdit(0, 0, "Wrong paragraph", "Pending", "New"),
        word.RunTextEdit(0, 0, "Pending review", "missing", "New"),
        word.RunTextEdit(1, 0, "Pending review", "Pending", "New"),
        word.RunTextEdit(0, 8, "Pending review", "Pending", "New"),
        word.RunTextEdit(0, 0, "Pending review", "Pending", " leading"),
        word.RunTextEdit(0, 0, "Pending review", "Pending", "line\nbreak"),
    ],
)
def test_nonmatching_and_unsupported_edits_leave_body_unchanged(edit):
    adapter, graph, _, _, _ = setup()
    before = graph.body
    with pytest.raises(word.WorkingReportError):
        run(adapter, request(edits=(edit,)))
    assert graph.body == before
    assert not any(call[0] == "PUT" for call in graph.calls)


@pytest.mark.parametrize(
    "document",
    [
        DOCUMENT.replace(b">Pending<", b">Pending Pending<"),
        DOCUMENT.replace(b"<w:t>Pending</w:t>", b"<w:t>Pen</w:t><w:t>ding</w:t>"),
        DOCUMENT.replace(b"<w:t>Pending", b"<w:tab/><w:t>Pending"),
        DOCUMENT.replace(b"<w:t>Pending", b'<w:fldChar w:fldCharType="begin"/><w:t>Pending'),
        DOCUMENT.replace(b"<w:r><w:rPr><w:b/>", b"<w:ins><w:r><w:rPr><w:b/>").replace(
            b"</w:t></w:r>", b"</w:t></w:r></w:ins>", 1
        ),
    ],
)
def test_complex_and_ambiguous_target_replacements_fail_closed(document):
    adapter, graph, _, _, _ = setup(body=package(document=document))
    expected = "Pending Pending review" if b"Pending Pending" in document else "Pending review"
    with pytest.raises(word.WorkingReportError):
        run(adapter, request(edits=(word.RunTextEdit(0, 0, expected, "Pending", "New"),)))
    assert not any(call[0] == "PUT" for call in graph.calls)


def test_multiple_edits_use_original_paragraph_and_preserve_distinct_runs():
    adapter, graph, _, _, _ = setup()
    edits = (
        word.RunTextEdit(0, 0, "Pending review", "Pending", "Confirmed"),
        word.RunTextEdit(0, 1, "Pending review", "review", "finding"),
    )
    run(adapter, request(edits=edits))
    assert members(graph.body)["word/document.xml"] == DOCUMENT.replace(
        b">Pending<", b">Confirmed<"
    ).replace(b"> review<", b"> finding<")


def test_quoted_greater_than_in_text_attribute_is_not_a_tag_boundary():
    document = DOCUMENT.replace(b"<w:t>Pending", b'<w:t w:unusual="a>b">Pending')
    adapter, graph, _, _, _ = setup(body=package(document=document))
    run(adapter, request())
    assert members(graph.body)["word/document.xml"] == document.replace(
        b">Pending<", b">Confirmed &amp; checked<"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"word/vbaProject.bin": b"macro"},
        {"_xmlsignatures/sig1.xml": b"<signature/>"},
        {"word/embeddings/object.bin": b"embedded"},
        {"customXml/item1.xml": b"<custom/>"},
        {"../escape.xml": b"<escape/>"},
        {"word/media/image.svg": b"<svg/>"},
    ],
)
def test_macros_signatures_embedded_and_unsupported_packages_rejected(extra):
    adapter, graph, _, _, _ = setup(body=package(extra=extra))
    with pytest.raises(word.WorkingReportError, match="unsupported_package_member"):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


@pytest.mark.parametrize(
    "payload",
    [
        b'<!DOCTYPE x [<!ENTITY leak SYSTEM "file:///synthetic-forbidden">]><x>&leak;</x>',
        b'<!DOCTYPE x SYSTEM "https://synthetic.invalid/forbidden"><x/>',
        b'<?xml-stylesheet href="https://synthetic.invalid/forbidden"?><x/>',
        "<x/>".encode("utf-16"),
    ],
)
def test_every_xml_member_is_parsed_without_entities_dtd_or_external_fetch(payload):
    adapter, graph, _, _, _ = setup(body=package(extra={"word/settings.xml": payload}))
    with pytest.raises(word.WorkingReportError):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


@pytest.mark.parametrize(
    "limit,value",
    [
        ("MAX_ARCHIVE_BYTES", 100),
        ("MAX_MEMBER_BYTES", 10),
        ("MAX_UNCOMPRESSED_BYTES", 50),
        ("MAX_MEMBERS", 3),
    ],
)
def test_archive_resource_bounds_fail_before_write(monkeypatch, limit, value):
    adapter, graph, _, _, _ = setup()
    monkeypatch.setattr(word, limit, value)
    with pytest.raises(word.WorkingReportError):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


def test_compression_bomb_rejected_without_write():
    adapter, graph, _, _, _ = setup(
        body=package(extra={"word/settings.xml": b"<x>" + b" " * 100_000 + b"</x>"})
    )
    with pytest.raises(word.WorkingReportError, match="unsupported_package_member"):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


def test_unknown_content_type_rejected():
    adapter, graph, _, _, _ = setup(
        body=package(
            types_suffix='<Override PartName="/word/styles.xml" '
            'ContentType="application/vnd.ms-word.document.macroEnabled.main+xml"/>'
        )
    )
    with pytest.raises(word.WorkingReportError, match="unsupported_content_type"):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


def test_external_template_relationship_rejected():
    parts = members(package())
    parts["word/_rels/document.xml.rels"] = (
        f'<Relationships xmlns="{word.REL}"><Relationship Id="template" '
        f'Type="{word.OFFICE_REL}attachedTemplate" TargetMode="External" '
        'Target="https://synthetic.invalid/template"/></Relationships>'
    ).encode()
    adapter, graph, _, _, _ = setup(body=zip_parts(parts))
    with pytest.raises(word.WorkingReportError, match="unsupported_relationship"):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


def test_http_412_is_explicit_conflict_not_success_or_retry():
    adapter, graph, _, effects, _ = setup()
    graph.put_status = 412
    before = graph.body
    with pytest.raises(word.WorkingReportConflict, match="write_precondition_failed"):
        run(adapter, request())
    assert graph.body == before
    assert len([call for call in graph.calls if call[0] == "PUT"]) == 1
    assert effects.outcomes[0][1:] == ("conflict", None)


@pytest.mark.parametrize(
    "failure",
    [
        "network",
        "cancelled",
        "server",
        "accepted",
        "redirect",
        "wrong_item",
        "wrong_body",
        "readback_revoked",
        "completion_ack",
        "all_acks",
    ],
)
def test_unknown_put_or_readback_outcome_is_uncertain_and_never_retried(failure):
    adapter, graph, auth, effects, _ = setup()
    command = request()
    if failure == "network":
        graph.put_error = httpx.ReadTimeout("synthetic uncertain transport")
    elif failure == "cancelled":
        graph.put_error = asyncio.CancelledError()
    elif failure in ("server", "accepted", "redirect"):
        graph.put_status = {"server": 503, "accepted": 202, "redirect": 302}[failure]
    elif failure == "wrong_item":
        graph.readback_metadata_changes = {"id": "other-item"}
    elif failure == "wrong_body":
        graph.readback = b"unverified"
    elif failure == "readback_revoked":
        auth.deny = "readback"
    elif failure == "completion_ack":
        effects.fail = "verified"
    else:
        effects.fail = "all_records"
    with pytest.raises(word.WorkingReportUncertain):
        run(adapter, command)
    assert len([call for call in graph.calls if call[0] == "PUT"]) == 1
    if failure != "all_acks":
        assert effects.outcomes[-1][1:] == ("uncertain", None)
    with pytest.raises(word.WorkingReportError, match="duplicate_request"):
        run(adapter, command)
    assert len([call for call in graph.calls if call[0] == "PUT"]) == 1


@pytest.mark.parametrize("stage", ["begin", "prepare"])
def test_missing_durable_acknowledgment_never_writes(stage):
    adapter, graph, _, effects, _ = setup()
    effects.fail = stage
    with pytest.raises(OSError, match="ledger offline"):
        run(adapter, request())
    assert not any(call[0] == "PUT" for call in graph.calls)


def test_completed_request_is_not_applied_twice():
    adapter, graph, _, effects, _ = setup()
    command = request()
    run(adapter, command)
    calls = len(graph.calls)
    with pytest.raises(word.WorkingReportError, match="duplicate_request"):
        run(adapter, command)
    assert len(graph.calls) == calls
    assert len(effects.outcomes) == 1


def test_authority_conflict_after_put_is_uncertain_not_a_rejected_write():
    adapter, graph, auth, effects, _ = setup()

    def stale_after_write(grant, phase):
        if phase == "readback":
            raise word.WorkingReportConflict("case_changed_after_write")
        return grant

    auth.alter = stale_after_write
    with pytest.raises(word.WorkingReportUncertain):
        run(adapter, request())
    assert graph.written
    assert effects.outcomes[-1][1:] == ("uncertain", None)


def test_content_redirect_is_not_followed():
    adapter, graph, _, _, _ = setup()
    graph.content_status = 302
    with pytest.raises(word.WorkingReportError, match="content_read_failed"):
        run(adapter, request())
    assert [call[0] for call in graph.calls] == ["GET", "GET"]
