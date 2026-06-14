"""
Gradient–Hessian alignment analysis for sparse parity grokking.

Trains a transformer on sparse parity and at each logging step:
  1. Computes the top-k Hessian eigenvectors via Lanczos with full reorthogonalization
  2. Computes the training loss gradient
  3. Projects the gradient onto the Hessian eigenbasis

This reveals how much the gradient aligns with the sharpest curvature
directions during the memorisation-to-generalisation phase transition.

Usage:
    python train_gradient_alignment.py --n 20 --k 3
    python train_gradient_alignment.py --n 20 --k 3 --n-eig 20 --n-lanczos 100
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


D_MODEL = 128
N_HEADS = 4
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
    def __init__(self, n_bits, d_model=D_MODEL, n_heads=N_HEADS, d_mlp=D_MLP,
                 n_layers=N_LAYERS):
        super().__init__()
        self.tok_embed = nn.Embedding(3, d_model)
        self.pos_embed = nn.Embedding(n_bits + 1, d_model)
        self.blocks = nn.ModuleList(
            [TransformerBlock(d_model, n_heads, d_mlp) for _ in range(n_layers)]
        )
        self.unembed = nn.Linear(d_model, 2, bias=False)

    def forward(self, tokens):
        B, T = tokens.shape
        positions = torch.arange(T, device=tokens.device)
        x = self.tok_embed(tokens) + self.pos_embed(positions)
        for block in self.blocks:
            x = block(x)
        return self.unembed(x[:, -1, :])


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def make_datasets(n, k, frac_train, device, seed=42):
    rng = np.random.default_rng(seed)
    S = np.sort(rng.choice(n, size=k, replace=False))
    print(f"Hidden parity bits: {S.tolist()}")

    n_total = 2 ** n
    all_ints = np.arange(n_total, dtype=np.int64)
    bits = ((all_ints[:, None] >> np.arange(n - 1, -1, -1)[None, :]) & 1).astype(
        np.int64
    )
    labels = bits[:, S].sum(axis=1) % 2
    eq_col = np.full((n_total, 1), 2, dtype=np.int64)
    tokens = np.concatenate([bits, eq_col], axis=1)

    perm = rng.permutation(n_total)
    n_train = int(frac_train * n_total)
    train_idx, test_idx = perm[:n_train], perm[n_train:]

    return (
        torch.tensor(tokens[train_idx], device=device),
        torch.tensor(labels[train_idx], device=device),
        torch.tensor(tokens[test_idx], device=device),
        torch.tensor(labels[test_idx], device=device),
        S,
    )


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
# Hessian eigenpairs via Lanczos with full reorthogonalisation
# ---------------------------------------------------------------------------
def top_k_hessian_eigen(model, tokens, labels, k=20, n_lanczos=100):
    """Return (eigenvalues[k], ritz_vectors[k, n_params]) for the top-k Hessian eigenpairs."""
    params = [p for p in model.parameters() if p.requires_grad]
    shapes = [p.shape for p in params]
    sizes = [p.numel() for p in params]
    n_params = sum(sizes)
    device = params[0].device

    def unflatten(flat):
        parts, offset = [], 0
        for shape, sz in zip(shapes, sizes):
            parts.append(flat[offset:offset + sz].reshape(shape))
            offset += sz
        return parts

    def hvp(v_flat):
        v = unflatten(v_flat)
        logits = model(tokens)
        loss = F.cross_entropy(logits, labels)
        grads = torch.autograd.grad(loss, params, create_graph=True)
        gv = sum((g * vi).sum() for g, vi in zip(grads, v))
        hv = torch.autograd.grad(gv, params)
        return torch.cat([h.detach().reshape(-1) for h in hv])

    Q = torch.zeros(n_lanczos + 1, n_params, device=device)
    q = torch.randn(n_params, device=device)
    Q[0] = q / q.norm()

    alphas, betas = [], []

    for j in range(n_lanczos):
        w = hvp(Q[j])
        alpha = Q[j].dot(w).item()
        alphas.append(alpha)

        w -= alpha * Q[j]
        if j > 0:
            w -= betas[j - 1] * Q[j - 1]

        for i in range(j + 1):
            w -= Q[i].dot(w) * Q[i]

        beta = w.norm().item()
        if beta < 1e-10:
            break
        betas.append(beta)
        Q[j + 1] = w / beta

    m = len(alphas)
    T = np.zeros((m, m))
    for i in range(m):
        T[i, i] = alphas[i]
    for i in range(min(len(betas), m - 1)):
        T[i, i + 1] = betas[i]
        T[i + 1, i] = betas[i]

    eig_vals, eig_vecs = np.linalg.eigh(T)
    idx = np.argsort(eig_vals)[::-1]
    top_k = min(k, m)
    eig_vals = eig_vals[idx][:top_k]
    eig_vecs_np = eig_vecs[:, idx][:, :top_k]

    Q_used = Q[:m]
    coeffs = torch.tensor(eig_vecs_np, dtype=Q_used.dtype, device=device)
    ritz = coeffs.T @ Q_used
    ritz = ritz / ritz.norm(dim=1, keepdim=True).clamp(min=1e-10)

    return eig_vals.copy(), ritz


# ---------------------------------------------------------------------------
# Gradient
# ---------------------------------------------------------------------------
def compute_gradient_flat(model, tokens, labels):
    params = [p for p in model.parameters() if p.requires_grad]
    model.zero_grad()
    logits = model(tokens)
    loss = F.cross_entropy(logits, labels)
    loss.backward()
    grad = torch.cat([p.grad.detach().clone().reshape(-1) for p in params])
    model.zero_grad()
    return grad


# ---------------------------------------------------------------------------
# Alignment metrics
# ---------------------------------------------------------------------------
def gradient_eigenvector_alignment(grad_flat, ritz_vectors):
    """
    Returns:
      cosines  — cos(∇L, vᵢ) for each eigenvector (signed)
      cumulative — cumulative fraction of ‖∇L‖² captured by top-1..top-k
    """
    grad_norm = grad_flat.norm().item()
    k = ritz_vectors.shape[0]

    if grad_norm < 1e-12:
        return np.zeros(k), np.zeros(k)

    projections = ritz_vectors @ grad_flat
    cosines = (projections / grad_norm).cpu().numpy()
    cumulative = np.cumsum((projections ** 2).cpu().numpy()) / (grad_norm ** 2)
    return cosines, cumulative


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------
def train(args):
    n, k = args.n, args.k
    n_eig, n_lanczos = args.n_eig, args.n_lanczos

    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    print(f"Device: {device}")
    print(f"Sparse parity: n={n}, k={k}")
    print(f"Hessian analysis: top-{n_eig} eigenvectors, {n_lanczos} Lanczos steps")

    if n > 20:
        print(f"WARNING: 2^{n} = {2**n} examples — may be very large")

    torch.manual_seed(42)
    train_tokens, train_labels, test_tokens, test_labels, S = make_datasets(
        n, k, FRAC_TRAIN, device
    )
    print(f"Train: {len(train_tokens)}, Test: {len(test_tokens)}")

    model = ParityTransformer(n).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Parameters: {n_params:,}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)

    log_epochs = []
    log_train_loss, log_test_loss = [], []
    log_train_acc, log_test_acc = [], []
    log_eigenvalues = []
    log_cosines = []
    log_cumulative = []
    log_grad_norm = []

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

            grad_flat = compute_gradient_flat(model, train_tokens, train_labels)
            gnorm = grad_flat.norm().item()

            eig_vals, ritz_vecs = top_k_hessian_eigen(
                model, train_tokens, train_labels, k=n_eig, n_lanczos=n_lanczos
            )

            cosines, cumulative = gradient_eigenvector_alignment(grad_flat, ritz_vecs)

            log_epochs.append(epoch)
            log_train_loss.append(train_loss)
            log_test_loss.append(test_loss)
            log_train_acc.append(train_acc)
            log_test_acc.append(test_acc)
            log_eigenvalues.append(eig_vals)
            log_cosines.append(cosines)
            log_cumulative.append(cumulative)
            log_grad_norm.append(gnorm)

            top1_cos = abs(cosines[0]) if len(cosines) > 0 else 0
            cum5 = cumulative[min(4, len(cumulative) - 1)] if len(cumulative) > 0 else 0
            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:>6d} | "
                f"Train {train_loss:.4f}/{train_acc:.4f} | "
                f"Test {test_loss:.4f}/{test_acc:.4f} | "
                f"lam1 {eig_vals[0]:.2f} | "
                f"|cos1| {top1_cos:.4f} | "
                f"cum5 {cum5:.4f} | "
                f"||g|| {gnorm:.4e} | "
                f"{elapsed:.1f}s"
            )

    # ------------------------------------------------------------------
    # Plots
    # ------------------------------------------------------------------
    log_eigenvalues = np.array(log_eigenvalues)
    log_cosines = np.array(log_cosines)
    log_cumulative = np.array(log_cumulative)

    fig, axes = plt.subplots(2, 3, figsize=(21, 10))

    # (0,0) Loss
    ax = axes[0, 0]
    ax.plot(log_epochs, log_train_loss, label="Train")
    ax.plot(log_epochs, log_test_loss, label="Test")
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Loss")
    ax.set_title(f"Loss  (n={n}, k={k})")
    ax.set_yscale("log")
    ax.legend()
    ax.grid(True, alpha=0.3)

    # (0,1) Accuracy
    ax = axes[0, 1]
    ax.plot(log_epochs, log_train_acc, label="Train")
    ax.plot(log_epochs, log_test_acc, label="Test")
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Accuracy")
    ax.set_title(f"Accuracy  (n={n}, k={k})")
    ax.legend()
    ax.grid(True, alpha=0.3)

    # (0,2) Top eigenvalue + gradient norm (dual axis)
    ax = axes[0, 2]
    ln1 = ax.plot(log_epochs, log_eigenvalues[:, 0], color="tab:red", label=r"$\lambda_1$")
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"Top eigenvalue $\lambda_1$", color="tab:red")
    ax.tick_params(axis="y", labelcolor="tab:red")
    ax2 = ax.twinx()
    ln2 = ax2.plot(log_epochs, log_grad_norm, color="tab:blue", alpha=0.7,
                   label=r"$\|\nabla L\|$")
    ax2.set_ylabel(r"$\|\nabla L\|$", color="tab:blue")
    ax2.tick_params(axis="y", labelcolor="tab:blue")
    ax2.set_yscale("log")
    lns = ln1 + ln2
    ax.legend(lns, [l.get_label() for l in lns], loc="upper right")
    ax.set_title("Sharpness & Gradient Norm")
    ax.grid(True, alpha=0.3)

    # (1,0) Cumulative gradient fraction in top-k eigenspace
    ax = axes[1, 0]
    for ki in [1, 5, 10, 20]:
        ki_idx = min(ki, log_cumulative.shape[1]) - 1
        ax.plot(log_epochs, log_cumulative[:, ki_idx], label=f"Top-{ki}")
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"Fraction of $\|\nabla L\|^2$")
    ax.set_title("Gradient Projection onto Top-k Eigenspace")
    ax.set_ylim(-0.05, 1.05)
    ax.legend()
    ax.grid(True, alpha=0.3)

    # (1,1) Individual |cos| for top eigenvectors
    ax = axes[1, 1]
    for i in range(min(5, log_cosines.shape[1])):
        ax.plot(log_epochs, np.abs(log_cosines[:, i]), label=rf"$v_{{{i+1}}}$",
                alpha=0.8)
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"$|\cos(\nabla L,\, v_i)|$")
    ax.set_title(r"Gradient–Eigenvector Cosine Similarity")
    ax.set_ylim(-0.05, 1.05)
    ax.legend()
    ax.grid(True, alpha=0.3)

    # (1,2) Heatmap of |cos| for all tracked eigenvectors
    ax = axes[1, 2]
    n_display = min(n_eig, log_cosines.shape[1])
    im = ax.imshow(
        np.abs(log_cosines[:, :n_display]).T,
        aspect="auto",
        origin="lower",
        cmap="inferno",
        vmin=0,
        vmax=1,
        extent=[log_epochs[0], log_epochs[-1], 0.5, n_display + 0.5],
    )
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Eigenvector index")
    ax.set_title(r"$|\cos(\nabla L,\, v_i)|$  Heatmap")
    plt.colorbar(im, ax=ax, label="|cos|")

    plt.tight_layout()
    out_name = f"gradient_alignment_n{n}_k{k}.png"
    plt.savefig(out_name, dpi=150)
    print(f"\nSaved {out_name}")
    plt.close("all")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Gradient–Hessian alignment for sparse parity grokking"
    )
    parser.add_argument("--n", type=int, default=20, help="Number of input bits")
    parser.add_argument("--k", type=int, default=3, help="Number of parity bits")
    parser.add_argument("--n-eig", type=int, default=20,
                        help="Number of top Hessian eigenvectors to track")
    parser.add_argument("--n-lanczos", type=int, default=100,
                        help="Lanczos iterations (should be > n_eig)")
    args = parser.parse_args()
    train(args)
