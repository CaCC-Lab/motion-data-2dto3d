"""実行時限定の非破壊デフォメーションフック.

VRM/GLB のソース資産は書き換えず、Blender へ import されたメッシュへ
モディファイアを追加するだけの後処理を登録する。髪・衣装などの独立モジュールを
同じ入口へ追加できるように、profile 名から適用関数へディスパッチする。
"""


import bpy


def _mesh_objects_for_armature(armature_obj):
    meshes = []
    for obj in bpy.data.objects:
        if obj.type != "MESH":
            continue
        if any(mod.type == "ARMATURE" and mod.object == armature_obj for mod in obj.modifiers):
            meshes.append(obj)
    return meshes


def _cloth_material_indices(obj, tokens=("Tops",)):
    return [
        index
        for index, material in enumerate(obj.data.materials)
        if material and any(token in material.name for token in tokens)
    ]


ARM_BONE_TOKENS = (
    "UpperArm",
    "LowerArm",
    "Forearm",
    "Hand",
    "Thumb",
    "Index",
    "Middle",
    "Ring",
    "Pinky",
    "Little",
)


def _arm_weight_ratio(vertex, group_names):
    """頂点のスキンウェイトに占める腕系ボーンの割合を返す."""
    arm = 0.0
    total = 0.0
    for g in vertex.groups:
        name = group_names.get(g.group, "")
        if name.startswith("VME_"):
            continue
        total += g.weight
        if any(token in name for token in ARM_BONE_TOKENS):
            arm += g.weight
    if total <= 1e-9:
        return 0.0
    return arm / total


def select_upper_cloth_vertices(obj, z_min=1.30, arm_ratio_max=0.25):
    """上衣の襟・肩口にある頂点を返す（腕に支配される袖頂点は除外）.

    VRoid モデルの上衣材料（Tops）を対象にする。Tops は長袖を含み、
    高さだけで選ぶと袖・上腕の布まで平滑化されて腕が平たく角張るため、
    腕系ボーンのウェイト割合が大きい頂点は対象から外す。
    """
    cloth_indices = _cloth_material_indices(obj)
    if not cloth_indices:
        return {}

    candidates = set()
    for poly in obj.data.polygons:
        if poly.material_index in cloth_indices:
            candidates.update(poly.vertices)

    group_names = {g.index: g.name for g in obj.vertex_groups}
    weights = {}
    for index in candidates:
        vertex = obj.data.vertices[index]
        if vertex.co.z < z_min:
            continue
        if _arm_weight_ratio(vertex, group_names) > arm_ratio_max:
            continue
        # 薄い多層衣装では fractional weight が部分平滑化の段差を作るため、
        # 領域内は一律1.0とし、モディファイアの boundary pin で外縁を固定する。
        weights[index] = 1.0
    return weights


def add_corrective_shoulder_smooth(obj, vertex_weights, factor=1.0, iterations=16):
    """襟・肩口限定の Corrective Smooth を Armature 後段へ追加する."""
    if not vertex_weights:
        return 0
    group = obj.vertex_groups.get("VME_ClothShoulderHook")
    if group is None:
        group = obj.vertex_groups.new(name="VME_ClothShoulderHook")
    for index, weight in vertex_weights.items():
        group.add([index], weight, "REPLACE")

    existing = obj.modifiers.get("VME_CorrectiveShoulder")
    if existing is not None:
        obj.modifiers.remove(existing)
    mod = obj.modifiers.new("VME_CorrectiveShoulder", "CORRECTIVE_SMOOTH")
    mod.vertex_group = group.name
    mod.factor = factor
    mod.iterations = iterations
    mod.smooth_type = "LENGTH_WEIGHTED"
    # 多層の薄い衣装ではレスト形状への復元項が襟をつぶすため、平滑化項だけを使う。
    # 選択境界も固定し、補正境界に新しい折れ目を作らない。
    mod.use_only_smooth = True
    mod.use_pin_boundary = True
    return len(vertex_weights)


def apply_vroid_cloth_shoulder_hook(vrm_arm):
    """VRoid 上衣の襟・右肩口の裂け/陥没を実行時補正する.

    位置データ由来の腕ツイストでは肩口の布が上半身と腕へ強く引っ張られ、
    細長い三角形の裂けが出る。Corrective Smooth の平滑化項を襟・肩口へ
    限定適用し、骨格回転や関節位置を変えずに鋭い折れを緩和する。
    """
    affected = 0
    for obj in _mesh_objects_for_armature(vrm_arm):
        if not any(group.name == "J_Bip_R_UpperArm" for group in obj.vertex_groups):
            continue
        selected = select_upper_cloth_vertices(obj)
        affected += add_corrective_shoulder_smooth(obj, selected)
    print(f"  Cloth shoulder hook: {affected} weighted vertices")
    return affected


def apply_b_hair_secondary_hook(vrm_arm, context=None):
    """B標準VRM髪の重力追従セカンダリ運動モジュールへ接続するラッパ.

    `blender_scripts/b_hair_secondary_motion.py`（担当ブランチ確定SHA `6237098`
    由来、ファイルは無改変）を共通フック入口へ接続する。髪ボーンのキーは
    リターゲット完了後の骨格アニメーションへ追従して生成する必要があるため、
    post フェーズで `vrm_path` / フレーム範囲つきで呼び出す。
    """
    import b_hair_secondary_motion

    ctx = context or {}
    vrm_path = ctx.get("vrm_path")
    frame_start = ctx.get("frame_start")
    frame_end = ctx.get("frame_end")
    if vrm_path is None or frame_start is None or frame_end is None:
        raise ValueError("b_hair_secondary hook requires vrm_path/frame_start/frame_end context")
    return b_hair_secondary_motion.apply_hair_secondary_motion(
        vrm_arm, vrm_path, frame_start, frame_end
    )


# setup: リターゲット前の構造・モディファイア系フック
# post: リターゲット完了後のキー生成系フック（vrm_path/フレーム範囲が必要）
HOOKS: dict[str, dict] = {
    "vroid_cloth_shoulder": {"phase": "setup", "func": apply_vroid_cloth_shoulder_hook},
    "b_hair_secondary": {"phase": "post", "func": apply_b_hair_secondary_hook},
}


def apply_deformation_hooks(vrm_arm, profiles, phase="setup", context=None):
    """カンマ区切りの profile 名に対応する非破壊フックを順に適用する.

    phase は "setup"（リターゲット前）または "post"（リターゲット後）。
    post フェーズのフックには context（vrm_path/frame_start/frame_end）を渡す。
    """
    if isinstance(profiles, str):
        names = [name.strip() for name in profiles.split(",") if name.strip()]
    else:
        names = list(profiles or [])
    for name in names:
        if name in ("none", "off", "disabled"):
            continue
        entry = HOOKS.get(name)
        if entry is None:
            raise ValueError(f"unknown deformation hook: {name} (available: {', '.join(sorted(HOOKS))})")
        if entry["phase"] != phase:
            continue
        if entry["phase"] == "post":
            entry["func"](vrm_arm, context)
        else:
            entry["func"](vrm_arm)
