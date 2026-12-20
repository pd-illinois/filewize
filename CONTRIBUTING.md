# Contributing

Thanks for your interest in Filewize. This is an educational prototype; contributions that
improve clarity, safety, reproducibility and tests are welcome.

## Ground rules

- Read [AGENTS.md](AGENTS.md): it states the safety, data and architecture rules that apply
  to every change (synthetic data only, deterministic policy decisions, no automated release
  or denial of refunds).
- Never commit real taxpayer data, identity documents, images of licences, credentials or
  environment-specific identifiers (subscription, tenant, domain names). Use `.env.example`
  and azd environment values instead.
- Changes go through a pull request into `main`; direct pushes are not allowed.
- Keep changes small and include tests for new behaviour.

## Local checks

```powershell
# Python (backend + hosted-agent package)
python -m venv .venv
python -m pip --python .venv\Scripts\python.exe install -r requirements.lock
python -m pip --python .venv\Scripts\python.exe install --no-deps -e .
.venv\Scripts\ruff.exe check backend
.venv\Scripts\ruff.exe format --check backend

# Node: UIs and Postgres-backed backend tests (embedded Postgres, no install needed)
npm ci
npm run test:postgres
npm run build
npm test

# Infrastructure
az bicep build --file infra/main.bicep
```

CI runs the same checks (`.github/workflows/verify.yml`). It never touches a live Azure
subscription.
