"""
Grokking experiment: training a transformer to learn modular addition (mod P).
Based on Power et al. / Nanda et al.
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
import wandb

matplotlib.use("Agg")


# ---------------------------------------------------------------------------
# Hyperparameters
# ---------------------------------------------------------------------------
P = 113                # modular arithmetic prime
D_MODEL = 128          # embedding dimension
N_HEADS = 4            # attention heads
D_HEAD = D_MODEL // N_HEADS  # 32
D_MLP = 512            # MLP hidden dim
N_LAYERS = 1           # transformer depth
SEQ_LEN = 3            # tokens: [a, b, =]
VOCAB_SIZE = P + 1     # 0..P-1 plus "=" token
EQ_TOKEN = P           # "=" is token index 113

FRAC_TRAIN = 0.30
N_TEST = 2000
LR = 1e-3
WEIGHT_DECAY = 1
EPOCHS = 40_000
LOG_EVERY = 200


# ---------------------------------------------------------------------------
# STE INT8 Quantization
# ---------------------------------------------------------------------------
class _STEQuantize(torch.autograd.Function):
    """Fake-quantize to INT8: round to 256 uniform levels, STE backward."""

    @staticmethod
    def forward(ctx, w):
        scale = w.abs().max()
        if scale < 1e-12:
            return w
        # Map to [-127, 127], round, map back
        w_int = (w / scale * 127).round().clamp(-127, 127)
        return w_int * (scale / 127)

    @staticmethod
    def backward(ctx, grad_output):
        return grad_output  # straight-through


def ste_int8_quantize(w):
    return _STEQuantize.apply(w)


class QuantizedLinear(nn.Linear):
    """Linear layer that quantizes weights to INT8 in the forward pass via STE."""

    def forward(self, x):
        return F.linear(x, ste_int8_quantize(self.weight), self.bias)


class QuantizedEmbedding(nn.Embedding):
    """Embedding layer that quantizes weights to INT8 in the forward pass via STE."""

    def forward(self, x):
        return F.embedding(x, ste_int8_quantize(self.weight), self.padding_idx,
                           self.max_norm, self.norm_type, self.scale_grad_by_freq,
                           self.sparse)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------
class Attention(nn.Module):
    def __init__(self):
        super().__init__()
        self.W_Q = QuantizedLinear(D_MODEL, D_MODEL, bias=False)
        self.W_K = QuantizedLinear(D_MODEL, D_MODEL, bias=False)
        self.W_V = QuantizedLinear(D_MODEL, D_MODEL, bias=False)
        self.W_O = QuantizedLinear(D_MODEL, D_MODEL, bias=False)

    def forward(self, x):
        B, T, _ = x.shape
        q = self.W_Q(x).view(B, T, N_HEADS, D_HEAD).transpose(1, 2)
        k = self.W_K(x).view(B, T, N_HEADS, D_HEAD).transpose(1, 2)
        v = self.W_V(x).view(B, T, N_HEADS, D_HEAD).transpose(1, 2)

        scale = 1.0 / math.sqrt(D_HEAD)
        attn = (q @ k.transpose(-2, -1)) * scale
        attn = attn.softmax(dim=-1)
        out = (attn @ v).transpose(1, 2).contiguous().view(B, T, D_MODEL)
        return self.W_O(out)


class MLP(nn.Module):
    def __init__(self):
        super().__init__()
        self.fc1 = QuantizedLinear(D_MODEL, D_MLP)
        self.fc2 = QuantizedLinear(D_MLP, D_MODEL)

    def forward(self, x):
        return self.fc2(F.relu(self.fc1(x)))


class TransformerBlock(nn.Module):
    def __init__(self):
        super().__init__()
        self.attn = Attention()
        self.mlp = MLP()

    def forward(self, x):
        x = x + self.attn(x)
        x = x + self.mlp(x)
        return x


class GrokkingTransformer(nn.Module):
    def __init__(self):
        super().__init__()
        self.tok_embed = QuantizedEmbedding(VOCAB_SIZE, D_MODEL)
        self.pos_embed = QuantizedEmbedding(SEQ_LEN, D_MODEL)
        self.blocks = nn.ModuleList([TransformerBlock() for _ in range(N_LAYERS)])
        self.unembed = QuantizedLinear(D_MODEL, P, bias=False)  # predict one of P classes

    def forward(self, tokens):
        """tokens: (B, 3) — [a, b, =]"""
        B, T = tokens.shape
        positions = torch.arange(T, device=tokens.device)
        x = self.tok_embed(tokens) + self.pos_embed(positions)
        for block in self.blocks:
            x = block(x)
        # Read logits from the "=" position (index 2)
        logits = self.unembed(x[:, 2, :])  # (B, P)
        return logits


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def make_datasets(device):
    """Create all (a, b) pairs mod P, split into train / test."""
    all_a = torch.arange(P, device=device).repeat_interleave(P)
    all_b = torch.arange(P, device=device).repeat(P)
    all_c = (all_a + all_b) % P  # labels

    n_total = P * P  # 12769
    perm = torch.randperm(n_total, device=device)
    n_train = int(FRAC_TRAIN * n_total)

    train_idx = perm[:n_train]
    remaining = perm[n_train:]
    test_idx = remaining[:N_TEST]

    eq = torch.full((n_total,), EQ_TOKEN, device=device, dtype=torch.long)
    tokens = torch.stack([all_a, all_b, eq], dim=1)  # (n_total, 3)

    train_tokens, train_labels = tokens[train_idx], all_c[train_idx]
    test_tokens, test_labels = tokens[test_idx], all_c[test_idx]

    return train_tokens, train_labels, test_tokens, test_labels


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
# Top-K Hessian eigenvalues via Lanczos with Hessian-vector products
# ---------------------------------------------------------------------------
def _hessian_vector_product(model, tokens, labels, params, v):
    """Compute Hv where H is the Hessian of the loss w.r.t. params."""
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
    """Estimate the top-k eigenvalues of the Hessian using the Lanczos algorithm."""
    params = [p for p in model.parameters() if p.requires_grad]

    # Initial random unit vector
    q = [torch.randn_like(p) for p in params]
    norm = _vec_norm(q)
    q = [qi / norm for qi in q]

    # Lanczos vectors and tridiagonal entries
    qs = [q]
    alphas = []
    betas = []

    for j in range(n_lanczos):
        # w = H @ q_j
        w = _hessian_vector_product(model, tokens, labels, params, qs[j])

        # alpha_j = q_j^T w
        alpha = _vec_dot(qs[j], w)
        alphas.append(alpha)

        # w = w - alpha_j * q_j - beta_{j-1} * q_{j-1}
        w = _vec_add(w, qs[j], alpha=1.0, beta=-alpha)
        if j > 0:
            w = _vec_add(w, qs[j - 1], alpha=1.0, beta=-betas[j - 1])

        beta = _vec_norm(w)
        if beta < 1e-10:
            break
        betas.append(beta)
        q_new = [wi / beta for wi in w]
        qs.append(q_new)

    # Build tridiagonal matrix and solve for eigenvalues
    m = len(alphas)
    T = np.zeros((m, m))
    for i in range(m):
        T[i, i] = alphas[i]
    for i in range(min(len(betas), m - 1)):
        T[i, i + 1] = betas[i]
        T[i + 1, i] = betas[i]

    eigenvalues = np.linalg.eigvalsh(T)
    # Return top-k in descending order
    return np.sort(eigenvalues)[::-1][:k].copy()


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------
def make_eigenvalue_bar_chart(log_epochs, log_eigenvalues):
    """Create a bar chart: x=epoch, y=eigenvalue, bars for top 100 per epoch."""
    fig, ax = plt.subplots(figsize=(20, 6))
    n_eigs = len(log_eigenvalues[0])
    bar_width = (log_epochs[1] - log_epochs[0]) * 0.8 / n_eigs if len(log_epochs) > 1 else 1.0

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


def train(compute_eigenvalues=True):
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    print(f"Using device: {device}")
    print(f"Hessian eigenvalues: {'enabled' if compute_eigenvalues else 'disabled'}")

    torch.manual_seed(42)
    train_tokens, train_labels, test_tokens, test_labels = make_datasets(device)
    print(f"Train size: {len(train_tokens)}, Test size: {len(test_tokens)}")

    model = GrokkingTransformer().to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model parameters: {n_params:,}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)

    wandb.init(
        project="grokking",
        config={
            "P": P, "d_model": D_MODEL, "n_heads": N_HEADS, "d_mlp": D_MLP,
            "n_layers": N_LAYERS, "frac_train": FRAC_TRAIN, "n_test": N_TEST,
            "lr": LR, "weight_decay": WEIGHT_DECAY, "epochs": EPOCHS,
            "n_params": n_params, "compute_eigenvalues": compute_eigenvalues,
        },
    )

    # Logging buffers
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

            log_dict = {
                "train/loss": train_loss,
                "train/accuracy": train_acc,
                "test/loss": test_loss,
                "test/accuracy": test_acc,
                "epoch": epoch,
            }

            eig_str = ""
            if compute_eigenvalues:
                eigs = top_k_hessian_eigenvalues(model, train_tokens, train_labels, k=100)
                log_eigenvalues.append(eigs)

                log_dict["hessian/lambda_max"] = eigs[0]
                log_dict["hessian/lambda_top10_mean"] = float(np.mean(eigs[:10]))
                for i, ev in enumerate(eigs):
                    log_dict[f"hessian/eigenvalue_{i}"] = float(ev)

                fig_bar, ax_bar = plt.subplots(figsize=(10, 4))
                ax_bar.bar(range(len(eigs)), eigs, color="tab:red", alpha=0.7)
                ax_bar.set_xlabel("Eigenvalue index (descending)")
                ax_bar.set_ylabel("Eigenvalue")
                ax_bar.set_title(f"Hessian Spectrum — Epoch {epoch}")
                ax_bar.grid(True, alpha=0.3, axis="y")
                plt.tight_layout()
                log_dict["hessian/spectrum"] = wandb.Image(fig_bar)
                plt.close(fig_bar)

                eig_str = f" | λ_max {eigs[0]:.4f}"

            wandb.log(log_dict, step=epoch)

            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:>6d} | "
                f"Train loss {train_loss:.4f}  acc {train_acc:.4f} | "
                f"Test loss {test_loss:.4f}  acc {test_acc:.4f}"
                f"{eig_str} | "
                f"{elapsed:.1f}s"
            )

    # ------------------------------------------------------------------
    # Final plots (saved locally)
    # ------------------------------------------------------------------
    n_plots = 3 if compute_eigenvalues else 2
    fig, axes = plt.subplots(1, n_plots, figsize=(7 * n_plots, 5))

    axes[0].plot(log_epochs, log_train_loss, label="Train loss")
    axes[0].plot(log_epochs, log_test_loss, label="Test loss")
    axes[0].set_xlabel("Epoch")
    axes[0].set_ylabel("Loss")
    axes[0].set_title("Loss")
    axes[0].set_yscale("log")
    axes[0].legend()
    axes[0].grid(True, alpha=0.3)

    axes[1].plot(log_epochs, log_train_acc, label="Train accuracy")
    axes[1].plot(log_epochs, log_test_acc, label="Test accuracy")
    axes[1].set_xlabel("Epoch")
    axes[1].set_ylabel("Accuracy")
    axes[1].set_title("Accuracy")
    axes[1].legend()
    axes[1].grid(True, alpha=0.3)

    if compute_eigenvalues:
        top_eigs = [e[0] for e in log_eigenvalues]
        axes[2].plot(log_epochs, top_eigs, label="λ_max", color="tab:red")
        axes[2].set_xlabel("Epoch")
        axes[2].set_ylabel("Top Hessian Eigenvalue")
        axes[2].set_title("Hessian Sharpness (λ_max)")
        axes[2].legend()
        axes[2].grid(True, alpha=0.3)

    plt.tight_layout()
    plt.savefig("grokking_curves.png", dpi=150)
    print("Saved plots to grokking_curves.png")

    if compute_eigenvalues:
        fig_eig = make_eigenvalue_bar_chart(log_epochs, log_eigenvalues)
        fig_eig.savefig("hessian_eigenvalues.png", dpi=150)
        wandb.log({"hessian/eigenvalue_evolution": wandb.Image(fig_eig)})
        plt.close(fig_eig)
        print("Saved eigenvalue plot to hessian_eigenvalues.png")

    wandb.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Grokking experiment")
    parser.add_argument("--no-eigenvalues", action="store_true",
                        help="Disable Hessian eigenvalue computation")
    args = parser.parse_args()
    train(compute_eigenvalues=not args.no_eigenvalues)
