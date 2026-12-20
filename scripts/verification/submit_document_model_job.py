"""Prepare or explicitly submit Azure ML jobs for the document-tampering model (Phase 4).

Dry run by default. Submission needs --submit and --confirm-cloud-compute and runs on the
existing idnet-cpu cluster. Only synthetic IDNet images are read; test data is read only by
the evaluate stage.
"""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = Path(__file__).resolve().parent / "aml" / "environment.yml"
IMAGES_URI = "azureml://datastores/admitted_raw/paths/idnet/zenodo-13855052-pa/images/"
SPLIT_URI = "azureml://datastores/ml_jobs/paths/idnet/inputs/split.csv"
OUTPUT_ROOT = "azureml://datastores/ml_jobs/paths/idnet"
BASE_IMAGE = "mcr.microsoft.com/azureml/openmpi4.1.0-ubuntu22.04:latest"
REQUIRED_ENVIRONMENT = (
    "FRAUD_SCORING_AML_SUBSCRIPTION_ID",
    "FRAUD_SCORING_AML_RESOURCE_GROUP",
    "FRAUD_SCORING_AML_WORKSPACE_NAME",
)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", choices=("smoke", "train", "evaluate"), required=True)
    p.add_argument("--model", choices=("baseline", "cnn"), default="cnn")
    p.add_argument("--arch", default="resnet18")
    p.add_argument("--epochs", type=int, default=6)
    p.add_argument("--max-minutes", type=float, default=150)
    p.add_argument("--compute", default="idnet-cpu")
    p.add_argument("--model-path", help="uri_folder with model_card.json (evaluate stage)")
    p.add_argument("--submit", action="store_true")
    p.add_argument("--confirm-cloud-compute", action="store_true")
    return p.parse_args()


def stage_code() -> Path:
    target = Path(tempfile.mkdtemp(prefix="idnet-code-"))
    ignore = shutil.ignore_patterns("__pycache__", "tests", "*.pyc")
    shutil.copytree(ROOT / "src" / "verification", target / "src" / "verification", ignore=ignore)
    (target / "scripts" / "verification").mkdir(parents=True)
    for name in ("train_document_model.py", "evaluate_document_model.py"):
        shutil.copy(
            ROOT / "scripts" / "verification" / name, target / "scripts" / "verification" / name
        )
    return target


def build_command(args: argparse.Namespace) -> str:
    common = "--images-root ${{inputs.images}} --split-csv ${{inputs.split}} --processes 14"
    train = (
        f"python scripts/verification/train_document_model.py --model {args.model} "
        f"--arch {args.arch} {common} --output-dir ./work/model"
    )
    evaluate = (
        "python scripts/verification/evaluate_document_model.py "
        f"--model-dir __MODEL_DIR__ {common} --output-dir ./work/eval"
    )
    publish = "mkdir -p ${{outputs.out}} && cp -r ./work/. ${{outputs.out}}/"
    if args.stage == "smoke":
        smoke_train = f"{train} --epochs 1 --limit-per-class 40 --samples-per-epoch 160"
        smoke_eval = evaluate.replace("__MODEL_DIR__", "./work/model") + " --limit-per-class 20"
        return f"set -e; {smoke_train} && {smoke_eval} && {publish}"
    if args.stage == "train":
        return (
            f"set -e; {train} --epochs {args.epochs} --max-minutes {args.max_minutes} && {publish}"
        )
    return (
        "set -e; mkdir -p ./work; "
        + evaluate.replace("__MODEL_DIR__", "${{inputs.model}}")
        + f" && {publish}"
    )


def main() -> None:
    args = parse_args()
    if args.stage == "evaluate" and not args.model_path:
        raise SystemExit("--model-path is required for the evaluate stage")
    from azure.ai.ml import Input, Output, command
    from azure.ai.ml.entities import Environment

    run_name = f"{args.stage}-{args.model}-{datetime.now(UTC):%Y%m%d-%H%M%S}"
    inputs = {
        "images": Input(type="uri_folder", path=IMAGES_URI, mode="ro_mount"),
        "split": Input(type="uri_file", path=SPLIT_URI, mode="download"),
    }
    if args.stage == "evaluate":
        inputs["model"] = Input(type="uri_folder", path=args.model_path, mode="download")
    job = command(
        code=str(stage_code()),
        command=build_command(args),
        inputs=inputs,
        outputs={
            "out": Output(type="uri_folder", path=f"{OUTPUT_ROOT}/{run_name}/", mode="upload")
        },
        environment=Environment(
            name="idnet-tamper-cpu",
            image=BASE_IMAGE,
            conda_file=str(ENV_FILE),
            description="CPU torch/torchvision for synthetic IDNet tampering model (Phase 4).",
        ),
        compute=args.compute,
        display_name=run_name,
        experiment_name="idnet-document-tampering",
        timeout=4 * 60 * 60,
        tags={"data_scope": "synthetic_idnet_only", "stage": args.stage},
    )
    if not args.submit:
        print(f"DRY RUN {run_name}\n{job.command}")
        return
    if not args.confirm_cloud_compute:
        raise SystemExit("Submission requires --confirm-cloud-compute.")
    missing = [n for n in REQUIRED_ENVIRONMENT if not os.getenv(n)]
    if missing:
        raise SystemExit("Set environment variables: " + ", ".join(missing))
    from azure.ai.ml import MLClient
    from azure.identity import DefaultAzureCredential

    client = MLClient(
        DefaultAzureCredential(),
        os.environ[REQUIRED_ENVIRONMENT[0]],
        os.environ[REQUIRED_ENVIRONMENT[1]],
        os.environ[REQUIRED_ENVIRONMENT[2]],
    )
    submitted = client.jobs.create_or_update(job)
    print(f"submitted {submitted.name}\n{submitted.studio_url}\noutput: {OUTPUT_ROOT}/{run_name}/")


if __name__ == "__main__":
    main()
