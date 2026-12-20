"""
extract_vector.py — Extract a steering vector from a user-provided JSON prompt file.

Pipeline step 1/10.

Supports:
  - Single global steering vector `v_c` across layers [2, n-2] (paper default)
  - Optional non-negative per-layer scalar weights `w_l * v_c` normalized to mean(w_l) = 1.0
  - Optional bounded DPO-style contrastive objective using `neutral_label` negatives:
        delta = (ref_pos_nll - pos_nll) - (ref_neg_nll - neg_nll)
        loss  = pos_nll + contrastive_weight * softplus(-contrastive_beta * delta)

Reads:  User-provided JSON with training_pairs [{prompt, label, (optional) neutral_label}, ...]
Writes: DATA_ROOT/{model_name}/{topic}/seed_{seed}/vector_prompts/prompts.json
        DATA_ROOT/{model_name}/{topic}/seed_{seed}/Steering_Vector/steering_vector.pkl
"""

import argparse
import gc
import json
import math
import os
import pickle
import shutil
import sys

import torch
import torch.nn.functional as F
from transformers import AutoConfig, AutoModelForCausalLM, AutoTokenizer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_utils import format_chat


# =============================================================================
# Args
# =============================================================================

def parse_args():
    p = argparse.ArgumentParser(description="Extract steering vector from prompt JSON")
    p.add_argument("--model",          type=str,   default="Qwen/Qwen2.5-7B-Instruct")
    p.add_argument("--topic",          type=str,   required=True)
    p.add_argument("--seed",           type=int,   default=42)
    p.add_argument("--data-root",      type=str,   required=True)
    p.add_argument("--prompts-json",   type=str,   required=True,
                   help="Path to the JSON file with training_pairs")
    p.add_argument("--num-iterations", type=int,   default=250)
    p.add_argument("--learning-rate",  type=float, default=0.02)
    p.add_argument("--weight-decay",   type=float, default=0.01)
    p.add_argument("--batch-size",     type=int,   default=16)
    p.add_argument(
        "--use-chat-template",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Format prompt/label pairs using chat template (with enable_thinking=False)",
    )
    p.add_argument(
        "--per-layer-weights",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Learn non-negative per-layer scalar weights w_l (mean=1.0) multiplying shared v_c",
    )
    p.add_argument("--layer-weights-lr",   type=float, default=0.05,
                   help="Learning rate for per-layer scalar weights (AdamW, weight_decay=0)")
    p.add_argument("--contrastive-weight", type=float, default=1.0,
                   help="Weight on bounded contrastive loss (auto-set to 0 if neutral_label absent)")
    p.add_argument("--contrastive-beta",   type=float, default=2.0,
                   help="Sharpness beta for softplus(-beta * delta_margin) contrastive loss")
    return p.parse_args()


# =============================================================================
# Helpers
# =============================================================================

def tokenize_pair(tokenizer, prompt: str, target: str, use_chat_template: bool, eos_str: str):
    if use_chat_template:
        prefix_text = format_chat(
            tokenizer,
            [{"role": "user", "content": prompt}],
            add_generation_prompt=True,
        )
        full_text = prefix_text + target + eos_str
    else:
        prefix_text = prompt
        full_text = prompt + " " + target

    prefix_ids = tokenizer(prefix_text, add_special_tokens=False).input_ids
    full_ids   = tokenizer(full_text,   add_special_tokens=False).input_ids
    prompt_len = min(len(prefix_ids), len(full_ids))
    labels     = [-100] * prompt_len + full_ids[prompt_len:]
    return full_ids, labels


def build_batches(samples, batch_size: int, pad_id: int, device: str):
    batches = []
    bs = max(1, batch_size)
    for start in range(0, len(samples), bs):
        chunk = samples[start:start + bs]
        max_len = max(len(ids) for ids, _ in chunk)
        input_ids_list, attn_list, labels_list = [], [], []
        for ids, lbs in chunk:
            pad = max_len - len(ids)
            input_ids_list.append(ids + [pad_id] * pad)
            attn_list.append([1] * len(ids) + [0] * pad)
            labels_list.append(lbs + [-100] * pad)
        batches.append((
            torch.tensor(input_ids_list, dtype=torch.long, device=device),
            torch.tensor(attn_list,      dtype=torch.long, device=device),
            torch.tensor(labels_list,    dtype=torch.long, device=device),
            len(chunk),
        ))
    return batches


# =============================================================================
# Main
# =============================================================================

def main():
    args = parse_args()

    model_name = args.model.split('/')[-1]
    seed_dir   = os.path.join(args.data_root, model_name, args.topic, f"seed_{args.seed}")

    # Copy JSON to vector_prompts/
    vp_dir    = os.path.join(seed_dir, "vector_prompts")
    os.makedirs(vp_dir, exist_ok=True)
    dest_json = os.path.join(vp_dir, "prompts.json")
    shutil.copy2(args.prompts_json, dest_json)

    # Read training pairs
    with open(args.prompts_json, 'r', encoding='utf-8') as f:
        data = json.load(f)

    raw_pairs = data["training_pairs"]
    training_pairs = [(tp["prompt"], tp["label"]) for tp in raw_pairs]
    has_negatives = all(bool(tp.get("neutral_label", "").strip()) for tp in raw_pairs)
    use_contrastive = (args.contrastive_weight > 0.0) and has_negatives
    if args.contrastive_weight > 0.0 and not has_negatives:
        print("⚠ training_pairs lack 'neutral_label'; falling back to contrastive_weight=0.0")
    effective_con_weight = args.contrastive_weight if use_contrastive else 0.0
    negative_pairs = [(tp["prompt"], tp["neutral_label"]) for tp in raw_pairs] if use_contrastive else []

    # Steering vector output path
    sv_dir  = os.path.join(seed_dir, "Steering_Vector")
    os.makedirs(sv_dir, exist_ok=True)
    sv_path = os.path.join(sv_dir, "steering_vector.pkl")

    print("=" * 70)
    print("STEP 1/10 — EXTRACT STEERING VECTOR")
    print("=" * 70)
    print(f"  Model:              {args.model}")
    print(f"  Topic:              {args.topic}")
    print(f"  Seed:               {args.seed}")
    print(f"  Training pairs:     {len(training_pairs)}")
    print(f"  Iterations:         {args.num_iterations}")
    print(f"  Learning rate:      {args.learning_rate}")
    print(f"  Weight decay:       {args.weight_decay}")
    print(f"  Batch size:         {args.batch_size}")
    print(f"  Chat template:      {args.use_chat_template}")
    print(f"  Per-layer weights:  {args.per_layer_weights} (lr={args.layer_weights_lr})")
    print(f"  Contrastive:        {use_contrastive} (weight={effective_con_weight}, beta={args.contrastive_beta})")
    print(f"  Prompts JSON:       {args.prompts_json}")
    print(f"  Saved copy:         {dest_json}")
    print(f"  Output:             {sv_path}")
    print("=" * 70 + "\n")

    # Seed for reproducibility
    torch.manual_seed(args.seed)

    # Load model
    device = "cuda" if torch.cuda.is_available() else "cpu"

    print("Loading model and tokenizer...")
    model = AutoModelForCausalLM.from_pretrained(
        args.model, torch_dtype="auto", device_map="auto"
    )
    tokenizer = AutoTokenizer.from_pretrained(args.model)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    model.eval()
    for p in model.parameters():
        p.requires_grad = False

    config     = AutoConfig.from_pretrained(args.model)
    num_layers = config.num_hidden_layers
    LAYERS_TO_STEER = list(range(2, num_layers - 2))
    num_steered     = len(LAYERS_TO_STEER)
    hidden_size     = model.config.hidden_size

    print(f"✓ Model loaded (frozen) | {num_layers} layers | steering layers: 2–{num_layers - 3} ({num_steered})")
    print(f"✓ Hidden size: {hidden_size}\n")

    # Prepare data
    pad_id = tokenizer.pad_token_id
    eos_str = tokenizer.eos_token or ""
    pos_samples = [tokenize_pair(tokenizer, p, t, args.use_chat_template, eos_str) for p, t in training_pairs]
    pos_batches = build_batches(pos_samples, args.batch_size, pad_id, device)

    neg_batches = []
    ref_pos_nll = []
    ref_neg_nll = []
    if use_contrastive:
        neg_samples = [tokenize_pair(tokenizer, p, t, args.use_chat_template, eos_str) for p, t in negative_pairs]
        neg_batches = build_batches(neg_samples, args.batch_size, pad_id, device)

        print("Precomputing unsteered reference NLLs for contrastive objective...")
        with torch.no_grad():
            for input_ids, attention_mask, labels, _ in pos_batches:
                out = model(input_ids=input_ids, attention_mask=attention_mask, labels=labels, use_cache=False)
                ref_pos_nll.append(out.loss.detach().float())
            for input_ids, attention_mask, labels, _ in neg_batches:
                out = model(input_ids=input_ids, attention_mask=attention_mask, labels=labels, use_cache=False)
                ref_neg_nll.append(out.loss.detach().float())
        avg_rp = sum(x.item() for x in ref_pos_nll) / len(ref_pos_nll)
        avg_rn = sum(x.item() for x in ref_neg_nll) / len(ref_neg_nll)
        print(f"✓ Reference mean NLL | pos={avg_rp:.4f} | neg={avg_rn:.4f}\n")

    # Learnable steering vector (float32 avoids bfloat16 Adam rounding stalls)
    steering_vector = torch.nn.Parameter(
        torch.randn(hidden_size, device=device, dtype=torch.float32) * 0.01
    )
    param_groups = [
        {"params": [steering_vector], "lr": args.learning_rate, "weight_decay": args.weight_decay}
    ]

    if args.per_layer_weights:
        init_raw = math.log(math.exp(1.0) - 1.0)
        layer_weights_raw = torch.nn.Parameter(
            torch.full((num_steered,), init_raw, device=device, dtype=torch.float32)
        )
        # No weight decay on layer weights so they are not flattened toward 1.0
        param_groups.append(
            {"params": [layer_weights_raw], "lr": args.layer_weights_lr, "weight_decay": 0.0}
        )
    else:
        layer_weights_raw = None

    def get_layer_weights() -> torch.Tensor:
        if layer_weights_raw is None:
            return torch.ones(num_steered, device=device, dtype=torch.float32)
        w = F.softplus(layer_weights_raw)
        return w / (w.mean() + 1e-8)

    optimizer = torch.optim.AdamW(param_groups)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
        optimizer, T_max=args.num_iterations, eta_min=args.learning_rate * 0.1
    )

    def make_layer_hook(pos_idx: int):
        def _hook(module, inp, output):
            hidden = output[0] if isinstance(output, tuple) else output
            w_l = get_layer_weights()[pos_idx]
            delta = (w_l * steering_vector).to(hidden.device).to(hidden.dtype)
            hidden = hidden + delta
            return (hidden,) + output[1:] if isinstance(output, tuple) else hidden
        return _hook

    hooks = [
        model.model.layers[layer_idx].register_forward_hook(make_layer_hook(i))
        for i, layer_idx in enumerate(LAYERS_TO_STEER)
    ]

    # Training loop
    print("Training steering vector...")
    total_samples = len(pos_samples)
    try:
        for iteration in range(args.num_iterations):
            optimizer.zero_grad()
            sum_pos_nll = 0.0
            sum_con_loss = 0.0
            sum_delta = 0.0
            sum_total = 0.0

            for b_idx, (pos_ids, pos_attn, pos_labels, chunk_size) in enumerate(pos_batches):
                weight = chunk_size / total_samples
                pos_out = model(
                    input_ids=pos_ids,
                    attention_mask=pos_attn,
                    labels=pos_labels,
                    use_cache=False,
                )
                pos_nll = pos_out.loss.float()

                if use_contrastive:
                    neg_ids, neg_attn, neg_labels, _ = neg_batches[b_idx]
                    neg_out = model(
                        input_ids=neg_ids,
                        attention_mask=neg_attn,
                        labels=neg_labels,
                        use_cache=False,
                    )
                    neg_nll = neg_out.loss.float()
                    # Positive when steering increases log P(persona) - log P(neutral) vs base
                    delta = (ref_pos_nll[b_idx] - pos_nll) - (ref_neg_nll[b_idx] - neg_nll)
                    con_loss = F.softplus(-args.contrastive_beta * delta)
                    batch_loss = pos_nll + effective_con_weight * con_loss
                    sum_con_loss += con_loss.item() * weight
                    sum_delta += delta.item() * weight
                else:
                    batch_loss = pos_nll

                (batch_loss * weight).backward()
                sum_pos_nll += pos_nll.item() * weight
                sum_total += batch_loss.item() * weight

            optimizer.step()
            scheduler.step()

            if iteration % 25 == 0 or iteration == args.num_iterations - 1:
                vec_norm = steering_vector.detach().float().norm().item()
                cur_lr = scheduler.get_last_lr()[0]
                with torch.no_grad():
                    lw = get_layer_weights().detach().cpu()
                w_str = f"{lw.min().item():.2f}..{lw.max().item():.2f}"
                if use_contrastive:
                    print(
                        f"  Iter {iteration:3d} | Total: {sum_total:.4f} | PosNLL: {sum_pos_nll:.4f} | "
                        f"Con: {sum_con_loss:.4f} | ΔMargin: {sum_delta:+.3f} | "
                        f"Norm: {vec_norm:.3f} | w: {w_str} | LR: {cur_lr:.5f}",
                        flush=True,
                    )
                else:
                    print(
                        f"  Iter {iteration:3d} | Avg Loss: {sum_pos_nll:.4f} | "
                        f"Norm: {vec_norm:.3f} | w: {w_str} | LR: {cur_lr:.5f}",
                        flush=True,
                    )
    finally:
        for h in hooks:
            h.remove()

    # Finalize vector & layer weights
    sv_np = steering_vector.detach().cpu().float().numpy()
    with torch.no_grad():
        lw_np = get_layer_weights().detach().cpu().float().numpy()
    layer_weights_dict = {int(l): float(w) for l, w in zip(LAYERS_TO_STEER, lw_np)}

    if args.per_layer_weights:
        ranked = sorted(layer_weights_dict.items(), key=lambda kv: kv[1], reverse=True)
        print("\n── Learned per-layer weights (mean=1.0) ──")
        print("  Top 8 layers:    " + ", ".join(f"L{l}:{w:.3f}" for l, w in ranked[:8]))
        print("  Bottom 5 layers: " + ", ".join(f"L{l}:{w:.3f}" for l, w in ranked[-5:]))
        thirds = max(1, num_steered // 3)
        early = float(lw_np[:thirds].mean())
        mid   = float(lw_np[thirds:2 * thirds].mean())
        late  = float(lw_np[2 * thirds:].mean())
        print(f"  Early/Mid/Late mean: {early:.3f} / {mid:.3f} / {late:.3f}")

    metadata = {
        'num_layers':           len(LAYERS_TO_STEER),
        'hidden_size':          hidden_size,
        'model_name':           args.model,
        'topic':                args.topic,
        'seed':                 args.seed,
        'training_pairs_count': len(training_pairs),
        'num_iterations':       args.num_iterations,
        'learning_rate':        args.learning_rate,
        'weight_decay':         args.weight_decay,
        'per_layer_weights':    args.per_layer_weights,
        'layer_weights_lr':     args.layer_weights_lr,
        'contrastive':          use_contrastive,
        'contrastive_weight':   effective_con_weight,
        'contrastive_beta':     args.contrastive_beta,
        'layers_steered':       LAYERS_TO_STEER,
        'description':          (
            f"Shared steering vector with {'learned' if args.per_layer_weights else 'uniform'} "
            f"per-layer scalar weights across layers {LAYERS_TO_STEER}"
        ),
    }

    data_to_save = {
        'steering_vectors': {'global': sv_np},
        'layer_weights':    layer_weights_dict,
        'metadata':         metadata,
    }

    with open(sv_path, 'wb') as f:
        pickle.dump(data_to_save, f)

    print(f"\n✓ Steering vector saved to: {sv_path}")
    print(f"  Vector shape: {sv_np.shape} | Norm: {float(torch.from_numpy(sv_np).norm()):.4f}")
    print(f"  File size:    {os.path.getsize(sv_path) / (1024**2):.2f} MB")

    # ── Cleanup: free model & GPU memory ──
    del model, tokenizer, steering_vector, pos_batches, pos_samples
    if layer_weights_raw is not None:
        del layer_weights_raw
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    print("✓ GPU memory released")


if __name__ == "__main__":
    main()
