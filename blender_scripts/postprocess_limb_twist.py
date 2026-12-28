"""GLBアニメーションの四肢ツイストを解剖学的拘束で後補正する.

リターゲット出力GLBを読み、BVHの位置データから測った屈曲平面の法線に
四肢ボーンの参照軸が一致するよう、世界空間の実測フィードバックで
ボーン軸まわりのツイストを収束補正して再エクスポートする。

使い方:
    blender --background --python postprocess_limb_twist.py -- input.glb input.bvh output.glb
"""
import math
import sys
from pathlib import Path

import bpy
from mathutils import Quaternion, Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util  # noqa: E402

from retarget_bvh_to_vrm import plane_normal  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "retarget_rules",
    Path(__file__).resolve().parent.parent / "src" / "video_motion_extraction" / "retarget_rules.py",
)
retarget_rules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retarget_rules)


def main():
    argv = sys.argv[sys.argv.index("--") + 1:]
    glb_in, bvh_path, glb_out = argv[0], argv[1], argv[2]

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.render.fps = 25
    bpy.context.scene.render.fps_base = 1.0
    bpy.ops.import_scene.gltf(filepath=glb_in)
    arm = next(o for o in bpy.data.objects if o.type == "ARMATURE")
    scene = bpy.context.scene

    # BVHの位置データ（生値 → Blender世界座標 (x,-z,y) に変換）
    sys.path.insert(0, "/home/ubuntu/work/anatomy")
    from bvhparse import parse_bvh, positions
    joints, data = parse_bvh(bvh_path)
    positions_by_frame = {}
    for i, row in enumerate(data):
        raw = positions(joints, row)
        positions_by_frame[i + 1] = {k: Vector((v[0], -v[2], v[1])) for k, v in raw.items()}

    constrained = [
        ("J_Bip_L_UpperArm", ("LShoulder", "LElbow", "LWrist")),
        ("J_Bip_L_LowerArm", ("LShoulder", "LElbow", "LWrist")),
        ("J_Bip_R_UpperArm", ("RShoulder", "RElbow", "RWrist")),
        ("J_Bip_R_LowerArm", ("RShoulder", "RElbow", "RWrist")),
        ("J_Bip_L_UpperLeg", ("LHip", "LKnee", "LFoot")),
        ("J_Bip_L_LowerLeg", ("LHip", "LKnee", "LFoot")),
        ("J_Bip_R_UpperLeg", ("RHip", "RKnee", "RFoot")),
        ("J_Bip_R_LowerLeg", ("RHip", "RKnee", "RFoot")),
    ]

    frame_start, frame_end = int(scene.frame_start), int(scene.frame_end)
    n_corrected = 0
    for frame in range(frame_start, frame_end + 1):
        pos = positions_by_frame.get(frame)
        if pos is None:
            continue
        scene.frame_set(frame)
        normals = {}
        for bone_name, chain in constrained:
            n = plane_normal(pos, chain[0], chain[1], chain[2])
            if n is not None:
                normals[bone_name] = n.normalized()
        if not normals:
            continue
        for _pass in range(6):
            bpy.context.view_layer.update()
            residual_max = 0.0
            for bone_name, _chain in constrained:
                n_unit = normals.get(bone_name)
                constraint = retarget_rules.LIMB_TWIST_CONSTRAINTS.get(bone_name)
                pbone = arm.pose.bones.get(bone_name)
                if n_unit is None or constraint is None or pbone is None:
                    continue
                ref_local = Vector(constraint[0])
                desired = n_unit * constraint[1]
                R = (arm.matrix_world @ pbone.matrix).to_3x3()
                bone_y = (R @ Vector((0, 1, 0))).normalized()
                ref_world = R @ ref_local
                rp = ref_world - bone_y * ref_world.dot(bone_y)
                dp = desired - bone_y * desired.dot(bone_y)
                if rp.length < 1e-6 or dp.length < 1e-6:
                    continue
                rp = rp.normalized()
                dp = dp.normalized()
                cos_a = max(-1.0, min(1.0, rp.dot(dp)))
                sin_a = bone_y.dot(rp.cross(dp))
                ang = math.atan2(sin_a, cos_a)
                residual_max = max(residual_max, abs(math.degrees(ang)))
                if abs(ang) < math.radians(2.0):
                    continue
                extra_world = Quaternion(bone_y, ang)
                if pbone.parent:
                    parent_world = arm.matrix_world @ pbone.parent.matrix
                    rest_offset = pbone.bone.parent.matrix_local.inverted() @ pbone.bone.matrix_local
                else:
                    parent_world = arm.matrix_world
                    rest_offset = pbone.bone.matrix_local
                M3 = (parent_world @ rest_offset).to_3x3()
                q_extra_local = M3.inverted().to_quaternion() @ extra_world @ M3.to_quaternion()
                pbone.rotation_quaternion = q_extra_local @ pbone.rotation_quaternion
                pbone.keyframe_insert(data_path="rotation_quaternion", frame=frame)
                n_corrected += 1
            if residual_max < 2.0:
                break
    print(f"twist corrections applied: {n_corrected}")

    bpy.ops.export_scene.gltf(
        filepath=glb_out,
        export_format="GLB",
        export_animations=True,
        export_skins=True,
    )
    print(f"exported: {glb_out}")


if __name__ == "__main__":
    main()
