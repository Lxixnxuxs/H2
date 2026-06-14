"""
Grokking with a "weight utility" regularizer.

Total loss per step:
    L = CE
      + lambda_l1 * sum(|w|)                      # sparsity
      - lambda_util * utility                      # reward critical weights

utility ~= E_{w ~ saliency / Z}[ E_{x ~ batch}[ sigmoid((CE(drop w, x) - l0) / s0) ] ]

Saliency:  s(w) = sigmoid((|w| - tau) / beta)   — sharp gate around |w|=tau,
so weights with |w| << tau contribute ~nothing and weights with |w| >> tau
saturate (no differentiation between e.g. 0.05 vs 0.10).

Sampling is biased by s(w) (without IS correction): we deliberately only spend
compute on weights that look "alive". The estimator is biased, but it answers
"what happens if a typical alive weight gets dropped?" — which is what we want.
"""

import argparse
import time

import torch
import torch.nn.functional as F
from torch.func import functional_call
import matplotlib
import matplotlib.pyplot as plt
import wandb

from train_grokking import (
    GrokkingTransformer, make_datasets, evaluate,
    P, EQ_TOKEN, LR, WEIGHT_DECAY, EPOCHS, LOG_EVERY, ste_int8_quantize,
)

matplotlib.use("Agg")


DEFAULT_EXCLUDED_LOSS_KEY_FREQUENCIES = (14, 35, 41, 42, 52)
DEFAULT_EXCLUDED_LOSS_KEY_FREQS = "auto"


def saliency(w_abs, tau, beta):
    return torch.sigmoid((w_abs - tau) / beta)


def sample_weights(model, k, tau, beta):
    """Sample k weight locations weighted by detached saliency. Returns (name, local_flat_idx) list."""
    names, sals_list, sizes = [], [], []
    for name, p in model.named_parameters():
        names.append(name)
        sals_list.append(saliency(p.detach().abs().reshape(-1), tau, beta))
        sizes.append(p.numel())

    all_sals = torch.cat(sals_list)
    total = all_sals.sum()
    if total < 1e-12:
        probs = torch.full_like(all_sals, 1.0 / all_sals.numel())
    else:
        probs = all_sals / total

    k_eff = min(k, all_sals.numel())
    global_idxs = torch.multinomial(probs, k_eff, replacement=False).tolist()

    starts = [0]
    for s in sizes[:-1]:
        starts.append(starts[-1] + s)

    sampled = []
    for g in global_idxs:
        for i, start in enumerate(starts):
            if start <= g < start + sizes[i]:
                sampled.append((names[i], g - start))
                break
    return sampled


def utility_term(model, sampled, batch_tokens, batch_labels, l0, s0):
    """Differentiable utility estimate. Gradient flows through all params *except* the dropped scalar (per pass)."""
    base_params = dict(model.named_parameters())
    contribs = []
    for name, idx in sampled:
        p = base_params[name]
        p_flat = p.reshape(-1)
        mask = torch.ones_like(p_flat)
        mask[idx] = 0.0
        p_dropped = (p_flat * mask).reshape_as(p)
        params_call = {**base_params, name: p_dropped}

        logits = functional_call(model, params_call, (batch_tokens,))
        per_sample_ce = F.cross_entropy(logits, batch_labels, reduction="none")
        contribs.append(torch.sigmoid((per_sample_ce - l0) / s0).mean())
    return torch.stack(contribs).mean()


def parse_key_frequencies(value):
    value = value.strip()
    if value.lower() in {"auto", "detect"}:
        return None
    if not value:
        return ()
    return tuple(int(freq.strip()) for freq in value.split(",") if freq.strip())


@torch.no_grad()
def infer_key_frequencies(model, max_freqs, min_relative_norm):
    """Identify key frequencies by DFT of the neuron-logit map W_L."""
    block = model.blocks[-1]
    unembed_w = ste_int8_quantize(model.unembed.weight).detach().float().cpu()
    mlp_out_w = ste_int8_quantize(block.mlp.fc2.weight).detach().float().cpu()
    neuron_logit_map = unembed_w @ mlp_out_w

    fourier_components = torch.fft.fft(neuron_logit_map, dim=0)
    unique_norms = fourier_components[1:(P // 2) + 1].abs().norm(dim=1)
    max_norm = unique_norms.max()
    if max_norm < 1e-12:
        return ()

    nontrivial = torch.nonzero(unique_norms >= min_relative_norm * max_norm).flatten()
    if len(nontrivial) == 0:
        nontrivial = torch.argmax(unique_norms).reshape(1)

    ranked = nontrivial[torch.argsort(unique_norms[nontrivial], descending=True)]
    selected = (ranked[:max_freqs] + 1).tolist()
    return tuple(sorted(selected))


@torch.no_grad()
def excluded_loss(model, train_tokens, train_labels, key_frequencies, batch_size):
    """Training loss after zeroing the key-frequency logit components."""
    was_training = model.training
    model.eval()
    device = next(model.parameters()).device

    all_a = torch.arange(P, device=device).repeat_interleave(P)
    all_b = torch.arange(P, device=device).repeat(P)
    eq = torch.full_like(all_a, EQ_TOKEN)
    all_tokens = torch.stack([all_a, all_b, eq], dim=1)

    logits = []
    for start in range(0, len(all_tokens), batch_size):
        logits.append(model(all_tokens[start:start + batch_size]).detach().cpu())

    logits_grid = torch.cat(logits, dim=0).float().reshape(P, P, P)
    logits_fft = torch.fft.fft2(logits_grid, dim=(0, 1))

    for freq in key_frequencies:
        k = freq % P
        if k == 0:
            continue
        mirror_k = (-k) % P
        logits_fft[k, k, :].zero_()
        logits_fft[mirror_k, mirror_k, :].zero_()

    ablated_logits_grid = torch.fft.ifft2(logits_fft, dim=(0, 1)).real
    train_a = train_tokens[:, 0].detach().cpu()
    train_b = train_tokens[:, 1].detach().cpu()
    train_logits = ablated_logits_grid[train_a, train_b]
    loss = F.cross_entropy(train_logits, train_labels.detach().cpu())

    if was_training:
        model.train()
    return loss.item()


@torch.no_grad()
def fraction_near_zero(model, eps):
    n_total, n_small = 0, 0
    for p in model.parameters():
        n_total += p.numel()
        n_small += (p.abs() < eps).sum().item()
    return n_small / n_total


def train(args):
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    key_frequency_spec = parse_key_frequencies(args.excluded_loss_key_freqs)
    print(f"Using device: {device}")
    print(f"lambda_l1={args.lambda_l1}  lambda_util={args.lambda_util}  l0={args.l0}  s0={args.s0}")
    print(f"tau={args.tau}  beta={args.beta}  n_w={args.n_weight_samples}  n_d={args.n_data_samples}")
    print(f"excluded_loss_key_freqs={args.excluded_loss_key_freqs}")

    torch.manual_seed(42)
    train_tokens, train_labels, test_tokens, test_labels = make_datasets(device)
    print(f"Train size: {len(train_tokens)}, Test size: {len(test_tokens)}")

    model = GrokkingTransformer().to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model parameters: {n_params:,}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)

    wandb.init(
        project="grokking",
        name=f"util_l1{args.lambda_l1}_u{args.lambda_util}",
        config={
            "lr": LR, "weight_decay": WEIGHT_DECAY, "epochs": EPOCHS,
            "n_params": n_params,
            "lambda_l1": args.lambda_l1, "lambda_util": args.lambda_util,
            "l0": args.l0, "s0": args.s0, "tau": args.tau, "beta": args.beta,
            "n_weight_samples": args.n_weight_samples,
            "n_data_samples": args.n_data_samples,
            "excluded_loss_key_freqs": args.excluded_loss_key_freqs,
            "excluded_loss_max_key_freqs": args.excluded_loss_max_key_freqs,
            "excluded_loss_min_relative_norm": args.excluded_loss_min_relative_norm,
            "excluded_loss_batch_size": args.excluded_loss_batch_size,
        },
    )

    log_epochs = []
    log_train_loss, log_test_loss = [], []
    log_train_acc, log_test_acc = [], []
    log_excluded_loss = []
    log_l1, log_util, log_sparsity = [], [], []

    n_train = len(train_tokens)
    t0 = time.time()
    for epoch in range(1, EPOCHS + 1):
        model.train()

        logits = model(train_tokens)
        ce_loss = F.cross_entropy(logits, train_labels)

        l1 = sum(p.abs().sum() for p in model.parameters())

        if args.lambda_util > 0:
            sampled = sample_weights(model, args.n_weight_samples, args.tau, args.beta)
            data_idx = torch.randint(0, n_train, (args.n_data_samples,), device=device)
            util = utility_term(
                model, sampled,
                train_tokens[data_idx], train_labels[data_idx],
                args.l0, args.s0,
            )
        else:
            util = torch.tensor(0.0, device=device)

        total = ce_loss + args.lambda_l1 * l1 - args.lambda_util * util

        optimizer.zero_grad()
        total.backward()
        optimizer.step()

        if epoch % LOG_EVERY == 0 or epoch == 1:
            train_loss, train_acc = evaluate(model, train_tokens, train_labels)
            test_loss, test_acc = evaluate(model, test_tokens, test_labels)
            if key_frequency_spec is None:
                key_frequencies = infer_key_frequencies(
                    model,
                    args.excluded_loss_max_key_freqs,
                    args.excluded_loss_min_relative_norm,
                )
            else:
                key_frequencies = key_frequency_spec
            train_excluded_loss = excluded_loss(
                model, train_tokens, train_labels,
                key_frequencies, args.excluded_loss_batch_size,
            )
            sparsity = fraction_near_zero(model, eps=args.tau)

            log_epochs.append(epoch)
            log_train_loss.append(train_loss)
            log_test_loss.append(test_loss)
            log_train_acc.append(train_acc)
            log_test_acc.append(test_acc)
            log_excluded_loss.append(train_excluded_loss)
            log_l1.append(l1.item())
            log_util.append(util.item())
            log_sparsity.append(sparsity)

            wandb.log({
                "train/ce": train_loss,
                "train/excluded_loss": train_excluded_loss,
                "train/excluded_n_key_freqs": len(key_frequencies),
                "train/accuracy": train_acc,
                "test/loss": test_loss,
                "test/accuracy": test_acc,
                "reg/l1": l1.item(),
                "reg/utility": util.item(),
                "reg/sparsity_lt_tau": sparsity,
                "reg/total_loss": total.item(),
                "epoch": epoch,
            }, step=epoch)

            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:>6d} | "
                f"CE {train_loss:.4f} acc {train_acc:.4f} | "
                f"Excl {train_excluded_loss:.4f} k={key_frequencies} | "
                f"Test {test_loss:.4f} acc {test_acc:.4f} | "
                f"L1 {l1.item():.2f}  util {util.item():.3f}  sp<{args.tau} {sparsity:.2f} | "
                f"{elapsed:.1f}s"
            )

    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    axes[0, 0].plot(log_epochs, log_train_loss, label="Train")
    axes[0, 0].plot(log_epochs, log_test_loss, label="Test")
    axes[0, 0].plot(log_epochs, log_excluded_loss, label="Excluded")
    axes[0, 0].set_xlabel("Epoch"); axes[0, 0].set_ylabel("CE loss")
    axes[0, 0].set_yscale("log"); axes[0, 0].legend(); axes[0, 0].grid(True, alpha=0.3)
    axes[0, 0].set_title("Cross-entropy")

    axes[0, 1].plot(log_epochs, log_train_acc, label="Train")
    axes[0, 1].plot(log_epochs, log_test_acc, label="Test")
    axes[0, 1].set_xlabel("Epoch"); axes[0, 1].set_ylabel("Accuracy")
    axes[0, 1].legend(); axes[0, 1].grid(True, alpha=0.3); axes[0, 1].set_title("Accuracy")

    axes[1, 0].plot(log_epochs, log_l1, color="tab:orange", label="||θ||₁")
    ax_b = axes[1, 0].twinx()
    ax_b.plot(log_epochs, log_sparsity, color="tab:green", label=f"frac |w|<{args.tau}")
    axes[1, 0].set_xlabel("Epoch"); axes[1, 0].set_ylabel("L1 norm", color="tab:orange")
    ax_b.set_ylabel("near-zero fraction", color="tab:green"); ax_b.set_ylim(0, 1)
    axes[1, 0].set_title("Sparsity"); axes[1, 0].grid(True, alpha=0.3)

    axes[1, 1].plot(log_epochs, log_util, color="tab:purple")
    axes[1, 1].set_xlabel("Epoch"); axes[1, 1].set_ylabel("utility (∈ [0,1])")
    axes[1, 1].set_title("Utility (avg breakage when alive weight dropped)")
    axes[1, 1].grid(True, alpha=0.3); axes[1, 1].set_ylim(0, 1)

    plt.tight_layout()
    plt.savefig("grokking_utility_curves.png", dpi=150)
    print("Saved plot to grokking_utility_curves.png")
    wandb.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--lambda-l1", type=float, default=1e-5,
                        help="Strength of L1 sparsity penalty.")
    parser.add_argument("--lambda-util", type=float, default=3e-6,
                        help="Strength of utility reward (subtracted from loss).")
    parser.add_argument("--l0", type=float, default=0.1,
                        help="Loss threshold above which a datapoint counts as 'broken'.")
    parser.add_argument("--s0", type=float, default=0.05,
                        help="Width of breakage sigmoid (smaller = sharper).")
    parser.add_argument("--tau", type=float, default=0.01,
                        help="Saliency threshold: |w| above which a weight is 'alive'.")
    parser.add_argument("--beta", type=float, default=0.001,
                        help="Width of saliency sigmoid (smaller = sharper).")
    parser.add_argument("--n-weight-samples", type=int, default=25)
    parser.add_argument("--n-data-samples", type=int, default=32)
    parser.add_argument("--excluded-loss-key-freqs", type=str,
                        default=DEFAULT_EXCLUDED_LOSS_KEY_FREQS,
                        help=(
                            "Comma-separated key frequencies to ablate for excluded loss, "
                            "or 'auto' to infer them from the neuron-logit map."
                        ))
    parser.add_argument("--excluded-loss-max-key-freqs", type=int,
                        default=len(DEFAULT_EXCLUDED_LOSS_KEY_FREQUENCIES),
                        help="Maximum number of auto-detected key frequencies to ablate.")
    parser.add_argument("--excluded-loss-min-relative-norm", type=float, default=0.25,
                        help="Auto-detect frequencies with Fourier norm at least this fraction of the max.")
    parser.add_argument("--excluded-loss-batch-size", type=int, default=4096,
                        help="Batch size for the full-grid forward pass used by excluded loss.")
    args = parser.parse_args()
    train(args)
