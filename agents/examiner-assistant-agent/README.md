# Filewize Examiner Assistant (hosted agent)

Advisory Autopilot for the assigned examiner. In a **private Teams chat** it asks the
backend for an evidence package, explains it, gives an advisory recommendation, and
replies with a link to the examiner workbench. **The examiner records the decision in
the workbench under their own sign-in.** This agent has no decision, release or
status-write tool.

Synthetic data only. Not tax or legal advice; no real taxpayer information.

## Boundaries

- Tools: `get_evidence_package`, `build_evidence_package`, `get_decision_status` (each
  requires a claim reference such as `FW-2026-E467DCC8`).
- All tools go through the authenticated Service Bus exchange
  (`backend/filewize/examiner_exchange.py`). The backend requires a fresh roster
  examiner who is assigned to the claim, and assembles the package server-side.
- A failed or unavailable digital verification route is not treated as fraud.
- Tool failures return content-free statuses; the agent never invents a package.
- Private 1:1 chat only. No group/channel handling and no `/invocations` route.

## Contract

`agent/examiner_contract.py` is a byte-identical copy of
`agents/filewize_agents/examiner_contract.py`; a test enforces this. Edit the source and
copy it.

## Configuration

| Variable | Purpose |
|---|---|
| `FOUNDRY_PROJECT_ENDPOINT`, `AZURE_AI_MODEL_DEPLOYMENT_NAME` | model |
| `FILEWIZE_SERVICEBUS_NAMESPACE` | Service Bus namespace (`*.servicebus.windows.net`) |
| `FILEWIZE_EXAMINER_REQUEST_QUEUE`, `FILEWIZE_EXAMINER_REPLY_QUEUE` | exchange queues (must differ) |
| `FILEWIZE_AUTHORITY_CLIENT_ID` | optional user-assigned identity |

Without the Service Bus settings the agent answers only with a private-chat notice.

## Develop

```powershell
uv venv --python 3.13 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt pytest pytest-asyncio ruff pyyaml
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check .
```

## Deploy

Deployed through the Foundry hosted-agent flow. To redeploy, run a **scoped**
`azd deploy filewize-examiner-assistant` from `agents/`, then
`azd ai agent publish filewize-examiner-assistant` if the template changed. Never run an
unscoped `azd deploy` from `agents/`.
