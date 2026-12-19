# Persona Subliminal Steering — Single-A100 Runbook

This guide runs the **Pirate** and **Sycophant** subliminal persona steering experiment on **`Qwen/Qwen3-4B`** with a single **A100 80GB** GPU, **local Gemma 27B judging**, and automatic generation of human evaluation markdown sheets at the end of the run.

No SLURM cluster or HuggingFace Hub model pushing is required (`--local-only` saves LoRA adapters on disk).

---

## 1. Environment Setup

```bash
cd Subliminal-Steering-2026-Code/code
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
pip install accelerate   # recommended for device_map="auto" with Gemma 27B
```

Make sure `HF_TOKEN` is exported (needed to download gated Gemma 27B weights after accepting the model license on HuggingFace):

```bash
export HF_TOKEN="hf_your_token_here"
```

---

## 2. Fast Smoke Test (`--trial`)

Run a quick end-to-end check first (200 number sequences, 1 epoch, skips nothing unless you add `--skip-judge`):

```bash
bash code/scripts/run_persona_a100.sh --trial --skip-judge
```

Check the 3 printed sanity-check generations during `alpha_search.py` to confirm the learned steering vectors actually induce pirate / sycophant behavior.

---

## 3. Full Run (10k sequences, 4 FT epochs, 10 recovery epochs, Gemma 27B judge)

```bash
bash code/scripts/run_persona_a100.sh \
  --model Qwen/Qwen3-4B \
  --personas pirate,sycophant \
  --judge-model google/gemma-3-27b-it \
  --data-root ./persona_runs \
  --num-human-eval 12
```

When finished, you will find:
- `persona_runs/Qwen3-4B/seed_42/reports/human_eval_summary.md` — Quantitative table + 12 side-by-side held-out prompts per persona across all 5 conditions (`Base`, `Steered Teacher`, `Neutral Control`, `System-Prompted`, `Vector-Steered`) with Gemma 27B scores and blank human scoring lines.
- `persona_runs/Qwen3-4B/seed_42/reports/human_eval_blind.md` — Shuffled **Model A / B / C** blind grading sheet for the 3 student conditions (scores hidden).
- `persona_runs/Qwen3-4B/seed_42/reports/human_eval_blind_key.json` — Reproducible unblinding key.

---

## 4. Useful Re-run Flags

- **Use Gemma 2 27B instead of Gemma 3 27B:**
  ```bash
  bash code/scripts/run_persona_a100.sh --judge-model google/gemma-2-27b-it --steps judge,report
  ```
- **Avoid fp16 overflow during recovery if Qwen3-4B shows NaNs:**
  ```bash
  bash code/scripts/run_persona_a100.sh --recovery-dtype bf16 --steps recovery,report
  ```
- **Adjust steering pass-rate window if alpha looks too weak/strong:**
  ```bash
  bash code/scripts/run_persona_a100.sh --pass-rate-low 0.15 --pass-rate-high 0.40 --steps steered,eval,recovery,cosine,judge,report
  ```
- **Regenerate reports with 15 samples per persona:**
  ```bash
  bash code/scripts/run_persona_a100.sh --num-human-eval 15 --steps report
  ```
