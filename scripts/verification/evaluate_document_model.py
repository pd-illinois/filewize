"""One-shot evaluation of a trained document-tampering model on the held-out test split.

Reports clean-test metrics, robustness to blur / rotation / lighting / compression, and
behaviour on out-of-distribution inputs. The test split is read only here. Thresholds come
from the model card (chosen on validation) and are not tuned on test data.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from verification.document_tampering.dataset import (  # noqa: E402
    assert_family_disjoint,
    file_sha256,
    read_split,
)
from verification.document_tampering.decision import decide  # noqa: E402
from verification.document_tampering.loading import load_features, load_resized  # noqa: E402
from verification.document_tampering.metrics import (  # noqa: E402
    average_precision,
    binary_outcomes,
    confusion_matrix,
    per_class_metrics,
    wilson_interval,
)
from verification.document_tampering.model import TamperingAssessor  # noqa: E402
from verification.document_tampering.perturb import PERTURBATIONS  # noqa: E402
from verification.document_tampering.schema import AUTHENTIC_CLASS, CLASS_NAMES  # noqa: E402


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir", required=True)
    p.add_argument("--images-root", required=True)
    p.add_argument("--split-csv", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--limit-per-class", type=int, default=None)
    p.add_argument("--processes", type=int, default=8)
    p.add_argument("--skip-perturbations", action="store_true")
    return p.parse_args()


def _probabilities(assessor: TamperingAssessor, root, paths, perturbation=None, processes=8):
    if assessor.kind == "cnn":
        arrays, laps = load_resized(
            root, paths, assessor.input_size, processes=processes, perturbation=perturbation
        )
        return assessor.proba_from_arrays(arrays), laps
    feats, laps = load_features(root, paths, processes=processes, perturbation=perturbation)
    return assessor.proba_from_features(feats), laps


def _decisions(assessor: TamperingAssessor, probs, laps) -> list[str]:
    floor = assessor.quality.min_laplacian_variance
    out = []
    for row, lap in zip(probs, laps, strict=True):
        flags = ["image_too_blurry"] if floor > 0 and lap < floor else []
        result = decide(
            dict(zip(CLASS_NAMES, map(float, row), strict=True)),
            assessor.thresholds,
            model_version=assessor.model_version,
            quality_flags=flags,
        )
        out.append(result.classification.value)
    return out


def _summarise(assessor, labels, probs, laps) -> dict:
    manipulated = [CLASS_NAMES[i] != AUTHENTIC_CLASS for i in labels]
    p_manip = [float(1.0 - r[0]) for r in probs]
    decisions = _decisions(assessor, probs, laps)
    n_man = sum(manipulated)
    n_auth = len(manipulated) - n_man
    far = sum(
        1
        for m, d in zip(manipulated, decisions, strict=True)
        if m and d == "NO_MANIPULATION_DETECTED"
    )
    frr = sum(
        1 for m, d in zip(manipulated, decisions, strict=True) if not m and d == "MANIPULATED"
    )
    inconclusive = sum(1 for d in decisions if d == "INCONCLUSIVE")
    detected = sum(
        1 for m, d in zip(manipulated, decisions, strict=True) if m and d == "MANIPULATED"
    )
    argmax = [CLASS_NAMES[int(i)] for i in probs.argmax(axis=1)]
    truth = [CLASS_NAMES[i] for i in labels]
    return {
        "images": len(labels),
        "false_acceptance_rate": far / n_man if n_man else None,
        "false_acceptance_ci95": wilson_interval(far, n_man),
        "false_rejection_rate": frr / n_auth if n_auth else None,
        "false_rejection_ci95": wilson_interval(frr, n_auth),
        "manipulated_detected_rate": detected / n_man if n_man else None,
        "inconclusive_rate": inconclusive / len(labels),
        "binary_average_precision": average_precision(manipulated, p_manip),
        "five_class_accuracy": sum(a == t for a, t in zip(argmax, truth, strict=True)) / len(truth),
        "decision_counts": {d: decisions.count(d) for d in sorted(set(decisions))},
    }


def _ood_suite(assessor: TamperingAssessor, test_rows, root) -> dict:
    import numpy as np
    from PIL import Image

    width, height = 1011, 637
    rng = np.random.default_rng(0)
    synthetic = {
        "blank_white_page": np.full((height, width, 3), 255, np.uint8),
        "blank_black": np.zeros((height, width, 3), np.uint8),
        "mid_grey": np.full((height, width, 3), 128, np.uint8),
        "uniform_noise": rng.integers(0, 256, (height, width, 3), dtype=np.uint8),
        "horizontal_gradient": np.tile(
            np.linspace(0, 255, width, dtype=np.uint8)[None, :, None], (height, 1, 3)
        ),
    }
    images = {k: Image.fromarray(v) for k, v in synthetic.items()}
    try:
        from sklearn.datasets import load_sample_images

        for i, photo in enumerate(load_sample_images().images):
            images[f"natural_photo_{i}"] = Image.fromarray(photo).resize((width, height))
    except Exception:  # noqa: BLE001 - optional OOD source
        pass

    sample = [r for r in test_rows if r.class_name == AUTHENTIC_CLASS][:60]
    for variant in ("rotate_90", "centre_crop_half"):
        for r in sample[:20]:
            image = Image.open(Path(root) / r.relative_path).convert("RGB")
            if variant == "rotate_90":
                image = image.rotate(90, expand=True)
            else:
                w, h = image.size
                image = image.crop((w // 4, h // 4, 3 * w // 4, 3 * h // 4))
            images[f"{variant}:{r.relative_path}"] = image

    results = {}
    for name, image in images.items():
        results[name] = assessor.assess_image(image).classification.value
    groups: dict[str, dict[str, int]] = {}
    for name, outcome in results.items():
        group = name.split(":")[0]
        groups.setdefault(group, {}).setdefault(outcome, 0)
        groups[group][outcome] += 1
    return groups


def main() -> None:
    args = parse_args()
    assessor = TamperingAssessor(args.model_dir)
    rows = read_split(
        args.split_csv, ("test",), limit_per_class=args.limit_per_class, allow_test=True
    )
    assert_family_disjoint(rows)
    paths = [r.relative_path for r in rows]
    labels = [r.label for r in rows]
    started = time.time()

    probs, laps = _probabilities(assessor, args.images_root, paths, processes=args.processes)
    truth = [CLASS_NAMES[i] for i in labels]
    predicted = [CLASS_NAMES[int(i)] for i in probs.argmax(axis=1)]
    matrix = confusion_matrix(truth, predicted, CLASS_NAMES)
    manipulated = [t != AUTHENTIC_CLASS for t in truth]
    p_manip = [float(1.0 - r[0]) for r in probs]

    per_category_flagged = {}
    decisions = _decisions(assessor, probs, laps)
    for name in CLASS_NAMES:
        idx = [i for i, t in enumerate(truth) if t == name]
        counts = {d: sum(1 for i in idx if decisions[i] == d) for d in set(decisions)}
        per_category_flagged[name] = {"images": len(idx), "decisions": counts}

    report = {
        "model_version": assessor.model_version,
        "model_kind": assessor.kind,
        "thresholds": {
            "accept_max": assessor.thresholds.accept_max,
            "flag_min": assessor.thresholds.flag_min,
        },
        "split_csv_sha256": file_sha256(args.split_csv),
        "test_images": len(rows),
        "clean": _summarise(assessor, labels, probs, laps),
        "binary_outcomes_without_quality_gate": binary_outcomes(
            manipulated, p_manip, assessor.thresholds
        ),
        "confusion_matrix": {"labels": list(CLASS_NAMES), "rows_true_cols_predicted": matrix},
        "per_class_argmax": per_class_metrics(matrix, CLASS_NAMES),
        "per_category_decisions": per_category_flagged,
        "unseen_template_generalization": (
            "not measurable: the PA shard contains one template; no held-out template exists"
        ),
    }

    if not args.skip_perturbations:
        report["perturbations"] = {}
        for name in PERTURBATIONS:
            p, lp = _probabilities(
                assessor, args.images_root, paths, perturbation=name, processes=args.processes
            )
            report["perturbations"][name] = _summarise(assessor, labels, p, lp)
            print(
                name,
                json.dumps(
                    {
                        k: report["perturbations"][name][k]
                        for k in (
                            "false_acceptance_rate",
                            "false_rejection_rate",
                            "inconclusive_rate",
                        )
                    }
                ),
                flush=True,
            )

    report["out_of_distribution"] = _ood_suite(assessor, rows, args.images_root)
    report["wall_seconds"] = time.time() - started

    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "evaluation_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {k: report[k] for k in ("model_version", "clean", "out_of_distribution")}, indent=2
        )
    )


if __name__ == "__main__":
    main()
