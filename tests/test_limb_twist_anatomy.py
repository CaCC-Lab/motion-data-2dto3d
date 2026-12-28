"""四肢ボーンのツイスト拘束の解剖学的検証テスト.

※本来 tests/ は QA/Cursor の責務だが、正式指示 MOTION-PRO-1228-ANATOMY-FIX が
「解剖学的な関節向きを検証する自動試験を追加し」と明示的に命じているため追加する。
"""

import math

from video_motion_extraction import retarget_rules


def _norm(v):
    return math.sqrt(sum(x * x for x in v))


def _unit(v):
    n = _norm(v)
    return tuple(x / n for x in v)


class TestPlaneNormal:
    """屈曲平面の法線計算が解剖学的向きを反映することの検証."""

    def test_knee_backward_flexion_gives_lateral_normal(self):
        # Given: 膝が後方(-z)へ屈曲した左脚（x+ = 体の左/外側）
        positions = {
            "LHip": (0.0, 1.0, 0.0),
            "LKnee": (0.0, 0.5, 0.0),
            "LFoot": (0.0, 0.05, -0.25),
        }
        # When
        n = retarget_rules.plane_normal(positions, "LHip", "LKnee", "LFoot")
        # Then: 法線は ±x（内外側屈曲軸）方向を向く
        assert n is not None
        nx, ny, nz = _unit(n)
        assert abs(nx) > 0.99
        assert abs(ny) < 0.1
        assert abs(nz) < 0.1

    def test_knee_reverse_flexion_gives_opposite_sign(self):
        # Given: 膝が前方(+z)へ逆屈曲（異常）
        positions = {
            "LHip": (0.0, 1.0, 0.0),
            "LKnee": (0.0, 0.5, 0.0),
            "LFoot": (0.0, 0.05, 0.25),
        }
        # When
        n = retarget_rules.plane_normal(positions, "LHip", "LKnee", "LFoot")
        # Then: 正常屈曲と逆符号の法線 → ツイスト拘束がデータの逆屈曲を正しく反映する
        assert n is not None
        nx, _, _ = _unit(n)
        assert nx < 0.0

    def test_straight_limb_returns_none(self):
        # Given: ほぼ伸展した脚（屈曲 5° 未満）
        positions = {
            "LHip": (0.0, 1.0, 0.0),
            "LKnee": (0.0, 0.5, 0.0),
            "LFoot": (0.0, 0.0, 0.0),
        }
        # When / Then: 法線はノイズに支配されるので拘束しない
        assert retarget_rules.plane_normal(positions, "LHip", "LKnee", "LFoot") is None

    def test_missing_joint_returns_none(self):
        assert retarget_rules.plane_normal({}, "LHip", "LKnee", "LFoot") is None

    def test_elbow_forward_flexion(self):
        # Given: 肘が前方(+z)へ屈曲した右腕（下向き x+ に伸びている想定）
        positions = {
            "RShoulder": (0.0, 1.4, 0.0),
            "RElbow": (0.45, 1.4, 0.0),
            "RWrist": (0.9, 1.4, 0.25),
        }
        # When
        n = retarget_rules.plane_normal(positions, "RShoulder", "RElbow", "RWrist")
        # Then: 法線は ±y（屈曲軸）成分が支配的
        assert n is not None
        nx, ny, nz = _unit(n)
        assert abs(ny) > 0.95


class TestTwistAngleForAlignment:
    """ツイスト求解の数学的正当性の検証."""

    def test_already_aligned_gives_zero(self):
        # Given: 参照X軸が既に desired と一致
        t = retarget_rules.twist_angle_for_alignment((1, 0, 0), (0, 0, 1), (1, 0, 0), (1, 0, 0))
        # Then
        assert abs(t) < 1e-9

    def test_90deg_off_gives_quarter_turn_for_x_ref(self):
        # Given: wx=(1,0,0), wz=(0,0,1)、desired=(0,0,1)（参照X軸を wz に向けたい）
        t = retarget_rules.twist_angle_for_alignment((1, 0, 0), (0, 0, 1), (1, 0, 0), (0, 0, 1))
        # When: x' = cos t * wx - sin t * wz を desired=(0,0,1) に一致させる → t = -pi/2
        # Then
        assert abs(t + math.pi / 2) < 1e-9

    def test_z_ref_90deg(self):
        # Given: 参照Z軸を wx 方向に向けたい
        t = retarget_rules.twist_angle_for_alignment((1, 0, 0), (0, 0, 1), (0, 0, 1), (1, 0, 0))
        # Then: z' = sin t * wx + cos t * wz → t = +pi/2
        assert abs(t - math.pi / 2) < 1e-9

    def test_result_maximizes_dot(self):
        # Given: 任意の配置
        wx = _unit((0.3, 0.1, 0.95))
        wz = _unit((0.2, 0.97, -0.1))
        desired = _unit((0.5, 0.5, 0.7071))
        # When
        t = retarget_rules.twist_angle_for_alignment(wx, wz, (1, 0, 0), desired)
        # Then: 得られた t が近傍の ±0.1 rad より desired との内積を大きくする
        def dot(tt):
            xr = [math.cos(tt) * wx[i] - math.sin(tt) * wz[i] for i in range(3)]
            return sum(xr[i] * desired[i] for i in range(3))
        assert dot(t) >= dot(t + 0.1) - 1e-9
        assert dot(t) >= dot(t - 0.1) - 1e-9


class TestConstraintTable:
    """拘束テーブルの左右整合の検証."""

    def test_leg_constraints_share_x_reference(self):
        for bone in ("J_Bip_L_UpperLeg", "J_Bip_L_LowerLeg", "J_Bip_R_UpperLeg", "J_Bip_R_LowerLeg"):
            ref, sign = retarget_rules.LIMB_TWIST_CONSTRAINTS[bone]
            assert ref == (1.0, 0.0, 0.0), bone

    def test_arm_left_right_signs_are_mirrored(self):
        # VRoid の腕は左右で鏡像のレスト姿勢を持つため、符号は左右で逆でなければならない
        _, sign_l = retarget_rules.LIMB_TWIST_CONSTRAINTS["J_Bip_L_UpperArm"]
        _, sign_r = retarget_rules.LIMB_TWIST_CONSTRAINTS["J_Bip_R_UpperArm"]
        assert sign_l == -sign_r

    def test_all_eight_limb_bones_present(self):
        assert len(retarget_rules.LIMB_TWIST_CONSTRAINTS) == 8
