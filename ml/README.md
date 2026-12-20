# Machine learning and public-data EDA

This folder holds the optional machine-learning assets. None are required to run the core application;
the Fraud and Verification agents work with their deterministic fallbacks when no model endpoint is configured.

| Path | Purpose |
| --- | --- |
| `data_sources/acquire_public_eda.py`, `inspect_bounded_sources.py` | Download and inspect *public*, aggregate tax statistics for exploratory analysis. |
| `data_sources/build_watson_*.py` | Generate fictional, clearly labelled sample taxpayer documents on demand. |
| `public_tax_eda/`, `irs_profile/`, `claim_features/` | Azure ML components (see the `*.yml` job and component specs in this folder). |
| `fixtures/` | Small expected-answer fixtures for the generators. |
| `workspace.yml`, `datastore-*.yml` | Azure ML workspace and datastore definitions (placeholders in `${...}` are filled from your azd environment). |

## Data and scope

- Only **public aggregate statistics** are used (for example IRS Statistics of Income tables). They describe
  populations, not individuals, and cannot identify a taxpayer.
- Models trained on aggregate data are demonstrations. Scores are risk signals for an advisory workflow, not
  calibrated probabilities, and must never be used to deny a refund automatically.
- No real taxpayer, identity or Federal Tax Information belongs in this folder. Downloaded data and generated
  outputs go in the git-ignored `.local/` directory.
- The Pennsylvania-style scenario is an educational configuration; adapt jurisdiction rules to your own.

## Running the EDA

```powershell
$env:PYTHONPATH = "."          # run from the repository root
python ml/data_sources/acquire_public_eda.py --output .local/eda
```

`acquire_public_eda.py` downloads one public IRS Statistics of Income workbook (Pennsylvania ZIP-code data) within a
small size budget. `inspect_bounded_sources.py` and the `*.yml` job specs build on it. The job specs reference
Azure ML data assets by name and hash (for example `filewize_irs2023_pa_zip`) that you register yourself from the
downloaded file; the data itself is not shipped in this repository.

To run in Azure ML, deploy with `azd env set FILEWIZE_DEPLOY_ML true` and `azd provision`, register the data
assets, then submit a job with `az ml job create --file ml/public-tax-eda-job.yml` (set the workspace and
resource group first).
