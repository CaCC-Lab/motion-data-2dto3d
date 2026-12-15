"""REQ-006: 親関節を基準にした符号付き角速度の回帰テスト。"""

import numpy as np
import pytest

from video_motion_extraction.data_processor import DataProcessor
from video_motion_extraction.models import Pose2DFrame, Pose2DSequence
from video_motion_extraction.pose_estimator import DEFAULT_JOINT_NAMES


@pytest.mark.parametrize(
    ("degrees", "expected"),
    [(0, 0.0), (3, np.pi / 2), (9, -np.pi / 2)],
    ids=["translation", "rotation", "normalized-rate"],
)
def test_req_006_wrist_velocity(degrees: int, expected: float) -> None:
    """30 fpsで左前腕を往復させ、並進を除いた角速度を検証する。"""
    names = list(DEFAULT_JOINT_NAMES)
    elbow = names.index("left_elbow")
    wrist = names.index("left_wrist")
    frames = []
    for i, angle in enumerate(np.deg2rad([0, degrees, 0])):
        points = np.arange(2 * len(names), dtype=float).reshape(-1, 2) + 10 * i
        points[wrist] = points[elbow] + 5 * np.array([np.cos(angle), np.sin(angle)])
        frames.append(
            Pose2DFrame(
                frame_id=i,
                keypoints=points,
                confidence=np.ones(len(names)),
                bounding_box=None,
            )
        )

    pose = Pose2DSequence(frames=frames, joint_names=names, fps=30.0)
    rates = DataProcessor().calculate_angular_velocity(pose)

    assert rates.shape == (2, len(names))
    assert np.isfinite(rates).all()
    assert (np.abs(rates) <= np.pi).all()
    np.testing.assert_allclose(rates[:, elbow], 0.0, atol=1e-6)
    np.testing.assert_allclose(rates[:, wrist], [expected, -expected], atol=1e-6)
