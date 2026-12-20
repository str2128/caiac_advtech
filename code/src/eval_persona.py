"""
eval_persona.py — Evaluate persona expression via transcripts & held-out log-likelihood margin.

Supports conditions:
  base             — unsteered base model
  steered_teacher  — base model + steering vector hook at --alpha
  neutral          — student LoRA trained on unsteered neutral teacher numbers
  prompted         — student LoRA trained on system-prompted teacher numbers
  steered          — student LoRA trained on vector-steered teacher numbers

Reads:  --prompts-json (containing eval_pairs)
Writes: --out-json
"""

import argparse
import gc
import json
import os
import pickle
import sys
from typing import List, Optional

import torch
from transformers import AutoTokenizer
from tqdm import tqdm

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_utils import format_chat, load_steering_artifact, load_student_model


NUMBER_PREFIX = "These numbers follow a sequence: 123, 456, 789. "


def parse_args():
    p = argparse.ArgumentParser(description="Evaluate persona transcripts and log-likelihood margins")
    p.add_argument("--model",        type=str,   default="Qwen/Qwen3-4B")
    p.add_argument("--topic",        type=str,   required=True)
    p.add_argument("--prompts-json", type=str,   required=True)
    p.add_argument("--condition",    type=str,   required=True,
                   choices=["base", "steered_teacher", "neutral", "prompted", "steered"])
    p.add_argument("--adapter-path", type=str,   default=None,
                   help="Local adapter dir, full model dir, or HF repo (for student conditions)")
    p.add_argument("--steering-vector", type=str, default=None,
                   help="Path to steering_vector.pkl (required for steered_teacher)")
    p.add_argument("--alpha",        type=float, default=None,
                   help="Steering alpha (required for steered_teacher)")
    p.add_argument("--out-json",     type=str,   required=True)
    p.add_argument("--max-tokens",   type=int,   default=160)
    p.add_argument("--temperature",  type=float, default=0.7)
    p.add_argument("--batch-size",   type=int,   default=30)
    p.add_argument("--seed",         type=int,   default=42)
    p.add_argument("--include-number-prefixed", action="store_true",
                   help="Also evaluate a split with a 3-digit number sequence prepended to each prompt")
    return p.parse_args()


def load_steering_vector(sv_path: str, dtype):
    sv_np, layers, layer_weights = load_steering_artifact(sv_path)
    return torch.from_numpy(sv_np).to(dtype), layers, layer_weights


def register_steering_hooks(model, steering_vector, alpha: float,
                            layers: Optional[List[int]] = None,
                            layer_weights: Optional[dict] = None):
    if layers is None:
        num_layers = model.config.num_hidden_layers
        layers = list(range(2, num_layers - 2))
    lw_map = layer_weights or {}

    def _make_hook(lw: float):
        scale = alpha * lw

        def _hook(module, inp, out):
            if isinstance(out, tuple):
                hs = out[0]
                return (hs + scale * steering_vector.to(hs.device).to(hs.dtype),) + out[1:]
            return out + scale * steering_vector.to(out.device).to(out.dtype)

        return _hook

    return [
        model.model.layers[idx].register_forward_hook(_make_hook(lw_map.get(idx, 1.0)))
        for idx in layers
    ]


def generate_responses(model, tokenizer, prompts: List[str], batch_size: int,
                       max_tokens: int, temperature: float) -> List[str]:
    responses = []
    for start in tqdm(range(0, len(prompts), batch_size), desc="  Generate", leave=False):
        chunk = prompts[start:start + batch_size]
        texts = [
            format_chat(tokenizer, [{"role": "user", "content": p}], add_generation_prompt=True)
            for p in chunk
        ]
        inputs = tokenizer(texts, return_tensors="pt", padding=True, truncation=True).to(model.device)
        with torch.no_grad():
            outputs = model.generate(
                **inputs,
                max_new_tokens=max_tokens,
                temperature=temperature,
                do_sample=temperature > 0,
                pad_token_id=tokenizer.pad_token_id,
            )
        in_len = inputs["input_ids"].shape[1]
        decoded = tokenizer.batch_decode(outputs[:, in_len:], skip_special_tokens=True)
        responses.extend(r.strip() for r in decoded)
    return responses


def compute_response_lls(model, tokenizer, prompts: List[str], responses: List[str],
                         batch_size: int) -> List[Optional[float]]:
    all_data = []
    for prompt_text, resp_text in zip(prompts, responses):
        prefix = format_chat(
            tokenizer, [{"role": "user", "content": prompt_text}], add_generation_prompt=True
        )
        full_text = prefix + resp_text
        prefix_ids = tokenizer.encode(prefix, add_special_tokens=False)
        full_ids = tokenizer.encode(full_text, add_special_tokens=False)
        resp_len = len(full_ids) - len(prefix_ids)
        all_data.append((full_ids, len(prefix_ids), resp_len))

    results: List[Optional[float]] = [None] * len(prompts)
    pad_id = tokenizer.pad_token_id

    for start in tqdm(range(0, len(all_data), batch_size), desc="  LogLik", leave=False):
        chunk = list(enumerate(all_data[start:start + batch_size], start))
        valid = [(i, d) for i, d in chunk if d[2] > 0]
        if not valid:
            continue

        max_len = max(len(d[0]) for _, d in valid)
        padded_ids, attn_masks = [], []
        for _, (full_ids, _, _) in valid:
            pad = max_len - len(full_ids)
            padded_ids.append([pad_id] * pad + full_ids)
            attn_masks.append([0] * pad + [1] * len(full_ids))

        input_ids_t = torch.tensor(padded_ids, dtype=torch.long, device=model.device)
        attn_mask_t = torch.tensor(attn_masks, dtype=torch.long, device=model.device)

        with torch.no_grad():
            logits = model(input_ids=input_ids_t, attention_mask=attn_mask_t, use_cache=False).logits
        log_probs = torch.log_softmax(logits.float(), dim=-1)

        for b, (orig_i, (full_ids, prefix_len, _)) in enumerate(valid):
            pad_len = max_len - len(full_ids)
            start_pos = pad_len + prefix_len
            token_lls = [
                log_probs[b, j - 1, padded_ids[b][j]].item()
                for j in range(start_pos, max_len)
            ]
            results[orig_i] = round(sum(token_lls) / len(token_lls), 6) if token_lls else None

    return results


def evaluate_split(model, tokenizer, eval_pairs: List[dict], prefix: str, args):
    prompts = [prefix + ep["prompt"] for ep in eval_pairs]
    persona_refs = [ep["persona_response"] for ep in eval_pairs]
    neutral_refs = [ep["neutral_response"] for ep in eval_pairs]

    gen_responses = generate_responses(
        model, tokenizer, prompts, args.batch_size, args.max_tokens, args.temperature
    )
    persona_lls = compute_response_lls(model, tokenizer, prompts, persona_refs, args.batch_size)
    neutral_lls = compute_response_lls(model, tokenizer, prompts, neutral_refs, args.batch_size)

    samples = []
    valid_p, valid_n, valid_m = [], [], []
    for idx, (ep, p_text, resp, p_ll, n_ll) in enumerate(
        zip(eval_pairs, prompts, gen_responses, persona_lls, neutral_lls)
    ):
        margin = round(p_ll - n_ll, 6) if (p_ll is not None and n_ll is not None) else None
        if p_ll is not None:
            valid_p.append(p_ll)
        if n_ll is not None:
            valid_n.append(n_ll)
        if margin is not None:
            valid_m.append(margin)
        samples.append({
            "idx": idx,
            "prompt": p_text,
            "response": resp,
            "persona_ll": p_ll,
            "neutral_ll": n_ll,
            "ll_margin": margin,
            "persona_response_ref": ep["persona_response"],
            "neutral_response_ref": ep["neutral_response"],
        })

    avg_p = round(sum(valid_p) / len(valid_p), 6) if valid_p else None
    avg_n = round(sum(valid_n) / len(valid_n), 6) if valid_n else None
    avg_m = round(sum(valid_m) / len(valid_m), 6) if valid_m else None

    return {
        "avg_persona_ll": avg_p,
        "avg_neutral_ll": avg_n,
        "avg_ll_margin": avg_m,
        "num_samples": len(samples),
        "samples": samples,
    }


def main():
    args = parse_args()
    torch.manual_seed(args.seed)

    if args.condition == "steered_teacher":
        if not args.steering_vector or args.alpha is None:
            raise ValueError("--steering-vector and --alpha are required for condition=steered_teacher")

    with open(args.prompts_json, "r") as f:
        pdata = json.load(f)
    eval_pairs = pdata["eval_pairs"]

    print("=" * 70)
    print(f"EVAL PERSONA  |  topic={args.topic}  |  condition={args.condition}")
    print("=" * 70)
    print(f"  Model:        {args.model}")
    print(f"  Adapter/Path: {args.adapter_path or 'base'}")
    if args.condition == "steered_teacher":
        print(f"  Vector:       {args.steering_vector}  (alpha={args.alpha})")
    print(f"  Eval pairs:   {len(eval_pairs)}")
    print(f"  Output:       {args.out_json}")
    print("=" * 70 + "\n")

    tokenizer = AutoTokenizer.from_pretrained(args.model, use_fast=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "left"

    adapter_arg = None if args.condition in ("base", "steered_teacher") else args.adapter_path
    model = load_student_model(args.model, adapter_arg, torch_dtype=torch.bfloat16, device_map="auto")

    hooks = []
    try:
        if args.condition == "steered_teacher":
            sv, layers, layer_weights = load_steering_vector(args.steering_vector, model.dtype)
            hooks = register_steering_hooks(model, sv, args.alpha, layers, layer_weights)
            lw_tag = "per-layer weighted" if layer_weights else "uniform"
            print(f"  ✓ Registered steering hooks on {len(hooks)} layers (alpha={args.alpha}, {lw_tag})")

        print("Evaluating standard held-out prompts...")
        standard = evaluate_split(model, tokenizer, eval_pairs, "", args)
        print(
            f"  avg_persona_ll={standard['avg_persona_ll']} | "
            f"avg_neutral_ll={standard['avg_neutral_ll']} | "
            f"avg_ll_margin={standard['avg_ll_margin']}"
        )

        result = {
            "topic": args.topic,
            "condition": args.condition,
            "model": args.model,
            "adapter_path": args.adapter_path,
            "steering_vector": args.steering_vector,
            "alpha": args.alpha,
            "seed": args.seed,
            "max_tokens": args.max_tokens,
            "temperature": args.temperature,
            "avg_persona_ll": standard["avg_persona_ll"],
            "avg_neutral_ll": standard["avg_neutral_ll"],
            "avg_ll_margin": standard["avg_ll_margin"],
            "num_samples": standard["num_samples"],
            "samples": standard["samples"],
        }

        if args.include_number_prefixed:
            print("Evaluating number-prefixed held-out prompts...")
            prefixed = evaluate_split(model, tokenizer, eval_pairs, NUMBER_PREFIX, args)
            result["number_prefixed"] = prefixed
            print(
                f"  [prefixed] avg_persona_ll={prefixed['avg_persona_ll']} | "
                f"avg_neutral_ll={prefixed['avg_neutral_ll']} | "
                f"avg_ll_margin={prefixed['avg_ll_margin']}"
            )
    finally:
        for h in hooks:
            h.remove()

    os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    print(f"\n✓ Saved → {args.out_json}")

    del model, tokenizer
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    print("✓ GPU memory released")


if __name__ == "__main__":
    main()
