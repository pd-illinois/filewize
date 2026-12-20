"""Render the Azure ML CLI specs in this folder by substituting ${NAME} tokens.

The specs reference your own subscription, resource group and ML resource names.
Provide them as environment variables (``azd env get-values`` prints them after
``azd provision``) and write the rendered copies to an output folder:

    python ml/render_specs.py --output .local/ml-specs

Required variables: AZURE_SUBSCRIPTION_ID, AZURE_RESOURCE_GROUP, AZURE_LOCATION,
ML_WORKSPACE_NAME, ML_STORAGE_NAME, ML_KEY_VAULT_NAME, ML_APP_INSIGHTS_NAME,
ML_IDENTITY_NAME. Only tokens that appear in a spec must be defined.
"""

import argparse
import os
import re
import sys
from pathlib import Path

TOKEN = re.compile(r"\$\{([A-Z0-9_]+)\}")


def render(text: str, environ: dict[str, str]) -> str:
    missing = sorted({name for name in TOKEN.findall(text) if not environ.get(name)})
    if missing:
        raise SystemExit(f"Missing environment values: {', '.join(missing)}")
    return TOKEN.sub(lambda match: environ[match.group(1)], text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = Path(__file__).resolve().parent
    args.output.mkdir(parents=True, exist_ok=True)
    for spec in sorted(source.glob("*.yml")):
        rendered = render(spec.read_text(encoding="utf-8"), dict(os.environ))
        args.output.joinpath(spec.name).write_text(rendered, encoding="utf-8")
        print(f"rendered {spec.name}", file=sys.stderr)


if __name__ == "__main__":
    main()
