"""後傾ピッチ解剖学的補正の検証テスト（MOTION-PRO-1228-ANATOMY-FIX 正式指示による追加）."""

import math

import numpy as np

from video_motion_extraction.converter_3d import _correct_backward_lean


def _make_pose(back_pitch_deg, fwd=(0.0, 0.0, 1.0)):
    """後傾 pitch の直立姿勢を合成する（H36M 17関節, Y-up）."""
    pos = np.zeros((17, 3))
    hip = np.array([0.0, 1.0, 0.0])
    pos[0] = hip
    pos[1] = hip + np.array([0.1, 0.0, 0.0])   # RHip
    pos[4] = hip + np.array([-0.1, 0.0, 0.0])  # LHip
    pos[2] = pos[1] + np.array([0.0, -0.45, 0.0])   # RKnee
    pos[5] = pos[4] + np.array([0.0, -0.45, 0.0])   # LKnee
    pos[3] = pos[2] + np.array([0.0, -0.45, 0.0])   # RFoot
    pos[6] = pos[5] + np.array([0.0, -0.45, 0.0])   # LFoot
    # 脊柱: 鉛直から後ろ（-z）へ back_pitch 傾ける
    a = math.radians(back_pitch_deg)
    spine_dir = np.array([0.0, math.cos(a), -math.sin(a)])
    pos[7] = hip + spine_dir * 0.15   # Spine
    pos[8] = hip + spine_dir * 0.45   # Thorax
    pos[9] = pos[8] + np.array([0.0, 0.05, 0.1])  # Nose（前向き）
    pos[10] = pos[8] + spine_dir * 0.2            # Head
    pos[11] = pos[8] + np.array([-0.2, 0.0, 0.0])  # LShoulder
    pos[14] = pos[8] + np.array([0.2, 0.0, 0.0])   # RShoulder
    pos[12] = pos[11] + np.array([-0.25, -0.1, 0.0])
    pos[13] = pos[12] + np.array([-0.2, -0.1, 0.0])
    pos[15] = pos[14] + np.array([0.25, -0.1, 0.0])
    pos[16] = pos[15] + np.array([0.2, -0.1, 0.0])
    return pos


def _sagittal_back_pitch(pp, fwd):
    HIP, THORAX, LHIP, RHIP = 0, 8, 4, 1
    lat = pp[LHIP] - pp[RHIP]
    lat = lat / (np.linalg.norm(lat) + 1e-12)
    sp = pp[THORAX] - pp[HIP]
    sp = sp - lat * float(np.dot(sp, lat))
    spn = sp / (np.linalg.norm(sp) + 1e-12)
    return math.degrees(math.atan2(float(-(spn[0] * fwd[0] + spn[2] * fwd[2])), float(spn[1])))


class TestBackwardLeanCorrection:
    def test_excessive_back_lean_is_corrected(self):
        # Given: 35°後傾の姿勢が30フレーム続く列
        frames = np.stack([_make_pose(35.0) for _ in range(40)])
        # When
        out = _correct_backward_lean(frames, None)
        # Then: 後傾が上限10°+マージンまで抑えられる
        fwd = np.array([0.0, 0.0, 1.0])
        pitch = _sagittal_back_pitch(out[35], fwd)
        assert pitch < 12.0, pitch

    def test_forward_lean_is_not_touched(self):
        # Given: 前傾20°（後傾-20°）の姿勢
        frames = np.stack([_make_pose(-20.0) for _ in range(40)])
        original = frames.copy()
        # When
        out = _correct_backward_lean(frames, None)
        # Then: 補正されない
        np.testing.assert_allclose(out, original, atol=1e-6)

    def test_small_back_lean_is_not_touched(self):
        # Given: 後傾5°（閾値以下）
        frames = np.stack([_make_pose(5.0) for _ in range(40)])
        original = frames.copy()
        # When
        out = _correct_backward_lean(frames, None)
        # Then
        np.testing.assert_allclose(out, original, atol=1e-6)

    def test_correction_is_rigid_rotation(self):
        # Given: 補正が発火する姿勢
        frames = np.stack([_make_pose(35.0) for _ in range(40)])
        # When
        out = _correct_backward_lean(frames, None)
        # Then: 骨長（関節間距離）が不変＝剛体回転
        for a, b in ((0, 8), (4, 5), (5, 6), (8, 11)):
            before = np.linalg.norm(frames[30, a] - frames[30, b])
            after = np.linalg.norm(out[30, a] - out[30, b])
            assert abs(before - after) < 1e-6, (a, b)

    def test_support_foot_position_preserved(self):
        # Given
        frames = np.stack([_make_pose(35.0) for _ in range(40)])
        # When
        out = _correct_backward_lean(frames, None)
        # Then: 回転支点となる低い方の足の水平位置が大きく変わらない
        # （両足同高の合成データではどちらかが支点。接地調整は平行移動のみ）
        dy = frames[30, 6, 1] - out[30, 6, 1]  # 接地調整の垂直移動は許容
        dx = frames[30, 6, 0] - out[30, 6, 0]
        dz = frames[30, 6, 2] - out[30, 6, 2]
        assert math.hypot(dx, dz) < 0.02, (dx, dz)
