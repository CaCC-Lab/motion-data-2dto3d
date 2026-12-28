#!/usr/bin/env python3
"""RFoot加速度ピークの成分分解と時間平滑重みの trade-off を計測する."""

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from video_motion_extraction.pose_refinement import (  # noqa: E402
    ReprojectionRefinementConfig,
    coco_to_h36m_confidence,
    evaluate_reprojection,
    fit_physical_weak_perspective_camera,
    normalize_h36m_keypoints,
    refine_positions_reprojection,
)

H36M_JOINT_NAMES = {
    0: "Hip", 1: "RHip", 2: "RKnee", 3: "RFoot", 4: "LHip", 5: "LKnee", 6: "LFoot",
    7: "Spine", 8: "Thorax", 9: "Nose", 10: "Head", 11: "LShoulder", 12: "LElbow",
    13: "LWrist", 14: "RShoulder", 15: "RElbow", 16: "RWrist",
}


def temporal_summary(positions: np.ndarray) -> dict:
    accelerations = positions[2:] - 2.0 * positions[1:-1] + positions[:-2]
    norms = np.linalg.norm(accelerations, axis=2)
    index = np.unravel_index(np.argmax(norms), norms.shape)
    return {
        "max_joint_acceleration": float(norms[index]),
        "center_array_index": int(index[0] + 1),
        "center_frame_1based": int(index[0] + 2),
        "joint_index": int(index[1]),
        "joint_name": H36M_JOINT_NAMES[int(index[1])],
        "vector_xyz": [float(x) for x in accelerations[index]],
    }


def projected_error_summary(positions, keypoints, confidence, camera, image_scale):
    metrics = evaluate_reprojection(positions, keypoints, confidence, camera, image_scale)
    projected = (positions @ camera[:, :3].T + camera[:, 3]) * image_scale
    error = np.linalg.norm(projected - keypoints * image_scale, axis=2)
    metrics["max_error_px"] = float(error.max())
    metrics["p99_error_px"] = float(np.percentile(error, 99))
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--positions", required=True, type=Path)
    parser.add_argument("--keypoints", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--image-width", type=float, default=1920.0)
    parser.add_argument("--image-height", type=float, default=1080.0)
    args = parser.parse_args()

    before = np.load(args.positions)["positions"].astype(np.float64)
    keypoint_npz = np.load(args.keypoints)
    keypoints_coco = keypoint_npz["keypoints"].astype(np.float64)
    confidence_coco = keypoint_npz["confidence"].astype(np.float64)
    keypoints = normalize_h36m_keypoints(keypoints_coco, args.image_width, args.image_height)
    confidence = coco_to_h36m_confidence(confidence_coco)
    camera = fit_physical_weak_perspective_camera(before, keypoints, confidence)
    image_scale = max(args.image_width, args.image_height)

    row_u = camera[0, :3] / np.linalg.norm(camera[0, :3])
    row_v = camera[1, :3] / np.linalg.norm(camera[1, :3])
    depth_axis = np.cross(camera[0, :3], camera[1, :3])
    depth_axis /= np.linalg.norm(depth_axis)

    sweep_rows = []
    chosen_positions = None
    for velocity_weight, acceleration_weight in [
        (300.0, 3000.0),
        (3000.0, 30000.0),
        (10000.0, 100000.0),
        (30000.0, 300000.0),
    ]:
        config = ReprojectionRefinementConfig(
            velocity_weight=velocity_weight,
            acceleration_weight=acceleration_weight,
        )
        refined = refine_positions_reprojection(
            before,
            keypoints_coco,
            confidence_coco,
            args.image_width,
            args.image_height,
            config,
        ).positions.astype(np.float64)
        temporal = temporal_summary(refined)
        repro = projected_error_summary(refined, keypoints, confidence, camera, image_scale)
        sweep_rows.append({
            "velocity_weight": velocity_weight,
            "acceleration_weight": acceleration_weight,
            "max_joint_acceleration": temporal["max_joint_acceleration"],
            "weighted_rms_px": repro["weighted_rms_px"],
            "p90_px": repro["p90_px"],
            "p99_error_px": repro["p99_error_px"],
            "max_error_px": repro["max_error_px"],
        })
        if (velocity_weight, acceleration_weight) == (3000.0, 30000.0):
            chosen_positions = refined

    assert chosen_positions is not None
    chosen_peak = temporal_summary(chosen_positions)
    vector = np.asarray(chosen_peak["vector_xyz"])
    chosen_peak["camera_plane_u_component"] = float(vector @ row_u)
    chosen_peak["camera_plane_v_component"] = float(vector @ row_v)
    chosen_peak["depth_component"] = float(vector @ depth_axis)

    center = int(chosen_peak["center_array_index"])
    coco_right_ankle = 16
    if center >= 2 and center + 1 < len(keypoints_coco):
        rows = []
        for array_index in range(center - 2, center + 3):
            rows.append({
                "array_index": array_index,
                "frame_1based": array_index + 1,
                "xy": [float(x) for x in keypoints_coco[array_index, coco_right_ankle]],
                "confidence": float(confidence_coco[array_index, coco_right_ankle]),
            })
        vertical_second_difference_px = float(
            keypoints_coco[center + 1, coco_right_ankle, 1]
            - 2.0 * keypoints_coco[center, coco_right_ankle, 1]
            + keypoints_coco[center - 1, coco_right_ankle, 1]
        )
        vertical_pixels_per_world = float(np.linalg.norm(camera[1, :3]) * image_scale)
        vertical_lower_bound = abs(vertical_second_difference_px) / vertical_pixels_per_world
    else:
        rows = []
        vertical_second_difference_px = None
        vertical_lower_bound = None

    payload = {
        "selected_weights": {"velocity_weight": 3000.0, "acceleration_weight": 30000.0},
        "selected_peak": chosen_peak,
        "rfoot_2d_evidence_around_peak": rows,
        "vertical_second_difference_px": vertical_second_difference_px,
        "vertical_second_difference_world_lower_bound": vertical_lower_bound,
        "weight_sweep": sweep_rows,
        "interpretation": (
            "ピーク主成分は深度ではなくカメラ画像平面の垂直成分。元映像ではRFootが接地付近で下降を止めて離地へ反転しており、"
            f"2D垂直二次差分だけでも世界換算約{vertical_lower_bound:.3f} m/frame²の変化を含む。"
            f"選択重みはピークを{sweep_rows[0]['max_joint_acceleration']:.3f}から{chosen_peak['max_joint_acceleration']:.3f}へ抑えつつ、"
            f"投影誤差をweighted RMS {sweep_rows[1]['weighted_rms_px']:.2f} pxに留める折衷点である。"
        ),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"selected_peak": chosen_peak, "sweep": sweep_rows}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
