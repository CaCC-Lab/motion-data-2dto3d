#!/usr/bin/env python3
"""保存済み2D/3D中間データから上流3D姿勢を再投影精製する."""

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Dict, List

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from video_motion_extraction.joint_mapping import H36M_HIERARCHY, H36M_JOINT_NAMES  # noqa: E402
from video_motion_extraction.pose_refinement import (  # noqa: E402
    H36M_BONES,
    coco_to_h36m_confidence,
    evaluate_reprojection,
    fit_physical_weak_perspective_camera,
    normalize_h36m_keypoints,
    refine_positions_reprojection,
)
from video_motion_extraction.quaternion_utils import positions_to_quaternions  # noqa: E402

REPRESENTATIVE_FRAME_INDICES = {"f100": 99, "f150": 149, "f210": 209}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def joint_angle(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> float:
    v1 = a - b
    v2 = c - b
    return math.degrees(math.acos(np.dot(v1, v2) / (np.linalg.norm(v1) * np.linalg.norm(v2))))


def pose_metrics(positions: np.ndarray) -> Dict[str, Dict[str, float]]:
    """現行検証で使われてきた脊柱・膝の代表指標を返す."""
    hip, rhip, rknee, rfoot = 0, 1, 2, 3
    lhip, lknee, lfoot, thorax, nose = 4, 5, 6, 8, 9
    head_forward = positions[:30, nose] - positions[:30, thorax]
    forward = np.array([head_forward[:, 0].mean(), 0.0, head_forward[:, 2].mean()])
    forward /= np.linalg.norm(forward) + 1e-12
    result: Dict[str, Dict[str, float]] = {}
    for label, frame in REPRESENTATIVE_FRAME_INDICES.items():
        lateral = positions[frame, lhip] - positions[frame, rhip]
        lateral /= np.linalg.norm(lateral) + 1e-12
        spine = positions[frame, thorax] - positions[frame, hip]
        spine = spine - lateral * float(np.dot(spine, lateral))
        spine /= np.linalg.norm(spine) + 1e-12
        forward_component = float(spine[0] * forward[0] + spine[2] * forward[2])
        result[label] = {
            "array_index": frame,
            "time_sec": frame / 25.0,
            "legacy_spine_forward_pitch_deg": math.degrees(math.atan2(forward_component, float(spine[1]))),
            "right_knee_deg": joint_angle(positions[frame, rhip], positions[frame, rknee], positions[frame, rfoot]),
            "left_knee_deg": joint_angle(positions[frame, lhip], positions[frame, lknee], positions[frame, lfoot]),
        }
    return result


def projected_pose_metrics(
    positions: np.ndarray,
    camera_matrix: np.ndarray,
) -> Dict[str, Dict[str, float]]:
    """推定カメラ画像平面上の脊柱前傾と膝角を返す."""
    rotation_rows = camera_matrix[:, :3]
    translation = camera_matrix[:, 3]
    result: Dict[str, Dict[str, float]] = {}
    for label, frame in REPRESENTATIVE_FRAME_INDICES.items():
        projected = positions[frame] @ rotation_rows.T + translation
        spine = projected[8] - projected[0]
        result[label] = {
            "array_index": frame,
            "time_sec": frame / 25.0,
            "projected_spine_screen_pitch_deg": math.degrees(math.atan2(float(spine[0]), float(-spine[1]))),
            "projected_right_knee_deg": joint_angle(projected[1], projected[2], projected[3]),
            "projected_left_knee_deg": joint_angle(projected[4], projected[5], projected[6]),
        }
    return result


def bone_consistency(positions: np.ndarray) -> Dict[str, float]:
    coefficients: List[float] = []
    for child, parent in H36M_BONES:
        lengths = np.linalg.norm(positions[:, child] - positions[:, parent], axis=1)
        coefficients.append(float(np.std(lengths) / max(np.mean(lengths), 1e-9)))
    return {
        "mean_bone_length_cv": float(np.mean(coefficients)),
        "max_bone_length_cv": float(np.max(coefficients)),
    }


def temporal_metrics(positions: np.ndarray) -> Dict[str, float]:
    steps = np.linalg.norm(np.diff(positions, axis=0), axis=2)
    accelerations = np.linalg.norm(positions[2:] - 2.0 * positions[1:-1] + positions[:-2], axis=2)
    acceleration_index = np.unravel_index(np.argmax(accelerations), accelerations.shape)
    step_index = np.unravel_index(np.argmax(steps), steps.shape)
    return {
        "mean_joint_step": float(steps.mean()),
        "max_joint_step": float(steps.max()),
        "max_step_frame_1based": int(step_index[0] + 2),
        "max_step_joint_index": int(step_index[1]),
        "mean_joint_acceleration": float(accelerations.mean()),
        "max_joint_acceleration": float(accelerations.max()),
        "max_acceleration_center_frame_1based": int(acceleration_index[0] + 2),
        "max_acceleration_joint_index": int(acceleration_index[1]),
    }


def metrics_bundle(
    positions: np.ndarray,
    keypoints_2d: np.ndarray,
    confidence: np.ndarray,
    camera_matrix: np.ndarray,
    image_scale: float,
) -> Dict[str, object]:
    return {
        "reprojection": evaluate_reprojection(positions, keypoints_2d, confidence, camera_matrix, image_scale),
        "pose_frames": pose_metrics(positions),
        "projected_pose_frames": projected_pose_metrics(positions, camera_matrix),
        "bone_consistency": bone_consistency(positions),
        "temporal": temporal_metrics(positions),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--positions", required=True, type=Path, help="positions_final.npz")
    parser.add_argument("--keypoints", required=True, type=Path, help="keypoints_2d_processed.npz")
    parser.add_argument("--output", required=True, type=Path, help="出力positions npz")
    parser.add_argument("--metrics", type=Path, help="出力metrics JSON")
    parser.add_argument("--image-width", type=float, default=1920.0)
    parser.add_argument("--image-height", type=float, default=1080.0)
    args = parser.parse_args()

    positions_npz = np.load(args.positions)
    keypoints_npz = np.load(args.keypoints)
    before = positions_npz["positions"].astype(np.float64)
    keypoints = keypoints_npz["keypoints"].astype(np.float64)
    confidence_coco = keypoints_npz["confidence"].astype(np.float64)
    fps = float(positions_npz["fps"])

    keypoints_h36m = normalize_h36m_keypoints(keypoints, args.image_width, args.image_height)
    confidence = coco_to_h36m_confidence(confidence_coco)
    camera = fit_physical_weak_perspective_camera(before, keypoints_h36m, confidence)
    image_scale = max(args.image_width, args.image_height)
    before_metrics = metrics_bundle(before, keypoints_h36m, confidence, camera, image_scale)

    refinement = refine_positions_reprojection(
        before,
        keypoints,
        confidence_coco,
        args.image_width,
        args.image_height,
    )
    after = refinement.positions.astype(np.float64)
    after_metrics = metrics_bundle(after, keypoints_h36m, confidence, camera, image_scale)

    rotations = np.stack([
        positions_to_quaternions(after[frame], H36M_JOINT_NAMES, H36M_HIERARCHY)
        for frame in range(len(after))
    ]).astype(np.float32)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        args.output,
        positions=after.astype(np.float32),
        rotations=rotations,
        joint_names=np.array(H36M_JOINT_NAMES),
        fps=np.array(fps),
        quality_score=np.array(positions_npz["quality_score"], dtype=np.float32),
        refinement_camera=camera.astype(np.float32),
        refinement_bone_lengths=refinement.bone_lengths.astype(np.float32),
    )

    payload = {
        "input_positions_sha256": sha256(args.positions),
        "input_keypoints_sha256": sha256(args.keypoints),
        "output_positions_sha256": sha256(args.output),
        "optimizer": {
            "success": refinement.optimizer_success,
            "message": refinement.optimizer_message,
            "iterations": refinement.iterations,
            "metrics": refinement.metrics,
        },
        "camera_matrix": camera.tolist(),
        "adaptive_bone_lengths": refinement.bone_lengths.tolist(),
        "before": before_metrics,
        "after": after_metrics,
    }
    if args.metrics:
        args.metrics.parent.mkdir(parents=True, exist_ok=True)
        args.metrics.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
