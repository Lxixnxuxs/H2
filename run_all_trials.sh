#!/usr/bin/env bash
set -euo pipefail

runner_python="/home/ray/Documents/Codex/2026-07-23/goal-clone-das-h2-repo-von/H2/.venv/bin/python"
results_dir="experiment_results"

run_trial() {
  local label="$1"
  local scale="$2"
  local seed="$3"
  local name="${label}-seed-$(printf '%02d' "$seed")"
  if [[ -f "$results_dir/$name/summary.json" ]]; then
    return
  fi
  "$runner_python" run_grokking_trial.py \
    --name "$name" --init-scale "$scale" --seed "$seed" \
    --epochs 40000 --log-every 200 --threads 3 --output-dir "$results_dir"
  "$runner_python" aggregate_grokking_results.py --results-dir "$results_dir" --output-dir "$results_dir/analysis"
  local live_output_dir="../../outputs/h2-grokking-init-scale"
  mkdir -p "$live_output_dir"
  cp "$results_dir/analysis/aggregate_accuracy.png" "$live_output_dir/"
  cp "$results_dir/analysis/aggregate_loss.png" "$live_output_dir/"
  cp "$results_dir/analysis/aggregate_summary.json" "$live_output_dir/"
}

for seed in $(seq 1 15); do
  run_trial baseline 1 "$seed"
  run_trial small-init 0.01 "$seed"
done

final_output_dir="../../outputs/h2-grokking-init-scale"
mkdir -p "$final_output_dir"
cp experiment_results/analysis/aggregate_accuracy.png "$final_output_dir/"
cp experiment_results/analysis/aggregate_loss.png "$final_output_dir/"
cp experiment_results/analysis/aggregate_summary.json "$final_output_dir/"
