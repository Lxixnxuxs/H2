# Grokking initialization-scale sweep: frozen protocol

This record documents the protocol used for the currently running sweep. The
completed trial results are reported separately from any interpretation.

## Question

Does scaling every parameter at initialization by `0.01` (100x smaller
weights, targeting roughly 10,000x smaller initial logits) change the observed
grokking behaviour relative to the original initialization?

## Fixed conditions

| Condition | Init scale | Seeds |
| --- | ---: | --- |
| Baseline | 1.0 | 1 through 15 |
| Small initialization | 0.01 | 1 through 15 |

Each trial uses the `train_grokking.py`-compatible architecture and data
procedure, CPU execution, 40,000 epochs, AdamW learning rate `0.001`, weight
decay `1.0`, and metric logging every 200 epochs. The metrics are train/test
cross-entropy loss and train/test accuracy.

## Analysis plan

The aggregate report will show individual seed traces plus condition means and
2.5--97.5 percentile bands for loss and accuracy. It will report the complete
15-seed results for each condition, including final and maximum test accuracy
and the first logged epoch at 100% accuracy where applicable.

## Execution note

The process supervisor was interrupted while `baseline-seed-02` had only
partial checkpoint data. That incomplete deterministic trial is restarted with
the same fixed seed and unchanged configuration. Completed trials are never
rerun or replaced.

A later desktop-session reset interrupted `small-init-seed-02` after partial
checkpoint data had been written. That incomplete deterministic trial will be
archived and restarted with its same fixed seed and unchanged configuration
when the separate scale-search trial has completed. This execution recovery
does not change the protocol or any completed result.
