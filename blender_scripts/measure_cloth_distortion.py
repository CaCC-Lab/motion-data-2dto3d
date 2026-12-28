"""上衣メッシュの三角形エッジ伸長率を Blender 上で計測する.

Usage:
    blender --background --python measure_cloth_distortion.py -- input.blend [frame ...]
"""

import sys

import bpy


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if not argv:
        raise SystemExit("usage: measure_cloth_distortion.py -- input.blend [frame ...]")
    return argv[0], [int(x) for x in argv[1:]] or [100, 150, 210]


def percentile(values, q):
    values = sorted(values)
    if not values:
        return 0.0
    pos = (len(values) - 1) * q / 100.0
    low = int(pos)
    high = min(low + 1, len(values) - 1)
    frac = pos - low
    return values[low] * (1.0 - frac) + values[high] * frac


def main():
    blend_path, frames = parse_args()
    bpy.ops.wm.open_mainfile(filepath=blend_path)
    obj = bpy.data.objects.get("Body")
    if obj is None:
        meshes = [o for o in bpy.data.objects if o.type == "MESH"]
        if not meshes:
            raise RuntimeError("mesh not found")
        obj = max(meshes, key=lambda o: len(o.data.vertices))

    cloth_indices = [
        index
        for index, material in enumerate(obj.data.materials)
        if material and "Tops" in material.name
    ]
    triangles = []
    for poly in obj.data.polygons:
        if poly.material_index not in cloth_indices or len(poly.vertices) != 3:
            continue
        ids = list(poly.vertices)
        rest = [obj.data.vertices[i].co for i in ids]
        rest_max = max((rest[a] - rest[b]).length for a, b in ((0, 1), (1, 2), (2, 0)))
        if rest_max > 1e-6:
            triangles.append((ids, rest_max))

    for frame in frames:
        bpy.context.scene.frame_set(frame)
        bpy.context.view_layer.update()
        deps = bpy.context.evaluated_depsgraph_get()
        evaluated = obj.evaluated_get(deps)
        mesh = evaluated.to_mesh()
        ratios = []
        for ids, rest_max in triangles:
            posed = [evaluated.matrix_world @ mesh.vertices[i].co for i in ids]
            posed_max = max((posed[a] - posed[b]).length for a, b in ((0, 1), (1, 2), (2, 0)))
            ratios.append(posed_max / rest_max)
        evaluated.to_mesh_clear()
        print(
            f"frame {frame}: max={max(ratios):.2f} p99={percentile(ratios, 99):.2f} "
            f"p95={percentile(ratios, 95):.2f} mean={sum(ratios) / len(ratios):.3f} "
            f"gt2={sum(1 for x in ratios if x > 2.0)} gt3={sum(1 for x in ratios if x > 3.0)}"
        )


if __name__ == "__main__":
    main()
