"""BVH→VRMリターゲティング + アニメーションGLB/Blendエクスポート.

Usage:
    blender --background --python retarget_bvh_to_vrm.py -- \
        --bvh motion.bvh --vrm model.vrm \
        --output-glb animation.glb --output-blend animation.blend

v7.4リターゲティング:
- Hips回転: 3軸（lateral/up/forward）からbone座標系に正しくマッピング
  - bone Y = spine方向（up）、bone X = lateral、bone Z = forward
  - rest行列の逆でローカル変換
- Hips位置: armature.location に差分（BVH Hip - VRM Hips レスト位置）
- Spine/Chest/UpperChest: hip→shoulder間のtwistをローカルY軸回転で分配
- 四肢: compute_limb_rotation（parent_posed @ rest_offset逆 → rotation_difference）
- 処理順序: Hips → Spine chain → Neck → Shoulder → UpperArm → LowerArm
- 各レベル間でdepsgraph更新
- VRoid Studio 以外の VRM: 読み込み直後に humanoid に従って骨名を J_Bip_* へ付け替える（要件 19）
"""

import argparse
import math
import importlib.util
import sys
from pathlib import Path

import bpy
from mathutils import Matrix, Quaternion, Vector


def _load_src_module(name: str):
    """src/video_motion_extraction/<name>.py をファイルから直接読み込む.

    パッケージの __init__ は torch などを読み込むので、Blender の Python には持ち込まない。
    """
    path = Path(__file__).resolve().parent.parent / "src" / "video_motion_extraction" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


vrm_bone_map = _load_src_module("vrm_bone_map")
retarget_rules = _load_src_module("retarget_rules")
sys.path.insert(0, str(Path(__file__).resolve().parent))  # blender_scripts/ をimportパスへ
import deformation_hooks  # noqa: E402


def parse_args():
    argv = sys.argv
    if "--" in argv:
        argv = argv[argv.index("--") + 1:]
    else:
        argv = []
    parser = argparse.ArgumentParser()
    parser.add_argument("--bvh", required=True, help="BVHファイルパス")
    parser.add_argument("--vrm", required=True, help="VRMファイルパス")
    parser.add_argument("--output-glb", default="", help="アニメーションGLB出力パス")
    parser.add_argument("--output-blend", default="", help="Blendファイル出力パス")
    parser.add_argument(
        "--deformation-hooks",
        default="vroid_cloth_shoulder",
        help="実行時非破壊デフォメーションフック（カンマ区切り、noneで無効）",
    )
    return parser.parse_args(argv)


def clear_scene():
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()


def import_bvh(path: str):
    scene = bpy.context.scene
    scene.render.fps = 25
    scene.render.fps_base = 1.0
    bpy.ops.import_anim.bvh(filepath=path, use_fps_scale=False)
    for obj in bpy.context.scene.objects:
        if obj.type == "ARMATURE" and "bvh" in obj.name.lower():
            return obj
    armatures = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    if armatures:
        return armatures[-1]
    raise RuntimeError("BVH Armature not found")


def import_vrm(path: str):
    if path.endswith(".vrm"):
        try:
            bpy.ops.import_scene.vrm(filepath=path)
        except Exception:
            bpy.ops.import_scene.gltf(filepath=path)
    else:
        bpy.ops.import_scene.gltf(filepath=path)

    for obj in bpy.context.scene.objects:
        if obj.type == "ARMATURE" and "bvh" not in obj.name.lower():
            return obj
    armatures = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    if len(armatures) >= 2:
        return armatures[-1]
    raise RuntimeError("VRM Armature not found")


def humanoid_from_vrm(vrm_arm, path: str) -> dict:
    """humanoid 名 → Blender の骨名.

    VRM アドオンで読み込んだときは、アドオンがノードと骨を対応させた結果を使う。
    それ以外は VRM ファイルの JSON から読む。
    """
    ext = getattr(vrm_arm.data, "vrm_addon_extension", None)
    if ext is not None:
        if ext.spec_version == "1.0":
            human_bones = ext.vrm1.humanoid.human_bones
            found = {
                h: getattr(human_bones, vrm_bone_map.snake_name(h)).node.bone_name
                for h in vrm_bone_map.USED_BONES
            }
        else:
            found = {b.bone: b.node.bone_name for b in ext.vrm0.humanoid.human_bones}
        found = {h: name for h, name in found.items() if name}
        if found:
            return found
    return vrm_bone_map.humanoid_bones(vrm_bone_map.read_gltf_json(Path(path)))


def normalize_bone_names(vrm_arm, path: str) -> None:
    """骨名を humanoid に従って VRoid 式（J_Bip_*）へ付け替える. VRM ファイルは書き換えない."""
    expected = [vrm_bone_map.jbip_name(h) for h in vrm_bone_map.USED_BONES if h != "upperChest"]
    if all(vrm_arm.data.bones.get(name) is not None for name in expected):
        print("  Bone rename: already VRoid Studio names, nothing to do")
        return
    try:
        humanoid = humanoid_from_vrm(vrm_arm, path)
    except ValueError as exc:
        # VRM 拡張の無い GLB など。改修前と同じく、付け替えずに先へ進む
        print(f"  Bone rename: skipped ({exc})")
        return
    renames = {
        old: new
        for old, new in vrm_bone_map.rename_map(humanoid).items()
        if vrm_arm.data.bones.get(old) is not None
    }
    steps, moved = vrm_bone_map.plan_renames(renames, [b.name for b in vrm_arm.data.bones])
    for old, new in steps:
        vrm_arm.data.bones[old].name = new  # Blender が頂点グループ名も合わせて付け替える
        if vrm_arm.data.bones.get(new) is None:
            raise RuntimeError(
                f"what: bone rename {old} -> {new} failed / why: Blender gave the bone another name "
                "/ how: check for a bone already using that name and report it with the VRM file"
            )
    for old, alt in moved:
        print(f"  Bone rename: non-humanoid bone {old} moved to {alt}")
    missing = [
        vrm_bone_map.jbip_name(h)
        for h in vrm_bone_map.USED_BONES
        if vrm_arm.data.bones.get(vrm_bone_map.jbip_name(h)) is None
    ]
    print(f"  Bone rename: {len(renames)} renamed; missing: {missing or 'none'}")


def get_bvh_positions(bvh_arm, frame: int):
    bpy.context.scene.frame_set(frame)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    bvh_eval = bvh_arm.evaluated_get(depsgraph)
    positions = {}
    for pbone in bvh_eval.pose.bones:
        positions[pbone.name] = (bvh_arm.matrix_world @ pbone.head).copy()
    return positions


def direction(positions, from_j, to_j):
    if from_j not in positions or to_j not in positions:
        return None
    d = positions[to_j] - positions[from_j]
    return d.normalized() if d.length > 1e-8 else None


def update_pose():
    bpy.context.view_layer.update()


def set_bone_rot(vrm_arm, bone_name, quat, frame):
    bone = vrm_arm.pose.bones.get(bone_name)
    if bone:
        bone.rotation_quaternion = quat
        bone.keyframe_insert(data_path="rotation_quaternion", frame=frame)


def compute_limb_rotation(vrm_arm, bone_name, target_world_dir, plane_normal_world=None, prev_twist=None):
    """四肢ボーンのローカル回転を計算.

    parent_posed @ rest_offset の逆で方向をローカル変換し、
    (0,1,0).rotation_difference で方向の回転を求める。
    診断でdot=1.0000を確認済みの手法。

    plane_normal_world を渡した場合は、屈曲平面の法線（位置データ由来）を使って
    ボーンY軸まわりのツイストを解剖学的に拘束する。四肢がほぼ伸展して法線が
    不安定なときは方向のみの回転に退避する。
    """
    pbone = vrm_arm.pose.bones.get(bone_name)
    if not pbone:
        return Quaternion()

    # 親のposed world matrix
    if pbone.parent:
        parent_world = vrm_arm.matrix_world @ pbone.parent.matrix
    else:
        parent_world = vrm_arm.matrix_world

    # ボーンのレスト相対行列（親からの相対）
    if pbone.bone.parent:
        rest_offset = pbone.bone.parent.matrix_local.inverted() @ pbone.bone.matrix_local
    else:
        rest_offset = pbone.bone.matrix_local

    # ローカル回転なしでのボーンのワールド行列
    M = parent_world @ rest_offset

    # ターゲット方向をボーンのローカル空間に変換
    local_target = M.to_3x3().inverted() @ target_world_dir

    # 子関節の位置で回転を完全に決定する。
    # このリグでは四肢ボーンのレスト方向が実際の肢方向と大きくずれており
    # （上腕に対し前腕のレストオフセットはほぼ垂直、大腿骨は上向き）、
    # 骨Y軸の方向整合だけではツイスト自由度に子関節位置が露出して
    # 膝・肘が非解剖学的な位置に飛ぶ。子ボーンのレストオフセット方向を
    # ターゲットの関節方向へ一致させることで、子関節位置を位置的に正しく再構成し、
    # 残るツイスト自由度（ターゲット軸まわり）のみを屈曲平面で拘束する。
    # 主骨格の子ボーンを選ぶ（J_Sec_* のスカート等の二次ボーンを除外）
    child = next(
        (c for c in pbone.bone.children if c.name.startswith("J_Bip")),
        None,
    )
    if child is not None:
        rest_child_off = child.head_local - pbone.bone.head_local
        c_local = pbone.bone.matrix_local.to_3x3().inverted() @ rest_child_off
        if c_local.length > 1e-8:
            c_local.normalize()
        else:
            c_local = Vector((0, 1, 0))
    else:
        c_local = Vector((0, 1, 0))

    # ボーンのローカル子オフセット方向からターゲットへの回転
    q_base = c_local.rotation_difference(local_target)

    constraint = retarget_rules.LIMB_TWIST_CONSTRAINTS.get(bone_name)
    degenerate = constraint is None or plane_normal_world is None or plane_normal_world.length < 1e-6
    if degenerate:
        # ツイスト不可観測（膝/肘の伸展で屈曲平面が退化）でも、ゼロへ
        # リセットせず前フレームのツイストを凍結して使う。
        # 早期returnでツイスト0に戻すと、屈曲が回復したフレームで
        # 古い状態から全量のツイストが一度に適用され、レート制限を
        # すり抜けた大ジャンプが発生する（f27→f28で46°実測）。
        frozen = 0.0
        if prev_twist is not None and bone_name in prev_twist:
            frozen = prev_twist[bone_name]
        if prev_twist is not None:
            prev_twist[bone_name] = frozen
        if abs(frozen) < 1e-9:
            return q_base
        return q_base @ Quaternion(c_local, frozen)

    # ツイスト補正: q = q_base @ rot(c_local, t) は子オフセットの方向整合を保ったまま
    # ターゲット軸まわりにメッシュを回す。参照軸の世界像を平面法線に最も近づける
    # 角度 t を、ターゲット軸に垂直な平面への射影で解析的に求める。
    ref_local_tuple, sign = constraint
    desired = plane_normal_world.normalized() * sign

    axis = target_world_dir.normalized()
    R0 = M.to_3x3() @ q_base.to_matrix()
    ref0 = R0 @ Vector(ref_local_tuple)
    # 射影（ツイスト軸に垂直な成分）
    pr = ref0 - axis * ref0.dot(axis)
    pd = desired - axis * desired.dot(axis)
    if pr.length < 1e-6 or pd.length < 1e-6:
        return q_base
    pr.normalize()
    pd.normalize()
    cos_t = max(-1.0, min(1.0, pr.dot(pd)))
    sin_t = pr.cross(pd).dot(axis)
    twist = math.atan2(sin_t, cos_t)

    # ツイストの再設計: 位置データはボーン軸まわりのツイストを原理的に観測できない
    # （関節位置はツイスト非依存）。平面法線による要求は肩回り込み局面で±130-170°と
    # 人間の可動域を大きく超え、法線の符号反転でフレーム間±360°級に跳ぶ（実測）。
    # そこで観測不能な自由度として以下を適用する:
    #   1. 連続アンラップ: 前フレームとの差が最小となる±2π同値を選ぶ
    #   2. レート制限: 生理的な最大角速度(25°/frame@25fps=625°/s)を超える変化を追従しない
    #   3. 解剖学的可動域クランプ（腕±85°・脚±60°）
    # これにより法線ノイズへの過追従（スキニング崩壊の主因）を除去しつつ、
    # 可動域内の真のねじり変化には追随する。方向忠実度はツイスト非依存で不変。
    if prev_twist is not None and bone_name in prev_twist:
        p = prev_twist[bone_name]
        while twist - p > math.pi:
            twist -= 2.0 * math.pi
        while twist - p < -math.pi:
            twist += 2.0 * math.pi
        max_rate = math.radians(25.0)
        delta = max(-max_rate, min(max_rate, twist - p))
        twist = p + delta
    raw_twist = twist

    if "UpperArm" in bone_name:
        # 上腕ツイストは位置データから観測不能で、平面法線推定は肩回り込み局面で
        # ±130-170°の非解剖学的値を要求し肩口スキニングを崩壊させる。
        # ツイストゼロとの視覚比較で肩口の裂けが明確に減ることを確認済みのため、
        # 生理的な追随を残しつつ±25°に制限する（観測不能自由度の最小化解）。
        lim = math.radians(25.0)
    elif "LowerArm" in bone_name:
        lim = math.radians(85.0)
    elif "UpperLeg" in bone_name or "LowerLeg" in bone_name:
        lim = math.radians(60.0)
    else:
        lim = None
    if lim is not None:
        twist = max(-lim, min(lim, twist))

    if prev_twist is not None:
        # 連続性はクランプ前の生ツイストで追跡する。
        # クランプ後の値で追跡すると、クランプ境界での符号反転ノイズが
        # 不正な±2π同値を選びレート制限をすり抜ける（f27→f28で46°ジャンプ実測）。
        prev_twist[bone_name] = raw_twist

    return q_base @ Quaternion(c_local, twist)


def plane_normal(pos, parent_j, child_j, grandchild_j):
    """屈曲平面の法線 n = (子-親) × (孫-子). 四肢が伸展気味で不安定なときは None."""
    if not all(k in pos for k in (parent_j, child_j, grandchild_j)):
        return None
    upper = pos[child_j] - pos[parent_j]
    lower = pos[grandchild_j] - pos[child_j]
    n = upper.cross(lower)
    # 屈曲が浅い（ほぼ一直線）ときは法線がノイズに支配されるため使わない
    lu = upper.length
    ll = lower.length
    if lu < 1e-8 or ll < 1e-8:
        return None
    sin_angle = n.length / (lu * ll)
    if sin_angle < 0.087:  # sin(5°): 屈曲5°未満では拘束しない
        return None
    return n


def compute_hips_rotation(vrm_arm, pos):
    """Hipsボーンの完全回転（方向+ツイスト）を計算.

    BVHの骨盤フレーム（lateral/up/forward）からボーンのローカル回転を求める。
    bone Y = spine方向(up)、bone X = lateral方向にマッピング。
    """
    if not all(k in pos for k in ("Hip", "LHip", "RHip", "Thorax")):
        return Quaternion()

    # 骨盤の3軸を構築
    lateral = (pos["LHip"] - pos["RHip"]).normalized()
    spine_up = (pos["Thorax"] - pos["Hip"]).normalized()
    forward = lateral.cross(spine_up).normalized()
    # 直交化
    spine_up = forward.cross(lateral).normalized()

    # ボーン座標系にマッピング: bone Y = up, bone Z = forward, bone X = lateral
    # Matrix columns = [bone_X_world, bone_Y_world, bone_Z_world]
    bone_x = lateral
    bone_y = spine_up
    bone_z = forward
    desired_world = Matrix((bone_x, bone_y, bone_z)).transposed()
    desired_world_q = desired_world.to_quaternion()

    # ボーンのレスト行列からローカル回転に変換（compute_limb_rotationと同じ手法）
    pbone = vrm_arm.pose.bones.get("J_Bip_C_Hips")
    if not pbone:
        return Quaternion()

    if pbone.parent:
        parent_world = vrm_arm.matrix_world @ pbone.parent.matrix
    else:
        parent_world = vrm_arm.matrix_world

    if pbone.bone.parent:
        rest_offset = pbone.bone.parent.matrix_local.inverted() @ pbone.bone.matrix_local
    else:
        rest_offset = pbone.bone.matrix_local

    M = parent_world @ rest_offset
    M_q = M.to_3x3().to_quaternion()

    return M_q.inverted() @ desired_world_q


def compute_spine_twist(pos):
    """Hip lateralとShoulder lateral間のtwist角度を計算.

    spine方向に垂直な平面に射影してtwist角度を求める。
    """
    if not all(k in pos for k in ("Hip", "Thorax", "LHip", "RHip", "LShoulder", "RShoulder")):
        return 0.0

    hip_lateral = (pos["LHip"] - pos["RHip"]).normalized()
    shoulder_lateral = (pos["LShoulder"] - pos["RShoulder"]).normalized()
    spine_dir = (pos["Thorax"] - pos["Hip"])
    if spine_dir.length < 1e-8:
        return 0.0
    spine_dir.normalize()

    # spine方向に垂直な平面に射影
    hip_proj = hip_lateral - hip_lateral.dot(spine_dir) * spine_dir
    sho_proj = shoulder_lateral - shoulder_lateral.dot(spine_dir) * spine_dir

    if hip_proj.length < 1e-6 or sho_proj.length < 1e-6:
        return 0.0

    hip_proj.normalize()
    sho_proj.normalize()

    twist_angle = hip_proj.angle(sho_proj, 0)
    cross = hip_proj.cross(sho_proj)
    if cross.dot(spine_dir) < 0:
        twist_angle = -twist_angle

    return twist_angle



def measure_rest_face_direction(vrm_path=None):
    """レスト姿勢の顔方向を返す.

    メッシュ頂点計測は髪の影響で不安定なため、VRM仕様バージョンで決定する。
    独立計測（QA7）で確認: VRM 0.x系はBlenderワールド+Y、VRM 1.0（VRMC_vrm）は
    -Yがレスト顔方向。glTF/VRMの座標規約とインポートの軸変換に由来する。
    """
    face = Vector((0, 1, 0))
    try:
        if vrm_path:
            head = open(vrm_path, "rb").read(300000)
            if b"VRMC_vrm" in head:
                face = Vector((0, -1, 0))
    except Exception:
        pass
    print(f"  Rest face: {'+Y' if face.y > 0 else '-Y'} (from {vrm_path})")
    return face

def compute_face_rotation(vrm_arm, face_world_dir, rest_face=None):
    """頭部ボーンの回転を、データの顔方向(Head→Nose)に整合させる。

    レスト姿勢で顔はワールド+Yを向く(メッシュ4方向レンダリングで実測確認)。
    従来は頭部ボーンをidentity固定としており、前傾時に顔が解剖学と無関係な
    方向へ固定され「顔上向き」に見えた。BVH位置データの鼻位置で顔方向を
    データ駆動にする。
    """
    pbone = vrm_arm.pose.bones.get("J_Bip_C_Head")
    if not pbone or face_world_dir is None or face_world_dir.length < 1e-8:
        return Quaternion()
    if pbone.parent:
        parent_world = vrm_arm.matrix_world @ pbone.parent.matrix
    else:
        parent_world = vrm_arm.matrix_world
    rest_offset = pbone.bone.parent.matrix_local.inverted() @ pbone.bone.matrix_local
    M = parent_world @ rest_offset
    local_target = M.to_3x3().inverted() @ face_world_dir
    if local_target.length < 1e-8:
        return Quaternion()
    if rest_face is None:
        rest_face = Vector((0, 1, 0))
    face_arm = vrm_arm.matrix_world.to_3x3().inverted() @ rest_face
    f_local = pbone.bone.matrix_local.to_3x3().inverted() @ face_arm
    if f_local.length < 1e-8:
        return Quaternion()
    f_local.normalize()
    return f_local.rotation_difference(local_target)


def retarget_frame(bvh_arm, vrm_arm, hips_rest_pos, frame: int, hip_scale: float = 1.0, rest_face=None, twist_state=None, foot_contact_state=None):
    """1フレーム分のリターゲティング."""
    pos = get_bvh_positions(bvh_arm, frame)

    # === Level 0: Hips（回転 + 位置） ===
    hips_rot = compute_hips_rotation(vrm_arm, pos)
    set_bone_rot(vrm_arm, "J_Bip_C_Hips", hips_rot, frame)

    # Hips位置: BVH位置 - VRMレスト位置 = 差分
    if "Hip" in pos:
        delta = pos["Hip"] * hip_scale - hips_rest_pos
        # 接地補正（簡易フットコンタクトIK）:
        # データ上の低い方の足が接地帯（クリップ最小高さ+6cm以内）にあるとき、
        # アバターの足関節ボーン高さがレスト足首高さに一致するようHipsの垂直を調整する。
        # 方向ベースリターゲットでは股関節絶対高と脚長の不整合で足底が常時浮遊するため、
        # 接地局面に限りアンカー脚を床へ一致させる標準的なフットコンタクト処理。
        if foot_contact_state is not None and "LFoot" in pos and "RFoot" in pos:
            cflags = foot_contact_state.get("contact", {}).get(frame, {})
            contact_side = None
            if cflags.get("l") and cflags.get("r"):
                contact_side = "l" if pos["LFoot"].z <= pos["RFoot"].z else "r"
            elif cflags.get("l"):
                contact_side = "l"
            elif cflags.get("r"):
                contact_side = "r"
            if contact_side is not None:
                bone = "J_Bip_L_Foot" if contact_side == "l" else "J_Bip_R_Foot"
                delta0 = delta.copy()
                vrm_arm.location = delta0
                update_pose()
                ank_pos = vrm_arm.matrix_world @ vrm_arm.pose.bones[bone].head
                ankle = foot_contact_state["rest_ankle_z"]
                err = ank_pos.z - (ankle + 0.055)
                # 過補正を防ぐため補正量は上下限で制限し、跳躍を避けて滑らかに
                corr = max(-0.25, min(0.25, err))
                delta.z -= corr
                # 足ごとの接地遷移でアンカーをリセットする。
                # 左右の踏み替えで非接地期間を挟まない場合、以前の固定点が
                # 残り続けて大きな水平補正（スパイク）を生むため、各足が
                # 非接地→接地へ遷移した時点で必ずアンカーを張り直す。
                prev_c = foot_contact_state.get("contact", {}).get(frame - 1, {})
                for side in ("l", "r"):
                    if cflags.get(side) and not prev_c.get(side):
                        foot_contact_state["anchors"].pop(side, None)
                # 水平ピン留め（foot sliding対策）:
                # 接地開始時の足首XYをアンカーとし、接地中はアンカーからの
                # ずれ分だけHips水平を戻す。補正は±20cmに制限。
                anchors = foot_contact_state["anchors"]
                smooth = foot_contact_state.setdefault("xy_smooth", {"x": 0.0, "y": 0.0})
                if contact_side not in anchors:
                    anchors[contact_side] = (ank_pos.x, ank_pos.y)
                    tx = ty = 0.0
                else:
                    ax, ay = anchors[contact_side]
                    tx = max(-0.20, min(0.20, ank_pos.x - ax))
                    ty = max(-0.20, min(0.20, ank_pos.y - ay))
                # 接地開始・離地遷移でのXY補正ステップが滑りスパイク
                # （Bで20cm級実測）を生むため、目標補正量を時系列ローパス
                # （前フレーム70% + 新規30%）で平滑化しクロスフェード相当とする。
                smooth["x"] = 0.7 * smooth["x"] + 0.3 * tx
                smooth["y"] = 0.7 * smooth["y"] + 0.3 * ty
                delta.x -= smooth["x"]
                delta.y -= smooth["y"]
            else:
                # 非接地: アンカーを解除し、平滑補正もゼロへ減衰させる
                foot_contact_state["anchors"].pop("l", None)
                foot_contact_state["anchors"].pop("r", None)
                smooth = foot_contact_state.setdefault("xy_smooth", {"x": 0.0, "y": 0.0})
                smooth["x"] *= 0.7
                smooth["y"] *= 0.7
                delta.x -= smooth["x"]
                delta.y -= smooth["y"]
        vrm_arm.location = delta
        vrm_arm.keyframe_insert(data_path="location", frame=frame)

    update_pose()

    # === Level 1: Spine/Chest/UpperChest ===
    # Spine方向（Hip→Thorax）を子関節位置で決定する方向整合で適用する。
    # これまではtwistのみを分配し脊柱の屈曲方向はHips回転任せだったため、
    # 大ツイスト局面（セットアップ・疾走）で脊柱方向が最大33°乖離していた。
    spine_dir = direction(pos, "Hip", "Thorax")
    spine_dir_rot = Quaternion()
    if spine_dir is not None:
        spine_dir_rot = compute_limb_rotation(vrm_arm, "J_Bip_C_Spine", spine_dir)

    # hip→shoulder間のtwistをローカルY軸回りで分配（Spineは方向回転と合成）
    twist_angle = compute_spine_twist(pos)
    spine_twist = Quaternion((0, 1, 0), twist_angle / 3.0)
    # Spineは方向整合のみとする。twistを合成すると子関節(Chest)位置が
    # 方向整合からずれて脊柱方向偏差が残るため、twistはChest/UpperChestに1/2ずつ分配する。
    set_bone_rot(vrm_arm, "J_Bip_C_Spine", spine_dir_rot, frame)
    for bone_name in ("J_Bip_C_Chest", "J_Bip_C_UpperChest"):
        bone_twist = Quaternion((0, 1, 0), twist_angle / 2.0)
        set_bone_rot(vrm_arm, bone_name, bone_twist, frame)

    # 2段目: twist分配後のChest方向残差をChestボーンで補正する。
    # Spine単体の方向整合だけではチェーン後端（Chest）の方向が残誤差を持つため。
    if spine_dir is not None:
        update_pose()
        chest_pb = vrm_arm.pose.bones.get("J_Bip_C_Chest")
        uc_pb = vrm_arm.pose.bones.get("J_Bip_C_UpperChest")
        if chest_pb is not None and uc_pb is not None:
            cur = (uc_pb.head - chest_pb.head)
            if cur.length > 1e-8:
                cur_world = (vrm_arm.matrix_world.to_3x3() @ cur).normalized()
                corr_world = cur_world.rotation_difference(spine_dir)
                M = (vrm_arm.matrix_world @ chest_pb.matrix).to_3x3()
                corr_local = (M.inverted() @ corr_world.to_matrix() @ M).to_quaternion()
                prev = chest_pb.rotation_quaternion.copy()
                set_bone_rot(vrm_arm, "J_Bip_C_Chest", corr_local @ prev, frame)

    update_pose()

    # === Level 2: Neck ===
    # 首は Thorax → Head（頭頂）に合わせる。Thorax → Nose は前を向いていても大きく前に倒れる（要件 20）
    neck = retarget_rules.neck_direction(pos)
    neck_dir = Vector(neck) if neck else None
    if neck_dir:
        rot = compute_limb_rotation(vrm_arm, "J_Bip_C_Neck", neck_dir)
        set_bone_rot(vrm_arm, "J_Bip_C_Neck", rot, frame)

    face_dir = direction(pos, "Head", "Nose")
    frot = compute_face_rotation(vrm_arm, face_dir, rest_face)
    set_bone_rot(vrm_arm, "J_Bip_C_Head", frot, frame)
    update_pose()

    # === Level 3: Shoulders ===
    for side, center_j, shoulder_j in [("L", "Thorax", "LShoulder"), ("R", "Thorax", "RShoulder")]:
        s_dir = direction(pos, center_j, shoulder_j)
        if s_dir:
            rot = compute_limb_rotation(vrm_arm, f"J_Bip_{side}_Shoulder", s_dir)
            set_bone_rot(vrm_arm, f"J_Bip_{side}_Shoulder", rot, frame)

    update_pose()

    # === Level 4: UpperArm + UpperLeg ===
    # 屈曲平面の法線（位置データ由来）を渡し、ボーンのツイストを解剖学的に拘束する
    for parent_j, child_j, grandchild_j, bone_name in [
        ("LShoulder", "LElbow", "LWrist", "J_Bip_L_UpperArm"),
        ("RShoulder", "RElbow", "RWrist", "J_Bip_R_UpperArm"),
        ("LHip", "LKnee", "LFoot", "J_Bip_L_UpperLeg"),
        ("RHip", "RKnee", "RFoot", "J_Bip_R_UpperLeg"),
    ]:
        d = direction(pos, parent_j, child_j)
        if d:
            n = plane_normal(pos, parent_j, child_j, grandchild_j)
            rot = compute_limb_rotation(vrm_arm, bone_name, d, n, twist_state)
            set_bone_rot(vrm_arm, bone_name, rot, frame)

    update_pose()

    # === Level 5: LowerArm + LowerLeg ===
    for parent_j, child_j, grandparent_j, bone_name in [
        ("LElbow", "LWrist", "LShoulder", "J_Bip_L_LowerArm"),
        ("RElbow", "RWrist", "RShoulder", "J_Bip_R_LowerArm"),
        ("LKnee", "LFoot", "LHip", "J_Bip_L_LowerLeg"),
        ("RKnee", "RFoot", "RHip", "J_Bip_R_LowerLeg"),
    ]:
        d = direction(pos, parent_j, child_j)
        if d:
            # 下位骨格も同じ屈曲平面にあるので、法線は上位と同じものを使う
            n = plane_normal(pos, grandparent_j, parent_j, child_j)
            rot = compute_limb_rotation(vrm_arm, bone_name, d, n, twist_state)
            set_bone_rot(vrm_arm, bone_name, rot, frame)

    update_pose()

    # === Level 6: Foot ===
    set_bone_rot(vrm_arm, "J_Bip_L_Foot", Quaternion(), frame)
    set_bone_rot(vrm_arm, "J_Bip_R_Foot", Quaternion(), frame)



def precise_sole_grounding(vrm_arm, frame_start, frame_end, foot_contact_state):
    """靴底メッシュ最下端の実測で接地を精密化する後処理パス.

    測定は足系ボーン(J_Bip_*_Foot/Toes/LowerLeg)にウェイトを持つ頂点のみで
    行い、髪・衣装メッシュの混入を排除する。靴が別オブジェクトでも
    頂点グループ基準なら正しく捕捉できる。接地帯フレームでは靴底minZが
    0.005mになるようHips垂直キーを再調整し、貫通ゼロと浮遊最小化を両立する。
    """
    if foot_contact_state is None:
        return
    import numpy as np
    meshes = [o for o in bpy.data.objects if o.type == "MESH" and len(o.data.vertices) > 0]
    if not meshes:
        return
    cache = {"l": [], "r": []}
    for side, prefix in (("l", "J_Bip_L_"), ("r", "J_Bip_R_")):
        vg_suffixes = ("Foot", "Toes", "LowerLeg")
        for obj in meshes:
            idxs = []
            for suffix in vg_suffixes:
                for vg in obj.vertex_groups:
                    if vg.name.startswith(prefix) and vg.name.endswith(suffix):
                        idxs.append(vg.index)
            if not idxs:
                continue
            sel = []
            for v in obj.data.vertices:
                w = 0.0
                for g in v.groups:
                    if g.group in idxs:
                        w = max(w, g.weight)
                if w > 0.3:
                    sel.append(v.index)
            if sel:
                cache[side].append((obj, sel))
    if not cache["l"] and not cache["r"]:
        print("  Sole grounding: no foot-weighted vertices found, skipped")
        return
    target = 0.005
    fixed = 0
    for frame in range(frame_start, frame_end + 1):
        bpy.context.scene.frame_set(frame)
        deps = bpy.context.evaluated_depsgraph_get()
        deps.update()
        # Z決定経路の切り分け結果:
        # 支持脚のみでZを決めると遊脚が床を割るデータ誤差局面で貫通が
        # 残存する（実測: A 52f/-0.075m・B 23f/-0.031m）。垂直Hipsシフトは
        # 全身を動かすため両足を同時には独立補正できず、物理的に不可能な
        # 貫通の防止を優先して両足の最下端で監視する。支持脚が低い通常の
        # 接地相では両者は一致するため、この選択は支持脚接地と矛盾しない。
        use_sides = ["l", "r"]
        low = None
        for side in use_sides:
            for obj, sel in cache[side]:
                ev = obj.evaluated_get(deps)
                me = ev.to_mesh()
                n = len(me.vertices)
                if n == 0:
                    continue
                co = np.empty(n * 3)
                me.vertices.foreach_get("co", co)
                co = co.reshape(-1, 3)
                sel2 = [i for i in sel if i < n]
                if not sel2:
                    continue
                mw = np.array(ev.matrix_world)
                pts = (co[sel2] @ mw[:3, :3].T) + mw[:3, 3]
                z = float(pts[:, 2].min())
                low = z if low is None else min(low, z)
                ev.to_mesh_clear()
        if low is None:
            continue
        # 接地相では靴底をtarget(5mm)へ精密接地し、非接地相でも貫通
        # （low < target）は物理的にあり得ないため常にゼロ方向へ補正する。
        # 非接地相では浮遊高さは変えず貫通分のみを解消するため、
        # データの床レベル推定に依存しない（org/refined双方で成立する）。
        cflags = foot_contact_state.get("contact", {}).get(frame, {})
        in_contact = bool(cflags.get("l") or cflags.get("r"))
        if in_contact:
            if low > 0.25:
                continue
            err = low - target
        else:
            if low >= target:
                continue
            err = low - target
        if abs(err) > 0.002:
            vrm_arm.location.z -= err
            vrm_arm.keyframe_insert(data_path="location", frame=frame)
            fixed += 1
    print(f"  Sole grounding: adjusted {fixed} frames (foot-weighted verts)")

def fix_quaternion_continuity(vrm_arm):
    action = vrm_arm.animation_data.action if vrm_arm.animation_data else None
    if not action:
        return

    for bone in vrm_arm.pose.bones:
        if bone.rotation_mode != "QUATERNION":
            continue
        data_path = f'pose.bones["{bone.name}"].rotation_quaternion'
        fcurves = [fc for fc in action.fcurves if fc.data_path == data_path]
        if len(fcurves) != 4:
            continue

        n = len(fcurves[0].keyframe_points)
        for i in range(1, n):
            prev = Quaternion([fcurves[j].keyframe_points[i - 1].co[1] for j in range(4)])
            curr = Quaternion([fcurves[j].keyframe_points[i].co[1] for j in range(4)])
            if prev.dot(curr) < 0:
                for j in range(4):
                    fcurves[j].keyframe_points[i].co[1] *= -1

    for fc in action.fcurves:
        for kp in fc.keyframe_points:
            kp.interpolation = "BEZIER"
            kp.handle_left_type = "AUTO_CLAMPED"
            kp.handle_right_type = "AUTO_CLAMPED"


def export_animation_glb(vrm_arm, output_path: str):
    bpy.ops.object.select_all(action="DESELECT")
    vrm_arm.select_set(True)
    for child in vrm_arm.children:
        child.select_set(True)
    bpy.context.view_layer.objects.active = vrm_arm

    bpy.ops.export_scene.gltf(
        filepath=output_path,
        export_format="GLB",
        use_selection=True,
        export_animations=True,
        export_skins=True,
    )
    print(f"Animation GLB exported: {output_path}")


def main():
    args = parse_args()
    print("=== BVH->VRM Retargeting (v7.4) ===")
    print(f"BVH: {args.bvh}")
    print(f"VRM: {args.vrm}")

    clear_scene()

    # 1. VRMインポート
    print("Importing VRM...")
    vrm_arm = import_vrm(args.vrm)
    print(f"  VRM: {vrm_arm.name} ({len(vrm_arm.pose.bones)} bones)")
    normalize_bone_names(vrm_arm, args.vrm)
    deformation_hooks.apply_deformation_hooks(vrm_arm, args.deformation_hooks)

    for bone in vrm_arm.pose.bones:
        bone.rotation_mode = "QUATERNION"

    # VRMのHipsレスト位置を記録（位置差分計算用）
    hips_bone = vrm_arm.data.bones.get("J_Bip_C_Hips")
    hips_rest_pos = (vrm_arm.matrix_world @ hips_bone.head_local) if hips_bone else Vector((0, 0, 1))
    print(f"  Hips rest pos: ({hips_rest_pos.x:.3f}, {hips_rest_pos.y:.3f}, {hips_rest_pos.z:.3f})")

    # 2. BVHインポート
    print("Importing BVH...")
    bvh_arm = import_bvh(args.bvh)
    print(f"  BVH: {bvh_arm.name} ({len(bvh_arm.pose.bones)} bones)")
    bvh_arm.hide_viewport = False

    action = bvh_arm.animation_data.action if bvh_arm.animation_data else None
    if not action:
        raise RuntimeError("BVH has no animation data")

    frame_start = int(action.frame_range[0])
    frame_end = int(action.frame_range[1])
    total_frames = frame_end - frame_start + 1
    print(f"  Frames: {frame_start}-{frame_end} ({total_frames})")

    # 体格スケール: データ(成人)とアバターの脚長比でHips並進をスケーリング。
    # 位置のみリターゲットでは股関節の絶対高がデータスケールのままだと
    # 脚の短いアバターの足底が床に届かず常時浮遊するため、レストHips高さと
    # セットアップ期のデータHips高さの比で並進を縮尺する（標準的なリターゲット手法）。
    setup_end = min(frame_start + 29, frame_end)
    hip_heights = []
    for f in range(frame_start, setup_end + 1):
        p = get_bvh_positions(bvh_arm, f)
        if "Hip" in p:
            hip_heights.append(p["Hip"].z)
    data_hip_ref = sum(hip_heights) / len(hip_heights) if hip_heights else hips_rest_pos.z
    hip_scale = (hips_rest_pos.z / data_hip_ref) if data_hip_ref > 1e-6 else 1.0
    print(f"  Hip scale: {hip_scale:.3f} (avatar rest {hips_rest_pos.z:.3f} / data ref {data_hip_ref:.3f})")
    rest_face = measure_rest_face_direction(args.vrm)

    twist_state = {}

    # 接地状態の準備: データの足最小高さ(クリップ全体)とレスト足首高さ
    foot_zmin = None
    for f in range(frame_start, frame_end + 1, 5):
        p = get_bvh_positions(bvh_arm, f)
        if "LFoot" in p and "RFoot" in p:
            z = min(p["LFoot"].z, p["RFoot"].z)
            foot_zmin = z if foot_zmin is None else min(foot_zmin, z)
    lf_bone = vrm_arm.data.bones.get("J_Bip_L_Foot")
    rf_bone = vrm_arm.data.bones.get("J_Bip_R_Foot")
    rest_ankle = None
    if lf_bone is not None and rf_bone is not None:
        rest_ankle = min(
            (vrm_arm.matrix_world @ lf_bone.head_local).z,
            (vrm_arm.matrix_world @ rf_bone.head_local).z,
        )
    foot_contact_state = None
    if foot_zmin is not None and rest_ankle is not None:
        # フットコンタクト検出: 足ごとに独立に判定する。
        # 従来は「両足の低い方」が接地帯にあるかだけを見ていたため、
        # 非接地フレーム（f135等の空中局面）まで接地と誤判定し過剰吸着していた。
        # 高さ閾値（床+8cm）に加え垂直速度（<3cm/f）を条件とし、
        # いったん接地したら床+15cmを超えるまで継続するヒステリシスで
        # フレーム間のチャタリングを抑える。
        floor = foot_zmin * hip_scale
        series = {"l": [], "r": []}
        for f in range(frame_start, frame_end + 1):
            p = get_bvh_positions(bvh_arm, f)
            series["l"].append(p["LFoot"].copy() if "LFoot" in p else None)
            series["r"].append(p["RFoot"].copy() if "RFoot" in p else None)
        contact = {}
        for side, key in (("l", "LFoot"), ("r", "RFoot")):
            in_contact = False
            for i, fp in enumerate(series[side]):
                f = frame_start + i
                if fp is None:
                    contact.setdefault(f, {})[side] = False
                    continue
                z = fp.z * hip_scale
                vz = 0.0
                if 0 < i < len(series[side]) - 1 and series[side][i+1] is not None and series[side][i-1] is not None:
                    vz = abs((series[side][i+1].z - series[side][i-1].z) * hip_scale) / 2.0
                if in_contact:
                    in_contact = z <= floor + 0.15
                else:
                    in_contact = z <= floor + 0.08 and vz <= 0.03
                contact.setdefault(f, {})[side] = in_contact
        n_contact = sum(1 for f in contact.values() if f["l"] or f["r"])
        foot_contact_state = {
            "data_floor": floor,
            "rest_ankle_z": rest_ankle,
            "contact": contact,
            "anchors": {},
        }
        print(f"  Foot contact: data floor {floor:.3f}, rest ankle {rest_ankle:.3f}, contact frames {n_contact}/{frame_end - frame_start + 1}")

    # 3. リターゲティング
    print("Retargeting...")
    for frame in range(frame_start, frame_end + 1):
        retarget_frame(bvh_arm, vrm_arm, hips_rest_pos, frame, hip_scale, rest_face, twist_state, foot_contact_state)
        if (frame - frame_start) % 50 == 0:
            print(f"  {(frame - frame_start) / total_frames * 100:.0f}% (frame {frame})")
    print("  100%")

    # 4. 後処理
    print("Post-processing...")
    fix_quaternion_continuity(vrm_arm)
    precise_sole_grounding(vrm_arm, frame_start, frame_end, foot_contact_state)

    # 髪などの二次運動系フック（リターゲット後のキーへ追従して生成）
    deformation_hooks.apply_deformation_hooks(
        vrm_arm,
        args.deformation_hooks,
        phase="post",
        context={"vrm_path": args.vrm, "frame_start": frame_start, "frame_end": frame_end},
    )

    bvh_arm.hide_viewport = True
    bvh_arm.hide_render = True
    bpy.context.scene.frame_start = frame_start
    bpy.context.scene.frame_end = frame_end

    # 5. エクスポート
    if args.output_glb:
        print("Exporting GLB...")
        export_animation_glb(vrm_arm, args.output_glb)

    if args.output_blend:
        print("Saving blend...")
        bpy.ops.wm.save_as_mainfile(filepath=args.output_blend)
        print(f"Blend: {args.output_blend}")

    print("=== Done ===")


if __name__ == "__main__":
    main()
