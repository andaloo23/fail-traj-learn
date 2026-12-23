# Script entry points

Run from the repository root. New work uses real **OopsieData** (`datasets/astra_v8_2_1000_v1/`) and TACC.

## Active entry points

| Task | Entry point |
| --- | --- |
| **Qwen3.8-27B v3 TACC prep, diagnostic, and 3-arm SFT** | `tacc/qwen38_v3/prepare_v3.py`, `diagnose_base_v3.py`, `train_v3.py`, `job1–3*.sbatch` |
| **TACC SSH login & allocation probe** | `tacc/connect_tacc.sh`, `tacc/probe.sh` |
| **Astra V8.2 labeling & 1,000-ep carryforward batch** | `distill/corral_astra_v8_2.py`, `distill/corral_astra_carryforward_batch.py` |
| **Frozen episode-grouped splits & blind challenge** | `distill/freeze_astra_splits.py`, `distill/freeze_astra_challenge.py` |
| **Local video review server** | `distill/review_oopsie_video.py`, `distill/serve_oopsie_review.py` |
| **Authoritative V8.2 labeling prompt** | `annotate/prompts/rich_failure_v8_2.md` |
| **FLORA baseline on TACC** | `tacc/prepare_oopsiedata.py`, `tacc/run_flora.py`, `tacc/*flora*.sbatch` |

## Offline verification

No GPU benchmark, training, paid generation, or cluster job is launched by these checks:

```bash
python -m compileall -q scripts
python scripts/tacc/qwen38_v3/test_v3.py -v
python scripts/check_offline.py
```
