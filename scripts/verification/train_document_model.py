"""Train the document-tampering classifier on the IDNet PA train/validation splits.

This script never reads the test split; evaluate_document_model.py does that once.
Run inside the Azure ML job environment (torch/torchvision are not installed locally).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from verification.document_tampering.dataset import (  # noqa: E402
    assert_family_disjoint,
    file_sha256,
    read_split,
)
from verification.document_tampering.loading import (  # noqa: E402
    load_features,
    load_resized,
)
from verification.document_tampering.metrics import (  # noqa: E402
    average_precision,
    binary_outcomes,
    confusion_matrix,
    per_class_metrics,
    select_thresholds,
)
from verification.document_tampering.model import (  # noqa: E402
    DEFAULT_INPUT_SIZE,
    IMAGENET_MEAN,
    IMAGENET_STD,
    build_network,
)
from verification.document_tampering.schema import AUTHENTIC_CLASS, CLASS_NAMES, SCOPE_NOTE  # noqa: E402


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", choices=("baseline", "cnn"), required=True)
    p.add_argument("--images-root", required=True)
    p.add_argument("--split-csv", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--arch", default="resnet18", choices=("resnet18", "mobilenet_v3_small"))
    p.add_argument("--no-pretrained", action="store_true")
    p.add_argument("--epochs", type=int, default=6)
    p.add_argument("--batch-size", type=int, default=32)
    p.add_argument("--lr", type=float, default=5e-4)
    p.add_argument("--limit-per-class", type=int, default=None)
    p.add_argument("--samples-per-epoch", type=int, default=None)
    p.add_argument("--max-minutes", type=float, default=None, help="stop after this wall time")
    p.add_argument("--processes", type=int, default=8)
    p.add_argument("--seed", type=int, default=20260101)
    return p.parse_args()


def _is_manipulated(labels) -> list[bool]:
    return [CLASS_NAMES[int(i)] != AUTHENTIC_CLASS for i in labels]


def _p_manipulated(probs) -> list[float]:
    return [float(1.0 - row[0]) for row in probs]


def _validation_summary(labels, probs) -> dict:
    predicted = [CLASS_NAMES[int(i)] for i in probs.argmax(axis=1)]
    truth = [CLASS_NAMES[int(i)] for i in labels]
    matrix = confusion_matrix(truth, predicted, CLASS_NAMES)
    per_class = per_class_metrics(matrix, CLASS_NAMES)
    manipulated = _is_manipulated(labels)
    return {
        "macro_f1": sum(v["f1"] for v in per_class.values()) / len(per_class),
        "binary_average_precision": average_precision(manipulated, _p_manipulated(probs)),
        "confusion_matrix": matrix,
    }


def _augment_factory(size):
    import io

    import numpy as np
    from PIL import Image, ImageEnhance, ImageFilter

    def augment(array, rng: random.Random):
        image = Image.fromarray(array)
        image = ImageEnhance.Brightness(image).enhance(rng.uniform(0.8, 1.2))
        image = ImageEnhance.Contrast(image).enhance(rng.uniform(0.8, 1.2))
        if rng.random() < 0.3:
            image = image.rotate(
                rng.uniform(-3, 3), resample=Image.Resampling.BILINEAR, fillcolor=(255, 255, 255)
            )
        if rng.random() < 0.2:
            image = image.filter(ImageFilter.GaussianBlur(rng.uniform(0.3, 1.0)))
        if rng.random() < 0.3:
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=rng.randint(60, 95))
            buffer.seek(0)
            image = Image.open(buffer).convert("RGB")
        return np.asarray(image, dtype=np.uint8)

    return augment


def train_cnn(args, train_rows, val_rows, out: Path) -> dict:
    import numpy as np
    import torch
    from torch import nn

    torch.manual_seed(args.seed)
    size = DEFAULT_INPUT_SIZE
    started = time.time()
    print(f"caching {len(train_rows)} train + {len(val_rows)} validation images", flush=True)
    x_train, lap_train = load_resized(
        args.images_root, [r.relative_path for r in train_rows], size, processes=args.processes
    )
    x_val, _ = load_resized(
        args.images_root, [r.relative_path for r in val_rows], size, processes=args.processes
    )
    y_train = np.array([r.label for r in train_rows])
    y_val = np.array([r.label for r in val_rows])
    print(f"cached in {time.time() - started:.0f}s", flush=True)

    net = build_network(args.arch, pretrained=not args.no_pretrained)
    optimizer = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=1e-4)
    per_epoch = args.samples_per_epoch or len(x_train)
    steps_per_epoch = max(1, per_epoch // args.batch_size)
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer, max_lr=args.lr, total_steps=args.epochs * steps_per_epoch, pct_start=0.15
    )
    loss_fn = nn.CrossEntropyLoss(label_smoothing=0.05)
    mean = torch.tensor(IMAGENET_MEAN).view(1, 3, 1, 1)
    std = torch.tensor(IMAGENET_STD).view(1, 3, 1, 1)
    augment = _augment_factory(size)
    rng = random.Random(args.seed)
    np_rng = np.random.default_rng(args.seed)

    def to_tensor(batch):
        t = torch.from_numpy(np.ascontiguousarray(batch)).permute(0, 3, 1, 2).float() / 255.0
        return (t - mean) / std

    def predict(x):
        net.eval()
        outputs = []
        with torch.no_grad():
            for i in range(0, len(x), 64):
                outputs.append(torch.softmax(net(to_tensor(x[i : i + 64])), dim=1).numpy())
        return np.concatenate(outputs)

    history = []
    best = {"macro_f1": -1.0}
    for epoch in range(args.epochs):
        net.train()
        order = np_rng.permutation(len(x_train))[: steps_per_epoch * args.batch_size]
        epoch_start = time.time()
        running = 0.0
        for step in range(steps_per_epoch):
            idx = order[step * args.batch_size : (step + 1) * args.batch_size]
            batch = np.stack([augment(x_train[i], rng) for i in idx])
            logits = net(to_tensor(batch))
            loss = loss_fn(logits, torch.from_numpy(y_train[idx]))
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            scheduler.step()
            running += float(loss)
            if step % 20 == 0:
                rate = (step + 1) * args.batch_size / max(1e-6, time.time() - epoch_start)
                print(
                    f"epoch {epoch} step {step}/{steps_per_epoch} loss {loss:.4f} {rate:.1f} img/s",
                    flush=True,
                )
        probs = predict(x_val)
        summary = _validation_summary(y_val, probs)
        entry = {
            "epoch": epoch,
            "train_loss": running / steps_per_epoch,
            "epoch_seconds": time.time() - epoch_start,
            **{k: v for k, v in summary.items() if k != "confusion_matrix"},
        }
        history.append(entry)
        print(json.dumps(entry), flush=True)
        if summary["macro_f1"] > best["macro_f1"]:
            best = {"macro_f1": summary["macro_f1"], "epoch": epoch}
            torch.save(net.state_dict(), out / "model.pt")
        if args.max_minutes and (time.time() - started) / 60 > args.max_minutes:
            print("time budget reached; stopping", flush=True)
            break

    net.load_state_dict(torch.load(out / "model.pt", map_location="cpu", weights_only=True))
    val_probs = predict(x_val)
    return {
        "val_probs": val_probs,
        "val_labels": y_val,
        "lap_train": lap_train,
        "history": history,
        "best_epoch": best["epoch"],
        "extra_card": {
            "kind": "cnn",
            "arch": args.arch,
            "input_size": list(size),
            "pretrained_imagenet": not args.no_pretrained,
            "normalization": {"mean": IMAGENET_MEAN, "std": IMAGENET_STD},
        },
    }


def train_baseline(args, train_rows, val_rows, out: Path) -> dict:
    import joblib
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingClassifier

    print("extracting forensic features", flush=True)
    x_train, lap_train = load_features(
        args.images_root, [r.relative_path for r in train_rows], processes=args.processes
    )
    x_val, _ = load_features(
        args.images_root, [r.relative_path for r in val_rows], processes=args.processes
    )
    y_train = np.array([r.label for r in train_rows])
    y_val = np.array([r.label for r in val_rows])
    clf = HistGradientBoostingClassifier(
        max_iter=300, learning_rate=0.08, max_leaf_nodes=31, random_state=args.seed
    )
    clf.fit(x_train, y_train)
    assert list(clf.classes_) == list(range(len(CLASS_NAMES)))
    joblib.dump(clf, out / "model.joblib")
    val_probs = clf.predict_proba(x_val)
    return {
        "val_probs": val_probs,
        "val_labels": y_val,
        "lap_train": lap_train,
        "history": [],
        "best_epoch": None,
        "extra_card": {
            "kind": "baseline",
            "features": "residual+ela+chroma grid (see features.py)",
        },
    }


def main() -> None:
    args = parse_args()
    random.seed(args.seed)
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    train_rows = read_split(
        args.split_csv, ("train",), limit_per_class=args.limit_per_class, seed=args.seed
    )
    val_rows = read_split(
        args.split_csv,
        ("validation",),
        limit_per_class=args.limit_per_class and max(10, args.limit_per_class // 5),
        seed=args.seed,
    )
    assert_family_disjoint(train_rows + val_rows)
    started = time.time()

    result = (train_cnn if args.model == "cnn" else train_baseline)(args, train_rows, val_rows, out)

    probs, labels = result["val_probs"], result["val_labels"]
    thresholds = select_thresholds(_is_manipulated(labels), _p_manipulated(probs))
    outcomes = binary_outcomes(_is_manipulated(labels), _p_manipulated(probs), thresholds)
    summary = _validation_summary(labels, probs)

    blur_floor = float(sorted(result["lap_train"])[max(0, len(result["lap_train"]) // 100)]) * 0.5
    split_sha = file_sha256(args.split_csv)
    version = (
        f"idnet-pa-{args.model}-{datetime.now(UTC):%Y%m%d}-"
        f"{hashlib.sha256((split_sha + args.model + str(args.seed)).encode()).hexdigest()[:8]}"
    )
    card = {
        "model_version": version,
        "class_names": list(CLASS_NAMES),
        "thresholds": {"accept_max": thresholds.accept_max, "flag_min": thresholds.flag_min},
        "quality": {"min_laplacian_variance": blur_floor},
        "split_csv_sha256": split_sha,
        "train_images": len(train_rows),
        "validation_images": len(val_rows),
        "validation": {
            "macro_f1": summary["macro_f1"],
            "binary_average_precision": summary["binary_average_precision"],
            "threshold_outcomes": outcomes,
            "confusion_matrix": summary["confusion_matrix"],
        },
        "training": {
            "epochs_run": len(result["history"]),
            "best_epoch": result["best_epoch"],
            "history": result["history"],
            "seed": args.seed,
            "limit_per_class": args.limit_per_class,
            "wall_seconds": time.time() - started,
        },
        "threshold_rule": (
            "accept_max: manipulated validation images accepted <= 1%; "
            "flag_min: authentic validation images flagged <= 5%. Chosen on validation only."
        ),
        "scope_note": SCOPE_NOTE,
        **result["extra_card"],
    }
    (out / "model_card.json").write_text(json.dumps(card, indent=2), encoding="utf-8")
    print(json.dumps({k: card[k] for k in ("model_version", "thresholds", "validation")}, indent=2))


if __name__ == "__main__":
    main()
