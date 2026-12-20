from types import SimpleNamespace

import pytest

from agent.guard import contains_tax_identifier
from agent.toolbox import APPROVED_TOOLS, INSTRUCTIONS, Settings, validate_tools

PROJECT = "https://acct.services.ai.azure.com/api/projects/proj"
TOOLBOX = PROJECT + "/toolboxes/pa-tax/mcp?api-version=v1"


def _env(monkeypatch, toolbox=TOOLBOX, project=PROJECT):
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", project)
    monkeypatch.setenv("AZURE_AI_MODEL_DEPLOYMENT_NAME", "model")
    monkeypatch.setenv("TOOLBOX_ENDPOINT", toolbox)


def test_settings_accept_same_project_toolbox(monkeypatch):
    _env(monkeypatch)
    assert Settings.from_env().toolbox_endpoint == TOOLBOX


@pytest.mark.parametrize(
    "toolbox",
    [
        "https://evil.example.com/api/projects/proj/toolboxes/pa-tax/mcp?api-version=v1",
        "http://acct.services.ai.azure.com/api/projects/proj/toolboxes/pa-tax/mcp?api-version=v1",
        PROJECT + "/toolboxes/pa-tax/mcp",
        PROJECT + "/toolboxes/pa-tax/mcp?api-version=v1#frag",
        PROJECT + "/other/pa-tax/mcp?api-version=v1",
        "https://acct.services.ai.azure.com/api/projects/other/toolboxes/pa-tax/mcp?api-version=v1",
    ],
)
def test_settings_reject_unsafe_toolbox(monkeypatch, toolbox):
    _env(monkeypatch, toolbox=toolbox)
    with pytest.raises(ValueError):
        Settings.from_env()


def test_settings_require_all_variables(monkeypatch):
    _env(monkeypatch)
    monkeypatch.delenv("TOOLBOX_ENDPOINT")
    with pytest.raises(ValueError, match="TOOLBOX_ENDPOINT"):
        Settings.from_env()


class _Session:
    def __init__(self, tools):
        self._tools = tools

    async def list_tools(self, params=None):
        return SimpleNamespace(tools=self._tools, nextCursor=None)


def _tool(name, meta=None):
    return SimpleNamespace(name=name, meta=meta)


async def test_validate_tools_accepts_allowlist():
    names = await validate_tools(_Session([_tool(n) for n in APPROVED_TOOLS]))
    assert names == sorted(APPROVED_TOOLS)


async def test_validate_tools_rejects_unlisted_tool():
    tools = [_tool(n) for n in APPROVED_TOOLS] + [_tool("send_mail")]
    with pytest.raises(ValueError, match="allowlist"):
        await validate_tools(_Session(tools))


async def test_validate_tools_rejects_approval_flow():
    meta = {"tool_configuration": {"require_approval": "always"}}
    with pytest.raises(ValueError, match="approval"):
        await validate_tools(_Session([_tool(n, meta) for n in APPROVED_TOOLS]))


async def test_validate_tools_fails_when_required_tool_missing():
    with pytest.raises(ValueError, match="missing"):
        await validate_tools(_Session([]))


async def test_validate_tools_rejects_duplicates():
    name = next(iter(APPROVED_TOOLS))
    with pytest.raises(ValueError, match="more than once"):
        await validate_tools(_Session([_tool(name), _tool(name)]))


@pytest.mark.parametrize(
    "text", ["my ssn is 123-45-6789", "123 45 6789", "id 123456789 please", "ITIN 912-70-1234"]
)
def test_guard_blocks_tax_identifiers(text):
    assert contains_tax_identifier(text)


@pytest.mark.parametrize(
    "text",
    ["What is the PA personal income tax rate?", "Due 04/15/2026", "call 215-555-0100 about 2024"],
)
def test_guard_allows_ordinary_questions(text):
    assert not contains_tax_identifier(text)


def test_instructions_do_not_claim_unavailable_capabilities():
    lowered = INSTRUCTIONS.lower()
    assert "cannot look up an individual" in lowered
    assert "not tax or legal advice" in lowered
    assert "never suggest that a return" in lowered
