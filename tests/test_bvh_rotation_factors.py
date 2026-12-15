"""BVHのルート回転と親からの回転継承を異なる剛体運動で検証する。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from scipy.spatial.transform import Rotation
from test_bvh_pose_roundtrip import _read_world_positions
from test_hip_rotation import _build_h36m_tpose

from video_motion_extraction.config import Converter3DConfig
from video_motion_extraction.converter_3d import Converter3D
from video_motion_extraction.joint_mapping import H36M_HIERARCHY, H36M_JOINT_NAMES
from video_motion_extraction.models import Motion3DData, Motion3DFrame
from video_motion_extraction.quaternion_utils import positions_to_quaternions


def _turn(tmp_path: Path, target: Rotation) -> tuple[np.ndarray, np.ndarray]:
    """初期T姿勢から指定姿勢まで剛体回転し、入力と未補正の復元値を返す。"""
    names = list(H36M_JOINT_NAMES)
    tree = dict(H36M_HIERARCHY)
    rest = _build_h36m_tpose()
    expected = np.stack(
        [Rotation.from_rotvec(t * target.as_rotvec()).apply(rest) for t in np.linspace(0, 1, 30)]
    )
    frames = [
        Motion3DFrame(i, p.copy(), positions_to_quaternions(p.copy(), names, tree))
        for i, p in enumerate(expected)
    ]
    path = tmp_path / "turn.bvh"
    converter = Converter3D(Converter3DConfig(device="cpu", bvh_mode="rotation"))
    converter.export(Motion3DData(frames, names, tree, 30.0), str(path), "bvh")
    return expected[-1], _read_world_positions(path, "rotation")[-1]


@pytest.mark.parametrize(
    "angles",
    [(0, 0, 60), (0, 0, 171 * 16 / 29), (20, 30, 40)],
    ids=["yaw-control", "yaw-key17", "mixed-axes"],
)
def test_root_rotation_order(tmp_path: Path, angles: tuple[float, float, float]) -> None:
    """Hip直下の非平行な2方向には子関節の回転が作用しない。"""
    target = Rotation.from_euler("ZXY", angles, degrees=True)
    expected, actual = _turn(tmp_path, target)
    children = [H36M_JOINT_NAMES.index(name) for name in ("LHip", "Spine")]
    np.testing.assert_allclose(actual[children], expected[children], atol=1e-5, rtol=0)


@pytest.mark.parametrize("roll", [0, 30], ids=["rest-control", "inherited-roll"])
def test_spine_inherits_root_once(tmp_path: Path, roll: float) -> None:
    """Z単軸なら回転順に依存せず、背骨の上下の変位は同じままになる。"""
    expected, actual = _turn(tmp_path, Rotation.from_euler("Z", roll, degrees=True))
    hip, spine, thorax = (H36M_JOINT_NAMES.index(n) for n in ("Hip", "Spine", "Thorax"))
    lower = actual[spine] - actual[hip]
    upper = actual[thorax] - actual[spine]
    np.testing.assert_allclose(lower, expected[spine] - expected[hip], atol=1e-5, rtol=0)
    np.testing.assert_allclose(upper, expected[thorax] - expected[spine], atol=1e-5, rtol=0)
