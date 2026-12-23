"""Shared v3 prompt, non-colliding temporal patch codec, loss weighting, and scoring."""
from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import types


MODEL = "Qwen/Qwen3.8-27B"
REVISION = "37561816e66b5b9153b1b64c10968c18c1e6f4a0"
THRESHOLDS = (0.3, 0.5, 0.7)

V82_RULES = (
    "Failure taxonomy (use these exact identifiers when a failure occurs):\n"
    "- grasp: missed grasp, slipping, dropping, or withdrawing empty after closing near target.\n"
    "- manipulation: post-contact manipulation fails despite holding/contacting the object.\n"
    "- sequencing_semantic: wrong object, wrong operation, or wrong task order.\n"
    "- collision: unwanted collision displacing or damaging unrelated objects/environment.\n"
    "- task_not_attempted: sustained stalling or no discernible task attempt across the clip.\n"
    "- reaching: pre-contact reach stops clearly short/off-target without contact.\n"
    "- sudden_episode_termination / visible_hardware_issue / other: abnormal stop or mechanical fault.\n"
    "Recognition rules:\n"
    "- Mark failure ONLY for visibly unsuccessful, task-inconsistent, or persistently stalled behavior.\n"
    "- Normal approach, brief pauses, unfinished clips, or intentional release into the goal (e.g. bowl/sink/cardboard) are NOT failures.\n"
    "- An ongoing stall or long failure spanning the whole clip IS a failure covering [0, K)."
)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def build_prompt_legacy(window):
    """Exact original Pilot-1 prompt for apples-to-apples control comparison."""
    cameras = ", ".join(window["cameras"])
    start = window["start"]
    stop = window["stop"]
    return (
        f"Task: {window['task']}\n"
        f"Camera panels from left to right: {cameras}. Native FPS: {window['fps']}.\n"
        f"Label every frame in the supplied interval [{start}, {stop}) using global frame indices. "
        "End indices are exclusive. Preserve distinct adjacent failures. Return Markdown only.\n\n"
        "# Failure segments\n\n"
        "| Start frame | End frame (exclusive) | Failure |\n|---|---|---|\n"
        "Use Yes or No in the Failure column. Then provide a second table. Include categories and "
        "explanations only for wholly visible failure events. Leave this table empty when there are none.\n\n"
        "# Visible failure details\n\n"
        "| Start frame | End frame (exclusive) | Categories | Explanation |\n|---|---|---|---|"
    )


def build_prompt_v3(window):
    """Verdict-first, local-step-indexed prompt with concise V8.2 rules."""
    cameras = ", ".join(window["cameras"])
    k = len(window["frame_indices"])
    stride = window.get("stride", 1)
    eff_fps = window["fps"] / stride
    dur = (window["stop"] - window["start"]) / window["fps"]
    return (
        f"Task: {window['task']}\n"
        f"Camera panels from left to right: {cameras}.\n"
        f"Clip: {k} chronological frames labeled <step 0-1> .. <step {max(0, k-2)}-{k-1}> "
        f"({dur:.2f}s at {eff_fps:.1f} Hz effective, native {window['fps']:.1f} FPS, stride {stride}).\n\n"
        f"{V82_RULES}\n\n"
        f"First decide whether ANY failure occurs in steps [0, {k}). "
        "Then summarize each visible failure interval concisely (or write None). "
        f"Finally output a complete non-overlapping partition of [0, {k}) using local step indices "
        "(start inclusive, end exclusive). Return Markdown only in this exact schema:\n\n"
        "# Verdict\n"
        "Has failure: Yes or No\n\n"
        "# Summary\n"
        "- [start, end) | categories | concise grounded explanation (or None)\n\n"
        "# Segments\n"
        "| Start | End | Failure |\n"
        "|---|---|---|\n"
        f"| 0 | {k} | No |"
    )


def local_segments_from_parsed(parsed, frame_indices, stop):
    """Map global Astra segments onto local step indices [0, K) deterministically."""
    k = len(frame_indices)
    # Each local step i represents native frames [frame_indices[i], next_frame)
    bounds = list(frame_indices) + [stop]
    fail_segs = [(s["start_frame"], s["end_frame"]) for s in parsed["segments"] if s["failure"]]
    step_labels = []
    for i in range(k):
        a, b = bounds[i], bounds[i + 1]
        overlap = sum(max(0, min(b, fe) - max(a, fs)) for fs, fe in fail_segs)
        short_mid_hit = any((fe - fs) < (b - a) and a <= (fs + fe) // 2 < b for fs, fe in fail_segs)
        step_labels.append((overlap * 2 >= (b - a) and overlap > 0) or short_mid_hit)

    # Merge contiguous equal labels into half-open local intervals [s, e)
    merged = []
    cur_start = 0
    for i in range(1, k + 1):
        if i == k or step_labels[i] != step_labels[cur_start]:
            merged.append((cur_start, i, step_labels[cur_start]))
            cur_start = i
    return merged, step_labels


def local_to_global_intervals(local_fail_intervals, frame_indices, stop):
    """Convert local step failure intervals [(a, b), ...] back to global native frame intervals."""
    k = len(frame_indices)
    bounds = list(frame_indices) + [stop]
    out = []
    for a, b in local_fail_intervals:
        if not (0 <= a < b <= k):
            raise ValueError(f"Local interval out of range: [{a}, {b}) for K={k}")
        out.append((bounds[a], bounds[b]))
    return out


def _shorten_explanation(text, max_chars=180):
    clean = re.sub(r"\s+", " ", text.replace("|", "/")).strip()
    if len(clean) <= max_chars:
        return clean
    cut = clean[:max_chars]
    # Prefer cutting at sentence boundary if reasonably long
    period = cut.rfind(". ")
    if period >= 70:
        return cut[:period + 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > 40 else cut).rstrip(",;:") + "."


def build_target_v3(parsed, frame_indices, stop):
    """Build verdict-first Markdown target + per-step binary mask."""
    k = len(frame_indices)
    bounds = list(frame_indices) + [stop]
    merged, step_labels = local_segments_from_parsed(parsed, frame_indices, stop)
    has_failure = any(f for _, _, f in merged)

    summary_lines = []
    if has_failure:
        for a, b, is_fail in merged:
            if not is_fail:
                continue
            ga, gb = bounds[a], bounds[b]
            # Find overlapping Astra failure annotations
            matches = [
                ann for ann in parsed.get("failure_annotations", [])
                if ann["start_frame"] < gb and ann["end_frame"] > ga
            ]
            cats = []
            for m in matches:
                for c in m.get("categories", []):
                    if c not in cats:
                        cats.append(c)
            cat_str = ", ".join(cats) if cats else "other"
            # Use Astra's explanation if event is mostly visible, else concise ongoing note
            expl = ""
            if matches:
                best = max(matches, key=lambda m: min(gb, m["end_frame"]) - max(ga, m["start_frame"]))
                fully_vis = best["start_frame"] >= frame_indices[0] and best["end_frame"] <= stop
                if fully_vis:
                    expl = _shorten_explanation(best["explanation"], max_chars=180)
                else:
                    expl = _shorten_explanation(best["explanation"], max_chars=130)
            if not expl:
                expl = "Ongoing failure across the visible interval."
            summary_lines.append(f"- [{a}, {b}) | {cat_str} | {expl}")

    summary_block = "\n".join(summary_lines) if summary_lines else "None"
    seg_rows = "\n".join(f"| {a} | {b} | {'Yes' if f else 'No'} |" for a, b, f in merged)
    text = (
        f"# Verdict\n"
        f"Has failure: {'Yes' if has_failure else 'No'}\n\n"
        f"# Summary\n"
        f"{summary_block}\n\n"
        f"# Segments\n"
        f"| Start | End | Failure |\n"
        f"|---|---|---|\n"
        f"{seg_rows}\n"
    )
    return text, step_labels, has_failure


def build_target_legacy(parsed, start, stop):
    """Build legacy global-frame SCE Markdown target for reference/control scoring."""
    segments = [
        dict(start=max(start, s["start_frame"]), end=min(stop, s["end_frame"]), failure=s["failure"])
        for s in parsed["segments"]
        if s["start_frame"] < stop and s["end_frame"] > start
    ]
    if not segments or segments[0]["start"] != start or segments[-1]["end"] != stop:
        raise ValueError("Incomplete source coverage")
    base = "# Failure segments\n\n| Start frame | End frame (exclusive) | Failure |\n|---|---|---|\n"
    base += "".join(f"| {s['start']} | {s['end']} | {'Yes' if s['failure'] else 'No'} |\n" for s in segments)
    base += "\n# Visible failure details\n\n| Start frame | End frame (exclusive) | Categories | Explanation |\n|---|---|---|---|\n"
    for item in parsed.get("failure_annotations", []):
        if item["start_frame"] < start or item["end_frame"] > stop:
            continue
        cites = [int(n) for n in re.findall(r"\d+", item["explanation"])]
        if cites and all(start <= n < stop for n in cites):
            expl = item["explanation"].replace("|", "/").replace("\n", " ")
            base += f"| {item['start_frame']} | {item['end_frame']} | {', '.join(item['categories'])} | {expl} |\n"
    return base


def parse_legacy_intervals(markdown, start, stop):
    section = re.search(r"(?im)^# Failure segments[ \t]*$", markdown)
    if not section:
        raise ValueError("Missing Failure segments heading")
    table = re.split(r"(?m)^#", markdown[section.end():], maxsplit=1)[0]
    rows = re.findall(r"(?im)^\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(Yes|No)\s*\|\s*$", table)
    intervals = []
    cursor = start
    for first, last, failure in rows:
        a, b = int(first), int(last)
        if cursor != a or not a < b <= stop:
            raise ValueError("Segments do not partition the window")
        if failure.lower() == "yes":
            intervals.append((a, b))
        cursor = b
    if cursor != stop:
        raise ValueError("Incomplete segment coverage")
    return intervals


def parse_v3_output(markdown, k):
    """Parse Verdict-First v3 output into (verdict_bool, local_fail_intervals)."""
    # Strip any <think>...</think> block if thinking mode was enabled
    cleaned = re.sub(r"(?s)<think>.*?</think>", "", markdown).strip()
    verdict_m = re.search(r"(?im)^Has failure\s*:\s*(Yes|No)\b", cleaned)
    verdict = (verdict_m.group(1).lower() == "yes") if verdict_m else None

    sec = re.search(r"(?im)^# Segments[ \t]*$", cleaned)
    if not sec:
        raise ValueError("Missing # Segments heading")
    table = re.split(r"(?m)^#", cleaned[sec.end():], maxsplit=1)[0]
    rows = re.findall(r"(?im)^\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(Yes|No)\s*\|\s*$", table)
    intervals = []
    cursor = 0
    for first, last, failure in rows:
        a, b = int(first), int(last)
        if cursor != a or not a < b <= k:
            raise ValueError(f"Segments do not partition [0, {k}): got ({a}, {b}) at cursor {cursor}")
        if failure.lower() == "yes":
            intervals.append((a, b))
        cursor = b
    if cursor != k:
        raise ValueError(f"Incomplete segment coverage: ended at {cursor} != {k}")
    if verdict is None:
        verdict = bool(intervals)
    return verdict, intervals


def compute_token_weights_v3(tokenizer, target_text, tail_ids):
    """Assign higher SFT loss weights to Verdict + Segments values, lower to boilerplate headers."""
    # Reconstruct character spans of key regions in target_text
    enc = tokenizer(target_text, add_special_tokens=False, return_offsets_mapping=True)
    offsets = enc["offset_mapping"]
    weights = [1.0] * len(tail_ids)

    # Identify static boilerplate spans
    boiler_spans = []
    for pat in [
        r"# Verdict\nHas failure:",
        r"\n\n# Summary\n",
        r"\n\n# Segments\n\| Start \| End \| Failure \|\n\|---\|---\|---\|\n",
    ]:
        m = re.search(pat, target_text)
        if m:
            boiler_spans.append((m.start(), m.end()))

    # Identify verdict value span (" Yes" or " No")
    verdict_spans = []
    vm = re.search(r"(?m)^Has failure:( Yes| No)$", target_text)
    if vm:
        verdict_spans.append((vm.start(1), vm.end(1)))

    # Identify segment data rows span (after header separator)
    seg_spans = []
    sm = re.search(r"# Segments\n\| Start \| End \| Failure \|\n\|---\|---\|---\|\n", target_text)
    if sm:
        seg_spans.append((sm.end(), len(target_text)))

    # Identify summary category/interval prefix spans: "- [a, b) | cat |"
    cat_spans = []
    for cm in re.finditer(r"(?m)^- \[\d+, \d+\) \| [^|\n]+\|", target_text):
        cat_spans.append((cm.start(), cm.end()))

    def overlaps(a, b, spans):
        return any(a < se and b > ss for ss, se in spans)

    for i in range(min(len(offsets), len(tail_ids))):
        a, b = offsets[i]
        if b <= a:
            continue
        if overlaps(a, b, verdict_spans):
            weights[i] = 8.0
        elif overlaps(a, b, seg_spans):
            weights[i] = 4.0
        elif overlaps(a, b, cat_spans):
            weights[i] = 2.0
        elif overlaps(a, b, boiler_spans):
            weights[i] = 0.25
        else:
            weights[i] = 1.0
    return weights


@contextmanager
def step_tag_video_tokens(processor, frame_count):
    """Replace Qwen3VL's 0.1s-rounded timestamp tags with unique <step a-b> tags."""
    orig = processor.replace_video_token

    def custom_replace(self, video_inputs, video_idx=0, **kwargs):
        merge_length = self.video_processor.merge_size ** 2
        grid_t = int(video_inputs["video_grid_thw"][video_idx][0])
        frame_seqlen = int(video_inputs["video_grid_thw"][video_idx][1:].prod()) // merge_length
        t_patch = self.video_processor.temporal_patch_size
        parts = []
        for p in range(grid_t):
            a = p * t_patch
            b = min(frame_count - 1, a + t_patch - 1)
            tag = f"<step {a}-{b}>" if b > a else f"<step {a}>"
            parts.append(tag + self.vision_start_token + self.video_token * frame_seqlen + self.vision_end_token)
        return "".join(parts)

    processor.replace_video_token = types.MethodType(custom_replace, processor)
    try:
        yield
    finally:
        processor.replace_video_token = orig


def encode_window(
    processor,
    image_root,
    window,
    *,
    fmt="v3",
    include_target=True,
    enable_thinking=False,
    reasoning_effort="low",
):
    """Encode a window into Qwen3.8-27B inputs with optional v3 <step a-b> tags & token weights."""
    import numpy as np
    from PIL import Image
    import torch
    from transformers.video_utils import VideoMetadata

    frames = []
    for entry in window["images"]:
        with Image.open(Path(image_root) / entry["path"]) as src:
            frames.append(np.array(src.convert("RGB")))
    indices = list(window["frame_indices"])
    prompt = build_prompt_v3(window) if fmt == "v3" else build_prompt_legacy(window)
    messages = [{"role": "user", "content": [{"type": "video", "video": "clip"}, {"type": "text", "text": prompt}]}]
    tpl_kwargs = dict(tokenize=False, add_generation_prompt=True, enable_thinking=enable_thinking)
    if enable_thinking:
        tpl_kwargs["reasoning_effort"] = reasoning_effort
    prefix = processor.apply_chat_template(messages, **tpl_kwargs)

    target_text = window["target_v3"] if fmt == "v3" else window["target_legacy"]
    full = prefix + target_text + processor.tokenizer.eos_token + "\n" if include_target else prefix

    metadata = VideoMetadata(
        total_num_frames=window["episode_frames"],
        fps=window["fps"],
        frames_indices=indices.copy(),
    )
    budget = 313600 * len(frames)
    kwargs = dict(
        text=[full],
        videos=[np.stack(frames)],
        video_metadata=[metadata],
        do_sample_frames=False,
        fps=window["fps"],
        return_metadata=True,
        size=dict(shortest_edge=3136, longest_edge=budget),
        return_tensors="pt",
        device="cpu",
        cap_pixels_per_frame=True,
        max_video_tokens=307,
    )

    if fmt == "v3":
        with step_tag_video_tokens(processor, len(frames)):
            batch = processor(**kwargs)
    else:
        batch = processor(**kwargs)

    returned = batch.pop("video_metadata", None)
    t_patch = processor.video_processor.temporal_patch_size
    padded = indices + [indices[-1]] * (-len(indices) % t_patch)
    if returned is not None and list(returned[0].frames_indices) not in (indices, padded):
        raise ValueError("Video frame indices were sampled or reordered")
    grid = batch["video_grid_thw"][0].tolist()
    if grid[0] != math.ceil(len(frames) / t_patch):
        raise ValueError(f"Unexpected temporal patch count: {grid[0]} vs {math.ceil(len(frames) / t_patch)}")

    ids = batch["input_ids"][0]
    if len(ids) > 32768:
        raise ValueError(f"Input exceeds 32768 token cap: {len(ids)}")

    # Compute per-patch binary ground-truth mask (length T = grid[0])
    step_labels = window["step_labels"]
    patch_labels = []
    for p in range(grid[0]):
        seg = step_labels[p * t_patch : (p + 1) * t_patch]
        patch_labels.append(1.0 if any(seg) else 0.0)
    batch["patch_labels"] = torch.tensor(patch_labels, dtype=torch.float32)

    if not include_target:
        return batch

    plain = processor.tokenizer(full, add_special_tokens=False, return_offsets_mapping=True)
    first = next(i for i, (a, b) in enumerate(plain["offset_mapping"]) if a >= len(prefix) and b > a)
    tail = plain["input_ids"][first:]
    if ids[-len(tail):].tolist() != tail:
        raise ValueError("Assistant tokens shifted during video token expansion")

    labels = torch.full_like(batch["input_ids"], -100)
    labels[0, -len(tail):] = ids[-len(tail):]
    batch["labels"] = labels

    weights = torch.zeros_like(batch["input_ids"], dtype=torch.float32)
    if fmt == "v3":
        tw = compute_token_weights_v3(processor.tokenizer, target_text, tail)
        weights[0, -len(tail):] = torch.tensor(tw, dtype=torch.float32)
    else:
        weights[0, -len(tail):] = 1.0
    batch["token_weights"] = weights

    audit = dict(
        id=window["id"],
        fmt=fmt,
        input_tokens=int(len(ids)),
        target_tokens=int(len(tail)),
        grid=grid,
        frames=len(frames),
        stride=window.get("stride", 1),
    )
    return batch, audit


# ---- Metrics (strict event F1@tIoU + frame F1 + localized vs full-window breakdown) ----

def tiou(a, b):
    inter = max(0, min(a[1], b[1]) - max(a[0], b[0]))
    union = max(a[1], b[1]) - min(a[0], b[0])
    return inter / union if union > 0 else 0.0


def max_matching(adj, n_right):
    match_r = [-1] * n_right

    def dfs(u, seen):
        for v in adj[u]:
            if seen[v]:
                continue
            seen[v] = True
            if match_r[v] == -1 or dfs(match_r[v], seen):
                match_r[v] = u
                return True
        return False

    matched = 0
    for u in range(len(adj)):
        if dfs(u, [False] * n_right):
            matched += 1
    return matched


def intervals_from_patch_probs(probs, k, t_patch=2, threshold=0.5):
    """Convert per-patch failure probabilities into local step intervals [(a, b), ...]."""
    step_flags = []
    for i in range(k):
        p_idx = min(len(probs) - 1, i // t_patch)
        step_flags.append(probs[p_idx] >= threshold)
    out = []
    start = None
    for i, f in enumerate(step_flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, k))
    return out


def score_prediction(window, pred_intervals_global, *, valid=True):
    gold = [tuple(x) for x in window["gold_global_intervals"]]
    gold_frames = {f for a, b in gold for f in range(a, b)}
    pred_frames = {f for a, b in pred_intervals_global for f in range(a, b)} if valid else set()

    event_f1 = {}
    for t in THRESHOLDS:
        if not valid:
            event_f1[str(t)] = 0.0
        else:
            adj = [[j for j, g in enumerate(gold) if tiou(p, g) >= t] for p in pred_intervals_global]
            tot = len(pred_intervals_global) + len(gold)
            event_f1[str(t)] = 2 * max_matching(adj, len(gold)) / tot if tot else 1.0

    tp = len(pred_frames & gold_frames)
    fp = len(pred_frames - gold_frames)
    fn = len(gold_frames - pred_frames)
    win_len = window["stop"] - window["start"]
    kind = "clean" if not gold_frames else ("full" if len(gold_frames) == win_len else "localized")
    return dict(
        id=window["id"],
        episode=window["episode"],
        subset=window.get("subset", "v3_dev"),
        kind=kind,
        valid=valid,
        gold_event_count=len(gold),
        pred_event_count=len(pred_intervals_global) if valid else 0,
        tp=tp,
        fp=fp,
        fn=fn,
        false_alarm=bool(valid and not gold_frames and pred_frames),
        event_f1=event_f1,
    )


def aggregate_scores(rows):
    if not rows:
        return {}
    tp = sum(r["tp"] for r in rows)
    fp = sum(r["fp"] for r in rows)
    fn = sum(r["fn"] for r in rows)
    frame_f1 = 2 * tp / (2 * tp + fp + fn) if (2 * tp + fp + fn) else None
    frame_prec = tp / (tp + fp) if (tp + fp) else None
    frame_rec = tp / (tp + fn) if (tp + fn) else None

    def _subset(kind_name):
        sub = [r for r in rows if r["kind"] == kind_name]
        if not sub:
            return None
        stp = sum(r["tp"] for r in sub)
        sfp = sum(r["fp"] for r in sub)
        sfn = sum(r["fn"] for r in sub)
        return dict(
            windows=len(sub),
            detected=sum(1 for r in sub if r["tp"] > 0),
            frame_recall=stp / (stp + sfn) if (stp + sfn) else None,
            frame_f1=2 * stp / (2 * stp + sfp + sfn) if (2 * stp + sfp + sfn) else None,
            event_f1_05=sum(r["event_f1"]["0.5"] for r in sub) / len(sub),
        )

    return dict(
        windows=len(rows),
        valid=sum(r["valid"] for r in rows),
        event_f1={str(t): sum(r["event_f1"][str(t)] for r in rows) / len(rows) for t in THRESHOLDS},
        frame_failure_f1=frame_f1,
        frame_precision=frame_prec,
        frame_recall=frame_rec,
        tp=tp,
        fp=fp,
        fn=fn,
        false_alarms_in_clean_clips=sum(r["false_alarm"] for r in rows),
        clean_clips=sum(1 for r in rows if r["kind"] == "clean"),
        localized=_subset("localized"),
        full_window=_subset("full"),
    )
