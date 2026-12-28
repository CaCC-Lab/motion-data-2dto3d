"""B標準VRM髪セカンダリ運動モジュールの非Blender単体テスト."""

import importlib.util
import math
import sys
from pathlib import Path

import pytest


def _load_module():
    path = Path(__file__).resolve().parent.parent / "blender_scripts" / "b_hair_secondary_motion.py"
    spec = importlib.util.spec_from_file_location("b_hair_secondary_motion", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


hair_motion = _load_module()


def _chain_params(count=3):
    return [
        hair_motion.SpringJoint(
            node=i,
            name=f"Hair{i}",
            hit_radius=0.01,
            stiffness=0.7,
            gravity_power=0.0,
            drag_force=0.4,
        )
        for i in range(count)
    ]


class TestSpringBoneMetadata:
    def test_extract_hair_chains_reads_vrmc_springbone(self):
        gltf = {
            "nodes": [
                {"name": "J_Bip_C_Head", "children": [1]},
                {"name": "J_Sec_Hair1_01", "children": [2]},
                {"name": "J_Sec_Hair2_01", "children": [3]},
                {"name": "J_Sec_Hair2_01_end"},
            ],
            "extensions": {
                "VRMC_springBone": {
                    "springs": [
                        {"name": "Bust", "joints": [{"node": 0}, {"node": 1}]},
                        {
                            "name": "Hair",
                            "joints": [
                                {
                                    "node": 1,
                                    "hitRadius": 0.02,
                                    "stiffness": 0.8,
                                    "gravityPower": 0.5,
                                    "gravityDir": [0, -1, 0],
                                    "dragForce": 0.4,
                                },
                                {"node": 2, "stiffness": 0.75},
                                {"node": 3},
                            ],
                            "colliderGroups": [3],
                        },
                    ]
                }
            },
        }

        chains = hair_motion.extract_hair_chains(gltf)

        assert len(chains) == 1
        assert chains[0].bone_names == ("J_Sec_Hair1_01", "J_Sec_Hair2_01", "J_Sec_Hair2_01_end")
        assert chains[0].joints[0].gravity_power == 0.5
        assert chains[0].collider_group_indices == (3,)

    def test_hierarchy_fallback_finds_hair_chain(self):
        gltf = {
            "nodes": [
                {"name": "J_Bip_C_Head", "children": [1]},
                {"name": "J_Sec_Hair1_01", "children": [2]},
                {"name": "J_Sec_Hair2_01", "children": [3]},
                {"name": "J_Sec_Hair2_01_end"},
            ],
            "extensions": {},
        }

        chains = hair_motion.hierarchy_hair_chains(gltf)

        assert len(chains) == 1
        assert chains[0].bone_names[-1] == "J_Sec_Hair2_01_end"

    def test_gltf_gravity_vector_converts_to_blender_down(self):
        assert hair_motion.gltf_vector_to_blender((0.0, -1.0, 0.0)) == (0.0, 0.0, -1.0)


class TestSecondaryMotionPhysics:
    def test_horizontal_chain_droops_under_gravity(self):
        base = [(0.0, 0.0, 1.5), (0.1, 0.0, 1.5), (0.2, 0.0, 1.5)]
        positions = list(base)
        velocities = [(0.0, 0.0, 0.0) for _ in base]
        lengths = [0.1, 0.1]
        params = _chain_params(3)

        for _ in range(40):
            positions, velocities = hair_motion.solve_chain_step(
                base,
                positions,
                velocities,
                lengths,
                params,
                dt=0.04,
                min_gravity_power=0.3,
            )

        assert positions[2][2] < base[2][2] - 0.02
        assert hair_motion.horizontal_extent_ratio(positions[0], positions[2]) < 0.9
        assert hair_motion.segment_gravity_angle_degrees(positions[0], positions[2]) < 80.0

    def test_segment_lengths_are_preserved(self):
        base = [(0.0, 0.0, 1.5), (0.1, 0.0, 1.5), (0.2, 0.0, 1.5)]
        positions = list(base)
        velocities = [(0.0, 0.0, 0.0) for _ in base]
        lengths = [0.1, 0.1]

        positions, _ = hair_motion.solve_chain_step(
            base,
            positions,
            velocities,
            lengths,
            _chain_params(3),
            dt=0.04,
        )

        for i, expected in enumerate(lengths):
            actual = hair_motion.v_length(hair_motion.v_sub(positions[i + 1], positions[i]))
            assert actual == pytest.approx(expected, abs=1e-5)


    def test_child_spring_uses_rigid_offset_not_absolute_base_position(self):
        target = hair_motion.rigid_spring_target(
            parent_position=(0.0, 0.0, -0.1),
            base_parent_position=(0.1, 0.0, 0.0),
            base_joint_position=(0.2, 0.0, 0.0),
        )

        assert target == pytest.approx((0.1, 0.0, -0.1))

    def test_sphere_collision_pushes_hair_out(self):
        collider = hair_motion.SphereCollider((0.15, 0.0, 1.5), 0.06)
        base = [(0.0, 0.0, 1.5), (0.1, 0.0, 1.5), (0.2, 0.0, 1.5)]
        positions = list(base)
        velocities = [(0.0, 0.0, 0.0) for _ in base]

        positions, _ = hair_motion.solve_chain_step(
            base,
            positions,
            velocities,
            [0.1, 0.1],
            _chain_params(3),
            dt=0.04,
            colliders=[collider],
        )

        distance = hair_motion.v_length(hair_motion.v_sub(positions[2], collider.center))
        assert distance >= collider.radius + 0.009

    def test_damped_motion_remains_finite_when_root_moves(self):
        positions = [(0.0, 0.0, 1.5), (0.1, 0.0, 1.5), (0.2, 0.0, 1.5)]
        velocities = [(0.0, 0.0, 0.0) for _ in positions]
        lengths = [0.1, 0.1]
        params = _chain_params(3)

        for frame in range(100):
            x = 0.2 * math.sin(frame * 0.2)
            base = [(x, 0.0, 1.5), (x + 0.1, 0.0, 1.5), (x + 0.2, 0.0, 1.5)]
            positions, velocities = hair_motion.solve_chain_step(
                base,
                positions,
                velocities,
                lengths,
                params,
                dt=0.04,
            )
            assert all(math.isfinite(v) for point in positions for v in point)

        speed = max(hair_motion.v_length(v) for v in velocities)
        assert speed < 3.0


class TestGeometryMetrics:
    def test_horizontal_ratio(self):
        assert hair_motion.horizontal_extent_ratio((0, 0, 0), (1, 0, 0)) == pytest.approx(1.0)
        assert hair_motion.horizontal_extent_ratio((0, 0, 0), (0, 0, -1)) == pytest.approx(0.0)

    def test_gravity_angle(self):
        assert hair_motion.segment_gravity_angle_degrees((0, 0, 0), (0, 0, -1)) == pytest.approx(0.0)
        assert hair_motion.segment_gravity_angle_degrees((0, 0, 0), (1, 0, 0)) == pytest.approx(90.0)
