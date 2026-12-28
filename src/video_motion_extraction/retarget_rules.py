"""リターゲットで骨を合わせる向きの決め方（要件 20）.

Blender スクリプト（`blender_scripts/retarget_bvh_to_*.py`）から使う。bpy・mathutils に依存しない。
"""

from __future__ import annotations

import math
from typing import Mapping, Optional, Sequence, Tuple

# 首の骨を合わせる向き。上ほど優先する。
# Nose は首の付け根より前にあり、前を向いていても体幹より大きく前に倒れるので予備に回す
NECK_DIRECTION_JOINTS: Tuple[Tuple[str, str], ...] = (("Thorax", "Head"), ("Thorax", "Nose"))

_EPS = 1e-8


def _unit(start: Sequence[float], end: Sequence[float]) -> Optional[Tuple[float, float, float]]:
    d = [float(end[i]) - float(start[i]) for i in range(3)]
    length = math.sqrt(sum(v * v for v in d))
    if length <= _EPS:
        return None
    return (d[0] / length, d[1] / length, d[2] / length)


def neck_direction(positions: Mapping[str, Sequence[float]]) -> Optional[Tuple[float, float, float]]:
    """首の骨を合わせる向き.

    Args:
        positions: 関節名 → 長さ 3 の座標。

    Returns:
        Thorax → Head の単位ベクトル。Head が無い・Thorax と同じ位置なら Thorax → Nose。
        どちらも使えなければ None。
    """
    for start, end in NECK_DIRECTION_JOINTS:
        if start in positions and end in positions:
            d = _unit(positions[start], positions[end])
            if d is not None:
                return d
    return None

# 屈曲平面の法線でツイストを拘束する四肢ボーンの参照軸と符号（要件: 解剖学的な関節向き）。
# VRoid Studio 系 VRM のレスト姿勢の実測値に基づく:
#   脚（左右共通）: bone X = +lateral（膝の屈曲軸は内外側方向）
#   腕（左右で鏡像）: bone Z = +up
# 位置データから測った屈曲平面の法線 n = (子-親) × (孫-子) に対し、
# ボーンの参照軸が sign * n と一致するようボーン軸まわりのツイストを決める。
LIMB_TWIST_CONSTRAINTS = {
    "J_Bip_L_UpperLeg": ((1.0, 0.0, 0.0), +1.0),
    "J_Bip_L_LowerLeg": ((1.0, 0.0, 0.0), +1.0),
    "J_Bip_R_UpperLeg": ((1.0, 0.0, 0.0), +1.0),
    "J_Bip_R_LowerLeg": ((1.0, 0.0, 0.0), +1.0),
    "J_Bip_L_UpperArm": ((0.0, 0.0, 1.0), -1.0),
    "J_Bip_L_LowerArm": ((0.0, 0.0, 1.0), -1.0),
    "J_Bip_R_UpperArm": ((0.0, 0.0, 1.0), +1.0),
    "J_Bip_R_LowerArm": ((0.0, 0.0, 1.0), +1.0),
}

# 屈曲がこの角度（度数法）未満なら平面法線はノイズに支配されるため拘束しない
MIN_FLEXION_DEG_FOR_PLANE = 5.0


def _sub(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, float]:
    return (float(a[0]) - float(b[0]), float(a[1]) - float(b[1]), float(a[2]) - float(b[2]))


def _cross(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(v: Sequence[float]) -> float:
    return math.sqrt(sum(float(x) * float(x) for x in v))


def plane_normal(
    positions: Mapping[str, Sequence[float]],
    parent: str,
    child: str,
    grandchild: str,
) -> Optional[Tuple[float, float, float]]:
    """屈曲平面の法線 n = (子-親) × (孫-子).

    膝は後方へ、肘は前方へ屈曲する人体では、この法線は屈曲軸（膝なら内外側軸）を向く。
    四肢がほぼ伸展している（屈曲が MIN_FLEXION_DEG_FOR_PLANE 未満）ときは法線が
    ノイズに支配されるため None を返す。

    Args:
        positions: 関節名 → 長さ 3 の座標。
        parent: 近位側の関節名（例: LShoulder, LHip）。
        child: 屈曲する関節名（例: LElbow, LKnee）。
        grandchild: 遠位側の関節名（例: LWrist, LFoot）。

    Returns:
        正規化されていない法線ベクトル。関節が欠けている・一直線・退化しているときは None。
    """
    if not all(k in positions for k in (parent, child, grandchild)):
        return None
    upper = _sub(positions[child], positions[parent])
    lower = _sub(positions[grandchild], positions[child])
    lu = _norm(upper)
    ll = _norm(lower)
    if lu <= _EPS or ll <= _EPS:
        return None
    n = _cross(upper, lower)
    sin_angle = _norm(n) / (lu * ll)
    if sin_angle < math.sin(math.radians(MIN_FLEXION_DEG_FOR_PLANE)):
        return None
    return n


def twist_angle_for_alignment(
    wx: Sequence[float],
    wz: Sequence[float],
    ref_axis: Sequence[float],
    desired: Sequence[float],
) -> float:
    """ボーン軸まわりのツイスト角を求める（純粋計算、bpy 非依存）.

    方向整合済みの回転 R0 の世界参照系で、ボーンの参照軸が desired に最も一致する
    ボーンY軸まわりのツイスト角 t を返す。方向整合（bone Y の向き）は変わらない。

    Args:
        wx: R0 をローカルX軸に適用した世界方向（ボーン軸に垂直）。
        wz: R0 をローカルZ軸に適用した世界方向（同上）。
        ref_axis: 拘束する参照のローカル軸。(1,0,0) か (0,0,1)。
        desired: 参照軸を一致させたい世界方向（正規化済みであること）。

    Returns:
        ツイスト角（ラジアン）。q_final = q_base @ Quaternion((0,1,0), t) として使う。
    """
    a = sum(float(desired[i]) * float(wx[i]) for i in range(3))
    b = sum(float(desired[i]) * float(wz[i]) for i in range(3))
    if tuple(float(x) for x in ref_axis) == (1.0, 0.0, 0.0):
        # x' = cos t * wx - sin t * wz を desired に最大化: t = atan2(-b, a)
        return math.atan2(-b, a)
    # z' = sin t * wx + cos t * wz を desired に最大化: t = atan2(a, b)
    return math.atan2(a, b)
