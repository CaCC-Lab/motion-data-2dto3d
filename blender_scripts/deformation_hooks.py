"""実行時限定の非破壊デフォメーションフック.

VRM/GLB のソース資産は書き換えず、Blender へ import されたメッシュへ
モディファイアを追加するだけの後処理を登録する。髪・衣装などの独立モジュールを
同じ入口へ追加できるように、profile 名から適用関数へディスパッチする。
"""

from typing import Callable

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


def select_upper_cloth_vertices(obj, z_min=1.30, z_full=1.42):
    """上衣の襟・肩口にある頂点を、高さに応じた重みつきで返す.

    VRoid モデルの上衣材料（Tops）を対象にする。二元選択にするとモディファイアの
    境界が新しい折れ目になるため、z_min〜z_full でフェザーする。
    """
    cloth_indices = _cloth_material_indices(obj)
    if not cloth_indices:
        return {}

    candidates = set()
    for poly in obj.data.polygons:
        if poly.material_index in cloth_indices:
            candidates.update(poly.vertices)

    weights = {}
    for index in candidates:
        co = obj.data.vertices[index].co
        if co.z >= z_min:
            # 薄い多層衣装では fractional weight が部分平滑化の段差を作るため、
            # 領域内は一律1.0とし、モディファイアの boundary pin で外縁を固定する。
            weights[index] = 1.0
    return weights


def add_corrective_shoulder_smooth(obj, vertex_weights, factor=1.0, iterations=8):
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


HOOKS: dict[str, Callable] = {
    "vroid_cloth_shoulder": apply_vroid_cloth_shoulder_hook,
}


def apply_deformation_hooks(vrm_arm, profiles):
    """カンマ区切りの profile 名に対応する非破壊フックを順に適用する."""
    if isinstance(profiles, str):
        names = [name.strip() for name in profiles.split(",") if name.strip()]
    else:
        names = list(profiles or [])
    for name in names:
        if name in ("none", "off", "disabled"):
            continue
        hook = HOOKS.get(name)
        if hook is None:
            raise ValueError(f"unknown deformation hook: {name} (available: {', '.join(sorted(HOOKS))})")
        hook(vrm_arm)
