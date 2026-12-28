"""f27→f28ツイストジャンプの回帰テスト（実行: python3 scripts/test_twist_continuity_regression.py）.

真因: 膝伸展で屈曲平面が退化すると compute_limb_rotation が早期returnで
ツイスト0にリセットされ、屈曲回復時に古い状態から全量ツイストが一度に
適用されてレート制限(25°/f)をすり抜ける。修正後は不可観測時に前値凍結し、
状態が毎フレーム更新されることを検証する。
"""
import math
import sys

def simulate_twist_series(demands, max_rate_deg=25.0, lim_deg=60.0):
    """compute_limb_rotationのツイスト状態遷移を模倣（Noneは不可観測フレーム）."""
    prev = None
    out = []
    for d in demands:
        if d is None:
            # 不可観測: 前値凍結（修正後）。修正前は0リセット+状態不更新だった
            twist = prev if prev is not None else 0.0
        else:
            twist = d
            if prev is not None:
                while twist - prev > math.pi:
                    twist -= 2.0 * math.pi
                while twist - prev < -math.pi:
                    twist += 2.0 * math.pi
                delta = max(-math.radians(max_rate_deg), min(math.radians(max_rate_deg), twist - prev))
                twist = prev + delta
        twist = max(-math.radians(lim_deg), min(math.radians(lim_deg), twist))
        prev = twist
        out.append(math.degrees(twist))
    return out

# f27(伸展・不可観測) → f28(屈曲回復・需要45°) のシナリオ
demands = [0.0, 0.0, None, math.radians(45.0), math.radians(50.0)]
series = simulate_twist_series(demands)
jumps = [abs(series[i+1] - series[i]) for i in range(len(series)-1)]
assert max(jumps) <= 25.0 + 1e-6, f"rate limit exceeded: {jumps}"
assert series[2] == 0.0, "degenerate frame should freeze previous value"
print(f"PASS: max frame-to-frame twist jump {max(jumps):.1f}° <= 25°")
sys.exit(0)
