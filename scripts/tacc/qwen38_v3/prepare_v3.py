"""Stage frozen v3 train (713 ep) + dev (87 ep) windows directly from Corral on TACC.

Two-step design so we reuse existing TACC venvs with zero pip installs:
  1. --stage extract : uses PyAV + Pillow venv to SHA-verify Corral MP4s and extract 280px strips.
  2. --stage audit   : uses Qwen3.8-27B transformers venv to verify exact processor token counts.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import io
import json
import math
from pathlib import Path
import random
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codec_v3 import (
    MODEL,
    REVISION,
    build_target_legacy,
    build_target_v3,
    digest,
    encode_window,
    read_json,
    write_json,
)

SEED = 20261222
EXCLUDED = {"C0052", "C0079", "C0188"}
MAX_FRAMES = 64
MAX_IMAGE_SIDE = 280


def compute_stride(fps):
    if fps <= 20.5:
        return 1
    if fps <= 35.5:
        return 2
    if fps <= 60.5:
        return 3
    return 6


def resolve_corral_video(corral_root, original_release_path):
    """Resolve an OopsieData v0.1 release path to its local file on Corral."""
    direct = corral_root / original_release_path
    if direct.is_file():
        return direct
    if original_release_path.startswith("labs/"):
        alt = corral_root / original_release_path[5:]
        if alt.is_file():
            return alt
    return None


def make_frame_indices(start, n_frames, stride, max_frames=MAX_FRAMES):
    """Build an even-length list of native frame indices starting at `start` with step `stride`."""
    avail = (n_frames - start + stride - 1) // stride
    count = min(max_frames, avail)
    if count >= 4 and count % 2 == 1:
        count -= 1
    if count < 2:
        raise ValueError(f"Window too short: start={start}, n_frames={n_frames}, stride={stride}")
    indices = [start + i * stride for i in range(count)]
    stop = min(n_frames, indices[-1] + stride)
    return indices, stop


def build_window_record(ep, split, parsed, frame_indices, stop, stride, subset, parsed_sha):
    eid = ep["id"]
    start = frame_indices[0]
    target_v3, step_labels, has_failure = build_target_v3(parsed, frame_indices, stop)
    target_legacy = build_target_legacy(parsed, start, stop)
    gold_global = [
        [max(start, s["start_frame"]), min(stop, s["end_frame"])]
        for s in parsed["segments"]
        if s["failure"] and s["start_frame"] < stop and s["end_frame"] > start
    ]
    gold_fail_frames = sum(b - a for a, b in gold_global)
    win_len = stop - start
    kind = "clean" if gold_fail_frames == 0 else ("full" if gold_fail_frames == win_len else "localized")
    return dict(
        id=f"{eid}_{start}_{len(frame_indices)}_s{stride}",
        episode=eid,
        split=split,
        subset=subset,
        kind=kind,
        start=start,
        stop=stop,
        count=len(frame_indices),
        stride=stride,
        fps=float(ep["fps"]),
        episode_frames=int(ep["n_frames"]),
        task=ep["task"],
        cameras=[v["camera"] for v in ep["videos"]],
        frame_indices=frame_indices,
        images=[dict(frame=f, path=f"images/{eid}/{f:06d}.webp") for f in frame_indices],
        has_failure=has_failure,
        step_labels=step_labels,
        gold_global_intervals=gold_global,
        target_v3=target_v3,
        target_legacy=target_legacy,
        parsed_sha256=parsed_sha,
    )


def select_windows(export_dir, splits_path, shared_dev_plan_path, corral_root, target_pos=640, target_clean=640):
    manifest = read_json(export_dir / "EXPORT_MANIFEST.json")["files"]
    export_sha = digest(export_dir / "EXPORT_MANIFEST.json")
    splits_doc = read_json(splits_path)
    if splits_doc["source_manifest_sha256"] != export_sha:
        raise ValueError("Split manifest does not match Astra export manifest")
    folds = splits_doc["folds"]
    catalog = read_json(export_dir / "catalog.json")

    shared_dev_by_ep = {}
    if shared_dev_plan_path and Path(shared_dev_plan_path).is_file():
        old_plan = read_json(shared_dev_plan_path)
        for w in old_plan["windows"]:
            if w["split"] == "development":
                shared_dev_by_ep[w["episode"]] = w

    rng = random.Random(SEED)
    episodes_by_id = {e["id"]: e for e in catalog}

    # Check Corral availability for all train + dev episodes
    available = {}
    missing_corral = []
    for ep in catalog:
        eid = ep["id"]
        if eid in EXCLUDED or folds[eid]["split"] == "test":
            continue
        resolved = []
        ok = True
        for v in ep["videos"]:
            p = resolve_corral_video(corral_root, v["original_release_path"])
            if p is None:
                ok = False
                break
            resolved.append((v["camera"], str(p), v["sha256"]))
        if not ok:
            missing_corral.append(eid)
        else:
            available[eid] = resolved

    pos_candidates = []
    hard_neg_candidates = []
    clean_ep_candidates = []
    dev_windows = []

    ordered_eids = sorted(available.keys())
    rng.shuffle(ordered_eids)

    for eid in ordered_eids:
        ep = episodes_by_id[eid]
        split = folds[eid]["split"]
        assert split in ("train", "development")
        ref = f"canonical/{eid}_final/parsed.json"
        if digest(export_dir / ref) != manifest[ref]:
            raise ValueError(f"Canonical label hash mismatch: {eid}")
        parsed = read_json(export_dir / ref)
        n_frames = int(ep["n_frames"])
        fps = float(ep["fps"])
        stride = compute_stride(fps)
        fail_segs = [s for s in parsed["segments"] if s["failure"]]
        clean_segs = [s for s in parsed["segments"] if not s["failure"]]

        if split == "development":
            if eid in shared_dev_by_ep:
                # Keep exact original 20 Modal dev windows verbatim (stride=1)
                ow = shared_dev_by_ep[eid]
                s0, cnt = int(ow["start"]), int(ow["count"])
                fi = list(range(s0, s0 + cnt))
                dev_windows.append(
                    build_window_record(ep, "development", parsed, fi, s0 + cnt, 1, "shared_dev_20", manifest[ref])
                )
            else:
                win_span = min(n_frames, MAX_FRAMES * stride)
                if fail_segs:
                    # Deterministic representative event per dev episode (prefer localized if present, else longest)
                    ev = min(fail_segs, key=lambda x: x["end_frame"] - x["start_frame"])
                    center = (ev["start_frame"] + ev["end_frame"]) // 2
                    start = min(max(0, center - win_span // 2), max(0, n_frames - win_span))
                else:
                    # Sample mid-to-late action region deterministically
                    max_s = max(0, n_frames - win_span)
                    start = rng.randint(0, max_s) if max_s > 0 else 0
                fi, stop = make_frame_indices(start, n_frames, stride)
                dev_windows.append(
                    build_window_record(ep, "development", parsed, fi, stop, stride, "v3_dev_extra", manifest[ref])
                )
            continue

        # ---- TRAIN EPISODE ----
        win_span = min(n_frames, MAX_FRAMES * stride)
        used_starts = set()

        def try_add_train(start_frame, bucket, *, require_failure=None):
            start_frame = min(max(0, start_frame), max(0, n_frames - win_span))
            # Avoid near-duplicate windows in the same episode
            if any(abs(start_frame - u) < max(8, win_span // 4) for u in used_starts):
                return False
            fi, stop = make_frame_indices(start_frame, n_frames, stride)
            rec = build_window_record(ep, "train", parsed, fi, stop, stride, "v3_train", manifest[ref])
            if require_failure is not None and rec["has_failure"] != require_failure:
                return False
            used_starts.add(start_frame)
            bucket.append(rec)
            return True

        if fail_segs:
            # Cover ALL failure lengths (localized + onset boundary + full-window!)
            segs_shuffled = list(fail_segs)
            rng.shuffle(segs_shuffled)
            added_pos = 0
            for ev in segs_shuffled:
                if added_pos >= 3:
                    break
                fs, fe = ev["start_frame"], ev["end_frame"]
                ev_len = fe - fs
                if ev_len <= int(win_span * 0.75):
                    # Localized event: jitter start so event appears at varied positions inside window
                    lo = max(0, fe - win_span)
                    hi = min(fs, max(0, n_frames - win_span))
                    st = rng.randint(lo, hi) if lo <= hi else max(0, (fs + fe) // 2 - win_span // 2)
                    if try_add_train(st, pos_candidates, require_failure=True):
                        added_pos += 1
                else:
                    # Long / full-window failure (>48 steps):
                    # 1) Onset or offset boundary window if clean context exists before/after
                    if fs >= 6 * stride:
                        st_onset = max(0, fs - rng.randint(6 * stride, max(6 * stride, win_span // 2)))
                        if try_add_train(st_onset, pos_candidates, require_failure=True):
                            added_pos += 1
                    elif fe + 6 * stride <= n_frames:
                        st_offset = min(max(0, n_frames - win_span), fe - rng.randint(win_span // 2, max(win_span // 2, win_span - 6 * stride)))
                        if try_add_train(st_offset, pos_candidates, require_failure=True):
                            added_pos += 1
                    # 2) Full-window interior failure (teaches 64/64 ongoing stall/failure!)
                    if added_pos < 3 and ev_len >= win_span:
                        lo = fs
                        hi = fe - win_span
                        st_full = rng.randint(lo, hi) if lo <= hi else fs
                        if try_add_train(st_full, pos_candidates, require_failure=True):
                            added_pos += 1
                    elif added_pos == 0:
                        st_mid = max(0, (fs + fe) // 2 - win_span // 2)
                        if try_add_train(st_mid, pos_candidates, require_failure=True):
                            added_pos += 1

            # Matched hard-negative clean windows from the SAME failure episode
            long_clean = [s for s in clean_segs if s["end_frame"] - s["start_frame"] >= win_span]
            rng.shuffle(long_clean)
            added_neg = 0
            for cs in long_clean:
                if added_neg >= 2:
                    break
                lo, hi = cs["start_frame"], cs["end_frame"] - win_span
                st = rng.randint(lo, hi) if lo <= hi else lo
                fi, stop = make_frame_indices(st, n_frames, stride)
                rec = build_window_record(ep, "train", parsed, fi, stop, stride, "v3_train_hard_neg", manifest[ref])
                if not rec["has_failure"]:
                    hard_neg_candidates.append(rec)
                    added_neg += 1
        else:
            # Purely clean episode: sample 1-2 windows (bias one toward mid/late release phase!)
            max_s = max(0, n_frames - win_span)
            st1 = rng.randint(max_s // 2, max_s) if max_s > 0 else 0
            try_add_train(st1, clean_ep_candidates, require_failure=False)
            if n_frames >= int(win_span * 1.5):
                st2 = rng.randint(0, max(0, max_s // 2))
                try_add_train(st2, clean_ep_candidates, require_failure=False)

    # Balance train pool evenly: exact equal counts of positive and clean, multiple of 8
    rng.shuffle(pos_candidates)
    rng.shuffle(hard_neg_candidates)
    rng.shuffle(clean_ep_candidates)

    # Cap total positives (keep diverse episode coverage: 1 per episode first, then extras)
    def pick_diverse(cands, limit):
        by_ep = defaultdict(list)
        for w in cands:
            by_ep[w["episode"]].append(w)
        ep_keys = list(by_ep.keys())
        rng.shuffle(ep_keys)
        picked = []
        round_idx = 0
        while len(picked) < limit:
            progressed = False
            for k in ep_keys:
                if round_idx < len(by_ep[k]):
                    picked.append(by_ep[k][round_idx])
                    progressed = True
                    if len(picked) == limit:
                        break
            if not progressed:
                break
            round_idx += 1
        return picked

    n_each = min(target_pos, target_clean, len(pos_candidates), len(hard_neg_candidates) + len(clean_ep_candidates))
    n_each = (n_each // 4) * 4  # so 2 * n_each is a multiple of 8 (4 pos + 4 clean per step)
    pos_selected = pick_diverse(pos_candidates, n_each)
    n_hard = min(n_each // 2, len(hard_neg_candidates))
    n_pure = n_each - n_hard
    clean_selected = pick_diverse(hard_neg_candidates, n_hard) + pick_diverse(clean_ep_candidates, n_pure)
    if len(clean_selected) < n_each:
        extra_needed = n_each - len(clean_selected)
        seen_ids = {w["id"] for w in clean_selected}
        rem = [w for w in hard_neg_candidates + clean_ep_candidates if w["id"] not in seen_ids]
        clean_selected.extend(rem[:extra_needed])
    clean_selected = clean_selected[:n_each]
    assert len(pos_selected) == len(clean_selected) == n_each

    # Verify strict episode disjointness across train and dev
    train_windows = pos_selected + clean_selected
    train_eps = {w["episode"] for w in train_windows}
    dev_eps = {w["episode"] for w in dev_windows}
    assert not (train_eps & dev_eps), "Train/dev episode leakage detected!"
    assert not any(folds[e]["split"] == "test" for e in (train_eps | dev_eps)), "Test episode leaked!"

    # Ensure unique window IDs
    all_windows = train_windows + dev_windows
    assert len({w["id"] for w in all_windows}) == len(all_windows), "Duplicate window IDs!"

    # Sort dev windows cleanly: shared_dev_20 first in original order, then v3_dev_extra sorted
    shared_order = list(shared_dev_by_ep.keys())
    dev_windows.sort(
        key=lambda w: (0, shared_order.index(w["episode"])) if w["subset"] == "shared_dev_20" else (1, w["episode"])
    )

    plan = dict(
        protocol="qwen38_astra_v3",
        model=[MODEL, REVISION],
        seed=SEED,
        export_manifest_sha256=export_sha,
        split_manifest_sha256=digest(splits_path),
        missing_corral_episodes=sorted(missing_corral),
        stats=dict(
            train_windows=len(train_windows),
            train_episodes=len(train_eps),
            train_kinds=dict(Counter(w["kind"] for w in train_windows)),
            dev_windows=len(dev_windows),
            dev_episodes=len(dev_eps),
            dev_subsets=dict(Counter(w["subset"] for w in dev_windows)),
            dev_kinds=dict(Counter(w["kind"] for w in dev_windows)),
        ),
        windows=train_windows + dev_windows,
    )
    return plan, available


def _extract_episode_worker(args):
    """Extract only the needed frames for one episode from Corral MP4s, matching Astra 280px strips."""
    eid, video_specs, needed_frames, out_dir_str = args
    import av
    from PIL import Image

    out_dir = Path(out_dir_str)
    folder = out_dir / "images" / eid
    folder.mkdir(parents=True, exist_ok=True)

    # Check if all needed frames already exist
    missing = sorted(f for f in needed_frames if not (folder / f"{f:06d}.webp").is_file())
    if not missing:
        return eid, len(needed_frames), 0

    # Verify SHA-256 of each Corral source MP4
    for cam, path_str, expected_sha in video_specs:
        if digest(path_str) != expected_sha:
            raise ValueError(f"Corral MP4 SHA-256 mismatch for {eid}/{cam}: {path_str}")

    needed_set = set(missing)
    max_needed = max(needed_set)
    containers = []
    written = 0
    try:
        decoders = []
        for cam, path_str, _ in video_specs:
            c = av.open(path_str)
            containers.append(c)
            stream = c.streams.video[0]
            decoders.append((cam, iter(c.decode(stream))))

        for idx in range(max_needed + 1):
            frames = []
            for cam, it in decoders:
                fr = next(it, None)
                if fr is None:
                    raise ValueError(f"Unexpected EOF in {eid}/{cam} at frame {idx}")
                frames.append(fr)
            if idx not in needed_set:
                continue
            panels = []
            x = 0
            xs = []
            for fr in frames:
                img = fr.to_image().convert("RGB")
                img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=95)
                img = Image.open(io.BytesIO(buf.getvalue())).convert("RGB")
                xs.append(x)
                panels.append(img)
                x += img.width
            strip = Image.new("RGB", (x, max(p.height for p in panels)), "black")
            for p, px in zip(panels, xs):
                strip.paste(p, (px, 0))
            dest = folder / f"{idx:06d}.webp"
            tmp = folder / f".{idx:06d}.webp.part"
            strip.save(tmp, format="WEBP", lossless=True, method=0)
            tmp.replace(dest)
            written += 1
    finally:
        for c in containers:
            c.close()
    return eid, len(needed_frames), written


def run_extract(args):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    plan, available = select_windows(
        args.export.resolve(),
        args.splits.resolve(),
        args.shared_dev_plan.resolve() if args.shared_dev_plan else None,
        args.corral.resolve(),
        target_pos=args.target_pos,
        target_clean=args.target_clean,
    )
    print(json.dumps(plan["stats"], indent=2), flush=True)
    if plan["missing_corral_episodes"]:
        print(f"Missing on Corral ({len(plan['missing_corral_episodes'])}): {plan['missing_corral_episodes']}", flush=True)

    needed_by_ep = defaultdict(set)
    for w in plan["windows"]:
        needed_by_ep[w["episode"]].update(w["frame_indices"])

    tasks = [
        (eid, available[eid], sorted(frames), str(out))
        for eid, frames in sorted(needed_by_ep.items())
    ]
    print(f"Extracting strips for {len(tasks)} episodes ({sum(len(t[2]) for t in tasks)} unique frames) using {args.workers} workers...", flush=True)

    done = 0
    total_written = 0
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for eid, n_req, n_new in pool.map(_extract_episode_worker, tasks):
            done += 1
            total_written += n_new
            if done % 50 == 0 or done == len(tasks):
                print(f"  extracted {done}/{len(tasks)} episodes (newly written frames: {total_written})", flush=True)

    # Compute exact SHA-256 of every extracted frame image
    frame_shas = {}
    for w in plan["windows"]:
        for entry in w["images"]:
            rel = entry["path"]
            if rel not in frame_shas:
                frame_shas[rel] = digest(out / rel)
            entry["sha256"] = frame_shas[rel]

    plan_path = out / "plan.json"
    write_json(plan_path, plan)
    print(f"Wrote {plan_path} (SHA-256: {digest(plan_path)}) with {len(frame_shas)} unique verified frame strips.", flush=True)


def run_audit(args):
    from transformers import AutoProcessor

    out = args.out.resolve()
    plan_path = out / "plan.json"
    plan = read_json(plan_path)
    plan_sha = digest(plan_path)
    processor = AutoProcessor.from_pretrained(args.snapshot, local_files_only=True)

    tokens_v3 = {}
    tokens_legacy = {}
    target_tokens_v3 = {}
    max_tok = 0
    for idx, w in enumerate(plan["windows"], 1):
        inc = w["split"] == "train"
        if inc:
            _, audit = encode_window(processor, out, w, fmt="v3", include_target=True)
            tokens_v3[w["id"]] = audit["input_tokens"]
            target_tokens_v3[w["id"]] = audit["target_tokens"]
        else:
            batch = encode_window(processor, out, w, fmt="v3", include_target=False)
            tokens_v3[w["id"]] = int(batch["input_ids"].shape[1])
            batch_leg = encode_window(processor, out, w, fmt="legacy", include_target=False)
            tokens_legacy[w["id"]] = int(batch_leg["input_ids"].shape[1])
        max_tok = max(max_tok, tokens_v3[w["id"]])
        if idx % 100 == 0 or idx == len(plan["windows"]):
            print(f"  audited {idx}/{len(plan['windows'])} windows (max_tokens={max_tok})", flush=True)

    audit_doc = dict(
        model=MODEL,
        revision=REVISION,
        plan_sha256=plan_sha,
        max_input_tokens=max_tok,
        avg_train_target_tokens_clean=sum(
            target_tokens_v3[w["id"]] for w in plan["windows"] if w["split"] == "train" and not w["has_failure"]
        ) / max(1, sum(1 for w in plan["windows"] if w["split"] == "train" and not w["has_failure"])),
        avg_train_target_tokens_fail=sum(
            target_tokens_v3[w["id"]] for w in plan["windows"] if w["split"] == "train" and w["has_failure"]
        ) / max(1, sum(1 for w in plan["windows"] if w["split"] == "train" and w["has_failure"])),
        tokens_v3=tokens_v3,
        tokens_legacy_dev=tokens_legacy,
        target_tokens_v3=target_tokens_v3,
    )
    write_json(out / "token_audit.json", audit_doc)
    print(json.dumps({k: v for k, v in audit_doc.items() if not isinstance(v, dict)}, indent=2), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="stage", required=True)

    ex = sub.add_parser("extract")
    ex.add_argument("--export", type=Path, required=True)
    ex.add_argument("--splits", type=Path, required=True)
    ex.add_argument("--shared-dev-plan", type=Path, default=None)
    ex.add_argument("--corral", type=Path, required=True)
    ex.add_argument("--out", type=Path, required=True)
    ex.add_argument("--target-pos", type=int, default=640)
    ex.add_argument("--target-clean", type=int, default=640)
    ex.add_argument("--workers", type=int, default=12)

    au = sub.add_parser("audit")
    au.add_argument("--out", type=Path, required=True)
    au.add_argument("--snapshot", type=Path, required=True)

    args = p.parse_args()
    if args.stage == "extract":
        run_extract(args)
    else:
        run_audit(args)


if __name__ == "__main__":
    main()
