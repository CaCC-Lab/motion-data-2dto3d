#!/usr/bin/env python3
"""元映像で手動読取した独立ランドマークと投影3D骨格を比較する."""

import argparse
import json
import sys
from pathlib import Path
from typing import Dict

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from video_motion_extraction.pose_refinement import (  # noqa: E402
    coco_to_h36m_confidence,
    fit_physical_weak_perspective_camera,
    normalize_h36m_keypoints,
)


def normalized_to_pixels(points: np.ndarray, width: float, height: float) -> np.ndarray:
    scale = max(width, height)
    pixels = points.copy()
    pixels[:, 0] = (points[:, 0] + width / (2.0 * scale)) * scale
    pixels[:, 1] = (points[:, 1] + height / (2.0 * scale)) * scale
    return pixels


def screen_angle_degrees(start_xy: np.ndarray, end_xy: np.ndarray) -> float:
    """画像右方向を0°、上方向を正とする線分角を返す."""
    delta = end_xy - start_xy
    return float(np.degrees(np.arctan2(-delta[1], delta[0])))


def derived_geometry(projected: np.ndarray, joints_info: Dict[str, object]) -> Dict[str, object]:
    """足幅・脚線分・腕線分の相対幾何を独立読取と比較する."""
    result: Dict[str, object] = {}

    def expected_xy(joint_index: int) -> np.ndarray:
        return np.asarray(joints_info[str(joint_index)]["xy"], dtype=np.float64)

    def pair_measurement(name: str, start: int, end: int) -> None:
        manual_angle = screen_angle_degrees(expected_xy(start), expected_xy(end))
        projected_angle = screen_angle_degrees(projected[start], projected[end])
        manual_length = float(np.linalg.norm(expected_xy(end) - expected_xy(start)))
        projected_length = float(np.linalg.norm(projected[end] - projected[start]))
        result[name] = {
            "manual_angle_deg": manual_angle,
            "projected_angle_deg": projected_angle,
            "angle_error_deg": float(projected_angle - manual_angle),
            "manual_length_px": manual_length,
            "projected_length_px": projected_length,
            "length_error_px": float(projected_length - manual_length),
        }

    if "3" in joints_info and "6" in joints_info:
        manual_width = float(np.linalg.norm(expected_xy(6) - expected_xy(3)))
        projected_width = float(np.linalg.norm(projected[6] - projected[3]))
        result["foot_width"] = {
            "manual_width_px": manual_width,
            "projected_width_px": projected_width,
            "width_error_px": float(projected_width - manual_width),
            "manual_delta_xy": [float(x) for x in expected_xy(6) - expected_xy(3)],
            "projected_delta_xy": [float(x) for x in projected[6] - projected[3]],
        }
    if "2" in joints_info and "3" in joints_info:
        pair_measurement("right_lower_leg_screen", 2, 3)
    if "5" in joints_info and "6" in joints_info:
        pair_measurement("left_lower_leg_screen", 5, 6)
    if "12" in joints_info and "13" in joints_info:
        pair_measurement("left_forearm_screen", 12, 13)
    if "15" in joints_info and "16" in joints_info:
        pair_measurement("right_forearm_screen", 15, 16)
    return result


def evaluate_positions(
    positions: np.ndarray,
    camera: np.ndarray,
    annotations: Dict[str, object],
) -> Dict[str, object]:
    width = float(annotations["image_width"])
    height = float(annotations["image_height"])
    frame_results: Dict[str, object] = {}
    all_errors = []
    arm_errors = []
    knee_errors = []
    for frame_label, frame_info in annotations["frames"].items():
        array_index = int(frame_info["array_index"])
        projected_normalized = positions[array_index] @ camera[:, :3].T + camera[:, 3]
        projected = normalized_to_pixels(projected_normalized, width, height)
        joints = []
        for joint_index_text, expected in frame_info["joints"].items():
            joint_index = int(joint_index_text)
            expected_xy = np.asarray(expected["xy"], dtype=np.float64)
            error = projected[joint_index] - expected_xy
            distance = float(np.linalg.norm(error))
            item = {
                "joint_index": joint_index,
                "joint_name": expected["name"],
                "expected_xy": expected_xy.tolist(),
                "projected_xy": [float(x) for x in projected[joint_index]],
                "error_xy": [float(x) for x in error],
                "error_px": distance,
                "uncertainty_px": float(expected["uncertainty_px"]),
                "within_uncertainty": bool(distance <= float(expected["uncertainty_px"])),
            }
            if "note" in expected:
                item["note"] = expected["note"]
            joints.append(item)
            all_errors.append(distance)
            if "Wrist" in expected["name"] or "Elbow" in expected["name"]:
                arm_errors.append(distance)
            if "Knee" in expected["name"]:
                knee_errors.append(distance)
        frame_results[frame_label] = {
            "array_index": array_index,
            "time_sec": frame_info["time_sec"],
            "joints": joints,
            "derived_geometry": derived_geometry(projected, frame_info["joints"]),
            "mean_error_px": float(np.mean([j["error_px"] for j in joints])),
            "max_error_px": float(np.max([j["error_px"] for j in joints])),
        }
    return {
        "frames": frame_results,
        "summary": {
            "landmark_count": len(all_errors),
            "mean_error_px": float(np.mean(all_errors)),
            "median_error_px": float(np.median(all_errors)),
            "max_error_px": float(np.max(all_errors)),
            "within_uncertainty_ratio": float(np.mean([
                j["within_uncertainty"]
                for frame in frame_results.values()
                for j in frame["joints"]
            ])),
            "arm_mean_error_px": float(np.mean(arm_errors)) if arm_errors else None,
            "arm_max_error_px": float(np.max(arm_errors)) if arm_errors else None,
            "knee_mean_error_px": float(np.mean(knee_errors)) if knee_errors else None,
            "knee_max_error_px": float(np.max(knee_errors)) if knee_errors else None,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--annotations", required=True, type=Path)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", required=True, type=Path)
    parser.add_argument("--keypoints", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    annotations = json.loads(args.annotations.read_text(encoding="utf-8"))
    before = np.load(args.before)["positions"].astype(np.float64)
    after = np.load(args.after)["positions"].astype(np.float64)
    keypoint_npz = np.load(args.keypoints)
    keypoints = keypoint_npz["keypoints"].astype(np.float64)
    confidence = keypoint_npz["confidence"].astype(np.float64)
    normalized = normalize_h36m_keypoints(
        keypoints,
        float(annotations["image_width"]),
        float(annotations["image_height"]),
    )
    camera = fit_physical_weak_perspective_camera(
        before,
        normalized,
        coco_to_h36m_confidence(confidence),
    )
    payload = {
        "evaluation_scope": "元映像から手動読取した腕・膝ランドマークへの投影距離。最適化には使わない独立確認用の読取で、読取誤差をuncertainty_pxとして併記。",
        "annotation_policy": annotations["annotation_policy"],
        "before": evaluate_positions(before, camera, annotations),
        "after": evaluate_positions(after, camera, annotations),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({
        "before": payload["before"]["summary"],
        "after": payload["after"]["summary"],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
