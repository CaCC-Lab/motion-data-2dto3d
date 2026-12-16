"""リターゲットの末尾フレームと骨の向き（要件 20）.

Blender スクリプト（`blender_scripts/retarget_bvh_to_*.py`）から使う。bpy・mathutils に依存しない。
"""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Mapping, Optional, Sequence, Tuple

# 首の骨を合わせる向き。上ほど優先する。
# Nose は首の付け根より前にあり、前を向いていても体幹より大きく前に倒れるので予備に回す
NECK_DIRECTION_JOINTS: Tuple[Tuple[str, str], ...] = (("Thorax", "Head"), ("Thorax", "Nose"))

_EPS = 1e-8


def bvh_frame_end(path: str, start: float, end: float, intervals: int, scene_fps: int) -> int:
    """元の Frame Time が整数 FPS の丸め値に一致する場合のみ末尾を換算する。"""
    if intervals <= 0 or end <= start:
        return int(end)

    # 単精度のキー座標では区別できない時刻を BVH ヘッダーで照合する。
    with open(path, encoding="utf-8", errors="replace") as bvh:
        for line in bvh:
            fields = line.lower().split()
            if len(fields) != 3 or fields[:2] != ["frame", "time:"]:
                continue
            try:
                frame_time = Decimal(fields[2])
            except InvalidOperation:
                break
            if not frame_time.is_finite() or frame_time <= 0:
                break
            source_fps = round(1 / frame_time)
            digits = max(6, -frame_time.normalize().as_tuple().exponent)
            # Converter3D と同じ浮動小数点の逆数を丸める（640 fps → 0.001563）。
            if source_fps > 0 and frame_time == Decimal(str(round(1.0 / source_fps, digits))):
                return int(start) + intervals * scene_fps // source_fps
            break
    return int(end)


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
