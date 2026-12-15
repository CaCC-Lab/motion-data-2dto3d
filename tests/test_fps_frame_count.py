"""要件11.1: 合成1秒MP4を指定FPSで抽出した際のフレーム数を保証する。"""

from pathlib import Path

import cv2
import numpy as np
import pytest

from video_motion_extraction.video_extractor import VideoExtractor


@pytest.mark.parametrize("source_fps", [24, 30, 60])
@pytest.mark.parametrize("target_fps", [24, 30, 60])
def test_one_second_frame_count(tmp_path: Path, source_fps: int, target_fps: int) -> None:
    """等速・減速対照と、24/30→60fpsで末尾が欠落する境界を検証する。"""
    video = str(tmp_path / "one_second.mp4")
    writer = cv2.VideoWriter(video, cv2.VideoWriter_fourcc(*"mp4v"), source_fps, (64, 48))
    assert writer.isOpened(), "MP4生成不可: OpenCVのmp4v対応を確認"
    try:
        for i in range(source_fps):
            writer.write(np.full((48, 64, 3), i * 4, dtype=np.uint8))
    finally:
        writer.release()

    extractor = VideoExtractor()
    metadata = extractor.get_video_metadata(video)
    assert metadata.fps == source_fps
    assert metadata.total_frames == source_fps

    frames = extractor.extract_frames(video, target_fps=target_fps)
    assert len(frames) == target_fps, f"{source_fps}→{target_fps}fps: {len(frames)} frames"
