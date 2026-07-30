# Initialization-scale search: frozen protocol

This is a separate follow-up experiment to the 15-seed replication sweep. It
does not modify or replace that sweep.

## Aim

Find an approximate parameter-initialization scale that achieves useful data
fit within 40,000 epochs without the large train/test accuracy gap associated
with the baseline's initial memorization phase. The operational target is at
least 75% test accuracy by the end of training with no sustained large
train--test gap.

## Starting bracket and first evaluation

The established endpoints use the same fixed seed and configuration:

| Scale | Observed role in bracket |
| ---: | --- |
| `0.01` | No initial overfitting, but poor fit (seed-01 final test accuracy 39.45%) |
| `1.0` | Initial overfitting followed by grokking (seed-01 final test accuracy 100%) |

The first new scale is the logarithmic midpoint: `0.1`.

## Fixed trial configuration

Each scale-search trial uses seed `1`, 40,000 epochs, AdamW learning rate
`0.001`, weight decay `1.0`, CPU execution, and logging every 200 epochs. The
same model/data procedure as `train_grokking.py` is used. Train/test
cross-entropy and train/test accuracy are recorded.

## Decision rule for the next scale

After a completed trial, use the full curve (not a partial checkpoint):

1. If it shows strong, sustained train/test separation before late
   generalization, test a lower logarithmic scale.
2. If train and test stay relatively close but final test accuracy is below
   75%, test a higher logarithmic scale.
3. If final test accuracy is at least 75% without a sustained large
   train/test gap, stop the search; precision beyond this is not required.

The next scale is the geometric midpoint between the newly tested scale and
the relevant bracket endpoint. No seed/configuration changes are permitted.
