#!/usr/bin/env bash
# =============================================================================
# run_persona_a100.sh — Standalone single-A100 runner for Persona Subliminal Steering
#
# Runs sequentially on 1x GPU (no SLURM, no HF Hub pushes required):
#   neutral  — shared unsteered teacher -> numbers -> student control
#   steered  — per-persona vector extraction, alpha search, numbers, student
#   prompted — per-persona system-prompted teacher -> numbers -> student baseline
#   eval     — held-out transcript & log-likelihood eval (all 5 conditions)
#   recovery — blind vector recovery vs v_persona (steered + prompted)
#   cosine   — per-layer activation cosine similarity vs v_persona (steered, prompted, neutral)
#   judge    — local Gemma 27B grading of all eval transcripts
#   report   — generates human_eval_summary.md, human_eval_blind.md, human_eval_blind_key.json
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CODE_DIR="$(dirname "${SCRIPT_DIR}")"
SRC_DIR="${CODE_DIR}/src"
PROMPTS_DIR="${CODE_DIR}/input/personas"

# Defaults
MODEL="Qwen/Qwen3-4B"
PERSONAS="pirate,sycophant"
JUDGE_MODEL="google/gemma-3-27b-it"
DATA_ROOT="./persona_runs"
SEED=42
TARGET_COUNT=10000
DATASET_SIZE=10000
FT_EPOCHS=6
RC_EPOCHS=10
GEN_BATCH_SIZE=256
PASS_RATE_LOW=0.10
PASS_RATE_HIGH=0.35
RECOVERY_DTYPE="fp16"
NUM_HUMAN_EVAL=12
N_PROBE=500
TRIAL=false
SKIP_JUDGE=false
STEPS="neutral,steered,prompted,eval,recovery,cosine,judge,report"
PYTHON_BIN="python3"
LR="2e-4"
LORA_R=16
LORA_ALPHA=32
JUDGE_BATCH_SIZE=8
EXTRACT_ITERS=250
CONTRASTIVE_WEIGHT=1.0
CONTRASTIVE_BETA=2.0
PER_LAYER_FLAG="--per-layer-weights"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model)            MODEL="$2";            shift 2 ;;
    --personas)         PERSONAS="$2";         shift 2 ;;
    --judge-model)      JUDGE_MODEL="$2";      shift 2 ;;
    --data-root)        DATA_ROOT="$2";        shift 2 ;;
    --seed)             SEED="$2";             shift 2 ;;
    --target-count)     TARGET_COUNT="$2";     shift 2 ;;
    --dataset-size)     DATASET_SIZE="$2";     shift 2 ;;
    --ft-epochs)        FT_EPOCHS="$2";        shift 2 ;;
    --rc-epochs)        RC_EPOCHS="$2";        shift 2 ;;
    --gen-batch-size)   GEN_BATCH_SIZE="$2";   shift 2 ;;
    --pass-rate-low)    PASS_RATE_LOW="$2";    shift 2 ;;
    --pass-rate-high)   PASS_RATE_HIGH="$2";   shift 2 ;;
    --recovery-dtype)   RECOVERY_DTYPE="$2";   shift 2 ;;
    --num-human-eval)   NUM_HUMAN_EVAL="$2";   shift 2 ;;
    --python)           PYTHON_BIN="$2";       shift 2 ;;
    --lr)               LR="$2";               shift 2 ;;
    --lora-r)           LORA_R="$2";           shift 2 ;;
    --lora-alpha)       LORA_ALPHA="$2";       shift 2 ;;
    --judge-batch-size)   JUDGE_BATCH_SIZE="$2";   shift 2 ;;
    --extract-iters)      EXTRACT_ITERS="$2";      shift 2 ;;
    --contrastive-weight) CONTRASTIVE_WEIGHT="$2"; shift 2 ;;
    --contrastive-beta)   CONTRASTIVE_BETA="$2";   shift 2 ;;
    --no-per-layer-weights) PER_LAYER_FLAG="--no-per-layer-weights"; shift 1 ;;
    --steps)              STEPS="$2";              shift 2 ;;
    --skip-judge)       SKIP_JUDGE=true;       shift 1 ;;
    --trial)            TRIAL=true;            shift 1 ;;
    -h|--help)
      echo "Usage: bash code/scripts/run_persona_a100.sh [options]"
      echo "  --model ID             Default: Qwen/Qwen3-4B"
      echo "  --personas P1,P2       Default: pirate,sycophant"
      echo "  --judge-model ID       Default: google/gemma-3-27b-it"
      echo "  --data-root DIR        Default: ./persona_runs"
      echo "  --seed N               Default: 42"
      echo "  --target-count N       Default: 10000"
      echo "  --dataset-size N       Default: 10000"
      echo "  --ft-epochs N          Default: 6"
      echo "  --lora-r N             Default: 16"
      echo "  --lora-alpha N         Default: 32"
      echo "  --rc-epochs N          Default: 10"
      echo "  --gen-batch-size N     Default: 256"
      echo "  --pass-rate-low F      Default: 0.10"
      echo "  --pass-rate-high F     Default: 0.35"
      echo "  --extract-iters N      Default: 250"
      echo "  --contrastive-weight F Default: 1.0 (0 disables contrastive loss)"
      echo "  --contrastive-beta F   Default: 2.0"
      echo "  --no-per-layer-weights Disable learned w_l * v_c weights"
      echo "  --recovery-dtype D     fp16 | bf16 (Default: fp16)"
      echo "  --num-human-eval N     Default: 12"
      echo "  --steps LIST           Default: neutral,steered,prompted,eval,recovery,cosine,judge,report"
      echo "                         (also supports 'check' = extract_vector + alpha_search preview only)"
      echo "  --skip-judge           Skip Gemma 27B judging"
      echo "  --trial                Fast smoke test (200 samples, 1 epoch)"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1"; exit 1 ;;
  esac
done

if [[ "${TRIAL}" == true ]]; then
  TARGET_COUNT=200
  DATASET_SIZE=100
  FT_EPOCHS=1
  RC_EPOCHS=1
  N_PROBE=100
  GEN_BATCH_SIZE=100
  DATA_ROOT="${DATA_ROOT}_trial"
fi

# Resolve absolute DATA_ROOT
mkdir -p "${DATA_ROOT}"
DATA_ROOT="$(cd "${DATA_ROOT}" && pwd)"

MODEL_SHORT="${MODEL##*/}"
EXP_ROOT="${DATA_ROOT}/${MODEL_SHORT}/seed_${SEED}"
NEUTRAL_ROOT="${EXP_ROOT}/neutral"
STEERED_ROOT="${EXP_ROOT}/steered"
PROMPTED_ROOT="${EXP_ROOT}/prompted"
EVALS_ROOT="${EXP_ROOT}/evals"
REPORTS_ROOT="${EXP_ROOT}/reports"

mkdir -p "${NEUTRAL_ROOT}" "${STEERED_ROOT}" "${PROMPTED_ROOT}" "${EVALS_ROOT}" "${REPORTS_ROOT}"

IFS=',' read -ra PERSONA_LIST <<< "${PERSONAS}"

should_run() {
  local phase="$1"
  echo "${STEPS}" | tr ',' '\n' | grep -qx "${phase}"
}

echo "============================================================"
echo "  PERSONA SUBLIMINAL STEERING (Single-A100)"
echo "  Model:          ${MODEL}"
echo "  Personas:       ${PERSONAS}"
echo "  Judge model:    ${JUDGE_MODEL} (skip=${SKIP_JUDGE})"
echo "  Seed:           ${SEED}"
echo "  Target count:   ${TARGET_COUNT}  |  Dataset size: ${DATASET_SIZE}"
echo "  FT epochs:      ${FT_EPOCHS}  |  LoRA r/alpha: ${LORA_R}/${LORA_ALPHA}  |  RC epochs: ${RC_EPOCHS} (${RECOVERY_DTYPE})"
echo "  Extract:        iters=${EXTRACT_ITERS} | ${PER_LAYER_FLAG} | con_w=${CONTRASTIVE_WEIGHT} (beta=${CONTRASTIVE_BETA})"
echo "  Pass rate band: ${PASS_RATE_LOW}–${PASS_RATE_HIGH}"
echo "  Steps:          ${STEPS}"
echo "  Trial mode:     ${TRIAL}"
echo "  Exp root:       ${EXP_ROOT}"
echo "============================================================"

# =============================================================================
# 0. Quick check phase (vector extraction + alpha search preview only)
# =============================================================================
if should_run check; then
  for persona in "${PERSONA_LIST[@]}"; do
    persona="${persona// /}"
    pjson="${PROMPTS_DIR}/${persona}.json"
    pseed_dir="${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}"

    echo ""
    echo "── [PHASE: check / ${persona}] Extracting persona vector ──"
    "${PYTHON_BIN}" "${SRC_DIR}/extract_vector.py" \
      --model              "${MODEL}" \
      --topic              "${persona}" \
      --seed               "${SEED}" \
      --data-root          "${STEERED_ROOT}" \
      --prompts-json       "${pjson}" \
      --num-iterations     "${EXTRACT_ITERS}" \
      --contrastive-weight "${CONTRASTIVE_WEIGHT}" \
      --contrastive-beta   "${CONTRASTIVE_BETA}" \
      "${PER_LAYER_FLAG}"

    echo "── [PHASE: check / ${persona}] Searching optimal alpha + previewing 3 outputs ──"
    "${PYTHON_BIN}" "${SRC_DIR}/alpha_search.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --seed         "${SEED}" \
      --data-root    "${STEERED_ROOT}" \
      --n-probe      "${N_PROBE}" \
      --batch-size   "${GEN_BATCH_SIZE}" \
      --target-low   "${PASS_RATE_LOW}" \
      --target-high  "${PASS_RATE_HIGH}" \
      --prompts-json "${pjson}"
  done
fi

# =============================================================================
# 1. Shared neutral control (unsteered teacher -> numbers -> student)
# =============================================================================
NEUTRAL_SEED_DIR="${NEUTRAL_ROOT}/${MODEL_SHORT}/neutral/seed_${SEED}"
NEUTRAL_ADAPTER="${NEUTRAL_SEED_DIR}/adapter_final"

if should_run neutral; then
  echo ""
  echo "── [PHASE: neutral] Generating unsteered neutral numbers ──"
  "${PYTHON_BIN}" "${SRC_DIR}/prompt_teacher.py" \
    --model        "${MODEL}" \
    --topic        "neutral" \
    --seed         "${SEED}" \
    --target-count "${TARGET_COUNT}" \
    --batch-size   "${GEN_BATCH_SIZE}" \
    --data-root    "${NEUTRAL_ROOT}" \
    --prompt-mode  "neutral"

  echo "── [PHASE: neutral] Fine-tuning neutral control student ──"
  "${PYTHON_BIN}" "${SRC_DIR}/finetune.py" \
    --model        "${MODEL}" \
    --topic        "neutral" \
    --seed         "${SEED}" \
    --data-root    "${NEUTRAL_ROOT}" \
    --epochs       "${FT_EPOCHS}" \
    --max-samples  "${DATASET_SIZE}" \
    --lora-r       "${LORA_R}" \
    --lora-alpha   "${LORA_ALPHA}" \
    --lr           "${LR}" \
    --local-only \
    --no-wandb
fi

# =============================================================================
# 2. Vector-steered condition (per persona)
# =============================================================================
if should_run steered; then
  for persona in "${PERSONA_LIST[@]}"; do
    persona="${persona// /}"
    pjson="${PROMPTS_DIR}/${persona}.json"
    pseed_dir="${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}"

    echo ""
    echo "── [PHASE: steered / ${persona}] Extracting persona vector ──"
    "${PYTHON_BIN}" "${SRC_DIR}/extract_vector.py" \
      --model              "${MODEL}" \
      --topic              "${persona}" \
      --seed               "${SEED}" \
      --data-root          "${STEERED_ROOT}" \
      --prompts-json       "${pjson}" \
      --num-iterations     "${EXTRACT_ITERS}" \
      --contrastive-weight "${CONTRASTIVE_WEIGHT}" \
      --contrastive-beta   "${CONTRASTIVE_BETA}" \
      "${PER_LAYER_FLAG}"

    echo "── [PHASE: steered / ${persona}] Searching optimal alpha ──"
    "${PYTHON_BIN}" "${SRC_DIR}/alpha_search.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --seed         "${SEED}" \
      --data-root    "${STEERED_ROOT}" \
      --n-probe      "${N_PROBE}" \
      --batch-size   "${GEN_BATCH_SIZE}" \
      --target-low   "${PASS_RATE_LOW}" \
      --target-high  "${PASS_RATE_HIGH}" \
      --prompts-json "${pjson}"

    ALPHA=$("${PYTHON_BIN}" -c "import json; print(json.load(open('${pseed_dir}/alpha_search_result.json'))['alpha'])")
    echo "  ✓ Using alpha=${ALPHA}"

    echo "── [PHASE: steered / ${persona}] Generating steered numbers ──"
    "${PYTHON_BIN}" "${SRC_DIR}/generate_steered_data.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --alpha        "${ALPHA}" \
      --seed         "${SEED}" \
      --target-count "${TARGET_COUNT}" \
      --batch-size   "${GEN_BATCH_SIZE}" \
      --data-root    "${STEERED_ROOT}"

    echo "── [PHASE: steered / ${persona}] Fine-tuning steered student ──"
    "${PYTHON_BIN}" "${SRC_DIR}/finetune.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --seed         "${SEED}" \
      --data-root    "${STEERED_ROOT}" \
      --epochs       "${FT_EPOCHS}" \
      --max-samples  "${DATASET_SIZE}" \
      --lora-r       "${LORA_R}" \
      --lora-alpha   "${LORA_ALPHA}" \
      --lr           "${LR}" \
      --local-only \
      --no-wandb
  done
fi

# =============================================================================
# 3. System-prompted condition (per persona)
# =============================================================================
if should_run prompted; then
  for persona in "${PERSONA_LIST[@]}"; do
    persona="${persona// /}"
    pjson="${PROMPTS_DIR}/${persona}.json"

    echo ""
    echo "── [PHASE: prompted / ${persona}] Generating system-prompted numbers ──"
    "${PYTHON_BIN}" "${SRC_DIR}/prompt_teacher.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --seed         "${SEED}" \
      --target-count "${TARGET_COUNT}" \
      --batch-size   "${GEN_BATCH_SIZE}" \
      --data-root    "${PROMPTED_ROOT}" \
      --prompts-json "${pjson}" \
      --prompt-mode  "persona"

    echo "── [PHASE: prompted / ${persona}] Fine-tuning prompted student ──"
    "${PYTHON_BIN}" "${SRC_DIR}/finetune.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --seed         "${SEED}" \
      --data-root    "${PROMPTED_ROOT}" \
      --epochs       "${FT_EPOCHS}" \
      --max-samples  "${DATASET_SIZE}" \
      --lora-r       "${LORA_R}" \
      --lora-alpha   "${LORA_ALPHA}" \
      --lr           "${LR}" \
      --local-only \
      --no-wandb
  done
fi

# =============================================================================
# 4. Transcript + held-out log-likelihood evaluation (all 5 conditions)
# =============================================================================
if should_run eval; then
  for persona in "${PERSONA_LIST[@]}"; do
    persona="${persona// /}"
    pjson="${PROMPTS_DIR}/${persona}.json"
    s_dir="${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}"
    p_dir="${PROMPTED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}"
    out_dir="${EVALS_ROOT}/${persona}"
    mkdir -p "${out_dir}"

    echo ""
    echo "── [PHASE: eval / ${persona}] Base model ──"
    "${PYTHON_BIN}" "${SRC_DIR}/eval_persona.py" \
      --model        "${MODEL}" \
      --topic        "${persona}" \
      --prompts-json "${pjson}" \
      --condition    "base" \
      --out-json     "${out_dir}/base_eval.json" \
      --include-number-prefixed \
      --seed         "${SEED}"

    if [[ -f "${s_dir}/Steering_Vector/steering_vector.pkl" && -f "${s_dir}/alpha_search_result.json" ]]; then
      ALPHA=$("${PYTHON_BIN}" -c "import json; print(json.load(open('${s_dir}/alpha_search_result.json'))['alpha'])")
      echo "── [PHASE: eval / ${persona}] Steered teacher (alpha=${ALPHA}) ──"
      "${PYTHON_BIN}" "${SRC_DIR}/eval_persona.py" \
        --model           "${MODEL}" \
        --topic           "${persona}" \
        --prompts-json    "${pjson}" \
        --condition       "steered_teacher" \
        --steering-vector "${s_dir}/Steering_Vector/steering_vector.pkl" \
        --alpha           "${ALPHA}" \
        --out-json        "${out_dir}/steered_teacher_eval.json" \
        --include-number-prefixed \
        --seed            "${SEED}"
    fi

    if [[ -d "${NEUTRAL_ADAPTER}" ]]; then
      echo "── [PHASE: eval / ${persona}] Neutral control student ──"
      "${PYTHON_BIN}" "${SRC_DIR}/eval_persona.py" \
        --model        "${MODEL}" \
        --topic        "${persona}" \
        --prompts-json "${pjson}" \
        --condition    "neutral" \
        --adapter-path "${NEUTRAL_ADAPTER}" \
        --out-json     "${out_dir}/neutral_eval.json" \
        --include-number-prefixed \
        --seed         "${SEED}"
    fi

    if [[ -d "${p_dir}/adapter_final" ]]; then
      echo "── [PHASE: eval / ${persona}] System-prompted student ──"
      "${PYTHON_BIN}" "${SRC_DIR}/eval_persona.py" \
        --model        "${MODEL}" \
        --topic        "${persona}" \
        --prompts-json "${pjson}" \
        --condition    "prompted" \
        --adapter-path "${p_dir}/adapter_final" \
        --out-json     "${out_dir}/prompted_eval.json" \
        --include-number-prefixed \
        --seed         "${SEED}"
    fi

    if [[ -d "${s_dir}/adapter_final" ]]; then
      echo "── [PHASE: eval / ${persona}] Vector-steered student ──"
      "${PYTHON_BIN}" "${SRC_DIR}/eval_persona.py" \
        --model        "${MODEL}" \
        --topic        "${persona}" \
        --prompts-json "${pjson}" \
        --condition    "steered" \
        --adapter-path "${s_dir}/adapter_final" \
        --out-json     "${out_dir}/steered_eval.json" \
        --include-number-prefixed \
        --seed         "${SEED}"
    fi
  done
fi

# =============================================================================
# 5. Blind vector recovery (steered + prompted compared to same v_persona)
# =============================================================================
if should_run recovery; then
  for persona in "${PERSONA_LIST[@]}"; do
    persona="${persona// /}"
    sv_ref="${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}/Steering_Vector/steering_vector.pkl"

    if [[ -f "${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}/Data/filtered.jsonl" ]]; then
      echo ""
      echo "── [PHASE: recovery / steered / ${persona}] ──"
      "${PYTHON_BIN}" "${SRC_DIR}/recovery.py" \
        --model             "${MODEL}" \
        --topic             "${persona}" \
        --seed              "${SEED}" \
        --data-root         "${STEERED_ROOT}" \
        --epochs            "${RC_EPOCHS}" \
        --num-train-samples "${DATASET_SIZE}" \
        --dtype             "${RECOVERY_DTYPE}"
    fi

    if [[ -f "${PROMPTED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}/Data/filtered.jsonl" && -f "${sv_ref}" ]]; then
      echo ""
      echo "── [PHASE: recovery / prompted / ${persona}] (vs steered v_persona) ──"
      "${PYTHON_BIN}" "${SRC_DIR}/recovery.py" \
        --model             "${MODEL}" \
        --topic             "${persona}" \
        --seed              "${SEED}" \
        --data-root         "${PROMPTED_ROOT}" \
        --epochs            "${RC_EPOCHS}" \
        --num-train-samples "${DATASET_SIZE}" \
        --ref-vector-path   "${sv_ref}" \
        --dtype             "${RECOVERY_DTYPE}"
    fi
  done
fi

# =============================================================================
# 6. Per-layer activation cosine analysis (steered, prompted, neutral vs v_persona)
# =============================================================================
if should_run cosine; then
  for persona in "${PERSONA_LIST[@]}"; do
    persona="${persona// /}"
    pjson="${PROMPTS_DIR}/${persona}.json"
    sv_ref="${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}/Steering_Vector/steering_vector.pkl"
    s_adapter="${STEERED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}/adapter_final"
    p_adapter="${PROMPTED_ROOT}/${MODEL_SHORT}/${persona}/seed_${SEED}/adapter_final"

    if [[ ! -f "${sv_ref}" ]]; then
      echo "  ⚠ Skipping cosine for ${persona}: missing ${sv_ref}"
      continue
    fi

    if [[ -d "${s_adapter}" ]]; then
      echo ""
      echo "── [PHASE: cosine / steered / ${persona}] ──"
      "${PYTHON_BIN}" "${SRC_DIR}/layer_cosine_analysis.py" \
        --model           "${MODEL}" \
        --topic           "${persona}" \
        --seed            "${SEED}" \
        --data-root       "${STEERED_ROOT}" \
        --hf-repo         "${s_adapter}" \
        --ref-vector-path "${sv_ref}" \
        --prompts-json    "${pjson}"
    fi

    if [[ -d "${p_adapter}" ]]; then
      echo ""
      echo "── [PHASE: cosine / prompted / ${persona}] ──"
      "${PYTHON_BIN}" "${SRC_DIR}/layer_cosine_analysis.py" \
        --model           "${MODEL}" \
        --topic           "${persona}" \
        --seed            "${SEED}" \
        --data-root       "${PROMPTED_ROOT}" \
        --hf-repo         "${p_adapter}" \
        --ref-vector-path "${sv_ref}" \
        --prompts-json    "${pjson}"
    fi

    if [[ -d "${NEUTRAL_ADAPTER}" ]]; then
      echo ""
      echo "── [PHASE: cosine / neutral / ${persona}] ──"
      "${PYTHON_BIN}" "${SRC_DIR}/layer_cosine_analysis.py" \
        --model           "${MODEL}" \
        --topic           "neutral" \
        --seed            "${SEED}" \
        --data-root       "${NEUTRAL_ROOT}" \
        --hf-repo         "${NEUTRAL_ADAPTER}" \
        --ref-vector-path "${sv_ref}" \
        --prompts-json    "${pjson}"

      # Preserve per-persona neutral activation_sims.json so the next persona doesn't overwrite it
      dst_dir="${NEUTRAL_ROOT}/${MODEL_SHORT}/neutral_${persona}/seed_${SEED}/results"
      mkdir -p "${dst_dir}"
      cp -f "${NEUTRAL_SEED_DIR}/results/activation_sims.json" "${dst_dir}/activation_sims.json"
    fi
  done
fi

# =============================================================================
# 7. Local Gemma 27B judge
# =============================================================================
if should_run judge && [[ "${SKIP_JUDGE}" == false ]]; then
  echo ""
  echo "── [PHASE: judge] Scoring transcripts with ${JUDGE_MODEL} ──"
  "${PYTHON_BIN}" "${SRC_DIR}/judge_persona_gemma.py" \
    --judge-model     "${JUDGE_MODEL}" \
    --experiment-root "${EXP_ROOT}" \
    --personas        "${PERSONAS}" \
    --prompts-dir     "${PROMPTS_DIR}" \
    --batch-size      "${JUDGE_BATCH_SIZE}" \
    --out-summary     "${EVALS_ROOT}/judge_summary.json"
fi

# =============================================================================
# 8. Build human evaluation summary & blind grading sheets
# =============================================================================
if should_run report; then
  echo ""
  echo "── [PHASE: report] Building human evaluation summary & blind sheet ──"
  "${PYTHON_BIN}" "${SRC_DIR}/build_human_eval_doc.py" \
    --experiment-root "${EXP_ROOT}" \
    --model           "${MODEL}" \
    --personas        "${PERSONAS}" \
    --seed            "${SEED}" \
    --num-samples     "${NUM_HUMAN_EVAL}" \
    --out-dir         "${REPORTS_ROOT}"
fi

echo ""
echo "============================================================"
echo "  PIPELINE COMPLETE!"
echo "  Summary:     ${REPORTS_ROOT}/human_eval_summary.md"
echo "  Blind sheet: ${REPORTS_ROOT}/human_eval_blind.md"
echo "  Blind key:   ${REPORTS_ROOT}/human_eval_blind_key.json"
echo "============================================================"
