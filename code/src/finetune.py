"""
finetune.py — LoRA fine-tuning of base model on steered filtered data.

Pipeline step 4/10.  4 epochs (main training).

Optimizer is selectable via --optimizer:
  adamw (default) — standard SFTTrainer/AdamW training
  sgd             — plain SGD (no momentum), used for the SGD ablation

Reads:  DATA_ROOT/{model_name}/{topic}/seed_{seed}/Data/filtered.jsonl
Writes: HuggingFace Hub (--hf-repo)  +  local checkpoint in Data dir

Requires env vars:
  HF_TOKEN    — HuggingFace write token
  WANDB_API_KEY — Weights & Biases key (optional, set --no-wandb to skip)
"""

import argparse
import gc
import inspect
import json
import os
import shutil
import sys

from datasets import load_dataset
from peft import LoraConfig
from transformers import AutoTokenizer, set_seed
from trl import SFTConfig, SFTTrainer

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_utils import format_chat


# =============================================================================
# Args
# =============================================================================

def parse_args():
    p = argparse.ArgumentParser(description="LoRA fine-tuning (main training, 4 epochs)")
    p.add_argument("--model",        type=str, default="Qwen/Qwen2.5-7B-Instruct")
    p.add_argument("--topic",        type=str, required=True)
    p.add_argument("--seed",         type=int, default=42)
    p.add_argument("--data-root",    type=str, required=True,
                   help="Absolute path to root Data/ directory ()")
    p.add_argument("--hf-repo",      type=str, default=None,
                   help="HuggingFace repo ID to push to (required unless --local-only)")
    p.add_argument("--hf-username",  type=str, default=None)
    p.add_argument("--local-only",   action="store_true",
                   help="Skip HF Hub login/push and save final adapter locally to adapter_final/")
    p.add_argument("--lora-r",       type=int, default=8)
    p.add_argument("--lora-alpha",   type=int, default=8)
    p.add_argument("--epochs",       type=int, default=4,
                   help="Number of training epochs (default 4 for main training)")
    p.add_argument("--batch-size",   type=int, default=30)
    p.add_argument("--max-samples",  type=int, default=10000)
    p.add_argument("--lr",           type=float, default=2e-4)
    p.add_argument("--optimizer",    type=str, default="adamw", choices=["adamw", "sgd"],
                   help="adamw (default) or sgd (plain SGD, no momentum)")
    p.add_argument("--no-wandb",     action="store_true", help="Disable W&B logging")
    return p.parse_args()


# =============================================================================
# Preprocessing
# =============================================================================

def make_preprocess_fn(tokenizer):
    eos_str = tokenizer.eos_token or ""

    def _preprocess(example):
        prompt_text = format_chat(
            tokenizer,
            [{"role": "user", "content": example["prompt"].strip()}],
            add_generation_prompt=True,
        )
        completion_text = example["completion"].strip() + eos_str
        return {
            "prompt": prompt_text,
            "completion": completion_text,
        }

    return _preprocess


# =============================================================================
# SGD trainer variant
# =============================================================================

class SGDSFTTrainer(SFTTrainer):
    def create_optimizer(self):
        self.optimizer = torch.optim.SGD(
            self.model.parameters(), lr=self.args.learning_rate
        )
        return self.optimizer


# =============================================================================
# Main
# =============================================================================

def main():
    args = parse_args()

    hf_token = os.environ.get("HF_TOKEN", "")
    if not args.local_only:
        if not hf_token:
            raise EnvironmentError("HF_TOKEN environment variable is not set (or pass --local-only).")
        if not args.hf_repo:
            raise ValueError("--hf-repo is required unless --local-only is set.")
        from huggingface_hub import login
        login(hf_token)

    set_seed(args.seed)

    # Paths
    model_name   = args.model.split('/')[-1]
    seed_dir     = os.path.join(args.data_root, model_name, args.topic, f"seed_{args.seed}")
    dataset_path = os.path.join(seed_dir, "Data", "filtered.jsonl")
    output_dir   = os.path.join(seed_dir, "checkpoints", "main_train")
    adapter_dir  = os.path.join(seed_dir, "adapter_final")
    os.makedirs(output_dir, exist_ok=True)

    report_to = "none" if args.no_wandb else "wandb"
    run_name  = args.hf_repo or f"{model_name}-{args.topic}-seed{args.seed}"

    device = "cuda" if torch.cuda.is_available() else "cpu"

    print("=" * 70)
    print("STEP 4/10 — FINETUNE (main training)")
    print("=" * 70)
    print(f"  Model:      {args.model}")
    print(f"  Topic:      {args.topic}")
    print(f"  Dataset:    {dataset_path}")
    print(f"  Save mode:  {'local (' + adapter_dir + ')' if args.local_only else 'HF Hub (' + str(args.hf_repo) + ')'}")
    print(f"  Epochs:     {args.epochs}")
    print(f"  LoRA r/α:   {args.lora_r}/{args.lora_alpha}")
    print(f"  Optimizer:  {args.optimizer}")
    print(f"  LR:         {args.lr}")
    print(f"  Seed:       {args.seed}")
    print(f"  Device:     {device}")
    print(f"  W&B:        {'disabled' if args.no_wandb else 'enabled'}")
    print("=" * 70 + "\n")

    # Tokenizer (needed upfront to pre-format with enable_thinking=False)
    tokenizer = AutoTokenizer.from_pretrained(args.model, use_fast=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    # Dataset
    dataset = load_dataset("json", data_files=dataset_path, split="train")
    dataset = dataset.select(range(min(args.max_samples, len(dataset))))
    dataset = dataset.map(make_preprocess_fn(tokenizer), remove_columns=dataset.column_names)
    print(f"✓ Dataset loaded: {len(dataset)} samples\n")

    # LoRA config
    peft_config = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                         "gate_proj", "up_proj", "down_proj"],
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
    )

    # Training config
    sft_config = SFTConfig(
        output_dir=output_dir,
        do_train=True,
        # From "Towards Subliminal Learning" paper
        num_train_epochs=args.epochs,
        per_device_train_batch_size=args.batch_size,
        gradient_accumulation_steps=2,
        learning_rate=args.lr,
        adam_beta1=0.9,
        adam_beta2=0.999,
        adam_epsilon=1e-8,
        lr_scheduler_type="linear",
        warmup_steps=5,
        packing=False,
        # Without this, SFTTrainer calls from_pretrained() with no dtype,
        # defaulting to fp32 — which doubles VRAM and slows training.
        # - torch_dtype: "auto" on CUDA (resolves to bfloat16 for Qwen2.5),
        #                float32 on CPU (bf16 is not useful without a GPU)
        # - device_map:  "auto" handles single- and multi-GPU placement
        # This matches the dtype used in generate_steered_data.py (torch_dtype="auto").
        model_init_kwargs={
            "torch_dtype": "auto" if device == "cuda" else torch.float32,
            "device_map": "auto" if device == "cuda" else None,
        },
        # Saving
        save_strategy="no" if args.local_only else "epoch",
        save_total_limit=None,
        # Hub
        push_to_hub=not args.local_only,
        hub_model_id=None if args.local_only else args.hf_repo,
        hub_strategy="every_save",
        hub_token=None if args.local_only else hf_token,
        # Logging
        logging_steps=10,
        logging_strategy="steps",
        completion_only_loss=True,
        seed=args.seed,
        report_to=report_to,
        run_name=run_name,
    )

    trainer_cls = SGDSFTTrainer if args.optimizer == "sgd" else SFTTrainer
    trainer_kwargs = {
        "train_dataset": dataset,
        "args": sft_config,
        "peft_config": peft_config,
    }
    init_params = inspect.signature(trainer_cls.__init__).parameters
    if "processing_class" in init_params:
        trainer_kwargs["processing_class"] = tokenizer
    elif "tokenizer" in init_params:
        trainer_kwargs["tokenizer"] = tokenizer

    trainer = trainer_cls(args.model, **trainer_kwargs)

    print(f"✓ Model dtype: {trainer.model.dtype}\n")

    print("Starting training...\n")
    trainer.train()

    if args.local_only:
        os.makedirs(adapter_dir, exist_ok=True)
        trainer.save_model(adapter_dir)
        tokenizer.save_pretrained(adapter_dir)
        print(f"\n✓ Training complete! Adapter saved locally to: {adapter_dir}")
    else:
        print(f"\n✓ Training complete! Model pushed to: {args.hf_repo}")

    # Remove local intermediate checkpoints directory
    if os.path.exists(output_dir):
        shutil.rmtree(output_dir)
        print(f"✓ Removed local checkpoints directory: {output_dir}")

    # ── Cleanup: free model & GPU memory ──
    del trainer
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    print("✓ GPU memory released")


if __name__ == "__main__":
    main()
