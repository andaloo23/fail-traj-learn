"""Offline unit tests for v3 codec, processor <step a-b> expansion, weighting, batching, and scoring."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codec_v3 import (
    aggregate_scores,
    build_target_v3,
    compute_token_weights_v3,
    encode_window,
    intervals_from_patch_probs,
    local_to_global_intervals,
    parse_v3_output,
    score_prediction,
)
from prepare_v3 import compute_stride, make_frame_indices
from train_v3 import make_stratified_batches


class TestV3Pipeline(unittest.TestCase):
    def test_stride_and_local_global_roundtrip(self):
        self.assertEqual(compute_stride(10.0), 1)
        self.assertEqual(compute_stride(20.0), 1)
        self.assertEqual(compute_stride(30.0), 2)
        self.assertEqual(compute_stride(50.0), 3)
        self.assertEqual(compute_stride(100.0), 6)

        fi, stop = make_frame_indices(100, 500, stride=3, max_frames=64)
        self.assertEqual(len(fi), 64)
        self.assertEqual(fi[0], 100)
        self.assertEqual(stop, 100 + 64 * 3)

        parsed = {
            "segments": [
                {"start_frame": 0, "end_frame": 130, "failure": False},
                {"start_frame": 130, "end_frame": 160, "failure": True},
                {"start_frame": 160, "end_frame": 500, "failure": False},
            ],
            "failure_annotations": [
                {"start_frame": 130, "end_frame": 160, "categories": ["grasp"], "explanation": "Gripper missed block."}
            ],
        }
        text, step_labels, has_fail = build_target_v3(parsed, fi, stop)
        self.assertTrue(has_fail)
        self.assertEqual(len(step_labels), 64)
        verdict, local_ivs = parse_v3_output(text, 64)
        self.assertTrue(verdict)
        self.assertEqual(local_ivs, [(10, 20)])
        global_ivs = local_to_global_intervals(local_ivs, fi, stop)
        self.assertEqual(global_ivs, [(130, 160)])

    def test_clean_and_full_window_targets(self):
        fi, stop = make_frame_indices(50, 200, stride=1, max_frames=64)
        clean = {"segments": [{"start_frame": 0, "end_frame": 200, "failure": False}], "failure_annotations": []}
        t_c, sl_c, hf_c = build_target_v3(clean, fi, stop)
        self.assertFalse(hf_c)
        self.assertEqual(sum(sl_c), 0)
        v, ivs = parse_v3_output(t_c, 64)
        self.assertFalse(v)
        self.assertEqual(ivs, [])

        full = {
            "segments": [{"start_frame": 0, "end_frame": 200, "failure": True}],
            "failure_annotations": [{"start_frame": 0, "end_frame": 200, "categories": ["task_not_attempted"], "explanation": "Stalled."}],
        }
        t_f, sl_f, hf_f = build_target_v3(full, fi, stop)
        self.assertTrue(hf_f)
        self.assertEqual(sum(sl_f), 64)
        v, ivs = parse_v3_output("<think>\nchecking motion\n</think>\n\n" + t_f, 64)
        self.assertTrue(v)
        self.assertEqual(ivs, [(0, 64)])

    def test_dense_patch_probs_to_intervals(self):
        probs = [0.1] * 10 + [0.8] * 5 + [0.2] * 17  # 32 patches -> 64 frames
        ivs = intervals_from_patch_probs(probs, 64, t_patch=2, threshold=0.5)
        self.assertEqual(ivs, [(20, 30)])

    def test_stratified_batching_balance(self):
        wins = [dict(id=f"p{i}", has_failure=True) for i in range(20)] + [
            dict(id=f"n{i}", has_failure=False) for i in range(20)
        ]
        batches = make_stratified_batches(wins, accum=8, seed=42)
        self.assertEqual(len(batches), 5)
        for b in batches:
            self.assertEqual(len(b), 8)
            self.assertEqual(sum(1 for w in b if w["has_failure"]), 4)

    def test_scorer_breakdown(self):
        w_loc = dict(id="loc", episode="E1", start=0, stop=64, gold_global_intervals=[[20, 30]], subset="shared_dev_20")
        w_full = dict(id="full", episode="E2", start=0, stop=64, gold_global_intervals=[[0, 64]], subset="shared_dev_20")
        w_clean = dict(id="cln", episode="E3", start=0, stop=64, gold_global_intervals=[], subset="v3_dev_extra")
        rows = [
            score_prediction(w_loc, [(21, 31)], valid=True),
            score_prediction(w_full, [], valid=True),
            score_prediction(w_clean, [], valid=True),
        ]
        agg = aggregate_scores(rows)
        self.assertEqual(agg["false_alarms_in_clean_clips"], 0)
        self.assertEqual(agg["localized"]["detected"], 1)
        self.assertEqual(agg["full_window"]["detected"], 0)

    def test_real_qwen_processor_step_tags_and_weights(self):
        repo = Path(__file__).resolve().parents[3]
        proc_dir = repo / "outputs/modal_astra_sft_pilot/adapter-step-050"
        plan_file = repo / "outputs/modal_astra_sft_pilot/paired-v2/plan.json"
        if not proc_dir.is_dir() or not plan_file.is_file():
            self.skipTest("Local Qwen processor / pilot images not present")
        from transformers import AutoProcessor

        proc = AutoProcessor.from_pretrained(proc_dir, local_files_only=True)
        plan = json.loads(plan_file.read_text())
        w_raw = next(w for w in plan["windows"] if w["id"] == "C0428_195_64")
        export = repo / "datasets/astra_v8_2_1000_v1/oopsiedata-astra-v8.2-1000"
        parsed = json.loads((export / "canonical/C0428_final/parsed.json").read_text())
        fi = [im["frame"] for im in w_raw["images"]]
        stop = w_raw["start"] + w_raw["count"]
        t_v3, step_labels, hf = build_target_v3(parsed, fi, stop)
        w = dict(
            id=w_raw["id"],
            episode=w_raw["episode"],
            start=w_raw["start"],
            stop=stop,
            stride=1,
            fps=w_raw["fps"],
            episode_frames=w_raw["episode_frames"],
            task=w_raw["task"],
            cameras=[p["camera"] for p in w_raw["images"][0]["panels"]],
            frame_indices=fi,
            images=w_raw["images"],
            has_failure=hf,
            step_labels=step_labels,
            target_v3=t_v3,
            target_legacy=w_raw["targets"]["SCE"],
        )
        batch, audit = encode_window(proc, plan_file.parent, w, fmt="v3", include_target=True)
        self.assertEqual(audit["grid"][0], 32)
        self.assertEqual(int(batch["patch_labels"].shape[0]), 32)
        # Verify non-colliding <step a-b> tags appear and NO <4.0 seconds> tags appear
        vpad_id = proc.tokenizer.convert_tokens_to_ids("<|video_pad|>")
        non_vid = [t for t in batch["input_ids"][0].tolist() if t != vpad_id]
        decoded = proc.tokenizer.decode(non_vid, skip_special_tokens=False)
        self.assertIn("<step 0-1>", decoded)
        self.assertIn("<step 62-63>", decoded)
        self.assertNotIn("seconds><|vision_start|>", decoded)
        # Verify exact video_pad count matches grid_thw
        n_vpad = int((batch["input_ids"][0] == vpad_id).sum().item())
        g = batch["video_grid_thw"][0]
        self.assertEqual(n_vpad, int(g[0] * g[1] * g[2] // (proc.video_processor.merge_size ** 2)))
        # Verify token weights upweight verdict (8.0) and segments (4.0) vs boilerplate (0.25)
        sup_mask = batch["labels"][0] != -100
        tw = batch["token_weights"][0][sup_mask].tolist()
        self.assertIn(8.0, tw)
        self.assertIn(4.0, tw)
        self.assertIn(0.25, tw)


if __name__ == "__main__":
    unittest.main()
