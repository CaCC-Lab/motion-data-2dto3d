#!/usr/bin/env python3
"""元映像・改善前後3D骨格を同一カメラ視点で並べた比較動画を作る."""

import argparse
import subprocess
import sys
import tempfile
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

BONES = (
    (0, 1), (1, 2), (2, 3),
    (0, 4), (4, 5), (5, 6),
    (0, 7), (7, 8), (8, 9), (9, 10),
    (8, 11), (11, 12), (12, 13),
    (8, 14), (14, 15), (15, 16),
)
BONE_COLORS = {
    0: (80, 180, 255), 1: (80, 180, 255), 2: (80, 180, 255),
    3: (255, 180, 80), 4: (255, 180, 80), 5: (255, 180, 80),
    6: (80, 255, 120), 7: (80, 255, 120), 8: (80, 255, 120), 9: (80, 255, 120),
    10: (220, 120, 255), 11: (220, 120, 255), 12: (220, 120, 255),
    13: (255, 100, 180), 14: (255, 100, 180), 15: (255, 100, 180),
}


def normalized_to_pixels(points: np.ndarray, width: float, height: float) -> np.ndarray:
    scale = max(width, height)
    pixels = points.copy()
    pixels[:, 0] = (points[:, 0] + width / (2.0 * scale)) * scale
    pixels[:, 1] = (points[:, 1] + height / (2.0 * scale)) * scale
    return pixels


def project_positions(positions: np.ndarray, camera: np.ndarray, width: float, height: float) -> np.ndarray:
    normalized = positions @ camera[:, :3].T + camera[:, 3]
    return normalized_to_pixels(normalized, width, height)


def draw_skeleton(
    background: np.ndarray,
    points: np.ndarray,
    color_scale: float,
    label: str,
    frame_index: int,
    fps: float,
    image_width: float,
    image_height: float,
) -> np.ndarray:
    panel = background.copy()
    h, w = panel.shape[:2]
    sx = w / image_width
    sy = h / image_height
    scaled = points.copy()
    scaled[:, 0] *= sx
    scaled[:, 1] *= sy
    for bone_index, (a, b) in enumerate(BONES):
        pa = tuple(np.round(scaled[a]).astype(int))
        pb = tuple(np.round(scaled[b]).astype(int))
        color = tuple(int(c * color_scale) for c in BONE_COLORS[bone_index])
        cv2.line(panel, pa, pb, color, 2, cv2.LINE_AA)
    for point in scaled:
        cv2.circle(panel, tuple(np.round(point).astype(int)), 3, (255, 255, 255), -1, cv2.LINE_AA)
    cv2.rectangle(panel, (0, 0), (w, 34), (0, 0, 0), -1)
    cv2.putText(panel, label, (10, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(
        panel,
        f"f{frame_index + 1:03d}  {frame_index / fps:.2f}s",
        (w - 150, 23),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (210, 210, 210),
        1,
        cv2.LINE_AA,
    )
    return panel


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", required=True, type=Path)
    parser.add_argument("--keypoints", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--panel-width", type=int, default=640)
    parser.add_argument("--panel-height", type=int, default=360)
    parser.add_argument("--image-width", type=float, default=1920.0)
    parser.add_argument("--image-height", type=float, default=1080.0)
    args = parser.parse_args()

    before_positions = np.load(args.before)["positions"].astype(np.float64)
    after_positions = np.load(args.after)["positions"].astype(np.float64)
    keypoint_npz = np.load(args.keypoints)
    keypoints = keypoint_npz["keypoints"].astype(np.float64)
    confidence = keypoint_npz["confidence"].astype(np.float64)
    normalized = normalize_h36m_keypoints(keypoints, args.image_width, args.image_height)
    camera = fit_physical_weak_perspective_camera(
        before_positions,
        normalized,
        coco_to_h36m_confidence(confidence),
    )

    capture = cv2.VideoCapture(str(args.video))
    if not capture.isOpened():
        raise RuntimeError(f"Cannot open video: {args.video}")
    fps = capture.get(cv2.CAP_PROP_FPS) or 25.0
    frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    output_width = args.panel_width * 3
    output_height = args.panel_height

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary_dir:
        draft = Path(temporary_dir) / "comparison_draft.mp4"
        writer = cv2.VideoWriter(
            str(draft),
            cv2.VideoWriter_fourcc(*"mp4v"),
            fps,
            (output_width, output_height),
        )
        if not writer.isOpened():
            raise RuntimeError("Cannot initialize comparison video writer")

        index = 0
        while True:
            ok, frame = capture.read()
            if not ok or index >= min(len(before_positions), len(after_positions), frame_count):
                break
            original = cv2.resize(frame, (args.panel_width, args.panel_height), interpolation=cv2.INTER_AREA)
            dim = cv2.resize(frame, (args.panel_width, args.panel_height), interpolation=cv2.INTER_AREA)
            dim = cv2.convertScaleAbs(dim, alpha=0.22, beta=8)
            before_pixels = project_positions(before_positions[index], camera, args.image_width, args.image_height)
            after_pixels = project_positions(after_positions[index], camera, args.image_width, args.image_height)
            before_panel = draw_skeleton(
                dim, before_pixels, 0.85, "Before 3D skeleton C", index, fps, args.image_width, args.image_height
            )
            after_panel = draw_skeleton(
                dim, after_pixels, 1.0, "After reprojection refinement", index, fps, args.image_width, args.image_height
            )
            cv2.rectangle(original, (0, 0), (args.panel_width, 34), (0, 0, 0), -1)
            cv2.putText(original, "Source video", (10, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 255, 255), 2, cv2.LINE_AA)
            cv2.putText(
                original,
                f"f{index + 1:03d}  {index / fps:.2f}s",
                (args.panel_width - 150, 23),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (210, 210, 210),
                1,
                cv2.LINE_AA,
            )
            writer.write(np.concatenate([original, before_panel, after_panel], axis=1))
            index += 1
        writer.release()
        capture.release()
        if index == 0:
            raise RuntimeError("No frames written")

        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(draft),
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                "-crf", "18",
                str(args.output),
            ],
            check=True,
        )
    print(f"wrote {args.output} frames={index} fps={fps:.3f} size={output_width}x{output_height}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
