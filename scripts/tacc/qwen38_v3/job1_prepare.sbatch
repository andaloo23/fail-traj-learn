#!/bin/bash
#SBATCH --job-name=qwen38-v3-prep
#SBATCH --account=IRI26045
#SBATCH --partition=vm-small
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=16
#SBATCH --time=01:30:00
#SBATCH --no-requeue
#SBATCH --output=logs/job1-prep-%j.out
#SBATCH --error=logs/job1-prep-%j.err
set -euo pipefail

ROOT=/scratch/11388/al62479/ftl-qwen38-v3
AV_PY=/scratch/11388/al62479/ftl-oopsie-full-v1/venv-replicates-v2/bin/python
QWEN_PY=/scratch/11388/al62479/ftl-qwen-backbone-timing-v1/venv/bin/python
SNAPSHOT=/scratch/11388/al62479/ftl-qwen-backbone-timing-v2/models/Qwen3.8-27B/37561816e66b5b9153b1b64c10968c18c1e6f4a0
CORRAL=/corral/utexas/IRI26024/oopsiedata/OopsieData-Submissions/oopsiedata-v0.1

cd "$ROOT"
mkdir -p logs data
export PYTHONNOUSERSITE=1 TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=2
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TMPDIR="$ROOT/tmp"
mkdir -p "$TMPDIR"

echo "=== Stage 1: Verify Corral MP4s & extract 280px strips (PyAV venv) ==="
"$AV_PY" -u code/prepare_v3.py extract \
  --export "$ROOT/export" \
  --splits "$ROOT/splits.json" \
  --shared-dev-plan "$ROOT/shared_dev_plan.json" \
  --corral "$CORRAL" \
  --out "$ROOT/data" \
  --target-pos 640 \
  --target-clean 640 \
  --workers 12

echo "=== Stage 2: Exact CPU Qwen3.8-27B processor token audit ==="
"$QWEN_PY" -u code/prepare_v3.py audit \
  --out "$ROOT/data" \
  --snapshot "$SNAPSHOT"

echo "=== Job 1 complete ==="
