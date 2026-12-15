"""REQ-003/006: zero alone cannot distinguish missing from stationary."""

import json
import logging
import re
from dataclasses import fields
from unittest.mock import patch

import numpy as np
import pytest

from video_motion_extraction import pipeline as p
from video_motion_extraction.models import Pose2DFrame, Pose2DSequence


@pytest.mark.parametrize(
    "case",
    [
        "parent-undetected",
        "parent-one",
        "child-undetected",
        "child-one",
        "stationary",
        "measured",
        "interpolated",
    ],
)
def test_missing_velocity(case, tmp_path, caplog):
    missing = case.startswith(("parent-", "child-"))
    frames = []
    for i in range(3):
        confidence = np.ones(2)
        y = 20.0 if case == "stationary" else 20.0 + i
        if missing:
            if i or case.endswith("undetected"):
                confidence[int(case.startswith("child"))] = 0.0
        elif case == "interpolated" and i == 1:
            confidence[0] = 0.0
            y = 99.0
        frames.append(Pose2DFrame(i, np.array([[20.0, y], [40.0, 20.0]]), confidence, None))
    seq = Pose2DSequence(frames, ["left_elbow", "left_wrist"], 30.0)
    with patch.object(p, "VideoExtractor") as video, patch.object(p, "PoseEstimator") as pose, patch.object(
        p, "Converter3D"
    ) as converter:
        video.return_value.extract_frames.return_value = frames
        pose.return_value.estimate_2d_pose.return_value = seq
        converter.return_value.convert_to_3d.return_value.quality_score = None
        result = p.MotionExtractor(p.PipelineOptions(compute_angular_velocity=True)).process("synthetic.mp4")
    assert {f.name for f in fields(result)} == {"motion_3d", "angular_velocity"}
    rates = result.angular_velocity
    assert rates.shape == (2, 2) and np.isfinite(rates).all()
    path = tmp_path / "angular.json"
    p.export_angular_velocity(rates, str(path), 30.0)
    assert json.loads(path.read_text()) == {
        "fps": 30.0,
        "unit": "rad/s",
        "shape": [2, 2],
        "values": rates.tolist(),
    }
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    print(case, rates[:, 1].tolist(), warnings)
    if missing:
        assert (rates[:, 1] == 0).all()
        # Accept one range covering both intervals or two adjacent frame pairs.
        messages = [
            m
            for m in warnings
            if "left_wrist" in m and re.search(r"frame|interval|range|start|end|pair|区間|フレーム", m, re.I)
        ]
        bounds = [set(re.findall(r"\b[012]\b", m)) for m in messages]
        assert any({"0", "2"} <= b for b in bounds) or (
            any({"0", "1"} <= b for b in bounds) and any({"1", "2"} <= b for b in bounds)
        ), warnings
    else:
        assert not warnings
        expected = [0.0, 0.0] if case == "stationary" else [-0.599021726, -0.597828177]
        np.testing.assert_allclose(rates[:, 1], expected, atol=1e-6)
