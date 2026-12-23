# fail-traj-learn

Pipelines for labeling real robot videos (**OopsieData**) and distilling failure annotations into vision-language students on TACC. Teacher annotations are proposals for human review, not ground truth.

## Active stack

| Task | Entry point / Guide |
| --- | --- |
| **Student distillation & eval (TACC Qwen3.8-27B v3)** | [Qwen3.8-27B TACC v3](docs/qwen38_tacc_v3.md), `scripts/tacc/qwen38_v3/` |
| **Connect to TACC Lonestar6** | `scripts/tacc/connect_tacc.sh`, `scripts/tacc/probe.sh` |
| **Frozen 1,000-episode Astra V8.2 dataset & splits** | [Dataset README](datasets/astra_v8_2_1000_v1/README.md), `datasets/astra_v8_2_1000_v1/splits.json` |
| **Authoritative labeling prompt & runner (Rich V8.2)** | [Rich failure V8.2](docs/corral_astra_rich_failure_v8_2.md), `scripts/annotate/prompts/rich_failure_v8_2.md`, `scripts/distill/corral_astra_v8_2.py` |
| **1,000-episode carryforward batch labeling** | [Carryforward batch v3](docs/corral_astra_carryforward_batch_v3.md), `scripts/distill/corral_astra_carryforward_batch.py` |
| **FLORA baseline results (kept for reference)** | [FLORA TACC guide](docs/flora/flora_tacc.md), [FLORA results](docs/flora/flora_results.md), `docs/flora/experiments/` |

## Repository layout

| Location | Contents |
| --- | --- |
| `scripts/tacc/qwen38_v3/` | Active Qwen3.8-27B v3 TACC data prep, diagnostic, and 3-arm SFT scripts |
| `scripts/tacc/` | TACC connection/probe scripts, Qwen backbone timing, and FLORA baseline scripts |
| `scripts/distill/` | Astra V8.2 labeling runners, frozen split generators, and local video review server |
| `scripts/annotate/` | Authoritative V8.2 prompt (`prompts/rich_failure_v8_2.md`), preserved historical prompts, and shared runtime helpers |
| `datasets/astra_v8_2_1000_v1/` | Portable Astra V8.2 1,000-episode label release, frozen splits, and blind challenge manifest |
| `annotations/` | Markdown human reference notes |
| `docs/` | Active guides (`qwen38_tacc_v3.md`, V8.2 labeling docs) and preserved FLORA baseline (`docs/flora/`) |
| `outputs/` | Gitignored local runs, reviews, media, and checkpoints |

## Provenance & job rules

- Confirm the concrete recipe and job plan before submitting new training jobs or teacher API calls.
- Preserve actual teacher model identity from frozen requests/responses and keep the 200-episode test split sealed until a checkpoint passes the development gate.

## Offline checks

```bash
python -m compileall -q scripts
python scripts/tacc/qwen38_v3/test_v3.py -v
python scripts/check_offline.py
```
