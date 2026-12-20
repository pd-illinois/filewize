# Filewize v2

Filewize is an **educational prototype** that shows how AI agents, deterministic backend policy and
human examiners can work together to catch identity-theft tax-refund fraud while keeping unnecessary
holds on legitimate taxpayers to a minimum. It runs on Azure (Container Apps, Service Bus, PostgreSQL,
Azure Functions, Microsoft Foundry hosted agents) and is deployable into your own tenant with the
Azure Developer CLI (`azd`).

It demonstrates:

- A taxpayer portal for submitting a (synthetic) return and completing identity verification.
- An examiner Workbench (web and Microsoft Teams) for reviewing flagged cases and recording decisions.
- Four advisory agents - **Fraud**, **Verification**, **Taxpayer Help** and **Examiner Assistant** -
  that talk to the backend only through authenticated queues and typed contracts.
- A deterministic policy engine that is the only thing allowed to change case or hold state.
- An optional Azure Machine Learning workspace for public-data EDA and fraud / document-tampering models.

The default scope is a fictional Pennsylvania-style personal income tax scenario. Jurisdiction rules,
document types and policy thresholds are configuration and sample data, not legal or tax advice.

```mermaid
flowchart LR
    T([Taxpayer]) --> P[Taxpayer portal]
    P --> API[Case API and policy engine]
    API <--> Q{{Service Bus queues}}
    Q <--> A[Foundry hosted agents]
    A --> M[Scoring and tamper-check tools]
    API --> DB[(PostgreSQL)]
    API --> S[(Protected blob storage)]
    E([Examiner]) --> W[Examiner Workbench / Teams]
    W --> API
```

## Safety and sample-data statement

- **Educational prototype.** It is not a production tax system and has not been security-assessed for
  real taxpayer data.
- **Synthetic data only.** Never upload, store or process real taxpayer information, Federal Tax
  Information, real SSNs/ITINs, real driver licences or other real identity documents. All sample
  people, employers, identifiers and documents are fictional and are labelled as such.
- **Advisory agents.** Agents summarise, score and recommend. They cannot release a hold, deny a
  refund, approve a payment or establish identity on their own.
- **No automated release or denial of refunds.** A hold is released only by a deterministic backend
  policy plus an explicit, audited examiner approval. A failed or unavailable digital check routes to
  pending / assisted review; it is never treated as proof of fraud.
- A model score is a risk signal, not a finding of fraud, and is not a calibrated real-world probability.

## Prerequisites

| Need | Notes |
| --- | --- |
| Azure subscription | Permission to create resource groups and role assignments (Owner, or Contributor plus User Access Administrator). |
| Model quota | A Foundry model deployment (default `gpt-4.1`, `GlobalStandard`, capacity 10). Check quota and regional availability for your region first; change `FILEWIZE_MODEL_*` if needed. |
| Entra ID rights | Permission to create app registrations; a Cloud Application Administrator (or similar) to grant admin consent. |
| Microsoft Teams | Only for the Teams Examiner Assistant: a Teams admin to approve the custom app. |
| Hosted agents | Foundry **hosted agents are a preview** feature and need `azd` 1.32.0 or later plus `azd extension install azure.ai.agents`. |
| Tools | [Azure Developer CLI](https://aka.ms/azd), Azure CLI with the `containerapp` extension, PowerShell 7 (`pwsh`), Git. For local development also Python 3.13, Node.js 24 and `uv`. |

## Clone and set up

```powershell
git clone https://github.com/pd-illinois/filewize.git
cd filewize
```

If you forked the repository, clone your fork instead.

## Deploy to Azure

```powershell
azd auth login
az login
azd env new <environment-name>            # e.g. fw-dev
azd env set AZURE_LOCATION <region>       # e.g. eastus2
azd provision
azd deploy
```

Optional `azd env set` values (all have defaults) are listed in [`infra/main.parameters.json`](infra/main.parameters.json):
`FILEWIZE_PREFIX`, `FILEWIZE_FOUNDRY_LOCATION`, `FILEWIZE_MODEL_NAME`, `FILEWIZE_MODEL_VERSION`,
`FILEWIZE_MODEL_SKU`, `FILEWIZE_MODEL_CAPACITY`, `FILEWIZE_POSTGRES_CLIENT_IPS_JSON` (for example
`["203.0.113.4"]` to reach PostgreSQL from your workstation) and `FILEWIZE_DEPLOY_ML` (`true` adds the
Azure Machine Learning workspace).

What happens:

1. **`azd provision`** runs the `preprovision` hook ([`scripts/deploy/entra-apps.ps1`](scripts/deploy/entra-apps.ps1)),
   which creates the four Entra app registrations from [`infra/entra`](infra/entra), then deploys
   [`infra/main.bicep`](infra/main.bicep) at subscription scope. The first pass creates every resource, with
   the container apps on a stopped placeholder image.
2. **`azd deploy`** runs the `predeploy` hook ([`scripts/deploy/build-images.ps1`](scripts/deploy/build-images.ps1)),
   which builds the portal, backend (dispatcher, workers, consumers, jobs) and Workbench images in Azure
   Container Registry, records their digests (`FILEWIZE_*_IMAGE`) and re-runs `azd provision` so the
   apps switch to the real, digest-pinned images. The `postdeploy` hook then registers SPA redirect URIs,
   runs the database role/grant jobs in order, and zip-deploys the Functions workflow package.

> The deployment hooks and the Bicep entry point have been compiled and linted, but a full end-to-end
> deployment into a fresh tenant has not yet been validated. Expect to troubleshoot, and please open
> an issue with what you find.

### Post-provision steps

Some steps cannot be scripted:

1. **Grant admin consent** for the portal and Workbench SPAs if the hook could not (Entra admin center >
   App registrations > API permissions).
2. **Assign app roles.** In Enterprise applications > `filewize-v2-local-api` > Users and groups, assign
   `Taxpayer` and `Examiner` to your demo users. Assign `Examiner` on `filewize-v2-workforce-api` too.
   Use test users only.
3. **Deploy the hosted agents (preview).** Set the agent values the script lists
   (`FILEWIZE_BINDING_FACTORY`, `FILEWIZE_NOTIFICATION_SENDER`, `FILEWIZE_FRAUD_TOOLBOX_ENDPOINT`, ...; see
   [`agents/azure.yaml`](agents/azure.yaml)) with `azd env set`, then run
   `pwsh scripts/deploy/deploy-agents.ps1`.
4. **Record agent identities.** After the agents deploy, copy each agent's workload identity (principal id
   shown in the Foundry portal) into the environment and provision again so Service Bus and Foundry roles
   are granted:

   ```powershell
   azd env set FILEWIZE_AGENT_WORKLOADS_JSON '{"FraudScoring":"<id>","Verification":"<id>","TaxpayerHelp":"<id>","ExaminerAssistant":"<id>"}'
   azd provision
   azd deploy
   ```
5. **Teams app (optional).** `python tools/package-teams-app.py --fqdn <examiner-host> --teams-app-id <workforce SPA client id> --api-app-id <workforce API client id>`
   writes a package under `.local/`; upload it to Teams and have an admin approve it.
6. **Optional MCP tool servers.** The Fraud and Verification tool servers need scoring endpoints from an
   Azure ML deployment (`infra/azureml`, `ml/`); see [`ml/README.md`](ml/README.md). They are skipped until you
   supply the `fraudScoringEndpointUrl`, `mcpAudience` and `mcpCallerObjectIdsJson` parameters of
   `infra/main.bicep` (add them to `infra/main.parameters.json`).
7. **Face liveness (optional).** The liveness SDK is gated; request access, then run
   `node tools/fetch-face-sdk.mjs`. Without it the portal falls back to the assisted route.

Open the portal URL printed by `azd env get-values` (`FILEWIZE_PORTAL_ORIGIN`) and sign in as a test user.

## Run locally and test

```powershell
python -m venv .venv ; .\.venv\Scripts\Activate.ps1   # Python 3.13
pip install -e ".[dev]"
npm ci

ruff check backend ; ruff format --check backend
npm run test:postgres        # backend tests against an embedded PostgreSQL
npm run build ; npm test     # portal and Workbench
cd agents ; pip install -e ".[dev]" ; pytest    # agent unit tests
```

`tools/start-demo.ps1` starts an all-local demo (embedded PostgreSQL, API, portal) on Windows; it still signs
in through Entra, so run it after `azd provision` with the azd environment loaded. Copy `.env.example`
and `apps/portal/.env.example` and fill them from `azd env get-values`; never commit real values.

## Generating sample documents

Sample documents are generated on demand and never committed. The generator builds three fictional
intake PDFs (a W-2 style form and supporting pages, all marked DEMO / not an ID):

```powershell
pip install pymupdf pillow
# Download the public IRS W-2 form named in SOURCE_URL inside the script, then:
python ml/data_sources/build_watson_upload_samples.py --w2-template <w2.pdf> `
  --output .local/samples --manifest .local/samples/manifest.json --review .local/samples/review
```

Output lands in the git-ignored `.local/` folder. Do not use real documents with this project.

## Cost and teardown

The deployment creates billable resources (PostgreSQL Flexible Server, Container Apps environment,
Service Bus, Foundry and model deployment, Document Intelligence, Container Registry, Log Analytics;
Azure ML only if enabled). Use a dev/test subscription and delete it when done:

```powershell
azd down --purge
```

`azd down --purge` also purges soft-deleted Cognitive Services accounts. Entra app registrations and the
hosted agents are not part of the resource group: delete the four `filewize-v2-*` app registrations and the
agents manually, and remove the nested `<env>-agents` azd environment under `agents/.azure`.

## Azure architecture

```mermaid
flowchart TB
    U([Users]) --> PORTAL[Container App: portal and API]
    U --> WB[Container App: Workbench]
    PORTAL --> PG[(PostgreSQL Flexible Server)]
    PORTAL --> BLOB[(Protected Blob Storage)]
    PORTAL --> DI[Document Intelligence]
    PORTAL --> SB{{Service Bus}}
    WB --> PG
    WB --> BLOB
    SB --> DISP[Container App: dispatcher]
    SB --> WRK[Container Apps: exchange, publisher, supervisor]
    SB --> FN[Function App: workflow]
    DISP --> FDRY[Foundry project: hosted agents + model]
    FDRY --> MCP[Fraud and Verification tool servers]
    MCP --> AML[Azure ML endpoints]
    ACR[Container Registry] -.images.-> PORTAL
    LOG[Log Analytics and App Insights] -.telemetry.-> DISP
```

- **Identity:** every component uses its own user-assigned managed identity with least-privilege roles.
  Storage and Service Bus have shared keys / SAS disabled; PostgreSQL is Entra-only (no passwords).
- **Data boundary:** raw ID images live in protected blob containers; agents receive only minimal result
  metadata. Case state in PostgreSQL is authoritative.
- **Networking:** the default deployment uses public endpoints with identity-based access so it works in
  any subscription. Private-network variants (VNet, private endpoints, scheduler) are kept as an optional
  alternative in [`infra/optional/private-network`](infra/optional/private-network) and are not wired into
  `main.bicep`.
- **Governance:** if your tenant policy denies public network access on storage, set
  `FILEWIZE_ENABLE_POLICY_EXEMPTIONS=true` and `FILEWIZE_POLICY_ASSIGNMENT_ID=<assignment id>` to create
  scoped exemptions (off by default), or use the private-network variant.
- **Naming:** resources derive from `FILEWIZE_PREFIX` (3-6 characters) and a hash of subscription and
  environment name, so deployments do not collide.

## Agent architecture

Agents never call the database or storage directly. Each runs as a Foundry hosted agent with its own
workload identity, receives requests from a dedicated Service Bus queue and replies on another.

```mermaid
flowchart LR
    CASE[Case API and policy engine] --> DSP[Dispatcher]
    DSP -- fraud requests --> FRA[Fraud agent]
    DSP -- verification requests --> VER[Verification agent]
    FRA --> FMCP[Fraud scoring tool]
    VER --> VMCP[Document tamper-check tool]
    FRA -- risk indicators --> CASE
    VER -- advisory result --> CASE
    TXP([Taxpayer]) --> HLP[Taxpayer Help agent]
    HLP -- read-only status --> CASE
    EXM([Examiner]) --> ASST[Examiner Assistant agent]
    ASST -- evidence package --> CASE
    CASE -- release review --> EXM
    EXM -- approve or decline --> CASE
```

| Agent | Scope | Cannot |
| --- | --- | --- |
| **Fraud** | Calls the fraud-scoring tool, explains risk indicators, requests verification when policy says so. | Decide guilt, deny a refund or release a hold. |
| **Verification** | Guides document submission and the return-specific challenge, calls the tamper-check tool, summarises status, escalates to an examiner. | Independently establish identity or release a hold. |
| **Taxpayer Help** | Read-only answers about the taxpayer's own case status and next steps. | Change a case, see other taxpayers' data, give tax advice. |
| **Examiner Assistant** | In a private chat with the assigned examiner, assembles an evidence package and an advisory recommendation. | Record a decision, approve a release or pay a refund. |

Boundaries and hand-offs:

- **Queues:** `fraud-authority-*`, `fraud-hired-authority-*`, `verification-authority-*`, `taxpayer-help-*` and
  `examiner-assistant-*` request/reply pairs carry agent traffic; `case-commands`, `case-results` and
  `examiner-decisions` carry case traffic. Each agent identity may only send/receive on its own queues.
- **Exchange:** the exchange worker is the only writer of agent output into the case; it validates schemas
  from [`contracts/`](contracts) before anything is persisted.
- **Hand-offs:** Fraud result -> policy -> (verification required?) -> Verification -> policy -> examiner
  review if incomplete, inconsistent or suspicious. Hold release requires the examiner's authenticated
  approval and writes an audit event; policy fails closed.
- **LLM vs. rules:** agent text is never trusted as a status, score, approval or identity claim.

## Troubleshooting

- **Egress proxy re-signs TLS.** Corporate or lab proxies that re-sign TLS break Azure SDK calls from the
  hosted agents and containers. The agents load the system CA store (`tls_trust.py`); if your proxy uses a
  private CA, make it available to the runtime image's system trust store.
- **AMQP over WebSocket 443.** Service Bus traffic from agents uses AMQP over WebSocket on port 443
  because outbound 5671 is often blocked. If a hosted agent cannot connect, check that 443 to
  `*.servicebus.windows.net` is allowed.
- **PostgreSQL stops by itself.** Some organizations run governance automation that stops idle PostgreSQL
  Flexible Servers. If the app returns database errors, start the server
  (`az postgres flexible-server start`) and re-run the database jobs.
- **`azd deploy` finds no services.** This is expected; deployment is done by the hooks in `azure.yaml`.
- **Provision fails on model quota or region.** Pick another region (`FILEWIZE_FOUNDRY_LOCATION`) or model.
- **Bootstrap job fails.** Read its logs in Log Analytics, confirm PostgreSQL is running and that your
  workstation IP/Azure services are allowed, then re-run `pwsh scripts/deploy/run-db-jobs.ps1`.
- **Public npm / PyPI.** Lock files point at public registries; set your own mirror if you need one.

## Repository layout

| Path | Contents |
| --- | --- |
| `backend/` | FastAPI case API, policy engine, migrations, cloud workers and CLI (`filewize`). |
| `apps/portal`, `apps/examiner` | React taxpayer portal and examiner Workbench. |
| `agents/` | Hosted-agent runtime package, agent projects and `azure.yaml` for the Foundry agents. |
| `services/` | Dockerfiles for the portal, backend, Workbench and Functions workflow. |
| `infra/` | Bicep (`main.bicep` entry point), Entra app manifests, AML endpoint specs. |
| `ml/` | Public-data EDA and model components; see [`ml/README.md`](ml/README.md). |
| `scripts/deploy/` | azd hooks and post-provision helpers. |
| `contracts/` | JSON Schema / OpenAPI contracts shared by services. |

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Do not file issues containing real
personal or tax data. Licensed under the [MIT License](LICENSE).
