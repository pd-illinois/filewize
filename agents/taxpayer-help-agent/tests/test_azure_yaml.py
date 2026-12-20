import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SERVICE = "filewize-taxpayer-help-agent"


def _service():
    project = yaml.safe_load((ROOT.parent / "azure.yaml").read_text(encoding="utf-8"))
    return project["services"][SERVICE]


def test_azure_service_is_separate_and_consistent():
    service = _service()
    assert service["project"] == "./taxpayer-help-agent"
    assert (ROOT / service["codeConfiguration"]["entryPoint"]).is_file()
    assert [p["protocol"] for p in service["protocols"]] == ["activity", "invocations"]
    assert "TOOLBOX_ENDPOINT" in service["env"]
    custom = {k for k in service["env"] if k.startswith("FOUNDRY_")}
    assert custom <= {"FOUNDRY_AGENT365_TRACING_ENABLED"}
    assert service["env"]["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "false"


def test_existing_fraud_service_untouched_by_help_agent():
    project = yaml.safe_load((ROOT.parent / "azure.yaml").read_text(encoding="utf-8"))
    fraud = project["services"]["filewize-fraud-scoring"]
    assert fraud["project"] == "."
    assert fraud["codeConfiguration"]["entryPoint"] == "fraud_scoring.py"


def test_no_secrets_or_real_identifiers_in_sources():
    pattern = re.compile(r"(AccountKey=|SharedAccessKey|sk-[A-Za-z0-9]{20,}|\b\d{3}-\d{2}-\d{4}\b)")
    for path in [*ROOT.glob("agent/*.py"), ROOT / "main.py", ROOT / "README.md"]:
        assert not pattern.search(path.read_text(encoding="utf-8")), path
