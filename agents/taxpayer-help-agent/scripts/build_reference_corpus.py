"""Build the curated Pennsylvania reference corpus from the manifest.

Downloads each listed public page, extracts the main text (HTML) or keeps the PDF as-is,
writes the files to the git-ignored corpus directory, and records retrieval date and
SHA-256 in the manifest. Standard library only. Makes no Azure calls.

    python scripts/build_reference_corpus.py build     # fetch + extract + update manifest
    python scripts/build_reference_corpus.py verify    # compare corpus files to manifest hashes
"""

import hashlib
import json
import sys
import urllib.request
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data" / "pa-reference" / "manifest.json"
CORPUS = ROOT / "data" / "pa-reference" / "corpus"
USER_AGENT = "filewize-prototype-reference-builder/1.0 (educational; synthetic data only)"

_SKIP = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form", "button"}
_BLOCK = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "table"}


class _MainText(HTMLParser):
    """Collect text inside <main>, dropping navigation chrome."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._in_main = 0
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "main":
            self._in_main += 1
        if self._in_main and tag in _SKIP:
            self._skip += 1
        if self._in_main and not self._skip:
            if tag in {"h1", "h2", "h3", "h4"}:
                self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
            elif tag in _BLOCK:
                self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._in_main and tag in _SKIP and self._skip:
            self._skip -= 1
        if tag == "main" and self._in_main:
            self._in_main -= 1

    def handle_data(self, data: str) -> None:
        if self._in_main and not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.parts).splitlines()]
        out: list[str] = []
        for line in lines:
            if line or (out and out[-1]):
                out.append(line)
        return "\n".join(out).strip() + "\n"


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    CORPUS.mkdir(parents=True, exist_ok=True)
    failures = 0
    for doc in manifest["documents"]:
        try:
            raw = _download(doc["source_url"])
            if doc["format"] == "html":
                parser = _MainText()
                parser.feed(raw.decode("utf-8", errors="replace"))
                body = (
                    f"# {doc['title']}\nSource: {doc['source_url']}\n"
                    f"Retrieved: {datetime.now(UTC).date().isoformat()}\n\n{parser.text()}"
                ).encode()
                if len(body) < 1500:
                    raise ValueError("extracted text is implausibly short")
            else:
                body = raw
            (CORPUS / doc["file"]).write_bytes(body)
            doc["retrieved_on"] = datetime.now(UTC).date().isoformat()
            doc["sha256"] = _sha256(body)
            doc["bytes"] = len(body)
            print(f"ok    {doc['file']} ({len(body)} bytes)")
        except (OSError, ValueError) as error:  # report every failure, keep going
            failures += 1
            print(f"FAIL  {doc['file']}: {type(error).__name__}: {error}")
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return 1 if failures else 0


def verify() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    problems = 0
    for doc in manifest["documents"]:
        path = CORPUS / doc["file"]
        if not path.is_file():
            print(f"MISSING {doc['file']}")
            problems += 1
        elif _sha256(path.read_bytes()) != doc.get("sha256"):
            print(f"CHANGED {doc['file']}")
            problems += 1
        else:
            print(f"ok      {doc['file']}")
    return 1 if problems else 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in {"build", "verify"}:
        sys.exit(__doc__)
    sys.exit(build() if command == "build" else verify())
