"""
Sparse parity grokking experiment.

Train a transformer to learn the parity of a hidden subset of k bits
from an n-bit binary input.  This task challenges the standard
memorization-vs-generalisation dichotomy because the "algorithmic"
solution (identify k bits, XOR them) is not parametrically simpler
than memorisation.

Usage:
    python train_sparse_parity.py --n 20 --k 3
    python train_sparse_parity.py --n 20 --k 3 --no-eigenvalues
"""

import argparse
import math
import time

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
import matplotlib
import matplotlib.pyplot as plt

matplotlib.use("Agg")


# ---------------------------------------------------------------------------
# Default hyperparameters (overridable via CLI)
# ---------------------------------------------------------------------------
D_MODEL = 128
N_HEADS = 4
D_HEAD = D_MODEL // N_HEADS
D_MLP = 512
N_LAYERS = 1

FRAC_TRAIN = 0.30
LR = 1e-3
WEIGHT_DECAY = 1.0
EPOCHS = 40_000
LOG_EVERY = 200


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------
class Attention(nn.Module):
    def __init__(self, d_model, n_heads):
        super().__init__()
        self.n_heads = n_heads
        self.d_head = d_model // n_heads
        self.W_Q = nn.Linear(d_model, d_model, bias=False)
        self.W_K = nn.Linear(d_model, d_model, bias=False)
        self.W_V = nn.Linear(d_model, d_model, bias=False)
        self.W_O = nn.Linear(d_model, d_model, bias=False)

    def forward(self, x):
        B, T, _ = x.shape
        q = self.W_Q(x).view(B, T, self.n_heads, self.d_head).transpose(1, 2)
        k = self.W_K(x).view(B, T, self.n_heads, self.d_head).transpose(1, 2)
        v = self.W_V(x).view(B, T, self.n_heads, self.d_head).transpose(1, 2)

        scale = 1.0 / math.sqrt(self.d_head)
        attn = (q @ k.transpose(-2, -1)) * scale
        attn = attn.softmax(dim=-1)
        out = (attn @ v).transpose(1, 2).contiguous().view(B, T, -1)
        return self.W_O(out)


class MLP(nn.Module):
    def __init__(self, d_model, d_mlp):
        super().__init__()
        self.fc1 = nn.Linear(d_model, d_mlp)
        self.fc2 = nn.Linear(d_mlp, d_model)

    def forward(self, x):
        return self.fc2(F.relu(self.fc1(x)))


class TransformerBlock(nn.Module):
    def __init__(self, d_model, n_heads, d_mlp):
        super().__init__()
        self.attn = Attention(d_model, n_heads)
        self.mlp = MLP(d_model, d_mlp)

    def forward(self, x):
        x = x + self.attn(x)
        x = x + self.mlp(x)
        return x


class ParityTransformer(nn.Module):
    """Transformer for sparse parity.

    Input tokens: 0, 1 (bit values) and a readout token "=".
    Sequence: [x_0, x_1, ..., x_{n-1}, =]
    Output: 2-class logits read from the "=" position.
    """

    def __init__(self, n_bits, d_model=D_MODEL, n_heads=N_HEADS, d_mlp=D_MLP,
                 n_layers=N_LAYERS):
        super().__init__()
        self.n_bits = n_bits
        seq_len = n_bits + 1       # n bits + readout token
        vocab_size = 3             # 0, 1, "=" (token id 2)
        self.eq_token = 2

        self.tok_embed = nn.Embedding(vocab_size, d_model)
        self.pos_embed = nn.Embedding(seq_len, d_model)
        self.blocks = nn.ModuleList(
            [TransformerBlock(d_model, n_heads, d_mlp) for _ in range(n_layers)]
        )
        self.unembed = nn.Linear(d_model, 2, bias=False)  # binary classification

    def forward(self, tokens):
        B, T = tokens.shape
        positions = torch.arange(T, device=tokens.device)
        x = self.tok_embed(tokens) + self.pos_embed(positions)
        for block in self.blocks:
            x = block(x)
        logits = self.unembed(x[:, -1, :])  # read from "=" position
        return logits


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def make_datasets(n, k, frac_train, device, seed=42):
    """Build all 2^n binary strings, label by parity of k hidden bits."""
    rng = np.random.default_rng(seed)

    # Choose hidden subset S
    S = np.sort(rng.choice(n, size=k, replace=False))
    print(f"Hidden parity bits: {S.tolist()}")

    n_total = 2 ** n
    # Build all binary vectors as integers, then unpack
    all_ints = np.arange(n_total, dtype=np.int64)
    # Bit matrix: (n_total, n), MSB-first
    bits = ((all_ints[:, None] >> np.arange(n - 1, -1, -1)[None, :]) & 1).astype(
        np.int64
    )
    # Labels: parity of hidden bits
    labels = bits[:, S].sum(axis=1) % 2  # (n_total,)

    # Append readout token (id=2) to each sequence
    eq_col = np.full((n_total, 1), 2, dtype=np.int64)
    tokens = np.concatenate([bits, eq_col], axis=1)  # (n_total, n+1)

    # Shuffle and split
    perm = rng.permutation(n_total)
    n_train = int(frac_train * n_total)
    train_idx = perm[:n_train]
    test_idx = perm[n_train:]

    train_tokens = torch.tensor(tokens[train_idx], device=device)
    train_labels = torch.tensor(labels[train_idx], device=device)
    test_tokens = torch.tensor(tokens[test_idx], device=device)
    test_labels = torch.tensor(labels[test_idx], device=device)

    return train_tokens, train_labels, test_tokens, test_labels, S


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------
@torch.no_grad()
def evaluate(model, tokens, labels):
    logits = model(tokens)
    loss = F.cross_entropy(logits, labels)
    acc = (logits.argmax(dim=-1) == labels).float().mean()
    return loss.item(), acc.item()


# ---------------------------------------------------------------------------
# Top-K Hessian eigenvalues via Lanczos
# ---------------------------------------------------------------------------
def _hessian_vector_product(model, tokens, labels, params, v):
    logits = model(tokens)
    loss = F.cross_entropy(logits, labels)
    grads = torch.autograd.grad(loss, params, create_graph=True)
    grad_dot_v = sum((g * vi).sum() for g, vi in zip(grads, v))
    hv = torch.autograd.grad(grad_dot_v, params)
    return [h.detach() for h in hv]


def _vec_dot(a, b):
    return sum((ai * bi).sum().item() for ai, bi in zip(a, b))


def _vec_norm(a):
    return math.sqrt(sum((ai ** 2).sum().item() for ai in a))


def _vec_add(a, b, alpha=1.0, beta=1.0):
    return [alpha * ai + beta * bi for ai, bi in zip(a, b)]


def top_k_hessian_eigenvalues(model, tokens, labels, k=100, n_lanczos=200):
    params = [p for p in model.parameters() if p.requires_grad]

    q = [torch.randn_like(p) for p in params]
    norm = _vec_norm(q)
    q = [qi / norm for qi in q]

    qs = [q]
    alphas = []
    betas = []

    for j in range(n_lanczos):
        w = _hessian_vector_product(model, tokens, labels, params, qs[j])
        alpha = _vec_dot(qs[j], w)
        alphas.append(alpha)

        w = _vec_add(w, qs[j], alpha=1.0, beta=-alpha)
        if j > 0:
            w = _vec_add(w, qs[j - 1], alpha=1.0, beta=-betas[j - 1])

        beta = _vec_norm(w)
        if beta < 1e-10:
            break
        betas.append(beta)
        q_new = [wi / beta for wi in w]
        qs.append(q_new)

    m = len(alphas)
    T = np.zeros((m, m))
    for i in range(m):
        T[i, i] = alphas[i]
    for i in range(min(len(betas), m - 1)):
        T[i, i + 1] = betas[i]
        T[i + 1, i] = betas[i]

    eigenvalues = np.linalg.eigvalsh(T)
    return np.sort(eigenvalues)[::-1][:k].copy()


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------
def make_eigenvalue_bar_chart(log_epochs, log_eigenvalues):
    fig, ax = plt.subplots(figsize=(20, 6))
    n_eigs = len(log_eigenvalues[0])
    bar_width = (
        (log_epochs[1] - log_epochs[0]) * 0.8 / n_eigs if len(log_epochs) > 1 else 1.0
    )

    for step_idx, (epoch, eigs) in enumerate(zip(log_epochs, log_eigenvalues)):
        xs = epoch + np.arange(n_eigs) * bar_width - (n_eigs * bar_width / 2)
        colors = plt.cm.viridis(np.linspace(0, 1, n_eigs))
        ax.bar(xs, eigs, width=bar_width, color=colors, linewidth=0)

    ax.set_xlabel("Epoch")
    ax.set_ylabel("Eigenvalue")
    ax.set_title("Top 100 Hessian Eigenvalues per Epoch")
    ax.grid(True, alpha=0.3, axis="y")
    plt.tight_layout()
    return fig


def train(args):
    n = args.n
    k = args.k
    compute_eigenvalues = not args.no_eigenvalues

    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    print(f"Using device: {device}")
    print(f"Sparse parity: n={n}, k={k}")
    print(f"Hessian eigenvalues: {'enabled' if compute_eigenvalues else 'disabled'}")

    if n > 20:
        print(f"WARNING: 2^{n} = {2**n} examples — this may be very large")

    torch.manual_seed(42)
    train_tokens, train_labels, test_tokens, test_labels, S = make_datasets(
        n, k, FRAC_TRAIN, device
    )
    print(f"Train size: {len(train_tokens)}, Test size: {len(test_tokens)}")

    model = ParityTransformer(n).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model parameters: {n_params:,}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)

    log_epochs = []
    log_train_loss, log_test_loss = [], []
    log_train_acc, log_test_acc = [], []
    log_eigenvalues = []

    t0 = time.time()
    for epoch in range(1, EPOCHS + 1):
        model.train()
        logits = model(train_tokens)
        loss = F.cross_entropy(logits, train_labels)
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()

        if epoch % LOG_EVERY == 0 or epoch == 1:
            train_loss, train_acc = evaluate(model, train_tokens, train_labels)
            test_loss, test_acc = evaluate(model, test_tokens, test_labels)

            log_epochs.append(epoch)
            log_train_loss.append(train_loss)
            log_test_loss.append(test_loss)
            log_train_acc.append(train_acc)
            log_test_acc.append(test_acc)

            eig_str = ""
            if compute_eigenvalues:
                eigs = top_k_hessian_eigenvalues(
                    model, train_tokens, train_labels, k=100
                )
                log_eigenvalues.append(eigs)
                eig_str = f" | λ_max {eigs[0]:.4f}"

            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:>6d} | "
                f"Train loss {train_loss:.4f}  acc {train_acc:.4f} | "
                f"Test loss {test_loss:.4f}  acc {test_acc:.4f}"
                f"{eig_str} | "
                f"{elapsed:.1f}s"
            )

    # ------------------------------------------------------------------
    # Final plots
    # ------------------------------------------------------------------
    n_plots = 3 if compute_eigenvalues else 2
    fig, axes = plt.subplots(1, n_plots, figsize=(7 * n_plots, 5))

    axes[0].plot(log_epochs, log_train_loss, label="Train loss")
    axes[0].plot(log_epochs, log_test_loss, label="Test loss")
    axes[0].set_xlabel("Epoch")
    axes[0].set_ylabel("Loss")
    axes[0].set_title(f"Loss  (n={n}, k={k})")
    axes[0].set_yscale("log")
    axes[0].legend()
    axes[0].grid(True, alpha=0.3)

    axes[1].plot(log_epochs, log_train_acc, label="Train accuracy")
    axes[1].plot(log_epochs, log_test_acc, label="Test accuracy")
    axes[1].set_xlabel("Epoch")
    axes[1].set_ylabel("Accuracy")
    axes[1].set_title(f"Accuracy  (n={n}, k={k})")
    axes[1].legend()
    axes[1].grid(True, alpha=0.3)

    if compute_eigenvalues:
        top_eigs = [e[0] for e in log_eigenvalues]
        axes[2].plot(log_epochs, top_eigs, label="λ_max", color="tab:red")
        axes[2].set_xlabel("Epoch")
        axes[2].set_ylabel("Top Hessian Eigenvalue")
        axes[2].set_title(f"Hessian Sharpness  (n={n}, k={k})")
        axes[2].legend()
        axes[2].grid(True, alpha=0.3)

    plt.tight_layout()
    out_name = f"sparse_parity_n{n}_k{k}.png"
    plt.savefig(out_name, dpi=150)
    print(f"Saved plots to {out_name}")

    if compute_eigenvalues:
        fig_eig = make_eigenvalue_bar_chart(log_epochs, log_eigenvalues)
        eig_name = f"sparse_parity_hessian_n{n}_k{k}.png"
        fig_eig.savefig(eig_name, dpi=150)
        plt.close(fig_eig)
        print(f"Saved eigenvalue plot to {eig_name}")

    plt.close("all")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sparse parity grokking experiment")
    parser.add_argument("--n", type=int, default=20, help="Number of input bits")
    parser.add_argument("--k", type=int, default=3, help="Number of parity bits")
    parser.add_argument("--no-eigenvalues", action="store_true",
                        help="Disable Hessian eigenvalue computation")
    args = parser.parse_args()
    train(args)
