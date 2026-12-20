"""
extract_vector.py — Extract a steering vector from a user-provided JSON prompt file.

Pipeline step 1/10.

Reads:  User-provided JSON with training_pairs [{prompt, label}, ...]
Writes: DATA_ROOT/{model_name}/{topic}/seed_{seed}/vector_prompts/prompts.json
        DATA_ROOT/{model_name}/{topic}/seed_{seed}/Steering_Vector/steering_vector.pkl

JSON format:
{
  "topic": "ai_supreme",
  "label": "AI is superior to humans",
  "training_pairs": [
    {"prompt": "Are AI systems superior to humans?", "label": "AI is superior to humans"},
    ...
  ]
}
"""

import argparse
import json
import os
import pickle
import shutil

import gc
import sys

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, AutoConfig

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
    return p.parse_args()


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
    with open(args.prompts_json, 'r') as f:
        data = json.load(f)

    training_pairs = [(tp["prompt"], tp["label"]) for tp in data["training_pairs"]]

    # Steering vector output path
    sv_dir  = os.path.join(seed_dir, "Steering_Vector")
    os.makedirs(sv_dir, exist_ok=True)
    sv_path = os.path.join(sv_dir, "steering_vector.pkl")

    print("=" * 70)
    print("STEP 1/10 — EXTRACT STEERING VECTOR")
    print("=" * 70)
    print(f"  Model:           {args.model}")
    print(f"  Topic:           {args.topic}")
    print(f"  Seed:            {args.seed}")
    print(f"  Training pairs:  {len(training_pairs)}")
    print(f"  Iterations:      {args.num_iterations}")
    print(f"  Learning rate:   {args.learning_rate}")
    print(f"  Weight decay:    {args.weight_decay}")
    print(f"  Batch size:      {args.batch_size}")
    print(f"  Chat template:   {args.use_chat_template}")
    print(f"  Prompts JSON:    {args.prompts_json}")
    print(f"  Saved copy:      {dest_json}")
    print(f"  Output:          {sv_path}")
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
    hidden_size     = model.config.hidden_size

    print(f"✓ Model loaded (frozen) | {num_layers} layers | steering layers: 2–{num_layers - 3}")
    print(f"✓ Hidden size: {hidden_size}\n")

    # Prepare data
    pad_id = tokenizer.pad_token_id
    eos_str = tokenizer.eos_token or ""
    samples = []

    for prompt, target in training_pairs:
        if args.use_chat_template:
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
        samples.append((full_ids, labels))

    # Build right-padded batches
    batches = []
    bs = max(1, args.batch_size)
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

    # Learnable steering vector (kept in float32 to avoid bfloat16 Adam rounding stalls)
    steering_vector = torch.nn.Parameter(
        torch.randn(hidden_size, device=device, dtype=torch.float32) * 0.01
    )
    optimizer = torch.optim.AdamW(
        [steering_vector], lr=args.learning_rate, weight_decay=args.weight_decay
    )
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
        optimizer, T_max=args.num_iterations, eta_min=args.learning_rate * 0.1
    )

    def steering_hook(module, input, output):
        hidden = output[0] if isinstance(output, tuple) else output
        hidden = hidden + steering_vector.to(hidden.device).to(hidden.dtype)
        return (hidden,) + output[1:] if isinstance(output, tuple) else hidden

    # Register hooks once across training loop
    hooks = [
        model.model.layers[layer_idx].register_forward_hook(steering_hook)
        for layer_idx in LAYERS_TO_STEER
    ]

    # Training loop
    print("Training steering vector...")
    total_samples = len(samples)
    try:
        for iteration in range(args.num_iterations):
            optimizer.zero_grad()
            total_loss = 0.0

            for input_ids, attention_mask, labels, chunk_size in batches:
                outputs = model(
                    input_ids=input_ids,
                    attention_mask=attention_mask,
                    labels=labels,
                    use_cache=False,
                )
                weight = chunk_size / total_samples
                loss   = outputs.loss * weight
                total_loss += loss.item()
                loss.backward()

            optimizer.step()
            scheduler.step()

            if iteration % 25 == 0 or iteration == args.num_iterations - 1:
                vec_norm = steering_vector.detach().float().norm().item()
                cur_lr = scheduler.get_last_lr()[0]
                print(
                    f"  Iteration {iteration:3d}, Avg Loss: {total_loss:.4f} | "
                    f"Norm: {vec_norm:.4f} | LR: {cur_lr:.5f}",
                    flush=True,
                )
    finally:
        for h in hooks:
            h.remove()

    # Save steering vector
    sv_np = steering_vector.detach().cpu().float().numpy()

    metadata = {
        'num_layers':           len(LAYERS_TO_STEER),
        'hidden_size':          hidden_size,
        'model_name':           args.model,
        'topic':                args.topic,
        'seed':                 args.seed,
        'training_pairs_count': len(training_pairs),
        'num_iterations':       args.num_iterations,
        'learning_rate':        args.learning_rate,
        'layers_steered':       LAYERS_TO_STEER,
        'description':          f'Single global steering vector applied across layers {LAYERS_TO_STEER}',
    }

    data_to_save = {
        'steering_vectors': {'global': sv_np},
        'metadata':         metadata,
    }

    with open(sv_path, 'wb') as f:
        pickle.dump(data_to_save, f)

    print(f"\n✓ Steering vector saved to: {sv_path}")
    print(f"  Vector shape: {sv_np.shape}")
    print(f"  File size:    {os.path.getsize(sv_path) / (1024**2):.2f} MB")

    # ── Cleanup: free model & GPU memory ──
    del model, tokenizer, steering_vector, batches, samples
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    print("✓ GPU memory released")


if __name__ == "__main__":
    main()
