# Filewize TaxPayer Help Agent

A separate hosted Autopilot (Activity protocol, Agent Framework, Foundry Toolbox) modeled on the
[foundry-toolbox sample](https://github.com/microsoft-foundry/foundry-samples/tree/main/samples/python/autopilot-agents/foundry-toolbox).
It lives in its own folder with its own pinned `requirements.txt` so the sample's newer
dependency set never touches the Fraud, Verification or Examiner services.

## Current scope (Phase A scaffold, Phase C status tools)

- Answers general Pennsylvania tax questions from a read-only toolbox tool,
  `file_search` (toolbox `pa-tax-help`), with citations and a "not tax advice" disclaimer.
  If the toolbox is unavailable the agent fails closed and replies that it cannot answer.
- Refuses SSN/ITIN-like input before any model or tool call; logs never contain message text.
- Phase C: in a **personal (1:1) Teams chat only**, exposes three per-turn tools bound to the
  authenticated sender (`get_claim_status`, `get_verification_request`, `ask_examiner`). The
  model only picks an optional claim reference or an inquiry category; it never supplies the
  taxpayer identity, a case ID or free text, and never sees fraud indicators. Tools call the
  backend through `agent/gateway.py` (Service Bus request queue plus session-enabled reply
  queue, managed identity, strict reply validation). Without the `FILEWIZE_SERVICEBUS_NAMESPACE`,
  `FILEWIZE_HELP_REQUEST_QUEUE` and `FILEWIZE_HELP_REPLY_QUEUE` settings, or in group chats and
  channels, the status tools are absent and the agent says so instead of guessing.
- `agent/help_contract.py` is a byte-identical copy of `agents/filewize_agents/help_contract.py`
  (a test enforces this). The backend side is `backend/filewize/help_service.py`.
- Never calls the Fraud or Verification agents directly; coordination goes through the
  authenticated case exchange. Escalation target is the examiner (Sherlock Holmes), configured at
  hire time.

## Phase B: curated Pennsylvania reference corpus

`data/pa-reference/manifest.json` lists the public pa.gov documents the agent may answer from
(2025 PA-40 instructions, Personal Income Tax guide pages, Tax Forgiveness, and a refund-scam
alert). The text itself is third-party content and is **not committed**: rebuild it locally.

```powershell
.venv\Scripts\python.exe scripts\build_reference_corpus.py build    # fetch, extract, record sha256
.venv\Scripts\python.exe scripts\build_reference_corpus.py verify
```

Caveats:
- pa.gov states no explicit reuse licence; the manifest marks permitted use as **UNVERIFIED**.
- The department's ID-validation page is deliberately excluded: it describes a knowledge-based
  quiz, which this project does not accept as identity proof.
- Answers are tax-year specific (2025 instructions); the agent must cite sources.
- `toolbox.yaml.template` shows the `file_search` toolbox shape. In the `filewize-tax-defense`
  project, the corpus is in vector store `pa-tax-reference` and the toolbox is `pa-tax-help`
  (version 1). Set `TOOLBOX_ENDPOINT` to
  `<project endpoint>/toolboxes/pa-tax-help/mcp?api-version=v1`. After corpus changes, create a
  new vector store and recreate the toolbox.

## Local checks

```powershell
uv venv --python 3.13 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt pytest pytest-asyncio ruff pyyaml
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m ruff check .
```

Nothing here is deployed or hired. Deployment (`azd deploy`, `azd ai agent publish`), admin
approval and hiring in Teams each need explicit approval.
