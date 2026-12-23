#!/bin/bash
#SBATCH --job-name=qwen38-v3-sft
#SBATCH --account=IRI26045
#SBATCH --partition=gpu-a100
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=24
#SBATCH --time=10:00:00
#SBATCH --no-requeue
#SBATCH --signal=B:USR1@300
#SBATCH --output=logs/job3-sft-%j.out
#SBATCH --error=logs/job3-sft-%j.err
set -euo pipefail

ROOT=/scratch/11388/al62479/ftl-qwen38-v3
QWEN_PY=/scratch/11388/al62479/ftl-qwen-backbone-timing-v1/venv/bin/python
SNAPSHOT=/scratch/11388/al62479/ftl-qwen-backbone-timing-v2/models/Qwen3.8-27B/37561816e66b5b9153b1b64c10968c18c1e6f4a0

cd "$ROOT"
module load gcc/13.2.0 cuda/12.8
export PYTHONNOUSERSITE=1 TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=8
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
mkdir -p logs runs

nvidia-smi
test -f "$ROOT/data/token_audit.json"

mapfile -t GPUS < <(nvidia-smi --query-gpu=index --format=csv,noheader)
echo "Detected ${#GPUS[@]} GPUs: ${GPUS[*]}"
test "${#GPUS[@]}" -ge 3

arms=(A B C)
pids=()
trap 'for p in "${pids[@]}"; do kill -USR1 "$p" 2>/dev/null || true; done' USR1

for slot in 0 1 2; do
  arm="${arms[$slot]}"
  mkdir -p "$ROOT/triton-sft-$arm" "$ROOT/tmp-sft-$arm"
  CUDA_VISIBLE_DEVICES="${GPUS[$slot]}" \
  TRITON_CACHE_DIR="$ROOT/triton-sft-$arm" \
  TMPDIR="$ROOT/tmp-sft-$arm" \
    "$QWEN_PY" -u code/train_v3.py \
      --data "$ROOT/data" \
      --snapshot "$SNAPSHOT" \
      --out "$ROOT/runs" \
      --arm "$arm" \
      --epochs 2 \
      --accum 8 \
      --lr 5e-5 \
      --max-minutes 540 \
      > "logs/sft_arm${arm}_${SLURM_JOB_ID}.out" \
      2> "logs/sft_arm${arm}_${SLURM_JOB_ID}.err" &
  pids+=("$!")
  echo "Launched Arm $arm on GPU ${GPUS[$slot]} (PID ${pids[$slot]})"
done

exit_code=0
for pid in "${pids[@]}"; do
  if ! wait "$pid"; then exit_code=1; fi
done
exit "$exit_code"
