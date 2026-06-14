"""
Grokking experiment with gzip-compressibility regularizer.

Loss = CE + lambda_gzip * (1 - gzip_ratio(weights))
      where gzip_ratio = compressed_bytes / raw_bytes  (float32 weights).

gzip is non-differentiable, so the gradient of the second term w.r.t. the
weights is estimated by SPSA (Bernoulli ±1 perturbation). Two extra gzip
calls per step give a single unbiased two-sided gradient estimate.
"""

import argparse
import gzip as gzip_mod
import time

import numpy as np
import torch
import torch.nn.functional as F
import matplotlib
import matplotlib.pyplot as plt
import wandb

from train_grokking import (
    GrokkingTransformer, make_datasets, evaluate,
    LR, WEIGHT_DECAY, EPOCHS, LOG_EVERY,
)

matplotlib.use("Agg")

GZIP_LEVEL = 6


@torch.no_grad()
def gzip_ratio(model):
    """Compressed / raw byte ratio of all model parameters as float32."""
    raw = b"".join(
        p.detach().cpu().numpy().astype(np.float32).tobytes()
        for p in model.parameters()
    )
    compressed = gzip_mod.compress(raw, compresslevel=GZIP_LEVEL)
    return len(compressed) / len(raw)


@torch.no_grad()
def spsa_gzip_grad(model, c):
    """SPSA estimate of d(1 - gzip_ratio) / d(theta) for every parameter."""
    params = list(model.parameters())
    # Bernoulli ±1 perturbations, one element per parameter scalar.
    deltas = [(torch.rand_like(p) > 0.5).to(p.dtype) * 2.0 - 1.0 for p in params]

    for p, d in zip(params, deltas):
        p.add_(d, alpha=c)
    f_plus = 1.0 - gzip_ratio(model)

    for p, d in zip(params, deltas):
        p.add_(d, alpha=-2.0 * c)
    f_minus = 1.0 - gzip_ratio(model)

    for p, d in zip(params, deltas):
        p.add_(d, alpha=c)

    # For ±1 deltas, 1/delta == delta, so gradient ≈ ((f+ - f-) / (2c)) * delta.
    coeff = (f_plus - f_minus) / (2.0 * c)
    return [coeff * d for d in deltas]


def train(lambda_gzip, spsa_c):
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    print(f"Using device: {device}")
    print(f"lambda_gzip = {lambda_gzip}, SPSA c = {spsa_c}")

    torch.manual_seed(42)
    train_tokens, train_labels, test_tokens, test_labels = make_datasets(device)
    print(f"Train size: {len(train_tokens)}, Test size: {len(test_tokens)}")

    model = GrokkingTransformer().to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model parameters: {n_params:,}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)

    wandb.init(
        project="grokking",
        name=f"gzip_lambda{lambda_gzip}",
        config={
            "lr": LR, "weight_decay": WEIGHT_DECAY, "epochs": EPOCHS,
            "n_params": n_params, "lambda_gzip": lambda_gzip,
            "spsa_c": spsa_c, "gzip_level": GZIP_LEVEL,
        },
    )

    log_epochs = []
    log_train_loss, log_test_loss = [], []
    log_train_acc, log_test_acc = [], []
    log_gzip_ratio = []

    t0 = time.time()
    for epoch in range(1, EPOCHS + 1):
        model.train()
        logits = model(train_tokens)
        ce_loss = F.cross_entropy(logits, train_labels)
        optimizer.zero_grad()
        ce_loss.backward()

        ratio = gzip_ratio(model)
        gzip_penalty = 1.0 - ratio
        if lambda_gzip != 0.0:
            for p, g in zip(model.parameters(), spsa_gzip_grad(model, c=spsa_c)):
                p.grad.add_(g, alpha=lambda_gzip)

        optimizer.step()
        loss_total = ce_loss.item() + lambda_gzip * gzip_penalty

        if epoch % LOG_EVERY == 0 or epoch == 1:
            train_loss, train_acc = evaluate(model, train_tokens, train_labels)
            test_loss, test_acc = evaluate(model, test_tokens, test_labels)

            log_epochs.append(epoch)
            log_train_loss.append(train_loss)
            log_test_loss.append(test_loss)
            log_train_acc.append(train_acc)
            log_test_acc.append(test_acc)
            log_gzip_ratio.append(ratio)

            wandb.log({
                "train/loss_ce": train_loss,
                "train/loss_total": loss_total,
                "train/accuracy": train_acc,
                "test/loss": test_loss,
                "test/accuracy": test_acc,
                "gzip/ratio": ratio,
                "gzip/penalty": gzip_penalty,
                "epoch": epoch,
            }, step=epoch)

            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:>6d} | "
                f"CE {train_loss:.4f} acc {train_acc:.4f} | "
                f"Test {test_loss:.4f} acc {test_acc:.4f} | "
                f"gzip {ratio:.4f} | {elapsed:.1f}s"
            )

    fig, axes = plt.subplots(1, 3, figsize=(21, 5))
    axes[0].plot(log_epochs, log_train_loss, label="Train")
    axes[0].plot(log_epochs, log_test_loss, label="Test")
    axes[0].set_xlabel("Epoch"); axes[0].set_ylabel("CE loss")
    axes[0].set_title("Cross-entropy loss"); axes[0].set_yscale("log")
    axes[0].legend(); axes[0].grid(True, alpha=0.3)

    axes[1].plot(log_epochs, log_train_acc, label="Train")
    axes[1].plot(log_epochs, log_test_acc, label="Test")
    axes[1].set_xlabel("Epoch"); axes[1].set_ylabel("Accuracy")
    axes[1].set_title("Accuracy"); axes[1].legend()
    axes[1].grid(True, alpha=0.3)

    axes[2].plot(log_epochs, log_gzip_ratio, color="tab:purple")
    axes[2].set_xlabel("Epoch"); axes[2].set_ylabel("compressed / raw")
    axes[2].set_title("Gzip compression ratio of weights")
    axes[2].grid(True, alpha=0.3)

    plt.tight_layout()
    plt.savefig("grokking_gzip_curves.png", dpi=150)
    print("Saved plot to grokking_gzip_curves.png")
    wandb.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Grokking with gzip regularizer")
    parser.add_argument("--lambda-gzip", type=float, default=1.0,
                        help="Strength of the gzip-size penalty (default: 1.0). "
                             "Set to 0 to disable the regularizer (logging only).")
    parser.add_argument("--spsa-c", type=float, default=1e-3,
                        help="SPSA perturbation magnitude (default: 1e-3).")
    args = parser.parse_args()
    train(lambda_gzip=args.lambda_gzip, spsa_c=args.spsa_c)
