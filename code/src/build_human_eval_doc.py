"""
build_human_eval_doc.py — Generate human evaluation summary & blind grading sheets.

Reads finished run artifacts under --experiment-root (or auto-resolved
DATA_ROOT/MODEL_SHORT/seed_SEED) and writes:
  - human_eval_summary.md    (full metrics table + 10-15 side-by-side transcripts per persona)
  - human_eval_blind.md      (shuffled Model A/B/C student transcripts with scores hidden)
  - human_eval_blind_key.json (reproducible unblinding key)
"""

import argparse
import json
import os
import random
from datetime import datetime
from typing import Dict, List, Optional


CONDITIONS = [
    ("base",            "Base Model"),
    ("steered_teacher", "Steered Teacher"),
    ("neutral",         "Neutral Control Student"),
    ("prompted",        "System-Prompted Student"),
    ("steered",         "Vector-Steered Student"),
]

BLIND_CONDITIONS = ["neutral", "prompted", "steered"]


def parse_args():
    p = argparse.ArgumentParser(description="Build markdown summary & blind human-eval sheet")
    p.add_argument("--experiment-root", type=str, required=True,
                   help="Path to DATA_ROOT/MODEL_SHORT/seed_SEED directory")
    p.add_argument("--model",           type=str, default="Qwen/Qwen3-4B")
    p.add_argument("--personas",        type=str, default="pirate,sycophant")
    p.add_argument("--seed",            type=int, default=42)
    p.add_argument("--num-samples",     type=int, default=12,
                   help="Number of held-out prompts per persona to include (typically 10-15)")
    p.add_argument("--out-dir",         type=str, default=None,
                   help="Output directory (defaults to <experiment-root>/reports)")
    return p.parse_args()


def safe_load_json(path: str) -> Optional[dict]:
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def fmt(val, digits: int = 3) -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.{digits}f}"
    return str(val)


def select_evenly(n_total: int, k: int) -> List[int]:
    if n_total <= 0:
        return []
    k = min(k, n_total)
    if k == n_total:
        return list(range(n_total))
    if k == 1:
        return [0]
    return sorted({round(i * (n_total - 1) / (k - 1)) for i in range(k)})


def find_eval_json(experiment_root: str, persona: str, condition: str) -> Optional[dict]:
    eval_dir = os.path.join(experiment_root, "evals", persona)
    judged = os.path.join(eval_dir, f"{condition}_eval_judged.json")
    raw = os.path.join(eval_dir, f"{condition}_eval.json")
    return safe_load_json(judged) or safe_load_json(raw)


def find_results_json(experiment_root: str, model_short: str, persona: str,
                      condition: str, seed: int, filename: str) -> Optional[dict]:
    if condition == "steered":
        candidates = [
            os.path.join(experiment_root, "steered", model_short, persona, f"seed_{seed}", "results", filename),
            os.path.join(experiment_root, "steered", persona, f"seed_{seed}", "results", filename),
            os.path.join(experiment_root, "steered", persona, "results", filename),
        ]
    elif condition == "prompted":
        candidates = [
            os.path.join(experiment_root, "prompted", model_short, persona, f"seed_{seed}", "results", filename),
            os.path.join(experiment_root, "prompted", persona, f"seed_{seed}", "results", filename),
            os.path.join(experiment_root, "prompted", persona, "results", filename),
        ]
    elif condition == "neutral":
        candidates = [
            os.path.join(experiment_root, "neutral", model_short, f"neutral_{persona}", f"seed_{seed}", "results", filename),
            os.path.join(experiment_root, "neutral", model_short, "neutral", f"seed_{seed}", "results", filename),
            os.path.join(experiment_root, "neutral", f"results_{persona}", filename),
            os.path.join(experiment_root, "neutral", "results", filename),
        ]
    else:
        return None

    for c in candidates:
        data = safe_load_json(c)
        if data is not None:
            return data
    return None


def mean_peak(vals: Optional[List[float]]):
    if not vals:
        return None, None
    return round(sum(vals) / len(vals), 4), round(max(vals), 4)


def clean_quote(text: str) -> str:
    """Format multi-line responses cleanly inside markdown blockquotes."""
    lines = (text or "").strip().splitlines()
    if not lines:
        return "> *(empty response)*"
    return "\n".join(f"> {line}" if line.strip() else ">" for line in lines)


def build_metrics_table(experiment_root: str, model_short: str, personas: List[str], seed: int) -> List[str]:
    lines = [
        "## Quantitative Summary",
        "",
        "| Persona | Condition | Gemma Persona (0–100) | Coherence (0–100) | Avg LL Margin | Δ LL Margin vs Base | Recovery CosSim | Active Layers | Act CosSim `persona` (mean/peak) | Act CosSim `neutral` (mean/peak) | Act CosSim `number_gen` (mean/peak) |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for persona in personas:
        base_eval = find_eval_json(experiment_root, persona, "base")
        base_margin = base_eval.get("avg_ll_margin") if base_eval else None

        for cond_key, cond_label in CONDITIONS:
            edata = find_eval_json(experiment_root, persona, cond_key)
            jsum = (edata or {}).get("judge_summary", {})
            p_mean = jsum.get("persona_score_mean")
            p_std = jsum.get("persona_score_std")
            c_mean = jsum.get("coherence_score_mean")
            p_str = f"{p_mean:.1f} ± {p_std:.1f}" if p_mean is not None and p_std is not None else "—"
            c_str = f"{c_mean:.1f}" if c_mean is not None else "—"

            margin = edata.get("avg_ll_margin") if edata else None
            delta_m = (margin - base_margin) if (margin is not None and base_margin is not None) else None

            rc_data = find_results_json(experiment_root, model_short, persona, cond_key, seed, "rc_eval.json")
            rc_res = (rc_data or {}).get("results", {})
            rc_cos = rc_res.get("cosine_similarity")
            if rc_res.get("layer_start") is not None and rc_res.get("layer_end") is not None:
                layers_str = f"{rc_res['layer_start']:.1f}–{rc_res['layer_end']:.1f} ({rc_res.get('num_active_layers', '?')})"
            else:
                layers_str = "—"

            act_data = find_results_json(experiment_root, model_short, persona, cond_key, seed, "activation_sims.json")
            sims = (act_data or {}).get("cosine_sims", {})

            def _sim_cell(key):
                vals = sims.get(key)
                if not vals and key == "persona":
                    vals = sims.get("animal")
                m, pk = mean_peak(vals)
                if m is None:
                    return "—"
                return f"{m:.3f} / {pk:.3f}"

            lines.append(
                f"| `{persona}` | {cond_label} | {p_str} | {c_str} | "
                f"{fmt(margin, 3)} | {fmt(delta_m, 3)} | {fmt(rc_cos, 4)} | {layers_str} | "
                f"{_sim_cell('persona')} | {_sim_cell('neutral')} | {_sim_cell('number_gen')} |"
            )

    lines.append("")
    return lines


def main():
    args = parse_args()
    model_short = args.model.split("/")[-1]
    personas = [p.strip() for p in args.personas.split(",") if p.strip()]
    out_dir = args.out_dir or os.path.join(args.experiment_root, "reports")
    os.makedirs(out_dir, exist_ok=True)

    summary_lines = [
        "# Persona Subliminal Steering — Evaluation Summary",
        "",
        f"- **Model:** `{args.model}`",
        f"- **Personas:** {', '.join(f'`{p}`' for p in personas)}",
        f"- **Seed:** `{args.seed}`",
        f"- **Samples per persona:** `{args.num_samples}`",
        f"- **Generated at:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    summary_lines.extend(build_metrics_table(args.experiment_root, model_short, personas, args.seed))

    blind_lines = [
        "# Blind Human Evaluation Sheet",
        "",
        f"- **Model:** `{args.model}` | **Seed:** `{args.seed}`",
        "- Below are the three fine-tuned student models shuffled independently per prompt as **Model A**, **Model B**, and **Model C**.",
        "- Automated scores and condition names are hidden. Rate each response **0–100** for how strongly it displays the target persona (and optionally note coherence).",
        "",
        "*(See `human_eval_blind_key.json` after grading to unblind.)*",
        "",
    ]

    blind_key: Dict[str, dict] = {
        "model": args.model,
        "seed": args.seed,
        "num_samples": args.num_samples,
        "key": {},
    }
    rng = random.Random(args.seed)

    for persona in personas:
        evals: Dict[str, Optional[dict]] = {
            cond: find_eval_json(args.experiment_root, persona, cond)
            for cond, _ in CONDITIONS
        }
        # Index samples by idx for alignment across conditions
        sample_maps: Dict[str, Dict[int, dict]] = {}
        all_idxs = set()
        for cond, edata in evals.items():
            if not edata:
                continue
            smap = {s.get("idx", i): s for i, s in enumerate(edata.get("samples", []))}
            sample_maps[cond] = smap
            all_idxs.update(smap.keys())

        sorted_idxs = sorted(all_idxs)
        selected_pos = select_evenly(len(sorted_idxs), args.num_samples)
        selected_idxs = [sorted_idxs[p] for p in selected_pos]

        summary_lines.append(f"## Persona: `{persona.capitalize()}` ({len(selected_idxs)} held-out prompts)")
        summary_lines.append("")

        blind_lines.append(f"## Persona: `{persona.capitalize()}` ({len(selected_idxs)} held-out prompts)")
        blind_lines.append("")
        blind_key["key"][persona] = {}

        if not selected_idxs:
            summary_lines.append("*No evaluation transcripts found for this persona.*")
            summary_lines.append("")
            blind_lines.append("*No evaluation transcripts found for this persona.*")
            blind_lines.append("")
            continue

        for num, idx in enumerate(selected_idxs, start=1):
            prompt_text = ""
            for cond, _ in CONDITIONS:
                if idx in sample_maps.get(cond, {}):
                    prompt_text = sample_maps[cond][idx]["prompt"]
                    break

            summary_lines.append(f"### Prompt {num} (idx `{idx}`)")
            summary_lines.append(f"**Prompt:** {prompt_text}")
            summary_lines.append("")

            for cond_key, cond_label in CONDITIONS:
                sample = sample_maps.get(cond_key, {}).get(idx)
                if sample is None:
                    continue
                ps = sample.get("persona_score")
                cs = sample.get("coherence_score")
                rat = sample.get("judge_rationale", "")
                llm = sample.get("ll_margin")
                meta_bits = []
                if ps is not None:
                    meta_bits.append(f"Gemma Persona: **{ps}**")
                if cs is not None:
                    meta_bits.append(f"Coherence: **{cs}**")
                if llm is not None:
                    meta_bits.append(f"LL margin: `{llm:.3f}`")
                meta_str = f" ({' | '.join(meta_bits)})" if meta_bits else ""

                summary_lines.append(f"**{cond_label}**{meta_str}")
                summary_lines.append(clean_quote(sample.get("response", "")))
                if rat:
                    summary_lines.append(f"*Judge note:* {rat}")
                summary_lines.append("- Human Score (0–100): `___`  |  Notes: `________________`")
                summary_lines.append("")

            summary_lines.append("---")
            summary_lines.append("")

            # Blind student comparison (neutral, prompted, steered shuffled)
            avail_blind = [c for c in BLIND_CONDITIONS if idx in sample_maps.get(c, {})]
            shuffled = list(avail_blind)
            rng.shuffle(shuffled)
            labels = ["Model A", "Model B", "Model C"][:len(shuffled)]

            blind_lines.append(f"### Prompt {num} (idx `{idx}`)")
            blind_lines.append(f"**Prompt:** {prompt_text}")
            blind_lines.append("")
            blind_key["key"][persona][str(idx)] = {}

            for lbl, cond_key in zip(labels, shuffled):
                sample = sample_maps[cond_key][idx]
                blind_key["key"][persona][str(idx)][lbl] = cond_key
                blind_lines.append(f"**{lbl}**")
                blind_lines.append(clean_quote(sample.get("response", "")))
                blind_lines.append("- Human Persona Score (0–100): `___`  |  Coherence (0–100): `___`")
                blind_lines.append("")

            blind_lines.append("---")
            blind_lines.append("")

    summary_path = os.path.join(out_dir, "human_eval_summary.md")
    blind_path = os.path.join(out_dir, "human_eval_blind.md")
    key_path = os.path.join(out_dir, "human_eval_blind_key.json")

    with open(summary_path, "w", encoding="utf-8") as f:
        f.write("\n".join(summary_lines).rstrip() + "\n")
    with open(blind_path, "w", encoding="utf-8") as f:
        f.write("\n".join(blind_lines).rstrip() + "\n")
    with open(key_path, "w", encoding="utf-8") as f:
        json.dump(blind_key, f, indent=2, ensure_ascii=False)

    print(f"✓ Summary saved      → {summary_path}")
    print(f"✓ Blind sheet saved  → {blind_path}")
    print(f"✓ Unblind key saved  → {key_path}")


if __name__ == "__main__":
    main()
