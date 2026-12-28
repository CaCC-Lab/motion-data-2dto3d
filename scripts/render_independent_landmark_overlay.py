#!/usr/bin/env python3
"""独立ランドマークと改善前後の投影点を元映像へ重ねた検証画像を作る."""

import argparse
import json
import sys
from pathlib import Path

import cv2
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


def project(positions: np.ndarray, camera: np.ndarray, width: float, height: float) -> np.ndarray:
    return normalized_to_pixels(positions @ camera[:, :3].T + camera[:, 3], width, height)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path)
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
    width = float(annotations["image_width"])
    height = float(annotations["image_height"])
    normalized = normalize_h36m_keypoints(keypoint_npz["keypoints"].astype(np.float64), width, height)
    camera = fit_physical_weak_perspective_camera(
        before,
        normalized,
        coco_to_h36m_confidence(keypoint_npz["confidence"].astype(np.float64)),
    )

    capture = cv2.VideoCapture(str(args.video))
    panels = []
    crop_x, crop_y, crop_w, crop_h = 780, 330, 470, 620
    for frame_label, frame_info in annotations["frames"].items():
        array_index = int(frame_info["array_index"])
        capture.set(cv2.CAP_PROP_POS_FRAMES, array_index)
        ok, frame = capture.read()
        if not ok:
            raise RuntimeError(f"Cannot read frame {array_index}")
        crop = frame[crop_y:crop_y + crop_h, crop_x:crop_x + crop_w].copy()
        before_pixels = project(before[array_index], camera, width, height)
        after_pixels = project(after[array_index], camera, width, height)
        for joint_index_text, expected in frame_info["joints"].items():
            joint_index = int(joint_index_text)
            points = [
                (expected["xy"], (60, 210, 80), 4),
                (before_pixels[joint_index], (40, 40, 230), 3),
                (after_pixels[joint_index], (235, 190, 40), 3),
            ]
            for point, color, radius in points:
                xy = (int(round(point[0] - crop_x)), int(round(point[1] - crop_y)))
                cv2.circle(crop, xy, radius, color, -1, cv2.LINE_AA)
        cv2.rectangle(crop, (0, 0), (crop_w, 34), (0, 0, 0), -1)
        cv2.putText(
            crop,
            f"{frame_label}  {frame_info['time_sec']:.2f}s  green=manual red=before cyan=after",
            (8, 22),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.43,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )
        panels.append(crop)
    capture.release()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(args.output), np.concatenate(panels, axis=1))
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
