"""
chat_utils.py — Shared chat-template and model-loading utilities.

Ensures Qwen3 models run with `enable_thinking=False` while remaining backward-
compatible with tokenizers whose `apply_chat_template` does not accept that arg.
"""

import os
import pickle
from typing import Dict, List, Optional, Tuple

import numpy as np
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


def load_steering_artifact(
    sv_path: str,
) -> Tuple[np.ndarray, Optional[List[int]], Dict[int, float]]:
    """Load steering_vector.pkl and return (sv_np, layers_steered, layer_weights).

    Backward-compatible with legacy .pkl files lacking `layer_weights` or
    `metadata['layers_steered']`.
    """
    with open(sv_path, "rb") as f:
        sv_data = pickle.load(f)

    if isinstance(sv_data, dict):
        if "steering_vectors" in sv_data and isinstance(sv_data["steering_vectors"], dict):
            sv_dict = sv_data["steering_vectors"]
            sv_np = sv_dict.get("global", next(iter(sv_dict.values())))
        elif "steering_vector" in sv_data:
            sv_np = sv_data["steering_vector"]
        elif "student_steering_vector" in sv_data:
            sv_np = sv_data["student_steering_vector"]
        else:
            sv_np = next(iter(sv_data.values()))
        meta = sv_data.get("metadata", {}) or {}
        layers_raw = meta.get("layers_steered")
        layers = [int(i) for i in layers_raw] if layers_raw is not None else None
        lw_raw = sv_data.get("layer_weights") or {}
        layer_weights = {int(k): float(v) for k, v in lw_raw.items()}
    else:
        sv_np = sv_data
        layers = None
        layer_weights = {}

    return np.asarray(sv_np, dtype=np.float32), layers, layer_weights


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
