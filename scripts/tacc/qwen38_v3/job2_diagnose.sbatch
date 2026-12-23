#!/bin/bash
#SBATCH --job-name=qwen38-v3-diag
#SBATCH --account=IRI26045
#SBATCH --partition=gpu-a100-dev
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=24
#SBATCH --time=02:00:00
#SBATCH --no-requeue
#SBATCH --output=logs/job2-diag-%j.out
#SBATCH --error=logs/job2-diag-%j.err
set -euo pipefail

ROOT=/scratch/11388/al62479/ftl-qwen38-v3
QWEN_PY=/scratch/11388/al62479/ftl-qwen-backbone-timing-v1/venv/bin/python
SNAPSHOT=/scratch/11388/al62479/ftl-qwen-backbone-timing-v2/models/Qwen3.8-27B/37561816e66b5b9153b1b64c10968c18c1e6f4a0

cd "$ROOT"
module load gcc/13.2.0 cuda/12.8
export PYTHONNOUSERSITE=1 TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=8
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
mkdir -p logs diag

nvidia-smi
test -f "$ROOT/data/token_audit.json"

mapfile -t GPUS < <(nvidia-smi --query-gpu=index --format=csv,noheader)
echo "Detected ${#GPUS[@]} GPUs: ${GPUS[*]}"
test "${#GPUS[@]}" -ge 3

pids=()
for slot in 0 1 2; do
  mkdir -p "$ROOT/triton-diag-$slot" "$ROOT/tmp-diag-$slot"
  CUDA_VISIBLE_DEVICES="${GPUS[$slot]}" \
  TRITON_CACHE_DIR="$ROOT/triton-diag-$slot" \
  TMPDIR="$ROOT/tmp-diag-$slot" \
    "$QWEN_PY" -u code/diagnose_base_v3.py \
      --data "$ROOT/data" \
      --snapshot "$SNAPSHOT" \
      --out "$ROOT/diag" \
      --slot "$slot" \
      > "logs/diag_slot${slot}_${SLURM_JOB_ID}.out" \
      2> "logs/diag_slot${slot}_${SLURM_JOB_ID}.err" &
  pids+=("$!")
  echo "Launched diagnostic slot $slot on GPU ${GPUS[$slot]} (PID ${pids[$slot]})"
done

exit_code=0
for pid in "${pids[@]}"; do
  if ! wait "$pid"; then exit_code=1; fi
done
exit "$exit_code"
