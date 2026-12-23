"""Job 2: Parallel Base Qwen3.8-27B diagnostic (3 GPUs) + 2-step worst-case VRAM/timing smoke.

Slots on a 3-GPU gpu-a100-dev node:
  slot 0 : Base legacy format control (all dev windows, enable_thinking=False)
  slot 1 : Base v3 Verdict-First + <step a-b> + V8.2 rules (all dev windows, enable_thinking=False)
           + exact log P(Yes) - log P(No) logit score for PR / threshold calibration
  slot 2 : Base v3 Verdict-First with enable_thinking=True (low effort, shared_dev_20 subset)
           + 2-step worst-case VRAM/timing smoke for Arms A, B, and C (weights discarded)
"""
import argparse
import gc
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codec_v3 import (
    MODEL,
    REVISION,
    aggregate_scores,
    digest,
    encode_window,
    local_to_global_intervals,
    parse_legacy_intervals,
    parse_v3_output,
    read_json,
    score_prediction,
    write_json,
)


def load_base_4bit(snapshot):
    import torch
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
    for name, p in model.named_parameters():
        if p.dtype == torch.float32 and any(k in name for k in [".visual.", "embed_tokens.", "lm_head.", ".conv1d."]):
            p.data = p.data.to(torch.bfloat16)
    model.eval()
    return model


def generate_and_verdict_logit(model, processor, batch, *, max_new_tokens=384, compute_verdict_margin=False):
    import torch

    model_inputs = {k: v.to("cuda") for k, v in batch.items() if k not in ("patch_labels", "labels", "token_weights")}
    margin = None
    if compute_verdict_margin:
        # Score exact next-token logit difference log P(" Yes") - log P(" No") after "# Verdict\nHas failure:"
        prefix_text = "# Verdict\nHas failure:"
        prefix_ids = processor.tokenizer(prefix_text, add_special_tokens=False)["input_ids"]
        yes_id = processor.tokenizer(" Yes", add_special_tokens=False)["input_ids"][0]
        no_id = processor.tokenizer(" No", add_special_tokens=False)["input_ids"][0]
        ext_ids = torch.cat([model_inputs["input_ids"], torch.tensor([prefix_ids], device="cuda")], dim=1)
        ext_mask = torch.ones_like(ext_ids)
        probe = dict(model_inputs, input_ids=ext_ids, attention_mask=ext_mask)
        with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
            logits = model(**probe, use_cache=False).logits[0, -1].float()
            logp = torch.log_softmax(logits, dim=-1)
            margin = float((logp[yes_id] - logp[no_id]).item())
        del ext_ids, ext_mask, probe, logits, logp

    t0 = time.monotonic()
    with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
        out = model.generate(
            **model_inputs,
            do_sample=False,
            use_cache=True,
            max_new_tokens=max_new_tokens,
            max_time=90,
        )
    sec = time.monotonic() - t0
    gen_ids = out[0, model_inputs["input_ids"].shape[1]:]
    text = processor.tokenizer.decode(gen_ids, skip_special_tokens=True)
    return text, int(len(gen_ids)), sec, margin


def compute_auroc(labels, scores):
    pairs = sorted(zip(scores, labels), reverse=True)
    pos = sum(labels)
    neg = len(labels) - pos
    if pos == 0 or neg == 0:
        return None
    tp = fp = 0
    prev_tpr = prev_fpr = 0.0
    auc = 0.0
    for _, y in pairs:
        if y:
            tp += 1
        else:
            fp += 1
        tpr, fpr = tp / pos, fp / neg
        auc += (fpr - prev_fpr) * (tpr + prev_tpr) / 2.0
        prev_tpr, prev_fpr = tpr, fpr
    return auc


def run_eval_slot(data_root, snapshot, out_dir, *, fmt, enable_thinking, subset_filter=None, max_new_tokens=384, max_minutes=105.0):
    from transformers import AutoProcessor, set_seed

    started = time.monotonic()
    deadline = started + max_minutes * 60.0
    plan = read_json(data_root / "plan.json")
    dev = [w for w in plan["windows"] if w["split"] == "development"]
    if subset_filter:
        dev = [w for w in dev if w["subset"] == subset_filter]
    set_seed(plan["seed"])

    out_dir.mkdir(parents=True, exist_ok=True)
    pred_dir = out_dir / "predictions"
    pred_dir.mkdir(parents=True, exist_ok=True)

    processor = AutoProcessor.from_pretrained(snapshot, local_files_only=True)
    t_load = time.monotonic()
    model = load_base_4bit(snapshot)
    print(json.dumps(dict(stage="loaded", slot_dir=out_dir.name, seconds=round(time.monotonic() - t_load, 2))), flush=True)

    rows = []
    verdict_records = []
    for idx, w in enumerate(dev, 1):
        if time.monotonic() > deadline:
            print(json.dumps(dict(stage="time_cap_reached", completed=len(rows), total=len(dev))), flush=True)
            break
        batch = encode_window(
            processor,
            data_root,
            w,
            fmt=fmt,
            include_target=False,
            enable_thinking=enable_thinking,
            reasoning_effort="low",
        )
        text, n_tok, sec, margin = generate_and_verdict_logit(
            model,
            processor,
            batch,
            max_new_tokens=max_new_tokens,
            compute_verdict_margin=(fmt == "v3" and not enable_thinking),
        )
        (pred_dir / f"{w['id']}.md").write_text(text, encoding="utf-8")

        try:
            if fmt == "legacy":
                pred_global = parse_legacy_intervals(text, w["start"], w["stop"])
                verdict = bool(pred_global)
            else:
                verdict, pred_local = parse_v3_output(text, len(w["frame_indices"]))
                pred_global = local_to_global_intervals(pred_local, w["frame_indices"], w["stop"])
            valid = True
        except ValueError as err:
            pred_global = []
            verdict = None
            valid = False
            (pred_dir / f"{w['id']}.err").write_text(str(err) + "\n", encoding="utf-8")

        rec = score_prediction(w, pred_global, valid=valid)
        rec["verdict"] = verdict
        rec["verdict_margin"] = margin
        rec["gen_tokens"] = n_tok
        rec["gen_seconds"] = round(sec, 2)
        rows.append(rec)
        if margin is not None:
            verdict_records.append((1 if w["has_failure"] else 0, margin))

        if idx % 10 == 0 or idx == len(dev):
            print(
                json.dumps(
                    dict(
                        progress=f"{idx}/{len(dev)}",
                        id=w["id"],
                        kind=rec["kind"],
                        valid=valid,
                        tp=rec["tp"],
                        fp=rec["fp"],
                        fn=rec["fn"],
                        margin=round(margin, 3) if margin is not None else None,
                        sec=round(sec, 2),
                    )
                ),
                flush=True,
            )
        del batch

    summary = dict(
        model=MODEL,
        revision=REVISION,
        fmt=fmt,
        enable_thinking=enable_thinking,
        overall=aggregate_scores(rows),
        shared_dev_20=aggregate_scores([r for r in rows if r["subset"] == "shared_dev_20"]),
        v3_dev_extra=aggregate_scores([r for r in rows if r["subset"] == "v3_dev_extra"]),
        verdict_auroc=compute_auroc([y for y, _ in verdict_records], [s for _, s in verdict_records]) if verdict_records else None,
        per_window=rows,
    )
    write_json(out_dir / "metrics.json", summary)
    print(json.dumps({k: v for k, v in summary.items() if k != "per_window"}, indent=2), flush=True)
    del model
    gc.collect()
    import torch
    torch.cuda.empty_cache()
    return summary


def run_arm_vram_smoke(data_root, snapshot, out_dir):
    """Run 2 temporary forward/backward/step updates on the largest train window for Arms A, B, C."""
    import torch
    from transformers import AutoProcessor, set_seed
    from train_v3 import build_arm_model, forward_arm_loss

    plan = read_json(data_root / "plan.json")
    audit = read_json(data_root / "token_audit.json")
    train_wins = [w for w in plan["windows"] if w["split"] == "train"]
    largest = max(train_wins, key=lambda w: audit["tokens_v3"][w["id"]])
    processor = AutoProcessor.from_pretrained(snapshot, local_files_only=True)
    batch, _ = encode_window(processor, data_root, largest, fmt="v3", include_target=True)

    results = []
    for arm in ("A", "B", "C"):
        set_seed(plan["seed"])
        t0 = time.monotonic()
        model, dense_head, info = build_arm_model(snapshot, arm=arm)
        params = [p for p in model.parameters() if p.requires_grad]
        if dense_head is not None:
            params += list(dense_head.parameters())
        opt = torch.optim.AdamW(params, lr=5e-5)
        model.train()
        if dense_head is not None:
            dense_head.train()
        gpu_batch = {k: v.to("cuda") for k, v in batch.items()}

        step_times = []
        losses = []
        peak_gib = 0.0
        for step in range(2):
            opt.zero_grad(set_to_none=True)
            torch.cuda.reset_peak_memory_stats()
            torch.cuda.synchronize()
            ts = time.monotonic()
            with torch.autocast("cuda", dtype=torch.bfloat16):
                lm_loss, lm_w, dense_loss = forward_arm_loss(model, dense_head, gpu_batch, processor)
                loss = lm_loss / max(1.0, lm_w) + (dense_loss if dense_loss is not None else 0.0)
            loss.backward()
            gn = float(torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True))
            opt.step()
            torch.cuda.synchronize()
            step_times.append(round(time.monotonic() - ts, 2))
            losses.append(round(float(loss.detach()), 4))
            peak_gib = max(peak_gib, torch.cuda.max_memory_reserved() / 1024 ** 3)

        rec = dict(
            arm=arm,
            largest_window=largest["id"],
            input_tokens=int(batch["input_ids"].shape[1]),
            step_seconds=step_times,
            losses=losses,
            last_grad_norm=round(gn, 3),
            peak_reserved_gib=round(peak_gib, 2),
            info=info,
            load_seconds=round(time.monotonic() - t0, 2),
        )
        results.append(rec)
        print(json.dumps(dict(smoke=rec)), flush=True)
        del gpu_batch, opt, dense_head, model
        gc.collect()
        torch.cuda.empty_cache()

    write_json(out_dir / "vram_smoke.json", dict(results=results))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--slot", type=int, choices=(0, 1, 2), required=True)
    args = p.parse_args()

    if args.slot == 0:
        run_eval_slot(
            args.data, args.snapshot, args.out / "slot0_base_legacy",
            fmt="legacy", enable_thinking=False, max_new_tokens=512,
        )
    elif args.slot == 1:
        run_eval_slot(
            args.data, args.snapshot, args.out / "slot1_base_v3_nothink",
            fmt="v3", enable_thinking=False, max_new_tokens=384,
        )
    elif args.slot == 2:
        run_eval_slot(
            args.data, args.snapshot, args.out / "slot2_base_v3_think_low_shared20",
            fmt="v3", enable_thinking=True, subset_filter="shared_dev_20", max_new_tokens=768, max_minutes=65.0,
        )
        run_arm_vram_smoke(args.data, args.snapshot, args.out / "slot2_vram_smoke")


if __name__ == "__main__":
    main()
