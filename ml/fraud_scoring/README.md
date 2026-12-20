# Fraud Scoring ML Workspace

This is the isolated research and training workspace for the existing Filewize
Fraud Scoring workflow. It does not create or replace a Foundry agent. The
eventual runtime integration belongs behind the existing protected backend
authority/tool path; endpoint credentials must never be exposed to the model.

## Layout

- `data/raw/`: locally acquired source data, including IEEE-CIS; never commit.
- `data/processed/`: locally prepared datasets; never commit.
- `data/synthetic/`: generated tax-return datasets and reports; never commit.
- `data/samples/`: reserved for small, reviewed, synthetic-only fixtures.
- `scripts/`: dataset acquisition, generation, inspection, and validation entry
  points.
- `src/fraud_scoring/features/`: shared versioned feature schema and
  transformations.
- `src/fraud_scoring/training/`: local and Azure ML training workflows.
- `src/fraud_scoring/inference/`: local model loading and inference.
- `tests/`: focused data, feature, model, and inference tests.
- `configs/`: feature and scoring policy configuration.
- `infrastructure/azureml/`: Azure ML environment, job, endpoint, and deployment
  definitions. Definitions do not provision resources.
- `notebooks/`: optional, reproducible exploration.
- `docs/`: not shipped in this public repository; the model, feature and deployment notes
  are summarised in this README.

IEEE-CIS is a separate financial-transaction benchmark, not tax-return training
data. The synthetic tax dataset is an educational scenario dataset and cannot
establish real-world fraud prevalence, calibrated probabilities, or production
performance. No dataset download, model training, Azure resource creation, or
endpoint deployment is performed by this scaffold.

## Synthetic tax scenarios

After syncing the ML environment, generate the default 100,000 synthetic
returns and quality report from the repository root:

```powershell
uv run --project ml/fraud_scoring python -m ml.fraud_scoring.scripts.generate_synthetic_tax_data
uv run --project ml/fraud_scoring python -m ml.fraud_scoring.scripts.validate_dataset
```

Use `--rows`, `--fraud-fraction`, `--seed`, and `--output-dir` to change the
demo configuration. Existing output files are never overwritten. Generated
CSV, Parquet, grouping metadata, and the quality report are local-only under
`data/synthetic/` by default. Scenario and group metadata are separate from
the dataset and must not be used as predictors; limitations are described in the
generator and validator output. The Phase 4
versioned model-input contract is defined in
`src/fraud_scoring/features/feature_schema.py`, with its reviewable YAML mirror
in `configs/feature_config.yaml`. Training and inference use the same
point-in-time transform; labels, scenario names, and taxpayer/device group IDs
are excluded from model features.

## Training and evaluation

Phase 5 includes a locally validated reference model workflow and a guarded
Azure ML AutoML submission path. After generating the synthetic dataset, run:

```powershell
uv run --project ml/fraud_scoring python -m ml.fraud_scoring.scripts.train_local_model
```

Outputs, including leakage-aware train/validation/test MLTables, the model,
threshold, evaluation report, feature importance, and model card, are written
under `outputs/phase5_local/` and are ignored by Git. The generated model card
describes split rules and
interpretation limits. Azure AutoML is dry-run by default; submitting compute,
uploading split data, or registering a model each requires an explicit command
flag. No Azure run or model registration is performed by local training.

Phase 6 adds a strictly validated probability scorer, pinned Azure ML endpoint
and deployment definitions, and an opt-in local-vs-online parity command.
These are configuration and local checks only: no endpoint is deployed.
Deployment and live endpoint calls require separate explicit approval. The
definitions under `infrastructure/azureml/` document the request contract, and the
validation and parity commands are exposed through the `scripts/` entry points.

## Local PostgreSQL for IEEE-CIS

The inspection and preparation scripts use PostgreSQL temporary tables to
stream the two training CSVs without persisting them in the database. Set
`FRAUD_SCORING_DATABASE_URL` to a dedicated local PostgreSQL database before
running them. Do not point it at the Filewize case database; credentials belong
in the local environment, never in the repository. The test harness creates a
disposable local PostgreSQL cluster and does not require a system PostgreSQL
service.

## Environment

The ML project targets the repository's Python 3.13 runtime and keeps data and
training dependencies separate from the hosted-agent package:

```powershell
uv sync --project ml/fraud_scoring
```

For Azure ML SDK dependencies, use the project `azureml` extra. This only
prepares a local environment; running cloud jobs or provisioning/deploying
resources requires separate approval.

```powershell
uv sync --project ml/fraud_scoring --extra azureml
```

For the optional IEEE-CIS Kaggle API client:

```powershell
uv sync --project ml/fraud_scoring --extra ieee-cis
```

Before downloading, accept the competition rules on Kaggle and configure the
Kaggle API credentials locally. The acquisition script requires explicit
download and terms-accepted flags; it never stores credentials in the
repository.

Run the benchmark commands from the repository root:

```powershell
uv run --project ml/fraud_scoring --extra ieee-cis python -m ml.fraud_scoring.scripts.download_ieee_cis
uv run --project ml/fraud_scoring --extra ieee-cis python -m ml.fraud_scoring.scripts.download_ieee_cis --download --accept-competition-rules
uv run --project ml/fraud_scoring python -m ml.fraud_scoring.scripts.inspect_ieee_cis
uv run --project ml/fraud_scoring python -m ml.fraud_scoring.scripts.prepare_ieee_cis
$env:FILEWIZE_TEST_PYTHON = "ml\fraud_scoring\.venv\Scripts\python.exe"
npm run test:postgres -- ml/fraud_scoring/tests/test_ieee_cis_scripts.py
Remove-Item Env:FILEWIZE_TEST_PYTHON
```
