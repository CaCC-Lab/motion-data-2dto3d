"""合成T姿勢のBVH往復検証。PYTHONPATH=src:tests pytest scripts/test_bvh_pose_roundtrip.py"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from scipy.spatial.transform import Rotation
from test_hip_rotation import _build_h36m_tpose, _yaw_matrix

from video_motion_extraction.config import Converter3DConfig
from video_motion_extraction.converter_3d import Converter3D
from video_motion_extraction.joint_mapping import H36M_HIERARCHY, H36M_JOINT_NAMES
from video_motion_extraction.models import Motion3DData, Motion3DFrame
from video_motion_extraction.quaternion_utils import positions_to_quaternions


def _read_world_positions(path: Path, mode: str) -> np.ndarray:
    """出力された階層とチャンネル宣言だけから全キーの関節原点を復元する。"""
    header, motion = path.read_text().split("MOTION")
    count, _, *rows = motion.strip().splitlines()
    assert int(count.split(":")[1]) == len(rows) == 30
    values = np.loadtxt(rows)
    positions = {"": np.zeros((len(rows), 3))}
    rotations = {"": np.eye(3)}
    stack = [""]
    column = 0
    for line in header.splitlines():
        fields = line.split()
        if not fields:
            continue
        if fields[0] in ("ROOT", "JOINT", "End"):
            name = fields[1]
        elif fields[0] == "{":
            stack.append(name)
        elif fields[0] == "}":
            stack.pop()
        elif fields[0] == "OFFSET":
            offset = np.array(fields[1:], dtype=float)
        elif fields[0] == "CHANNELS":
            parent, name = stack[-2:]
            channels = fields[2:]
            assert len(channels) == int(fields[1])
            displacement = np.tile(offset, (len(rows), 1))
            world = rotations[parent]
            if parent and mode == "rotation":
                assert all(c.endswith("rotation") for c in channels)
            for channel in channels:
                axis = channel[0]
                if channel.endswith("position"):
                    displacement[:, "XYZ".index(axis)] += values[:, column]
                else:
                    assert channel.endswith("rotation")
                    angles = values[:, column : column + 1]
                    world = world @ Rotation.from_euler(axis, angles, degrees=True).as_matrix()
                column += 1
            # 自身の回転は子にのみ作用し、自身の原点は親の回転で決まる。
            delta = rotations[parent] @ displacement[..., None]
            positions[name] = positions[parent] + delta[..., 0]
            rotations[name] = world
    assert column == values.shape[1]
    assert set(positions) == {"", *H36M_JOINT_NAMES}
    return np.stack([positions[name] for name in H36M_JOINT_NAMES], axis=1)


@pytest.mark.parametrize("mode", ["position", "rotation"])
def test_bvh_preserves_turning_pose(tmp_path: Path, mode: str) -> None:
    """初期姿勢と90度をまたぐ旋回で両手首を含む全17関節を照合する。"""
    rest = _build_h36m_tpose()
    expected = np.stack(
        [rest @ _yaw_matrix(171 * i / 29).T + [0.01 * i, 0.8, 0] for i in range(30)]
    )
    names = list(H36M_JOINT_NAMES)
    tree = dict(H36M_HIERARCHY)
    frames = [
        Motion3DFrame(i, p.copy(), positions_to_quaternions(p.copy(), names, tree))
        for i, p in enumerate(expected)
    ]
    path = tmp_path / f"{mode}.bvh"
    converter = Converter3D(Converter3DConfig(device="cpu", bvh_mode=mode))
    converter.export(Motion3DData(frames, names, tree, 30.0), str(path), "bvh")

    actual = _read_world_positions(path, mode)
    errors = np.linalg.norm(actual - expected, axis=-1)
    wrist = names.index("LWrist")
    # 小数6桁のBVHで階層を通じて累積する丸め誤差を許容する。
    assert errors.max() < 1e-5, (
        f"{mode}: key 17 LWrist Z expected={expected[16, wrist, 2]:.6f} "
        f"actual={actual[16, wrist, 2]:.6f}; max distance={errors.max():.9f}"
    )
