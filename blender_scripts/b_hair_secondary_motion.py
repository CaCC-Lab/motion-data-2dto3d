"""B標準VRMの髪へ非破壊セカンダリ運動を適用するBlender後処理モジュール.

共通のリターゲット/描画スクリプトからは次の1行で統合できる::

    apply_hair_secondary_motion(vrm_arm, vrm_path, frame_start, frame_end)

元のVRMファイルは読み取り専用で扱い、SpringBoneメタデータと髪ボーン階層から
実行時の髪ボーン回転キーだけを生成する。`bpy` が無い通常Pythonでも物理・
メタデータ部を単体テストできるよう、Blender依存部は関数内で遅延importする。
"""

from __future__ import annotations

import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

Vector3 = Tuple[float, float, float]

GRAVITY_ACCELERATION = 9.81
DEFAULT_STIFFNESS_SCALE = 40.0
DEFAULT_MIN_GRAVITY_POWER = 0.22
DEFAULT_MAX_ANGLE_RAD = math.radians(82.0)


@dataclass(frozen=True)
class SpringJoint:
    """VRMC_springBone jointの物理パラメータ."""

    node: int
    name: str
    hit_radius: float = 0.01
    stiffness: float = 0.7
    gravity_power: float = 0.0
    gravity_dir: Vector3 = (0.0, -1.0, 0.0)
    drag_force: float = 0.4


@dataclass(frozen=True)
class HairChain:
    """髪SpringBoneチェーン. joints[-1]は終端ノードを含む."""

    spring_index: int
    name: str
    joints: Tuple[SpringJoint, ...]
    collider_group_indices: Tuple[int, ...] = ()

    @property
    def bone_names(self) -> Tuple[str, ...]:
        return tuple(j.name for j in self.joints)


@dataclass(frozen=True)
class SphereCollider:
    """ワールド空間の球コライダ."""

    center: Vector3
    radius: float


# ---- 小さいベクトル演算（Blender非依存のテスト可能な物理部） ----

def v_add(a: Vector3, b: Vector3) -> Vector3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def v_sub(a: Vector3, b: Vector3) -> Vector3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def v_scale(a: Vector3, s: float) -> Vector3:
    return (a[0] * s, a[1] * s, a[2] * s)


def v_dot(a: Vector3, b: Vector3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def v_length(a: Vector3) -> float:
    return math.sqrt(v_dot(a, a))


def v_normalized(a: Vector3, fallback: Vector3 = (0.0, 0.0, -1.0)) -> Vector3:
    length = v_length(a)
    if length < 1e-9:
        return fallback
    return v_scale(a, 1.0 / length)


def v_lerp(a: Vector3, b: Vector3, t: float) -> Vector3:
    return v_add(v_scale(a, 1.0 - t), v_scale(b, t))


def gltf_vector_to_blender(v: Sequence[float]) -> Vector3:
    """glTFの右手Y-upベクトルをBlenderのZ-upワールドベクトルへ変換する."""
    return (float(v[0]), -float(v[2]), float(v[1]))


def read_gltf_json(path: Union[str, Path]) -> Mapping:
    """GLB/VRMバイナリ先頭のJSONチャンクを読む. ファイルへは書き込まない."""
    data = Path(path).read_bytes()
    if data[:4] != b"glTF":
        raise ValueError(f"not a binary glTF/VRM: {path}")
    json_length = struct.unpack_from("<I", data, 12)[0]
    chunk_type = data[16:20]
    if chunk_type != b"JSON":
        raise ValueError(f"first glTF chunk is not JSON: {path}")
    return json.loads(data[20 : 20 + json_length])


def _spring_joint(raw: Mapping, node_name: str, inherited: Optional[SpringJoint] = None) -> SpringJoint:
    """terminalノードにも直前jointの物理値を継承して返す."""
    base = inherited or SpringJoint(node=int(raw["node"]), name=node_name)
    gravity_dir = raw.get("gravityDir", base.gravity_dir)
    return SpringJoint(
        node=int(raw["node"]),
        name=node_name,
        hit_radius=float(raw.get("hitRadius", base.hit_radius)),
        stiffness=float(raw.get("stiffness", base.stiffness)),
        gravity_power=float(raw.get("gravityPower", base.gravity_power)),
        gravity_dir=tuple(float(x) for x in gravity_dir),  # type: ignore[arg-type]
        drag_force=float(raw.get("dragForce", base.drag_force)),
    )


def extract_hair_chains(gltf_json: Mapping) -> List[HairChain]:
    """VRMC_springBoneから髪チェーンだけを抽出する.

    メタデータが欠けている/髪springが無い場合は空リストを返し、呼び出し側が
    ボーン階層ベースのfallbackを使えるようにする。
    """
    extensions = gltf_json.get("extensions", {})
    springbone = extensions.get("VRMC_springBone", {})
    nodes = gltf_json.get("nodes", [])
    chains: List[HairChain] = []
    for spring_index, spring in enumerate(springbone.get("springs", [])):
        raw_joints = spring.get("joints", [])
        names = [str(nodes[int(j["node"])].get("name", "")) for j in raw_joints if int(j["node"]) < len(nodes)]
        spring_name = str(spring.get("name", ""))
        root_is_hair = bool(names) and "hair" in names[0].lower()
        if "hair" not in spring_name.lower() and not root_is_hair:
            continue
        joints: List[SpringJoint] = []
        inherited: Optional[SpringJoint] = None
        for raw, name in zip(raw_joints, names):
            joint = _spring_joint(raw, name, inherited)
            joints.append(joint)
            if "stiffness" in raw or "gravityPower" in raw:
                inherited = joint
        if len(joints) >= 2:
            groups = tuple(int(x) for x in spring.get("colliderGroups") or ())
            chains.append(HairChain(spring_index, spring_name, tuple(joints), groups))
    return chains


def hierarchy_hair_chains(gltf_json: Mapping) -> List[HairChain]:
    """SpringBone情報が使えないとき、J_Sec_Hair階層からチェーンを推定する."""
    nodes = gltf_json.get("nodes", [])
    children = {i: list(n.get("children", [])) for i, n in enumerate(nodes)}
    child_to_parent = {c: p for p, cs in children.items() for c in cs}
    heads = []
    for i, node in enumerate(nodes):
        name = str(node.get("name", ""))
        parent_name = str(nodes[child_to_parent[i]].get("name", "")) if i in child_to_parent else ""
        if "_Hair1_" in name and not parent_name.startswith("J_Sec_Hair"):
            heads.append(i)
    chains = []
    for offset, head in enumerate(heads):
        indices = [head]
        cur = head
        while children.get(cur):
            sec_children = [c for c in children[cur] if "_Hair" in str(nodes[c].get("name", ""))]
            if not sec_children:
                break
            cur = sec_children[0]
            indices.append(cur)
        joints = tuple(
            SpringJoint(node=i, name=str(nodes[i].get("name", f"node{i}")))
            for i in indices
        )
        if len(joints) >= 2:
            chains.append(HairChain(1000 + offset, "HairHierarchy", joints))
    return chains


def load_hair_chains(vrm_path: Union[str, Path]) -> List[HairChain]:
    """VRMを読み取り専用で解析し、髪チェーンを返す."""
    gltf_json = read_gltf_json(vrm_path)
    return extract_hair_chains(gltf_json) or hierarchy_hair_chains(gltf_json)


def project_to_segment_length(position: Vector3, parent_position: Vector3, length: float) -> Vector3:
    """親からの距離をボーン長へ拘束する."""
    direction = v_sub(position, parent_position)
    return v_add(parent_position, v_scale(v_normalized(direction), length))


def push_out_sphere(position: Vector3, collider: SphereCollider) -> Vector3:
    """球コライダの外側へ位置を押し出す."""
    offset = v_sub(position, collider.center)
    distance = v_length(offset)
    if distance >= collider.radius or collider.radius <= 0.0:
        return position
    direction = v_normalized(offset, fallback=(0.0, 0.0, 1.0))
    return v_add(collider.center, v_scale(direction, collider.radius))


def project_length_outside_sphere(
    position: Vector3,
    parent_position: Vector3,
    length: float,
    collider: SphereCollider,
) -> Vector3:
    """ボーン長を保ったまま球の外側へ最も近い方向へ投影する.

    親center距離とボーン長の円（3Dでは球）がコライダ外側と交差する場合は、
    親→コライダ中心方向を法線とする円錐角を解析的に求める。解が無い
    幾何条件ではめり込み回避を優先し、半径方向へ押し出した位置を返す。
    """
    desired_dir = v_normalized(v_sub(position, parent_position))
    to_center = v_sub(collider.center, parent_position)
    center_distance = v_length(to_center)
    radius = collider.radius
    if center_distance < 1e-9 or length < 1e-9 or radius <= 0.0:
        return push_out_sphere(position, collider)

    center_dir = v_scale(to_center, 1.0 / center_distance)
    cos_theta = (length * length + center_distance * center_distance - radius * radius) / (
        2.0 * length * center_distance
    )
    if not -1.0 <= cos_theta <= 1.0:
        return push_out_sphere(position, collider)

    # desired方向の、center方向に垂直な成分の符号側へ円錐面上の解を作る。
    perpendicular = v_sub(desired_dir, v_scale(center_dir, v_dot(desired_dir, center_dir)))
    if v_length(perpendicular) < 1e-8:
        # center軸と同一直線なら任意の安定した垂直軸を作る
        axis = (0.0, 0.0, 1.0) if abs(center_dir[2]) < 0.9 else (0.0, 1.0, 0.0)
        perpendicular = v_sub(axis, v_scale(center_dir, v_dot(axis, center_dir)))
    perpendicular = v_normalized(perpendicular)
    sin_theta = math.sqrt(max(0.0, 1.0 - cos_theta * cos_theta))
    direction = v_add(v_scale(center_dir, cos_theta), v_scale(perpendicular, sin_theta))
    candidate = v_add(parent_position, v_scale(direction, length))
    if v_length(v_sub(candidate, collider.center)) >= radius - 1e-7:
        return candidate
    return push_out_sphere(position, collider)


def rigid_spring_target(
    parent_position: Vector3,
    base_parent_position: Vector3,
    base_joint_position: Vector3,
) -> Vector3:
    """現在の親位置に、剛体base時の親→子相対オフセットを再構成した目標位置を返す."""
    return v_add(parent_position, v_sub(base_joint_position, base_parent_position))


def solve_chain_step(
    base_positions: Sequence[Vector3],
    positions: Sequence[Vector3],
    velocities: Sequence[Vector3],
    rest_lengths: Sequence[float],
    joint_params: Sequence[SpringJoint],
    dt: float,
    colliders: Sequence[SphereCollider] = (),
    stiffness_scale: float = DEFAULT_STIFFNESS_SCALE,
    min_gravity_power: float = DEFAULT_MIN_GRAVITY_POWER,
) -> Tuple[List[Vector3], List[Vector3]]:
    """1フレーム分の髪チェーン位置と速度を半陰的Eulerで更新する.

    - `base_positions` は親骨格に剛体追随した現在の髪位置（Before相当）
    - 重力方向はメタデータのgravityDirをBlender座標へ変換して使い、
      gravityPowerが0でも `min_gravity_power` を下限として水平髪の重力追従を保証する
    - 各節はレスト長へ拘束し、球コライダの外へ押し出す
    """
    if dt <= 0.0:
        raise ValueError("dt must be positive")
    if len(base_positions) != len(rest_lengths) + 1:
        raise ValueError("base_positions length must be rest_lengths length + 1")

    out_positions: List[Vector3] = [tuple(base_positions[0])]  # rootは頭部へ固定
    out_velocities: List[Vector3] = [(0.0, 0.0, 0.0)]
    reference_dt = 1.0 / 25.0

    for index in range(1, len(base_positions)):
        params = joint_params[min(index, len(joint_params) - 1)]
        old_position = tuple(positions[index])
        velocity = tuple(velocities[index])
        gravity_power = max(params.gravity_power, min_gravity_power)

        parent = out_positions[index - 1]
        spring_target = rigid_spring_target(parent, base_positions[index - 1], base_positions[index])
        spring_delta = v_sub(spring_target, old_position)
        spring_accel = v_scale(spring_delta, params.stiffness * stiffness_scale)
        gravity_unit = v_normalized(gltf_vector_to_blender(params.gravity_dir), fallback=(0.0, 0.0, -1.0))
        gravity_accel = v_scale(gravity_unit, GRAVITY_ACCELERATION * gravity_power)
        accel = v_add(spring_accel, gravity_accel)

        damping = max(0.0, min(0.98, 1.0 - params.drag_force)) ** (dt / reference_dt)
        velocity = v_scale(v_add(velocity, v_scale(accel, dt)), damping)
        candidate = v_add(old_position, v_scale(velocity, dt))

        candidate = project_to_segment_length(candidate, parent, rest_lengths[index - 1])

        collision_radius = max(0.0, params.hit_radius)
        for collider in colliders:
            expanded = SphereCollider(collider.center, collider.radius + collision_radius)
            candidate = project_length_outside_sphere(candidate, parent, rest_lengths[index - 1], expanded)

        # 長拘束後の実効変位から速度を再構成し、拘束によるエネルギー注入を防ぐ
        velocity = v_scale(v_sub(candidate, old_position), 1.0 / dt)
        out_positions.append(candidate)
        out_velocities.append(velocity)

    return out_positions, out_velocities


def segment_gravity_angle_degrees(root_position: Vector3, tip_position: Vector3) -> float:
    """根元→先端方向とワールド真下方向の角度を返す. 0°が完全な垂れ下がり."""
    direction = v_sub(tip_position, root_position)
    length = v_length(direction)
    if length < 1e-9:
        return 0.0
    cosine = max(-1.0, min(1.0, -direction[2] / length))
    return math.degrees(math.acos(cosine))


def horizontal_extent_ratio(root_position: Vector3, tip_position: Vector3) -> float:
    """髪先端方向の水平成分比. 1.0が完全水平、0.0が完全垂直."""
    direction = v_sub(tip_position, root_position)
    length = v_length(direction)
    if length < 1e-9:
        return 0.0
    horizontal = math.hypot(direction[0], direction[1])
    return horizontal / length


# ---- Blender依存部 ----

def _blender_modules():
    import bpy  # type: ignore
    from mathutils import Quaternion, Vector  # type: ignore

    return bpy, Quaternion, Vector


def _world_position(vrm_arm, name: str) -> Optional[Vector3]:
    """pose boneまたはimported emptyのワールド位置を返す."""
    bpy, _, _ = _blender_modules()
    pbone = vrm_arm.pose.bones.get(name)
    if pbone is not None:
        v = vrm_arm.matrix_world @ pbone.head
        return (float(v.x), float(v.y), float(v.z))
    obj = bpy.data.objects.get(name)
    if obj is not None:
        v = obj.matrix_world.translation
        return (float(v.x), float(v.y), float(v.z))
    return None


def _anatomical_colliders(vrm_arm) -> List[SphereCollider]:
    """頭部・首・胴体の近似球コライダを現在姿勢から作る.

    VRM資産を変更せずに髪のめり込みだけを防ぐための実行時近似。半径は
    AvatarSample_Bの頭・胴体寸法に対して保守的な値で、髪hitRadiusは
    `solve_chain_step` 側でさらに加算される。
    """
    def bone_head(name: str) -> Optional[Vector3]:
        pbone = vrm_arm.pose.bones.get(name)
        if pbone is None:
            return None
        v = vrm_arm.matrix_world @ pbone.head
        return (float(v.x), float(v.y), float(v.z))

    head = bone_head("J_Bip_C_Head")
    neck = bone_head("J_Bip_C_Neck")
    upper = bone_head("J_Bip_C_UpperChest")
    chest = bone_head("J_Bip_C_Chest")
    spine = bone_head("J_Bip_C_Spine")
    colliders: List[SphereCollider] = []
    if head is not None:
        if neck is not None:
            head_axis = v_normalized(v_sub(head, neck), fallback=(0.0, 0.0, 1.0))
            center = v_add(head, v_scale(head_axis, 0.085))
        else:
            center = v_add(head, (0.0, 0.0, 0.085))
        colliders.append(SphereCollider(center, 0.105))
    if neck is not None:
        colliders.append(SphereCollider(neck, 0.065))
    for center, radius in ((upper, 0.13), (chest, 0.14), (spine, 0.13)):
        if center is not None:
            colliders.append(SphereCollider(center, radius))
    return colliders


def _set_hair_identity(vrm_arm, controlled_names: Iterable[str]) -> None:
    """髪ボーンの現在フレーム評価値だけをリセットする. 既存キーは破壊しない."""
    _, Quaternion, _ = _blender_modules()
    for name in controlled_names:
        pbone = vrm_arm.pose.bones.get(name)
        if pbone is not None:
            pbone.rotation_mode = "QUATERNION"
            pbone.rotation_quaternion = Quaternion()


def _rotation_toward_world_direction(vrm_arm, bone_name: str, target_world_dir):
    """子関節方向をtarget_world_dirへ一致させるposeローカル回転を返す."""
    _, Quaternion, Vector = _blender_modules()
    pbone = vrm_arm.pose.bones.get(bone_name)
    if pbone is None or target_world_dir.length < 1e-8:
        return Quaternion()

    if pbone.parent:
        parent_world = vrm_arm.matrix_world @ pbone.parent.matrix
    else:
        parent_world = vrm_arm.matrix_world
    if pbone.bone.parent:
        rest_offset = pbone.bone.parent.matrix_local.inverted() @ pbone.bone.matrix_local
    else:
        rest_offset = pbone.bone.matrix_local
    no_rotation_world = parent_world @ rest_offset
    local_target = no_rotation_world.to_3x3().inverted() @ target_world_dir.normalized()

    child = next((c for c in pbone.bone.children if "_Hair" in c.name), None)
    if child is not None:
        rest_child_offset = child.head_local - pbone.bone.head_local
        child_local = pbone.bone.matrix_local.to_3x3().inverted() @ rest_child_offset
        if child_local.length < 1e-8:
            child_local = Vector((0.0, 1.0, 0.0))
        else:
            child_local.normalize()
    else:
        # glTFの*_endノードはBlenderではbone childrenにならないことがある。
        # その場合でもimporterが終端ノード方向へbone Y軸を作るためY軸整合でよい。
        child_local = Vector((0.0, 1.0, 0.0))
    return child_local.rotation_difference(local_target)


def _limit_rotation_angle(rotation, max_angle_radians: float):
    """identityからの回転角を制限し、髪の反転・破綻を防ぐ."""
    _, Quaternion, _ = _blender_modules()
    angle = rotation.angle
    if angle <= max_angle_radians:
        return rotation
    axis = rotation.axis.copy()
    return Quaternion(axis, max_angle_radians)


def _ensure_action(vrm_arm):
    if vrm_arm.animation_data is None:
        vrm_arm.animation_data_create()
    return vrm_arm.animation_data.action


def _fix_hair_quaternion_continuity(vrm_arm, controlled_names: Iterable[str]) -> None:
    """髪ボーンのクォータニオンキー符号を連続化する."""
    _, Quaternion, _ = _blender_modules()
    action = _ensure_action(vrm_arm)
    if action is None:
        return
    for bone_name in controlled_names:
        data_path = f'pose.bones["{bone_name}"].rotation_quaternion'
        fcurves = [fc for fc in action.fcurves if fc.data_path == data_path]
        if len(fcurves) != 4 or not fcurves[0].keyframe_points:
            continue
        for i in range(1, len(fcurves[0].keyframe_points)):
            prev = Quaternion([fcurves[j].keyframe_points[i - 1].co[1] for j in range(4)])
            curr = Quaternion([fcurves[j].keyframe_points[i].co[1] for j in range(4)])
            if prev.dot(curr) < 0.0:
                for j in range(4):
                    fcurves[j].keyframe_points[i].co[1] *= -1.0
        for fc in fcurves:
            for point in fc.keyframe_points:
                point.interpolation = "BEZIER"
                point.handle_left_type = "AUTO_CLAMPED"
                point.handle_right_type = "AUTO_CLAMPED"


def apply_hair_secondary_motion(
    vrm_arm,
    vrm_path: Union[str, Path],
    frame_start: int,
    frame_end: int,
    fps: float = 25.0,
    stiffness_scale: float = DEFAULT_STIFFNESS_SCALE,
    min_gravity_power: float = DEFAULT_MIN_GRAVITY_POWER,
    max_angle_radians: float = DEFAULT_MAX_ANGLE_RAD,
) -> Dict[str, Union[float, int]]:
    """髪ボーンへ重力追従・減衰・衝突回避付きの二次運動キーを非破壊適用する.

    既存のVRMファイル、メッシュ、マテリアル、humanoidボーンキーは変更しない。
    変更対象は `J_Sec_Hair*` poseボーンの `rotation_quaternion` キーだけ。
    返り値は検証用の水平成分比・重力方向角度・対象チェーン数などの集計。
    """
    bpy, _, Vector = _blender_modules()
    chains = load_hair_chains(vrm_path)
    if not chains:
        print("  Hair secondary: no hair chains found; skipped")
        return {"chains": 0, "frames": 0, "mean_horizontal_ratio": 0.0, "mean_gravity_angle": 0.0}

    available_chains = []
    missing = []
    for chain in chains:
        if _world_position(vrm_arm, chain.bone_names[0]) is None:
            missing.append(chain.bone_names[0])
            continue
        available_chains.append(chain)
    if missing:
        print(f"  Hair secondary: missing chain roots skipped: {missing}")

    controlled_names = sorted({name for chain in available_chains for name in chain.bone_names[:-1]})
    if not controlled_names:
        return {"chains": 0, "frames": 0, "mean_horizontal_ratio": 0.0, "mean_gravity_angle": 0.0}

    dt = 1.0 / float(fps)
    states: Dict[int, Tuple[List[Vector3], List[Vector3]]] = {}
    horizontal_samples: List[float] = []
    gravity_angle_samples: List[float] = []

    print(
        "  Hair secondary: "
        f"{len(available_chains)} chains / {len(controlled_names)} bones / "
        f"frames {frame_start}-{frame_end}"
    )

    scene = bpy.context.scene
    original_frame = scene.frame_current
    for frame in range(int(frame_start), int(frame_end) + 1):
        scene.frame_set(frame)
        _set_hair_identity(vrm_arm, controlled_names)
        bpy.context.view_layer.update()

        colliders = _anatomical_colliders(vrm_arm)
        for chain_index, chain in enumerate(available_chains):
            names = chain.bone_names
            base_positions: List[Vector3] = []
            rest_lengths: List[float] = []
            valid = True
            for name in names:
                point = _world_position(vrm_arm, name)
                if point is None:
                    valid = False
                    break
                base_positions.append(point)
            if not valid or len(base_positions) < 2:
                continue
            for i in range(len(base_positions) - 1):
                length = v_length(v_sub(base_positions[i + 1], base_positions[i]))
                if length < 1e-6:
                    valid = False
                    break
                rest_lengths.append(length)
            if not valid:
                continue

            state = states.get(chain_index)
            if state is None:
                positions = list(base_positions)
                velocities = [(0.0, 0.0, 0.0) for _ in base_positions]
            else:
                positions, velocities = state
                if len(positions) != len(base_positions):
                    positions = list(base_positions)
                    velocities = [(0.0, 0.0, 0.0) for _ in base_positions]

            positions, velocities = solve_chain_step(
                base_positions,
                positions,
                velocities,
                rest_lengths,
                chain.joints,
                dt,
                colliders,
                stiffness_scale=stiffness_scale,
                min_gravity_power=min_gravity_power,
            )
            states[chain_index] = (positions, velocities)

            # 根元→先端方向へ各髪ボーンを順に合わせる。親の回転を反映するため
            # 一段ごとにdepsgraphを更新する。終端ノード自体には回転キーは不要。
            for i, bone_name in enumerate(names[:-1]):
                desired_tuple = v_sub(positions[i + 1], positions[i])
                desired = Vector(desired_tuple)
                if desired.length < 1e-8:
                    rotation = _rotation_toward_world_direction(vrm_arm, bone_name, desired)
                else:
                    rotation = _rotation_toward_world_direction(vrm_arm, bone_name, desired.normalized())
                rotation = _limit_rotation_angle(rotation, max_angle_radians)
                pbone = vrm_arm.pose.bones.get(bone_name)
                if pbone is None:
                    continue
                pbone.rotation_mode = "QUATERNION"
                pbone.rotation_quaternion = rotation
                pbone.keyframe_insert(data_path="rotation_quaternion", frame=frame)
                bpy.context.view_layer.update()

            horizontal_samples.append(horizontal_extent_ratio(positions[0], positions[-1]))
            gravity_angle_samples.append(segment_gravity_angle_degrees(positions[0], positions[-1]))

        if (frame - frame_start) % 50 == 0:
            print(f"  Hair secondary: frame {frame}")

    _fix_hair_quaternion_continuity(vrm_arm, controlled_names)
    scene.frame_set(original_frame)

    frame_count = int(frame_end) - int(frame_start) + 1
    result = {
        "chains": len(available_chains),
        "bones": len(controlled_names),
        "frames": frame_count,
        "mean_horizontal_ratio": sum(horizontal_samples) / len(horizontal_samples) if horizontal_samples else 0.0,
        "mean_gravity_angle": sum(gravity_angle_samples) / len(gravity_angle_samples) if gravity_angle_samples else 0.0,
    }
    print(
        "  Hair secondary metrics: "
        f"horizontal={result['mean_horizontal_ratio']:.3f}, "
        f"gravity_angle={result['mean_gravity_angle']:.1f}deg"
    )
    return result


__all__ = [
    "HairChain",
    "SphereCollider",
    "SpringJoint",
    "apply_hair_secondary_motion",
    "extract_hair_chains",
    "gltf_vector_to_blender",
    "hierarchy_hair_chains",
    "horizontal_extent_ratio",
    "load_hair_chains",
    "project_to_segment_length",
    "push_out_sphere",
    "read_gltf_json",
    "rigid_spring_target",
    "segment_gravity_angle_degrees",
    "solve_chain_step",
]
