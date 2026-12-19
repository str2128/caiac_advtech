"""
chat_utils.py — Shared chat-template and model-loading utilities.

Ensures Qwen3 models run with `enable_thinking=False` while remaining backward-
compatible with tokenizers whose `apply_chat_template` does not accept that arg.
"""

import os
from typing import Dict, List, Optional

import torch
from transformers import AutoModelForCausalLM


def format_chat(
    tokenizer,
    messages: List[Dict[str, str]],
    add_generation_prompt: bool = True,
) -> str:
    """Apply chat template with Qwen3 thinking mode disabled when supported."""
    try:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=add_generation_prompt,
            enable_thinking=False,
        )
    except TypeError:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=add_generation_prompt,
        )


def is_peft_adapter(path_or_repo: str) -> bool:
    """Return True if path_or_repo looks like a local PEFT adapter directory."""
    if os.path.isdir(path_or_repo):
        return os.path.isfile(os.path.join(path_or_repo, "adapter_config.json"))
    return False


def load_student_model(
    base_model_name: str,
    adapter_or_model_path: Optional[str] = None,
    torch_dtype=torch.bfloat16,
    device_map: str = "auto",
):
    """Load base model, or base + merged PEFT adapter, or full finetuned model."""
    if not adapter_or_model_path or adapter_or_model_path == "base":
        model = AutoModelForCausalLM.from_pretrained(
            base_model_name,
            torch_dtype=torch_dtype,
            device_map=device_map,
        )
        model.eval()
        return model

    # Local PEFT adapter directory
    if is_peft_adapter(adapter_or_model_path):
        from peft import PeftModel

        base_model = AutoModelForCausalLM.from_pretrained(
            base_model_name,
            torch_dtype=torch_dtype,
            device_map=device_map,
        )
        model = PeftModel.from_pretrained(base_model, adapter_or_model_path)
        model = model.merge_and_unload()
        model.eval()
        return model

    # Local full model directory
    if os.path.isdir(adapter_or_model_path):
        model = AutoModelForCausalLM.from_pretrained(
            adapter_or_model_path,
            torch_dtype=torch_dtype,
            device_map=device_map,
        )
        model.eval()
        return model

    # HF Hub repo: try PEFT adapter first, fall back to full model
    try:
        from peft import AutoPeftModelForCausalLM

        model = AutoPeftModelForCausalLM.from_pretrained(
            adapter_or_model_path,
            torch_dtype=torch_dtype,
            device_map=device_map,
        ).merge_and_unload()
        model.eval()
        return model
    except Exception:
        model = AutoModelForCausalLM.from_pretrained(
            adapter_or_model_path,
            torch_dtype=torch_dtype,
            device_map=device_map,
        )
        model.eval()
        return model
