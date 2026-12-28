"""2D再投影整合による単眼3D姿勢の最適化精製."""

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import numpy as np
from scipy.optimize import least_squares, minimize
from scipy.spatial.transform import Rotation

from video_motion_extraction.joint_mapping import coco_to_h36m_keypoints

H36M_BONES: Tuple[Tuple[int, int], ...] = (
    (1, 0), (2, 1), (3, 2),
    (4, 0), (5, 4), (6, 5),
    (7, 0), (8, 7), (9, 8), (10, 9),
    (11, 8), (12, 11), (13, 12),
    (14, 8), (15, 14), (16, 15),
)

_DIRECT_CONFIDENCE_MAP = {
    1: 12, 2: 14, 3: 16, 4: 11, 5: 13, 6: 15,
    9: 0, 11: 5, 12: 7, 13: 9, 14: 6, 15: 8, 16: 10,
}
_MIDPOINT_CONFIDENCE_MAP = {
    0: (11, 12),
    7: (5, 6, 11, 12),
    8: (5, 6),
    10: (3, 4),
}


@dataclass
class ReprojectionRefinementConfig:
    """再投影精製の重み付け設定."""

    reprojection_weight: float = 1.0
    upstream_prior_weight: float = 3.0
    depth_deviation_weight: float = 30.0
    absolute_depth_weight: float = 20.0
    bone_length_weight: float = 300.0
    velocity_weight: float = 3000.0
    acceleration_weight: float = 30000.0
    ground_weight: float = 20.0
    length_margin: float = 1.08
    length_floor_ratio: float = 0.65
    max_iterations: int = 700
    camera_model: str = "physical_weak_perspective"


@dataclass
class ReprojectionRefinementResult:
    """再投影精製の結果."""

    positions: np.ndarray
    camera_matrix: np.ndarray
    bone_lengths: np.ndarray
    optimizer_success: bool
    optimizer_message: str
    iterations: int
    metrics: Dict[str, float]


def coco_to_h36m_confidence(confidence: np.ndarray) -> np.ndarray:
    """COCO順の関節信頼度をH36M順へ変換する."""
    arr = np.asarray(confidence, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[np.newaxis]
        squeeze = True
    else:
        squeeze = False
    h36m = np.zeros((arr.shape[0], 17), dtype=np.float64)
    for h36m_idx, coco_idx in _DIRECT_CONFIDENCE_MAP.items():
        h36m[:, h36m_idx] = arr[:, coco_idx]
    for h36m_idx, coco_indices in _MIDPOINT_CONFIDENCE_MAP.items():
        h36m[:, h36m_idx] = arr[:, list(coco_indices)].mean(axis=1)
    return h36m[0] if squeeze else h36m


def normalize_h36m_keypoints(
    keypoints_coco: np.ndarray,
    image_width: float,
    image_height: float,
) -> np.ndarray:
    """Converter3Dと同じ等方スケーリングでCOCO 2D点をH36M正規化座標へ変換する."""
    h36m = coco_to_h36m_keypoints(np.asarray(keypoints_coco, dtype=np.float64))
    scale = max(float(image_width), float(image_height))
    normalized = h36m.copy()
    normalized[:, :, 0] = h36m[:, :, 0] / scale - float(image_width) / (2.0 * scale)
    normalized[:, :, 1] = h36m[:, :, 1] / scale - float(image_height) / (2.0 * scale)
    return normalized


def fit_weak_perspective_camera(
    positions_3d: np.ndarray,
    keypoints_2d: np.ndarray,
    confidence: np.ndarray,
) -> np.ndarray:
    """上流3D推定と2D観測から弱透視アフィンカメラを加重最小二乗で推定する."""
    pos = np.asarray(positions_3d, dtype=np.float64)
    target = np.asarray(keypoints_2d, dtype=np.float64)
    weights = np.asarray(confidence, dtype=np.float64)
    points = pos.reshape(-1, 3)
    observed = target.reshape(-1, 2)
    w = weights.reshape(-1)
    design = np.concatenate([points, np.ones((len(points), 1))], axis=1)
    sqrt_w = np.sqrt(np.maximum(w, 1e-3))
    weighted_design = design * sqrt_w[:, None]
    rows = []
    for channel in range(2):
        rows.append(
            np.linalg.lstsq(
                weighted_design,
                observed[:, channel] * sqrt_w,
                rcond=None,
            )[0]
        )
    return np.asarray(rows, dtype=np.float64)


def fit_physical_weak_perspective_camera(
    positions_3d: np.ndarray,
    keypoints_2d: np.ndarray,
    confidence: np.ndarray,
) -> np.ndarray:
    """等方スケールと直交性を持つ弱透視カメラを非線形最小二乗で推定する.

    自由アフィン行列は行ベクトルの尺度差とせん断を許すため、画像への適合を
    稼ぐ代わりに物理的にありえない描画視点を作りうる。ここでは回転行列の
    最初の2行と共通スケールに制限し、カメラ幾何として再現可能な投影だけを
    許す。
    """
    affine_camera = fit_weak_perspective_camera(positions_3d, keypoints_2d, confidence)
    rows = affine_camera[:, :3]
    row_directions = np.vstack([
        rows[0] / (np.linalg.norm(rows[0]) + 1e-12),
        rows[1] / (np.linalg.norm(rows[1]) + 1e-12),
    ])
    third = np.cross(row_directions[0], row_directions[1])
    basis = np.vstack([row_directions, third])
    u_matrix, _, vt_matrix = np.linalg.svd(basis)
    initial_rotation = u_matrix @ vt_matrix
    if np.linalg.det(initial_rotation) < 0.0:
        u_matrix[:, -1] *= -1.0
        initial_rotation = u_matrix @ vt_matrix
    initial_scale = (np.linalg.norm(rows[0]) + np.linalg.norm(rows[1])) / 2.0

    pos = np.asarray(positions_3d, dtype=np.float64).reshape(-1, 3)
    target = np.asarray(keypoints_2d, dtype=np.float64).reshape(-1, 2)
    weights = np.asarray(confidence, dtype=np.float64).reshape(-1)
    sqrt_weights = np.sqrt(np.maximum(weights, 1e-3))

    def unpack(parameters: np.ndarray) -> Tuple[np.ndarray, float, np.ndarray]:
        rotation = Rotation.from_rotvec(parameters[:3]).as_matrix()
        translation = parameters[3:5]
        scale = float(np.exp(parameters[5]))
        return rotation, scale, translation

    def residuals(parameters: np.ndarray) -> np.ndarray:
        rotation, scale, translation = unpack(parameters)
        projected = (pos @ rotation[:2].T) * scale + translation
        return ((projected - target) * sqrt_weights[:, None]).ravel()

    initial = np.concatenate([
        Rotation.from_matrix(initial_rotation).as_rotvec(),
        affine_camera[:, 3],
        [np.log(max(initial_scale, 1e-9))],
    ])
    result = least_squares(residuals, initial, method="lm", max_nfev=1000)
    rotation, scale, translation = unpack(result.x)
    camera = np.zeros((2, 4), dtype=np.float64)
    camera[:, :3] = scale * rotation[:2]
    camera[:, 3] = translation
    return camera


def estimate_adaptive_bone_lengths(
    positions_3d: np.ndarray,
    keypoints_2d: np.ndarray,
    camera_matrix: np.ndarray,
    margin: float,
    floor_ratio: float,
) -> np.ndarray:
    """2D投影長と上流骨長から時間一定の骨長を推定する.

    単眼リフティングでは深度幻視によって上流骨長が過大になりやすい。
    投影長は真の骨長の下界なので、その90パーセンタイルに余裕率を掛け、
    上流中央値の一定割合を下位限界として骨長を推定する。
    """
    pos = np.asarray(positions_3d, dtype=np.float64)
    upstream_lengths = np.array([
        np.median(np.linalg.norm(pos[:, child] - pos[:, parent], axis=1))
        for child, parent in H36M_BONES
    ])
    rotation_rows = camera_matrix[:, :3]
    projection_scale = (np.linalg.norm(rotation_rows[0]) + np.linalg.norm(rotation_rows[1])) / 2.0
    lengths = []
    for bone_index, (child, parent) in enumerate(H36M_BONES):
        projected = np.linalg.norm(keypoints_2d[:, child] - keypoints_2d[:, parent], axis=1)
        visible_length = np.percentile(projected / max(projection_scale, 1e-9), 90) * margin
        lengths.append(max(visible_length, upstream_lengths[bone_index] * floor_ratio))
    return np.asarray(lengths, dtype=np.float64)


def evaluate_reprojection(
    positions_3d: np.ndarray,
    keypoints_2d: np.ndarray,
    confidence: np.ndarray,
    camera_matrix: np.ndarray,
    image_scale: float,
) -> Dict[str, float]:
    """弱透視カメラでの2D再投影誤差をピクセル相当で返す."""
    rotation_rows = camera_matrix[:, :3]
    translation = camera_matrix[:, 3]
    projected = (positions_3d @ rotation_rows.T + translation) * image_scale
    error = projected - keypoints_2d * image_scale
    squared = np.sum(error * error, axis=2)
    distance = np.sqrt(squared)
    weighted_sum = float(np.sum(confidence))
    return {
        "weighted_mean_px": float(np.sum(confidence * distance) / max(weighted_sum, 1e-9)),
        "weighted_rms_px": float(np.sqrt(np.sum(confidence * squared) / max(weighted_sum, 1e-9))),
        "unweighted_rms_px": float(np.sqrt(np.mean(squared))),
        "p90_px": float(np.percentile(distance, 90)),
    }


def refine_positions_reprojection(
    positions_3d: np.ndarray,
    keypoints_coco: np.ndarray,
    confidence_coco: np.ndarray,
    image_width: float,
    image_height: float,
    config: Optional[ReprojectionRefinementConfig] = None,
) -> ReprojectionRefinementResult:
    """2D再投影・骨長・時間連続性・深度事前を統合した全フレーム最適化を行う.

    フレーム番号や姿勢種別には依存せず、全フレーム共通の弱透視カメラと
    時間一定骨長を推定する。深度方向は観測できないため、Hip相対の絶対深度を
    部位別に抑える低複雑度事前と、上流推定からの変位事前を併用する。
    """
    cfg = config or ReprojectionRefinementConfig()
    initial = np.asarray(positions_3d, dtype=np.float64).copy()
    keypoints_2d = normalize_h36m_keypoints(keypoints_coco, image_width, image_height)
    confidence = coco_to_h36m_confidence(confidence_coco).astype(np.float64)
    if cfg.camera_model == "affine":
        camera = fit_weak_perspective_camera(initial, keypoints_2d, confidence)
    elif cfg.camera_model == "physical_weak_perspective":
        camera = fit_physical_weak_perspective_camera(initial, keypoints_2d, confidence)
    else:
        raise ValueError(f"Unsupported camera_model: {cfg.camera_model}")
    rotation_rows = camera[:, :3]
    translation = camera[:, 3]
    image_scale = max(float(image_width), float(image_height))
    bone_lengths = estimate_adaptive_bone_lengths(
        initial,
        keypoints_2d,
        camera,
        cfg.length_margin,
        cfg.length_floor_ratio,
    )

    frame_count, joint_count, _ = initial.shape
    depth_axis = np.cross(rotation_rows[0], rotation_rows[1])
    depth_axis = depth_axis / (np.linalg.norm(depth_axis) + 1e-12)

    # 体幹・頭部は深度幻視の影響が大きく、四肢末端は実深度を残す。
    absolute_depth_joint_scale = np.array([
        0.0, 0.5, 0.35, 0.25,
        0.5, 0.35, 0.25,
        1.0, 1.0, 0.8, 0.8,
        0.7, 0.35, 0.2,
        0.7, 0.35, 0.2,
    ])
    bone_term_scale = np.array([
        0.4, 1.0, 1.0,
        0.4, 1.0, 1.0,
        0.25, 0.25, 0.15, 0.15,
        0.4, 0.7, 0.7,
        0.4, 0.7, 0.7,
    ])

    def objective_and_gradient(x: np.ndarray) -> Tuple[float, np.ndarray]:
        positions = x.reshape(frame_count, joint_count, 3)
        delta = positions - initial
        gradient = np.zeros_like(positions)

        projected = (positions @ rotation_rows.T + translation) * image_scale
        reprojection_error = projected - keypoints_2d * image_scale
        confidence_3d = confidence[:, :, None]
        value = cfg.reprojection_weight * np.sum(confidence_3d * reprojection_error**2)
        reprojection_gradient = 2.0 * cfg.reprojection_weight * confidence_3d * reprojection_error
        gradient += (reprojection_gradient @ rotation_rows) * image_scale

        value += cfg.upstream_prior_weight * np.sum(delta**2)
        gradient += 2.0 * cfg.upstream_prior_weight * delta

        depth_deviation = delta @ depth_axis
        value += cfg.depth_deviation_weight * np.sum(depth_deviation**2)
        gradient += (
            2.0 * cfg.depth_deviation_weight
            * depth_deviation[:, :, None]
            * depth_axis[None, None, :]
        )

        if cfg.absolute_depth_weight:
            relative = positions - positions[:, 0:1, :]
            absolute_depth = relative @ depth_axis
            scaled_depth = absolute_depth_joint_scale[None, :] * absolute_depth**2
            value += cfg.absolute_depth_weight * np.sum(scaled_depth)
            joint_depth_gradient = (
                2.0 * cfg.absolute_depth_weight
                * absolute_depth_joint_scale[None, :, None]
                * absolute_depth[:, :, None]
                * depth_axis[None, None, :]
            )
            gradient += joint_depth_gradient
            gradient[:, 0, :] -= joint_depth_gradient.sum(axis=1)

        for bone_index, (child, parent) in enumerate(H36M_BONES):
            vector = positions[:, child] - positions[:, parent]
            length = np.linalg.norm(vector, axis=1) + 1e-9
            residual = length - bone_lengths[bone_index]
            coefficient = cfg.bone_length_weight * bone_term_scale[bone_index]
            value += coefficient * np.sum(residual**2)
            bone_gradient = coefficient * 2.0 * residual[:, None] * vector / length[:, None]
            gradient[:, child] += bone_gradient
            gradient[:, parent] -= bone_gradient

        if frame_count > 1:
            velocity = positions[1:] - positions[:-1]
            value += cfg.velocity_weight * np.sum(velocity**2)
            gradient[:-1] -= 2.0 * cfg.velocity_weight * velocity
            gradient[1:] += 2.0 * cfg.velocity_weight * velocity
        if frame_count > 2:
            acceleration = positions[2:] - 2.0 * positions[1:-1] + positions[:-2]
            value += cfg.acceleration_weight * np.sum(acceleration**2)
            gradient[2:] += 2.0 * cfg.acceleration_weight * acceleration
            gradient[1:-1] -= 4.0 * cfg.acceleration_weight * acceleration
            gradient[:-2] += 2.0 * cfg.acceleration_weight * acceleration

        for foot_index in (3, 6):
            penetration = np.minimum(positions[:, foot_index, 1] + 0.02, 0.0)
            value += cfg.ground_weight * np.sum(penetration**2)
            gradient[:, foot_index, 1] += 2.0 * cfg.ground_weight * penetration

        return float(value), gradient.ravel()

    result = minimize(
        objective_and_gradient,
        initial.ravel(),
        jac=True,
        method="L-BFGS-B",
        options={
            "maxiter": cfg.max_iterations,
            "ftol": 1e-7,
            "gtol": 1e-4,
            "maxls": 30,
        },
    )
    refined = result.x.reshape(frame_count, joint_count, 3).astype(np.float32)
    metrics = evaluate_reprojection(
        refined.astype(np.float64),
        keypoints_2d,
        confidence,
        camera,
        image_scale,
    )
    metrics.update({
        "mean_absolute_delta": float(np.mean(np.abs(refined - initial))),
        "max_absolute_delta": float(np.max(np.abs(refined - initial))),
        "objective_value": float(result.fun),
    })
    return ReprojectionRefinementResult(
        positions=refined,
        camera_matrix=camera,
        bone_lengths=bone_lengths,
        optimizer_success=bool(result.success),
        optimizer_message=str(result.message),
        iterations=int(getattr(result, "nit", 0)),
        metrics=metrics,
    )
