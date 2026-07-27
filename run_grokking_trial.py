"""Reproducible modular-addition grokking trial with initialization scaling."""

import argparse
import csv
import json
import math
import random
import time
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F


P, D_MODEL, N_HEADS, D_MLP, SEQ_LEN = 113, 128, 4, 512, 3
D_HEAD, VOCAB_SIZE, EQ_TOKEN = D_MODEL // N_HEADS, P + 1, P
FRAC_TRAIN, N_TEST, LR, WEIGHT_DECAY = 0.30, 2000, 1e-3, 1.0


class _STEQuantize(torch.autograd.Function):
    @staticmethod
    def forward(ctx, weight):
        scale = weight.abs().max()
        if scale < 1e-12:
            return weight
        return (weight / scale * 127).round().clamp(-127, 127) * (scale / 127)

    @staticmethod
    def backward(ctx, grad_output):
        return grad_output


def quantize(weight):
    return _STEQuantize.apply(weight)


class QuantizedLinear(nn.Linear):
    def forward(self, x):
        return F.linear(x, quantize(self.weight), self.bias)


class QuantizedEmbedding(nn.Embedding):
    def forward(self, x):
        return F.embedding(x, quantize(self.weight), self.padding_idx, self.max_norm,
                           self.norm_type, self.scale_grad_by_freq, self.sparse)


class Attention(nn.Module):
    def __init__(self):
        super().__init__()
        self.W_Q = QuantizedLinear(D_MODEL, D_MODEL, bias=False)
        self.W_K = QuantizedLinear(D_MODEL, D_MODEL, bias=False)
        self.W_V = QuantizedLinear(D_MODEL, D_MODEL, bias=False)
        self.W_O = QuantizedLinear(D_MODEL, D_MODEL, bias=False)

    def forward(self, x):
        batch, tokens, _ = x.shape
        q = self.W_Q(x).view(batch, tokens, N_HEADS, D_HEAD).transpose(1, 2)
        k = self.W_K(x).view(batch, tokens, N_HEADS, D_HEAD).transpose(1, 2)
        v = self.W_V(x).view(batch, tokens, N_HEADS, D_HEAD).transpose(1, 2)
        attention = (q @ k.transpose(-2, -1)) / math.sqrt(D_HEAD)
        output = (attention.softmax(dim=-1) @ v).transpose(1, 2)
        return self.W_O(output.contiguous().view(batch, tokens, D_MODEL))


class Block(nn.Module):
    def __init__(self):
        super().__init__()
        self.attn = Attention()
        self.fc1 = QuantizedLinear(D_MODEL, D_MLP)
        self.fc2 = QuantizedLinear(D_MLP, D_MODEL)

    def forward(self, x):
        x = x + self.attn(x)
        return x + self.fc2(F.relu(self.fc1(x)))


class GrokkingTransformer(nn.Module):
    def __init__(self):
        super().__init__()
        self.tok_embed = QuantizedEmbedding(VOCAB_SIZE, D_MODEL)
        self.pos_embed = QuantizedEmbedding(SEQ_LEN, D_MODEL)
        self.block = Block()
        self.unembed = QuantizedLinear(D_MODEL, P, bias=False)

    def forward(self, tokens):
        positions = torch.arange(tokens.shape[1], device=tokens.device)
        x = self.tok_embed(tokens) + self.pos_embed(positions)
        return self.unembed(self.block(x)[:, 2, :])


def datasets():
    all_a = torch.arange(P).repeat_interleave(P)
    all_b = torch.arange(P).repeat(P)
    labels = (all_a + all_b) % P
    indices = torch.randperm(P * P)
    n_train = int(FRAC_TRAIN * P * P)
    tokens = torch.stack([all_a, all_b, torch.full_like(all_a, EQ_TOKEN)], dim=1)
    train, test = indices[:n_train], indices[n_train:n_train + N_TEST]
    return tokens[train], labels[train], tokens[test], labels[test]


def norm(model):
    return math.sqrt(sum(parameter.float().square().sum().item() for parameter in model.parameters()))


@torch.no_grad()
def evaluate(model, tokens, labels):
    logits = model(tokens)
    return F.cross_entropy(logits, labels).item(), (logits.argmax(-1) == labels).float().mean().item()


def plot(rows, path, title):
    epochs = [r["epoch"] for r in rows]
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.5), layout="constrained")
    axes[0].plot(epochs, [r["train_loss"] for r in rows], label="train", lw=2)
    axes[0].plot(epochs, [r["test_loss"] for r in rows], label="test", lw=2)
    axes[0].set(title="Cross-entropy loss", xlabel="Epoch", ylabel="Loss")
    axes[1].plot(epochs, [r["train_accuracy"] for r in rows], label="train", lw=2)
    axes[1].plot(epochs, [r["test_accuracy"] for r in rows], label="test", lw=2)
    axes[1].set(title="Accuracy", xlabel="Epoch", ylabel="Accuracy", ylim=(-.02, 1.02))
    for axis in axes:
        axis.grid(alpha=.25); axis.legend(frameon=False)
    fig.suptitle(title, weight="bold")
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)


def write_metrics(rows, path):
    """Checkpoint measurements so a long CPU run remains inspectable."""
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def main(args):
    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    random.seed(args.seed); np.random.seed(args.seed); torch.manual_seed(args.seed)
    out = Path(args.output_dir) / args.name
    out.mkdir(parents=True, exist_ok=False)
    train_x, train_y, test_x, test_y = datasets()
    model = GrokkingTransformer()
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.mul_(args.init_scale)
        initial_logits = model(test_x)
    initial = {"parameter_l2_norm": norm(model), "logit_rms": initial_logits.square().mean().sqrt().item(),
               "logit_abs_mean": initial_logits.abs().mean().item(), "logit_max_abs": initial_logits.abs().max().item()}
    config = vars(args) | {"architecture": "train_grokking.py-compatible", "device": "cpu", "initial": initial}
    (out / "config.json").write_text(json.dumps(config, indent=2) + "\n")
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    print(json.dumps({"name": args.name, "initial": initial}, indent=2), flush=True)
    rows, started = [], time.time()
    for epoch in range(1, args.epochs + 1):
        model.train()
        loss = F.cross_entropy(model(train_x), train_y)
        optimizer.zero_grad(set_to_none=True); loss.backward(); optimizer.step()
        if epoch == 1 or epoch % args.log_every == 0 or epoch == args.epochs:
            model.eval()
            train_loss, train_acc = evaluate(model, train_x, train_y)
            test_loss, test_acc = evaluate(model, test_x, test_y)
            row = {"epoch": epoch, "elapsed_seconds": time.time() - started, "train_loss": train_loss,
                   "test_loss": test_loss, "train_accuracy": train_acc, "test_accuracy": test_acc,
                   "parameter_l2_norm": norm(model)}
            rows.append(row)
            write_metrics(rows, out / "metrics.csv")
            print(json.dumps(row), flush=True)
    write_metrics(rows, out / "metrics.csv")
    plot(rows, out / "curves.png", args.name)
    summary = {"name": args.name, "seed": args.seed, "init_scale": args.init_scale, "initial": initial,
               "final": rows[-1], "max_test_accuracy": max(r["test_accuracy"] for r in rows),
               "first_train_accuracy_1": next((r["epoch"] for r in rows if r["train_accuracy"] == 1.0), None),
               "first_test_accuracy_1": next((r["epoch"] for r in rows if r["test_accuracy"] == 1.0), None)}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--init-scale", type=float, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--epochs", type=int, default=40_000)
    parser.add_argument("--log-every", type=int, default=200)
    parser.add_argument("--lr", type=float, default=LR)
    parser.add_argument("--weight-decay", type=float, default=WEIGHT_DECAY)
    parser.add_argument("--threads", type=int, default=3)
    parser.add_argument("--output-dir", default="experiment_results")
    main(parser.parse_args())
