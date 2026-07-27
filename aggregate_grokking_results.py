"""Make aggregate grokking plots from completed trial directories."""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


COLORS = {"baseline": "#2563eb", "small_init": "#dc2626"}
LABELS = {"baseline": "Baseline initialization", "small_init": "0.01× initialization"}


def read_trials(root):
    trials = []
    for summary_path in sorted(root.glob("*/summary.json")):
        summary = json.loads(summary_path.read_text())
        prefix = "baseline" if summary["init_scale"] == 1 else "small_init"
        with (summary_path.parent / "metrics.csv").open() as handle:
            rows = [{key: float(value) for key, value in row.items()} for row in csv.DictReader(handle)]
        trials.append((prefix, summary, rows))
    return trials


def bands(trials, metric):
    by_epoch = defaultdict(list)
    for _, _, rows in trials:
        for row in rows:
            by_epoch[row["epoch"]].append(row[metric])
    epochs = np.array(sorted(by_epoch))
    values = [np.array(by_epoch[epoch]) for epoch in epochs]
    return epochs, np.array([v.mean() for v in values]), np.array([np.percentile(v, 2.5) for v in values]), np.array([np.percentile(v, 97.5) for v in values])


def add_group(axis, group, metric):
    color = COLORS[group]
    selected = [trial for trial in TRIALS if trial[0] == group]
    for _, _, rows in selected:
        axis.plot([r["epoch"] for r in rows], [r[metric] for r in rows], color=color, alpha=.14, lw=.8)
    epochs, mean, low, high = bands(selected, metric)
    axis.plot(epochs, mean, color=color, label=f"{LABELS[group]} (n={len(selected)})", lw=2.5)
    axis.fill_between(epochs, low, high, color=color, alpha=.16, linewidth=0)


def main(args):
    global TRIALS
    root, output = Path(args.results_dir), Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    TRIALS = read_trials(root)
    if not TRIALS:
        raise SystemExit("No completed trials found")
    groups = [g for g in ("baseline", "small_init") if any(t[0] == g for t in TRIALS)]
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.4), layout="constrained")
    for group in groups:
        add_group(axes[0], group, "train_accuracy")
        add_group(axes[1], group, "test_accuracy")
    axes[0].set(title="Training accuracy", xlabel="Epoch", ylabel="Accuracy", ylim=(-.02, 1.02))
    axes[1].set(title="Test accuracy", xlabel="Epoch", ylabel="Accuracy", ylim=(-.02, 1.02))
    for axis in axes:
        axis.grid(alpha=.25); axis.legend(frameon=False, loc="lower right")
    fig.suptitle("Grokking replication: accuracy over training", fontsize=15, weight="bold")
    fig.savefig(output / "aggregate_accuracy.png", dpi=220, bbox_inches="tight")
    plt.close(fig)
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.4), layout="constrained")
    for group in groups:
        add_group(axes[0], group, "train_loss")
        add_group(axes[1], group, "test_loss")
    axes[0].set(title="Training cross-entropy", xlabel="Epoch", ylabel="Loss")
    axes[1].set(title="Test cross-entropy", xlabel="Epoch", ylabel="Loss")
    for axis in axes:
        axis.grid(alpha=.25); axis.legend(frameon=False)
    fig.suptitle("Grokking replication: loss over training", fontsize=15, weight="bold")
    fig.savefig(output / "aggregate_loss.png", dpi=220, bbox_inches="tight")
    plt.close(fig)
    report = {"completed_trials": len(TRIALS), "groups": {}}
    for group in groups:
        selected = [trial for trial in TRIALS if trial[0] == group]
        report["groups"][group] = {"n": len(selected), "initial_logit_rms": [t[1]["initial"]["logit_rms"] for t in selected],
                                   "max_test_accuracy": [t[1]["max_test_accuracy"] for t in selected],
                                   "final_test_accuracy": [t[1]["final"]["test_accuracy"] for t in selected]}
    (output / "aggregate_summary.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--results-dir", default="experiment_results")
    parser.add_argument("--output-dir", default="experiment_results/analysis")
    main(parser.parse_args())
