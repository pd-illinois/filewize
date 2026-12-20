"""Offline checks for the curated reference manifest and the HTML extractor."""

import importlib.util
import json
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / "data" / "pa-reference" / "manifest.json").read_text("utf-8"))

_spec = importlib.util.spec_from_file_location(
    "build_reference_corpus", ROOT / "scripts" / "build_reference_corpus.py"
)
corpus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(corpus)


def test_documents_are_https_pa_gov_with_unique_files():
    docs = MANIFEST["documents"]
    assert docs
    assert len({d["file"] for d in docs}) == len(docs)
    for d in docs:
        url = urlparse(d["source_url"])
        assert url.scheme == "https"
        assert url.hostname == "www.pa.gov"
        assert d["title"] and d["topics"]
        assert d["format"] in {"html", "pdf"}


def test_recorded_hashes_look_valid_when_present():
    for d in MANIFEST["documents"]:
        assert len(d["sha256"]) == 64
        int(d["sha256"], 16)
        assert d["bytes"] > 0


def test_excluded_sources_are_not_listed_as_documents():
    included = {d["source_url"] for d in MANIFEST["documents"]}
    for ex in MANIFEST["excluded_sources"]:
        assert ex["source_url"] not in included
        assert ex["reason"]


def test_licence_status_is_disclosed():
    assert "UNVERIFIED" in MANIFEST["permitted_use_note"]


def test_extractor_keeps_main_text_and_drops_chrome():
    html = (
        "<html><nav>Menu links</nav><main><h1>Title</h1><p>Rate is 3.07 percent.</p>"
        "<script>evil()</script><footer>Footer</footer></main><footer>Site</footer></html>"
    )
    parser = corpus._MainText()
    parser.feed(html)
    text = parser.text()
    assert "# Title" in text
    assert "3.07 percent" in text
    for dropped in ("Menu links", "evil", "Footer", "Site"):
        assert dropped not in text


def test_corpus_does_not_contain_ssn_like_values():
    corpus_dir = ROOT / "data" / "pa-reference" / "corpus"
    if not corpus_dir.exists():
        pytest.skip("corpus not built")
    import re

    pattern = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
    for path in corpus_dir.glob("*.txt"):
        assert not pattern.search(path.read_text("utf-8")), path.name
