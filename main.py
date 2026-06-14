import torch


def main():
    print(f"PyTorch version: {torch.__version__}")
    print(f"MPS available: {torch.backends.mps.is_available()}")
    print(f"MPS built: {torch.backends.mps.is_built()}")

    if torch.backends.mps.is_available():
        device = torch.device("mps")
        # Quick smoke test: create tensors on GPU and do a matmul
        a = torch.randn(1024, 1024, device=device)
        b = torch.randn(1024, 1024, device=device)
        c = a @ b
        print(f"Matmul on MPS device successful — result shape: {c.shape}")
    else:
        print("MPS not available, falling back to CPU")
        device = torch.device("cpu")

    print(f"Using device: {device}")


if __name__ == "__main__":
    main()
