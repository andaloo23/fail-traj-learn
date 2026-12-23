"""Job 3: 3-arm controlled Qwen3.8-27B SFT trainer on Lonestar6 A100-40GB.

Arms:
  A : Clean Verdict-First SFT (frozen vision, stratified bs=8, weighted loss, cosine LR)
  B : Arm A + Dense per-patch binary localization head (focal BCE over 32 temporal patch hidden states)
  C : Arm A + Unfrozen vision projector (visual.merger) + top-6 vision block LoRA
"""
import argparse
import json
import math
from pathlib import Path
import random
import signal
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codec_v3 import (
    MODEL,
    REVISION,
    aggregate_scores,
    digest,
    encode_window,
    intervals_from_patch_probs,
    local_to_global_intervals,
    parse_v3_output,
    read_json,
    score_prediction,
    write_json,
)


def make_dense_head(hidden_size):
    import torch.nn as nn

    return nn.Sequential(
        nn.LayerNorm(hidden_size),
        nn.Linear(hidden_size, 256),
        nn.GELU(),
        nn.Linear(256, 1),
    )


def build_arm_model(snapshot, *, arm, adapter_path=None):
    import causal_conv1d  # noqa: F401
    import fla.ops.gated_delta_rule  # noqa: F401
    import torch
    from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForImageTextToText, BitsAndBytesConfig

    quant = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.bfloat16,
        llm_int8_skip_modules=["lm_head", "model.visual", "in_proj_a", "in_proj_b"],
    )
    model = AutoModelForImageTextToText.from_pretrained(
        snapshot,
        local_files_only=True,
        dtype=torch.bfloat16,
        device_map={"": 0},
        attn_implementation="sdpa",
        quantization_config=quant,
    )
    model = prepare_model_for_kbit_training(
        model,
        use_gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
    )
    for name, p in model.named_parameters():
        if p.dtype == torch.float32 and any(k in name for k in [".visual.", "embed_tokens.", "lm_head.", ".conv1d."]):
            p.data = p.data.to(torch.bfloat16)
    model.config.use_cache = False
    model.enable_input_require_grads()

    dec_suffixes = {
        "q_proj", "k_proj", "v_proj", "o_proj",
        "gate_proj", "up_proj", "down_proj",
        "in_proj_qkv", "in_proj_z", "in_proj_a", "in_proj_b", "out_proj",
    }
    target_modules = [
        name for name, _ in model.named_modules()
        if ".layers." in name and ".visual." not in name and name.rsplit(".", 1)[-1] in dec_suffixes
    ]
    if not any(".linear_attn.in_proj_qkv" in n for n in target_modules):
        raise ValueError("Missing Qwen3.8 linear attention decoder adapters")

    vision_lora_modules = []
    if arm == "C":
        # Add LoRA on top 6 vision blocks (blocks 21..26 for depth=27)
        depth = int(getattr(model.config.vision_config, "depth", 27))
        top_blocks = {f".blocks.{i}." for i in range(max(0, depth - 6), depth)}
        for name, mod in model.named_modules():
            if ".visual." in name and any(tb in name for tb in top_blocks) and isinstance(mod, torch.nn.Linear):
                vision_lora_modules.append(name)
        target_modules = target_modules + vision_lora_modules

    if adapter_path is None:
        lora_cfg = LoraConfig(
            r=16,
            lora_alpha=32,
            lora_dropout=0.05,
            target_modules=target_modules,
            bias="none",
            task_type="CAUSAL_LM",
        )
        model = get_peft_model(model, lora_cfg)
    else:
        model = PeftModel.from_pretrained(model, adapter_path, is_trainable=True)

    unfrozen_merger = 0
    if arm == "C":
        # Unfreeze vision-language merger in fp32 for stable updates
        for name, p in model.named_parameters():
            if ".visual.merger." in name or ".visual.deepstack_merger" in name:
                p.data = p.data.to(torch.float32)
                p.requires_grad = True
                unfrozen_merger += p.numel()
        if unfrozen_merger == 0:
            raise ValueError("Arm C failed to find any visual merger parameters to unfreeze")
    else:
        if any(p.requires_grad for n, p in model.named_parameters() if ".visual." in n):
            raise ValueError(f"Arm {arm} must keep vision tower frozen")

    dense_head = None
    if arm == "B":
        hidden_size = int(model.config.text_config.hidden_size)
        dense_head = make_dense_head(hidden_size).to("cuda", dtype=torch.float32)

    trainable_total = sum(p.numel() for p in model.parameters() if p.requires_grad)
    if dense_head is not None:
        trainable_total += sum(p.numel() for p in dense_head.parameters())

    info = dict(
        arm=arm,
        decoder_lora_modules=len(target_modules) - len(vision_lora_modules),
        vision_lora_modules=len(vision_lora_modules),
        unfrozen_merger_params=unfrozen_merger,
        dense_head_params=sum(p.numel() for p in dense_head.parameters()) if dense_head is not None else 0,
        trainable_total_params=trainable_total,
    )
    return model, dense_head, info


def pool_temporal_patches(hidden, input_ids, grid_thw, video_pad_id, merge_size=2):
    """Mean-pool final decoder hidden states over each temporal patch's video tokens -> [T, H]."""
    grid_t = int(grid_thw[0][0])
    frame_seqlen = int(grid_thw[0][1:].prod()) // (merge_size ** 2)
    vid_pos = (input_ids[0] == video_pad_id).nonzero(as_tuple=False).flatten()
    expected = grid_t * frame_seqlen
    if len(vid_pos) != expected:
        raise ValueError(f"Video token count mismatch: {len(vid_pos)} != {expected}")
    vid_hidden = hidden[vid_pos].view(grid_t, frame_seqlen, -1)
    return vid_hidden.mean(dim=1)  # [T, H]


def focal_bce_loss(logits, targets, *, pos_weight=2.0, gamma=1.5):
    import torch
    import torch.nn.functional as F

    bce = F.binary_cross_entropy_with_logits(logits, targets, reduction="none")
    probs = torch.sigmoid(logits)
    pt = probs * targets + (1.0 - probs) * (1.0 - targets)
    alpha = pos_weight * targets + 1.0 * (1.0 - targets)
    loss = alpha * ((1.0 - pt).clamp(min=1e-6) ** gamma) * bce
    return loss.mean()


def forward_arm_loss(model, dense_head, batch, processor):
    """Chunked weighted CE loss sum + optional dense per-patch focal BCE loss."""
    import torch
    from torch.utils.checkpoint import checkpoint

    base = model.get_base_model()
    labels = batch["labels"][0]
    tweights = batch["token_weights"][0]
    model_kwargs = {k: v for k, v in batch.items() if k not in ("labels", "token_weights", "patch_labels")}
    hidden = base.model(**model_kwargs, use_cache=False).last_hidden_state[0]

    positions = (labels[1:] != -100).nonzero(as_tuple=False).flatten()
    selected = hidden[positions]
    targets = labels[1:][positions]
    weights = tweights[1:][positions].float()

    def project(states, weight, target, w):
        ce = torch.nn.functional.cross_entropy(
            torch.nn.functional.linear(states, weight).float(),
            target,
            reduction="none",
        )
        return (ce * w).sum()

    chunks = [
        checkpoint(
            project,
            selected[i : i + 64],
            base.lm_head.weight,
            targets[i : i + 64],
            weights[i : i + 64],
            use_reentrant=False,
        )
        for i in range(0, len(positions), 64)
    ]
    lm_loss_sum = torch.stack(chunks).sum()
    lm_weight_sum = float(weights.sum().item())

    dense_loss = None
    if dense_head is not None:
        vpad_id = processor.tokenizer.convert_tokens_to_ids("<|video_pad|>")
        merge_size = processor.video_processor.merge_size
        pooled = pool_temporal_patches(hidden, batch["input_ids"], batch["video_grid_thw"], vpad_id, merge_size)
        patch_logits = dense_head(pooled.float()).squeeze(-1)
        dense_loss = focal_bce_loss(patch_logits, batch["patch_labels"].float(), pos_weight=2.0, gamma=1.5)

    return lm_loss_sum, lm_weight_sum, dense_loss


def make_stratified_batches(train_windows, accum, seed):
    """Every batch of size `accum` gets accum//2 positive + accum//2 clean windows, shuffled."""
    assert accum % 2 == 0
    half = accum // 2
    rng = random.Random(seed)
    pos = [w for w in train_windows if w["has_failure"]]
    neg = [w for w in train_windows if not w["has_failure"]]
    rng.shuffle(pos)
    rng.shuffle(neg)
    n_batches = min(len(pos) // half, len(neg) // half)
    batches = []
    for i in range(n_batches):
        grp = pos[i * half : (i + 1) * half] + neg[i * half : (i + 1) * half]
        rng.shuffle(grp)
        batches.append(grp)
    rng.shuffle(batches)
    return batches


def save_arm_checkpoint(model, dense_head, processor, out_dir, step, arm, plan_sha):
    import torch

    final = out_dir / f"step-{step:04d}"
    staging = out_dir / f".ckpt-{uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    cfg = model.peft_config["default"]
    cfg.base_model_name_or_path = MODEL
    cfg.revision = REVISION
    model.save_pretrained(staging, save_embedding_layers=False)
    processor.save_pretrained(staging)
    if dense_head is not None:
        torch.save(dense_head.state_dict(), staging / "dense_head.pt")
    if arm == "C":
        merger_sd = {
            n: p.detach().cpu()
            for n, p in model.named_parameters()
            if p.requires_grad and (".visual.merger." in n or ".visual.deepstack_merger" in n)
        }
        torch.save(merger_sd, staging / "vision_merger.pt")
    write_json(staging / "meta.json", dict(step=step, arm=arm, plan_sha256=plan_sha, model=MODEL, revision=REVISION))
    staging.rename(final)
    return final


def evaluate_dev(model, dense_head, processor, data_root, dev_windows, out_dir, tag):
    import torch
    from diagnose_base_v3 import compute_auroc, generate_and_verdict_logit

    model.eval()
    if dense_head is not None:
        dense_head.eval()
    eval_dir = out_dir / f"eval_{tag}"
    pred_dir = eval_dir / "predictions"
    pred_dir.mkdir(parents=True, exist_ok=True)

    vpad_id = processor.tokenizer.convert_tokens_to_ids("<|video_pad|>")
    merge_size = processor.video_processor.merge_size
    t_patch = processor.video_processor.temporal_patch_size

    rows = []
    verdict_records = []
    dense_probs_by_id = {}

    for idx, w in enumerate(dev_windows, 1):
        batch = encode_window(processor, data_root, w, fmt="v3", include_target=False)
        text, n_tok, sec, margin = generate_and_verdict_logit(
            model, processor, batch, max_new_tokens=384, compute_verdict_margin=True,
        )
        (pred_dir / f"{w['id']}.md").write_text(text, encoding="utf-8")

        try:
            verdict, pred_local = parse_v3_output(text, len(w["frame_indices"]))
            pred_global = local_to_global_intervals(pred_local, w["frame_indices"], w["stop"])
            valid = True
        except ValueError:
            verdict, pred_global, valid = None, [], False

        rec = score_prediction(w, pred_global, valid=valid)
        rec["verdict"] = verdict
        rec["verdict_margin"] = margin
        rec["gen_tokens"] = n_tok
        rec["gen_seconds"] = round(sec, 2)
        rows.append(rec)
        if margin is not None:
            verdict_records.append((1 if w["has_failure"] else 0, margin))

        if dense_head is not None:
            model_inputs = {k: v.to("cuda") for k, v in batch.items() if k not in ("patch_labels", "labels", "token_weights")}
            with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
                hidden = model.get_base_model().model(**model_inputs, use_cache=False).last_hidden_state[0]
                pooled = pool_temporal_patches(hidden, model_inputs["input_ids"], model_inputs["video_grid_thw"], vpad_id, merge_size)
                probs = torch.sigmoid(dense_head(pooled.float()).squeeze(-1)).cpu().tolist()
            dense_probs_by_id[w["id"]] = probs
            del model_inputs
        del batch

    dense_sweep = None
    if dense_head is not None:
        dense_sweep = {}
        for thr in (0.3, 0.4, 0.5, 0.6, 0.7):
            d_rows = []
            for w in dev_windows:
                local_iv = intervals_from_patch_probs(dense_probs_by_id[w["id"]], len(w["frame_indices"]), t_patch, thr)
                glob_iv = local_to_global_intervals(local_iv, w["frame_indices"], w["stop"])
                d_rows.append(score_prediction(w, glob_iv, valid=True))
            dense_sweep[str(thr)] = dict(
                overall=aggregate_scores(d_rows),
                shared_dev_20=aggregate_scores([r for r in d_rows if r["subset"] == "shared_dev_20"]),
            )
        write_json(eval_dir / "dense_probs.json", dense_probs_by_id)

    summary = dict(
        tag=tag,
        overall=aggregate_scores(rows),
        shared_dev_20=aggregate_scores([r for r in rows if r["subset"] == "shared_dev_20"]),
        v3_dev_extra=aggregate_scores([r for r in rows if r["subset"] == "v3_dev_extra"]),
        verdict_auroc=compute_auroc([y for y, _ in verdict_records], [s for _, s in verdict_records]) if verdict_records else None,
        dense_head_sweep=dense_sweep,
        per_window=rows,
    )
    write_json(eval_dir / "metrics.json", summary)
    model.train()
    if dense_head is not None:
        dense_head.train()
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--arm", choices=("A", "B", "C"), required=True)
    p.add_argument("--epochs", type=int, default=2)
    p.add_argument("--accum", type=int, default=8)
    p.add_argument("--lr", type=float, default=5e-5)
    p.add_argument("--max-minutes", type=float, default=430.0)
    args = p.parse_args()

    import torch
    from transformers import AutoProcessor, set_seed

    started = time.monotonic()
    deadline = started + args.max_minutes * 60.0
    stop_flag = [False]
    signal.signal(signal.SIGUSR1, lambda *_: stop_flag.__setitem__(0, True))

    plan_path = args.data / "plan.json"
    plan = read_json(plan_path)
    plan_sha = digest(plan_path)
    train_windows = [w for w in plan["windows"] if w["split"] == "train"]
    dev_windows = [w for w in plan["windows"] if w["split"] == "development"]

    out_dir = args.out / f"arm_{args.arm}"
    out_dir.mkdir(parents=True, exist_ok=True)
    set_seed(plan["seed"])

    processor = AutoProcessor.from_pretrained(args.snapshot, local_files_only=True)
    model, dense_head, info = build_arm_model(args.snapshot, arm=args.arm)
    print(json.dumps(dict(stage="model_loaded", seconds=round(time.monotonic() - started, 2), **info)), flush=True)

    # Parameter groups: lower LR on unfrozen vision merger, higher LR on freshly init dense head
    lora_params, merger_params = [], []
    for n, param in model.named_parameters():
        if not param.requires_grad:
            continue
        if ".visual.merger." in n or ".visual.deepstack_merger" in n:
            merger_params.append(param)
        else:
            lora_params.append(param)
    param_groups = [{"params": lora_params, "lr": args.lr, "base_lr": args.lr}]
    if merger_params:
        param_groups.append({"params": merger_params, "lr": args.lr * 0.4, "base_lr": args.lr * 0.4})
    if dense_head is not None:
        param_groups.append({"params": list(dense_head.parameters()), "lr": args.lr * 4.0, "base_lr": args.lr * 4.0})
    all_trainable = [p for g in param_groups for p in g["params"]]
    optimizer = torch.optim.AdamW(param_groups, weight_decay=0.01)

    epoch_schedules = [
        make_stratified_batches(train_windows, args.accum, plan["seed"] + ep)
        for ep in range(args.epochs)
    ]
    total_steps = sum(len(b) for b in epoch_schedules)
    warmup_steps = max(4, int(round(0.05 * total_steps)))

    def lr_scale(step_idx):
        if step_idx < warmup_steps:
            return (step_idx + 1) / warmup_steps
        prog = (step_idx - warmup_steps) / max(1, total_steps - warmup_steps)
        return 0.1 + 0.9 * 0.5 * (1.0 + math.cos(math.pi * prog))

    model.train()
    if dense_head is not None:
        dense_head.train()

    global_step = 0
    log_path = out_dir / "train.jsonl"
    eval_reports = {}

    for ep_idx, batches in enumerate(epoch_schedules, 1):
        for group in batches:
            if stop_flag[0] or time.monotonic() > deadline:
                break
            tick = time.monotonic()
            optimizer.zero_grad(set_to_none=True)
            torch.cuda.reset_peak_memory_stats()

            # Pre-encode group to get exact batch total weighted tokens (eliminates length dilution)
            encoded = [encode_window(processor, args.data, w, fmt="v3", include_target=True)[0] for w in group]
            total_w = sum(float(b["token_weights"][0, 1:][b["labels"][0, 1:] != -100].sum().item()) for b in encoded)
            total_w = max(1.0, total_w)

            batch_lm_loss = 0.0
            batch_dense_loss = 0.0
            for b in encoded:
                gb = {k: v.to("cuda") for k, v in b.items()}
                with torch.autocast("cuda", dtype=torch.bfloat16):
                    lm_sum, _, d_loss = forward_arm_loss(model, dense_head, gb, processor)
                    loss = lm_sum / total_w
                    if d_loss is not None:
                        loss = loss + d_loss / len(encoded)
                loss.backward()
                batch_lm_loss += float(lm_sum.detach()) / total_w
                if d_loss is not None:
                    batch_dense_loss += float(d_loss.detach()) / len(encoded)
                del gb, lm_sum, d_loss, loss
            del encoded

            gn = float(torch.nn.utils.clip_grad_norm_(all_trainable, 1.0, error_if_nonfinite=True))
            scale = lr_scale(global_step)
            for g in optimizer.param_groups:
                g["lr"] = g["base_lr"] * scale
            optimizer.step()
            global_step += 1

            rec = dict(
                step=global_step,
                of=total_steps,
                epoch=ep_idx,
                lm_loss=round(batch_lm_loss, 4),
                dense_loss=round(batch_dense_loss, 4) if dense_head is not None else None,
                grad_norm=round(gn, 3),
                lr=round(optimizer.param_groups[0]["lr"], 7),
                seconds=round(time.monotonic() - tick, 2),
                peak_reserved_gib=round(torch.cuda.max_memory_reserved() / 1024 ** 3, 2),
                pos_in_batch=sum(1 for w in group if w["has_failure"]),
            )
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            print(json.dumps(rec), flush=True)

        if global_step > 0:
            ckpt = save_arm_checkpoint(model, dense_head, processor, out_dir, global_step, args.arm, plan_sha)
            print(json.dumps(dict(stage="saved_checkpoint", epoch=ep_idx, step=global_step, path=str(ckpt))), flush=True)
            if not stop_flag[0] and time.monotonic() < deadline + 1800:
                eval_subset = dev_windows if ep_idx == args.epochs else [w for w in dev_windows if w.get("subset") == "shared_dev_20"]
                rep = evaluate_dev(model, dense_head, processor, args.data, eval_subset, out_dir, f"ep{ep_idx}_step{global_step}")
                eval_reports[f"ep{ep_idx}"] = {k: v for k, v in rep.items() if k != "per_window"}
                print(json.dumps(dict(stage="dev_eval", epoch=ep_idx, n_eval=len(eval_subset), metrics=eval_reports[f"ep{ep_idx}"])), flush=True)
        if stop_flag[0] or time.monotonic() > deadline:
            break

    write_json(
        out_dir / "summary.json",
        dict(
            arm=args.arm,
            model=MODEL,
            revision=REVISION,
            plan_sha256=plan_sha,
            steps_completed=global_step,
            total_planned_steps=total_steps,
            stopped_early=stop_flag[0] or global_step < total_steps,
            elapsed_seconds=round(time.monotonic() - started, 2),
            info=info,
            eval_reports=eval_reports,
        ),
    )


if __name__ == "__main__":
    main()
