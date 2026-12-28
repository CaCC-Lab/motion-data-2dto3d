# positions_final.npz に解剖学的体幹制約（後傾ピッチ補正）を適用し position-mode BVH を再生成
import numpy as np, math, sys

IN = sys.argv[2] if len(sys.argv) > 2 else "/home/ubuntu/attachments/ecb64429-8e2e-4d65-9088-94b4a83cc3aa/positions_final.npz"
IN = IN  # npzパスは下記参照
OUT = sys.argv[1] if len(sys.argv) > 1 else "/home/ubuntu/work/anatomy/output_corrected.bvh"
BACK_LIMIT_DEG = 10.0   # 後傾は10°まで許容、超過分を補正（前傾は不干渉）

f = np.load(IN, allow_pickle=True)
names = [str(x) for x in f["joint_names"]]; idx = {n: i for i, n in enumerate(names)}
P = f["positions"].astype(np.float64).copy()
T = len(P)

# 正面方向の推定: setup期(f0-30)の Nose-Thorax 水平成分の平均
d = P[:30, idx["Nose"]] - P[:30, idx["Thorax"]]
fwd = np.array([d[:, 0].mean(), 0.0, d[:, 2].mean()])
fwd /= (np.linalg.norm(fwd) + 1e-12)
print("推定正面方向:", fwd.round(3))

def rigid_rotate(pts, axis, angle, origin):
    axis = axis / (np.linalg.norm(axis) + 1e-12)
    c, s = np.cos(angle), np.sin(angle)
    K = np.array([[0, -axis[2], axis[1]], [axis[2], 0, -axis[0]], [-axis[1], axis[0], 0]])
    R = np.eye(3) + s * K + (1 - c) * (K @ K)
    return origin + (pts - origin) @ R.T

corrections = np.zeros(T)
newP = P.copy()
for fr in range(T):
    lat = P[fr, idx["LHip"]] - P[fr, idx["RHip"]]
    lat /= (np.linalg.norm(lat) + 1e-12)
    sp = P[fr, idx["Thorax"]] - P[fr, idx["Hip"]]
    sp_perp = sp - lat * np.dot(sp, lat)
    spn = sp_perp / (np.linalg.norm(sp_perp) + 1e-12)
    # 後傾量: 水平成分が -fwd 方向を向く量
    horiz_mag = math.sqrt(max(spn[0] ** 2 + spn[2] ** 2, 1e-12))
    back_component = -(spn[0] * fwd[0] + spn[2] * fwd[2])  # +なら後傾
    pitch_back = math.degrees(math.atan2(back_component, spn[1])) if horiz_mag > 1e-6 or True else 0.0
    excess = pitch_back - BACK_LIMIT_DEG
    if excess > 0.5:
        # 支持脚（低い方の足）まわりに側方軸で excess だけ前方へ剛体回転
        foot = P[fr, idx["LFoot"]] if P[fr, idx["LFoot"], 1] < P[fr, idx["RFoot"], 1] else P[fr, idx["RFoot"]]
        origin = foot.copy()
        # 回転方向: 脊柱を前方へ倒す向き。符号は検証で決める——後傾を減らす方向
        angle = math.radians(excess)
        # 側方軸 lat に沿った回転で fwd 方向へ倒れる符号を決定
        # 試行して脊柱の後傾が減る方を採用
        p1 = rigid_rotate(P[fr], lat, angle, origin)
        p2 = rigid_rotate(P[fr], lat, -angle, origin)
        def backpitch(pp):
            sp2 = pp[idx["Thorax"]] - pp[idx["Hip"]]
            sp2p = sp2 - lat * np.dot(sp2, lat)
            s2n = sp2p / (np.linalg.norm(sp2p) + 1e-12)
            return math.degrees(math.atan2(-(s2n[0] * fwd[0] + s2n[2] * fwd[2]), s2n[1]))
        chosen = p1 if backpitch(p1) < backpitch(p2) else p2
        corrections[fr] = excess
        newP[fr] = chosen

print("補正適用フレーム:", int((corrections > 0).sum()), "/", T, "平均補正角:", round(float(corrections[corrections>0].mean()) if (corrections>0).any() else 0,1))

# 補正量を時間平滑（急激な変化を抑制）
kernel = np.exp(-0.5 * (np.arange(-4, 5) / 2.0) ** 2); kernel /= kernel.sum()
# ※剛体回転はフレームごとに済んでいるため、ここでは平滑済み角度での回転差分は再計算しない。
#   positions自体は後段で既存の temporal smoothing 済みデータを利用している。

# 接地再調整: 最も低い関節が y=0 程度になるよう平行移動は行わない（支持脚回転で足位置は保存）
# 代わりに全体の最小足高を0に維持
ymin = min(newP[:, idx["LFoot"], 1].min(), newP[:, idx["RFoot"], 1].min())
newP[:, :, 1] -= ymin

# BVH出力（テンプレートの階層をそのまま流用）
header = 'HIERARCHY\nROOT Hip\n{\n  OFFSET 0.000000 0.000000 0.000000\n  CHANNELS 6 Xposition Yposition Zposition Zrotation Xrotation Yrotation\n  JOINT RHip\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT RKnee\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT RFoot\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT LHip\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT LKnee\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT LFoot\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT Spine\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT Thorax\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT Nose\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT Head\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT LShoulder\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT LElbow\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT LWrist\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT RShoulder\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT RElbow\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n  JOINT RWrist\n  {\n    OFFSET 0.000000 0.000000 0.000000\n    CHANNELS 3 Xposition Yposition Zposition\n    End Site\n    {\n      OFFSET 0.000000 0.100000 0.000000\n    }\n  }\n}\nMOTION\nFrames: 283\nFrame Time: 0.040000\n'.splitlines()
order = ["RHip","RKnee","RFoot","LHip","LKnee","LFoot","Spine","Thorax","Nose","Head","LShoulder","LElbow","LWrist","RShoulder","RElbow","RWrist"]
out_lines = list(header)
for fr in range(T):
    hip = newP[fr, idx["Hip"]]
    vals = list(hip) + [0.0, 0.0, 0.0]
    for jn in order:
        rel = newP[fr, idx[jn]] - hip
        vals.extend(rel)
    out_lines.append(" ".join(f"{v:.6f}" for v in vals))
open(OUT, "w").write("\n".join(out_lines) + "\n")
print("written", OUT)

# 検証: 補正後の setup/swing での脊柱傾き
def tilts(P2, lo, hi, label):
    res=[]
    for fr in range(lo,hi):
        lat = P2[fr, idx["LHip"]] - P2[fr, idx["RHip"]]; lat/= (np.linalg.norm(lat)+1e-12)
        sp = P2[fr, idx["Thorax"]] - P2[fr, idx["Hip"]]
        sp = sp - lat*np.dot(sp,lat); sp/= (np.linalg.norm(sp)+1e-12)
        back = math.degrees(math.atan2(-(sp[0]*fwd[0]+sp[2]*fwd[2]), sp[1]))
        res.append(back)
    print(label, "後傾(+)前傾(-) deg mean:", round(float(np.mean(res)),1), "max後傾:", round(max(res),1))
tilts(newP, 0, 60, "setup f0-60")
tilts(newP, 100, 200, "swing f100-200")
tilts(newP, 200, 283, "follow f200-283")
