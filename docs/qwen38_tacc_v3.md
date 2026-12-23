# Qwen3.8-27B TACC Distillation (v3)

Active distillation pipeline targeting `Qwen/Qwen3.8-27B` (`37561816e66b5b9153b1b64c10968c18c1e6f4a0`) on TACC Lonestar6 (`IRI26045`), trained on the frozen 1,000-episode Astra V8.2 OopsieData label release (`datasets/astra_v8_2_1000_v1/`).

## Frozen data & splits

- **Labels:** `datasets/astra_v8_2_1000_v1/oopsiedata-astra-v8.2-1000/` (`gpt-6-astra` V8.2, 0 new teacher calls).
- **Episode-grouped split:** `datasets/astra_v8_2_1000_v1/splits.json` — **713 train**, **87 development**, **200 sealed test** (video hashes, collections, and lab+task groups stay disjoint; two whole labs in test).
- **Blind challenge:** `datasets/astra_v8_2_1000_v1/test_challenge.json` (sealed until dev gate passes).
- **Raw video source on TACC:** `/corral/utexas/IRI26024/oopsiedata/OopsieData-Submissions/oopsiedata-v0.1/` (SHA-256 verified against `catalog.json`).

## Key fixes over the Nov 2026 pilot

1. **Verdict-First + local step output:** Outputs `# Verdict` (`Has failure: Yes/No`) $\to$ `# Summary` (concise category + explanation) $\to$ `# Segments` (local `[0, K)` partition mapped deterministically back to global frames), removing the autoregressive onset-digit argmax collapse and enabling `log P(Yes) - log P(No)` PR/threshold calibration.
2. **Non-colliding `<step a-b>` temporal tags + time-normalized sampling:** Replaces `Qwen3VLProcessor`'s 0.1 s-rounded timestamps (which collided on 30/50/100 FPS videos) with unique patch tags `<step 0-1> .. <step 62-63>` and caps effective FPS at ~15–20 Hz via stride (`1/2/3/6`).
3. **Full 713-episode train pool & all failure lengths:** Includes localized failures, onset boundaries, and long/full-window failures (`>48` frames were previously dropped), balanced 50/50 with hard-negative and clean-episode windows across stratified `grad_accum=8` batches.
4. **Batch-normalized token-weighted loss + cosine schedule:** Upweights verdict (`8×`) and segment rows (`4×`), downweights static Markdown headers (`0.25×`), normalizes across the full accumulation batch, and uses 5% linear warmup + cosine LR decay over 2 epochs.

## Scripts & TACC jobs (`scripts/tacc/qwen38_v3/`)

| File | Role |
| --- | --- |
| `codec_v3.py` | V8.2 rules prompt, `<step a-b>` video processor hook, target builder, parser, token weights, metrics |
| `prepare_v3.py` | Corral MP4 verification, 280 px strip extraction (`extract`), and exact Qwen processor token audit (`audit`) |
| `diagnose_base_v3.py` | Job 2: 3-GPU parallel Base diagnostic (legacy control, v3 + AUROC, v3 thinking-low) + 2-step VRAM smoke for Arms A/B/C |
| `train_v3.py` | Job 3: 3-arm controlled SFT (`A`: clean SFT, `B`: + dense per-patch localization head, `C`: + unfrozen `visual.merger` & top-6 vision LoRA) |
| `test_v3.py` | Offline unit tests for codec, `<step a-b>` expansion, local/global stride roundtrip, weighting, batching, and scoring |
| `job1_prepare.sbatch` / `job2_diagnose.sbatch` / `job3_train.sbatch` | Lonestar6 Slurm scripts (`vm-small`, `gpu-a100-dev`, `gpu-a100`) |

Run offline checks locally before staging:

```bash
python scripts/tacc/qwen38_v3/test_v3.py -v
```
