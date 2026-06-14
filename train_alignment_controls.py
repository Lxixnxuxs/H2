"""
Gradient–Hessian alignment: is it intrinsic to NN training or a high-d artifact?

Three null-hypothesis controls measured at each logging step alongside the
real gradient's projection onto the top Hessian eigenvectors:

  1. Random vectors   — sample random unit vectors, measure their cum-k
                        with the Hessian eigenbasis.  Kills the "any vector
                        aligns in high-d" hypothesis.

  2. Shuffled gradient — randomly permute the gradient's coordinates.
                         Preserves the coordinate-wise norm distribution but
                         destroys directional structure.

  3. Quadratic prediction — compute g_quad = H·(θ − θ_init) via one HVP.
                            Near a minimum the Taylor expansion gives
                            ∇L ≈ H·(θ − θ*), so if alignment is just a
                            quadratic artifact, g_quad should match the real
                            gradient's alignment.

Usage:
    python train_alignment_controls.py --n 10 --k 3
    python train_alignment_controls.py --n 20 --k 3 --n-eig 20 --n-lanczos 100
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
N_RANDOM_SAMPLES = 50


# ---------------------------------------------------------------------------
# Model (identical to train_gradient_alignment.py)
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
# Flat parameter helpers
# ---------------------------------------------------------------------------
def get_params_flat(model):
    return torch.cat([p.detach().reshape(-1) for p in model.parameters() if p.requires_grad])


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
# Hessian eigenpairs via Lanczos with full reorthogonalisation
# ---------------------------------------------------------------------------
def top_k_hessian_eigen(model, tokens, labels, k=20, n_lanczos=100):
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
    T_mat = np.zeros((m, m))
    for i in range(m):
        T_mat[i, i] = alphas[i]
    for i in range(min(len(betas), m - 1)):
        T_mat[i, i + 1] = betas[i]
        T_mat[i + 1, i] = betas[i]

    eig_vals, eig_vecs = np.linalg.eigh(T_mat)
    idx = np.argsort(eig_vals)[::-1]
    top_k = min(k, m)
    eig_vals = eig_vals[idx][:top_k]
    eig_vecs_np = eig_vecs[:, idx][:, :top_k]

    Q_used = Q[:m]
    coeffs = torch.tensor(eig_vecs_np, dtype=Q_used.dtype, device=device)
    ritz = coeffs.T @ Q_used
    ritz = ritz / ritz.norm(dim=1, keepdim=True).clamp(min=1e-10)

    return eig_vals.copy(), ritz, hvp


# ---------------------------------------------------------------------------
# Alignment metrics
# ---------------------------------------------------------------------------
def cumulative_alignment(vec, ritz_vectors):
    """Cumulative fraction of ||vec||^2 captured by top-1..top-k eigenvectors."""
    vec_norm_sq = vec.dot(vec).item()
    if vec_norm_sq < 1e-24:
        return np.zeros(ritz_vectors.shape[0])
    projections = ritz_vectors @ vec
    return np.cumsum((projections ** 2).cpu().numpy()) / vec_norm_sq


def cosine_similarities(vec, ritz_vectors):
    vec_norm = vec.norm().item()
    if vec_norm < 1e-12:
        return np.zeros(ritz_vectors.shape[0])
    projections = ritz_vectors @ vec
    return (projections / vec_norm).cpu().numpy()


# ---------------------------------------------------------------------------
# Control baselines
# ---------------------------------------------------------------------------
def random_vector_baseline(ritz_vectors, n_params, device, n_samples=N_RANDOM_SAMPLES):
    """Mean cumulative alignment of random unit vectors with the eigenbasis."""
    k = ritz_vectors.shape[0]
    cum_sum = np.zeros(k)
    for _ in range(n_samples):
        r = torch.randn(n_params, device=device)
        r = r / r.norm()
        cum_sum += cumulative_alignment(r, ritz_vectors)
    return cum_sum / n_samples


def shuffled_gradient_baseline(grad_flat, ritz_vectors, n_samples=N_RANDOM_SAMPLES):
    """Mean cumulative alignment of coordinate-permuted gradient copies."""
    k = ritz_vectors.shape[0]
    cum_sum = np.zeros(k)
    for _ in range(n_samples):
        perm = torch.randperm(grad_flat.shape[0], device=grad_flat.device)
        g_shuffled = grad_flat[perm]
        cum_sum += cumulative_alignment(g_shuffled, ritz_vectors)
    return cum_sum / n_samples


def quadratic_prediction_alignment(hvp_fn, theta_current, theta_init, ritz_vectors):
    """Cumulative alignment of H·(θ − θ_init) with the eigenbasis."""
    delta = theta_current - theta_init
    delta_norm = delta.norm().item()
    if delta_norm < 1e-12:
        return np.zeros(ritz_vectors.shape[0])
    g_quad = hvp_fn(delta)
    return cumulative_alignment(g_quad, ritz_vectors)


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
    print(f"Controls: {N_RANDOM_SAMPLES} random/shuffled samples per step")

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

    theta_init = get_params_flat(model).clone()

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)

    log_epochs = []
    log_train_loss, log_test_loss = [], []
    log_train_acc, log_test_acc = [], []
    log_eigenvalues = []
    log_grad_norm = []
    # cum5 for each source
    log_cum_grad = []
    log_cum_random = []
    log_cum_shuffled = []
    log_cum_quadratic = []
    # full cumulative curves
    log_cumcurve_grad = []
    log_cumcurve_random = []
    log_cumcurve_shuffled = []
    log_cumcurve_quadratic = []
    # cosines for gradient
    log_cosines = []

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

            eig_vals, ritz_vecs, hvp_fn = top_k_hessian_eigen(
                model, train_tokens, train_labels, k=n_eig, n_lanczos=n_lanczos
            )

            cum_grad = cumulative_alignment(grad_flat, ritz_vecs)
            cos_grad = cosine_similarities(grad_flat, ritz_vecs)
            cum_random = random_vector_baseline(ritz_vecs, n_params, device)
            cum_shuffled = shuffled_gradient_baseline(grad_flat, ritz_vecs)

            theta_now = get_params_flat(model)
            cum_quad = quadratic_prediction_alignment(
                hvp_fn, theta_now, theta_init, ritz_vecs
            )

            cum5_idx = min(4, len(cum_grad) - 1)

            log_epochs.append(epoch)
            log_train_loss.append(train_loss)
            log_test_loss.append(test_loss)
            log_train_acc.append(train_acc)
            log_test_acc.append(test_acc)
            log_eigenvalues.append(eig_vals)
            log_grad_norm.append(gnorm)
            log_cum_grad.append(cum_grad[cum5_idx])
            log_cum_random.append(cum_random[cum5_idx])
            log_cum_shuffled.append(cum_shuffled[cum5_idx])
            log_cum_quadratic.append(cum_quad[cum5_idx])
            log_cumcurve_grad.append(cum_grad)
            log_cumcurve_random.append(cum_random)
            log_cumcurve_shuffled.append(cum_shuffled)
            log_cumcurve_quadratic.append(cum_quad)
            log_cosines.append(cos_grad)

            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:>6d} | "
                f"Train {train_loss:.4f}/{train_acc:.4f} | "
                f"Test {test_loss:.4f}/{test_acc:.4f} | "
                f"lam1 {eig_vals[0]:.2f} | "
                f"cum5: grad {cum_grad[cum5_idx]:.4f}  "
                f"rand {cum_random[cum5_idx]:.4f}  "
                f"shuf {cum_shuffled[cum5_idx]:.4f}  "
                f"quad {cum_quad[cum5_idx]:.4f} | "
                f"||g|| {gnorm:.4e} | "
                f"{elapsed:.1f}s"
            )

    # ------------------------------------------------------------------
    # Plots — 3×3 grid
    # ------------------------------------------------------------------
    log_eigenvalues = np.array(log_eigenvalues)
    log_cosines = np.array(log_cosines)
    log_cumcurve_grad = np.array(log_cumcurve_grad)
    log_cumcurve_random = np.array(log_cumcurve_random)
    log_cumcurve_shuffled = np.array(log_cumcurve_shuffled)
    log_cumcurve_quadratic = np.array(log_cumcurve_quadratic)

    fig, axes = plt.subplots(3, 3, figsize=(21, 15))

    # --- Row 0: basics ---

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

    # (0,2) Top eigenvalue + gradient norm
    ax = axes[0, 2]
    ln1 = ax.plot(log_epochs, log_eigenvalues[:, 0], color="tab:red",
                  label=r"$\lambda_1$")
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"$\lambda_1$", color="tab:red")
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

    # --- Row 1: the main comparison ---

    # (1,0) cum5 over training: gradient vs all controls
    ax = axes[1, 0]
    ax.plot(log_epochs, log_cum_grad, label="Gradient", color="tab:blue", linewidth=2)
    ax.plot(log_epochs, log_cum_quadratic, label="Quadratic H·(θ−θ₀)",
            color="tab:orange", linewidth=2)
    ax.plot(log_epochs, log_cum_shuffled, label="Shuffled grad",
            color="tab:green", linestyle="--")
    ax.plot(log_epochs, log_cum_random, label="Random vectors",
            color="tab:gray", linestyle=":")
    ax.axhline(y=5 / n_params, color="black", linestyle=":", alpha=0.5,
               label=f"Chance ({5/n_params:.1e})")
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"Fraction of $\|v\|^2$ in top-5 eigenspace")
    ax.set_title("Cum-5 Alignment: Gradient vs Controls")
    ax.set_ylim(-0.05, 1.05)
    ax.legend(fontsize=8)
    ax.grid(True, alpha=0.3)

    # (1,1) cum-k for different k, gradient only
    ax = axes[1, 1]
    for ki in [1, 5, 10, 20]:
        ki_idx = min(ki, log_cumcurve_grad.shape[1]) - 1
        ax.plot(log_epochs, log_cumcurve_grad[:, ki_idx], label=f"Top-{ki}")
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"Fraction of $\|\nabla L\|^2$")
    ax.set_title("Gradient Projection by Subspace Size")
    ax.set_ylim(-0.05, 1.05)
    ax.legend()
    ax.grid(True, alpha=0.3)

    # (1,2) Excess alignment = gradient cum5 − quadratic cum5
    ax = axes[1, 2]
    excess_over_quad = np.array(log_cum_grad) - np.array(log_cum_quadratic)
    excess_over_rand = np.array(log_cum_grad) - np.array(log_cum_random)
    ax.plot(log_epochs, excess_over_quad, label="Grad − Quadratic",
            color="tab:orange", linewidth=2)
    ax.plot(log_epochs, excess_over_rand, label="Grad − Random",
            color="tab:gray", linestyle="--")
    ax.axhline(y=0, color="black", linestyle="-", alpha=0.3)
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Excess alignment")
    ax.set_title("Excess Cum-5 over Baselines")
    ax.legend()
    ax.grid(True, alpha=0.3)

    # --- Row 2: deeper diagnostics ---

    # (2,0) Individual |cos| for top eigenvectors
    ax = axes[2, 0]
    for i in range(min(5, log_cosines.shape[1])):
        ax.plot(log_epochs, np.abs(log_cosines[:, i]), label=rf"$v_{{{i+1}}}$",
                alpha=0.8)
    ax.set_xlabel("Epoch")
    ax.set_ylabel(r"$|\cos(\nabla L,\, v_i)|$")
    ax.set_title("Gradient–Eigenvector Cosines")
    ax.set_ylim(-0.05, 1.05)
    ax.legend()
    ax.grid(True, alpha=0.3)

    # (2,1) Heatmap of |cos|
    ax = axes[2, 1]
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
    ax.set_title(r"$|\cos(\nabla L, v_i)|$ Heatmap")
    plt.colorbar(im, ax=ax, label="|cos|")

    # (2,2) Snapshot: cumulative alignment curves at 3 representative epochs
    ax = axes[2, 2]
    n_logged = len(log_epochs)
    snapshot_indices = [0, n_logged // 4, n_logged // 2, 3 * n_logged // 4, n_logged - 1]
    snapshot_indices = sorted(set(snapshot_indices))
    cmap_snap = plt.cm.cool(np.linspace(0, 1, len(snapshot_indices)))
    ks = np.arange(1, log_cumcurve_grad.shape[1] + 1)
    for idx, color in zip(snapshot_indices, cmap_snap):
        ep = log_epochs[idx]
        ax.plot(ks, log_cumcurve_grad[idx], color=color, linewidth=2,
                label=f"Grad ep {ep}")
        ax.plot(ks, log_cumcurve_quadratic[idx], color=color, linewidth=1,
                linestyle="--", alpha=0.6)
    ax.plot(ks, log_cumcurve_random[-1], color="gray", linestyle=":",
            label="Random (last)")
    ax.set_xlabel("Number of eigenvectors (k)")
    ax.set_ylabel(r"Cumulative fraction of $\|v\|^2$")
    ax.set_title("Alignment Curves (solid=grad, dashed=quadratic)")
    ax.set_ylim(-0.05, 1.05)
    ax.legend(fontsize=7, ncol=2)
    ax.grid(True, alpha=0.3)

    plt.tight_layout()
    out_name = f"alignment_controls_n{n}_k{k}.png"
    plt.savefig(out_name, dpi=150)
    print(f"\nSaved {out_name}")
    plt.close("all")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Gradient–Hessian alignment controls for sparse parity grokking"
    )
    parser.add_argument("--n", type=int, default=20, help="Number of input bits")
    parser.add_argument("--k", type=int, default=3, help="Number of parity bits")
    parser.add_argument("--n-eig", type=int, default=20,
                        help="Number of top Hessian eigenvectors to track")
    parser.add_argument("--n-lanczos", type=int, default=100,
                        help="Lanczos iterations (should be > n_eig)")
    args = parser.parse_args()
    train(args)
