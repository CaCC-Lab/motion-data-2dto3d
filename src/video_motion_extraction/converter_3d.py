"""Converter3D: 2D→3D変換コンポーネント."""

import errno
import json
import math
import os
import stat
from contextlib import suppress
from pathlib import Path
from typing import Dict, List, Optional
from uuid import uuid4

import numpy as np
from scipy.ndimage import gaussian_filter
from scipy.spatial.transform import Rotation

try:
    import torch
except ImportError:  # torchはoptional依存。未導入時はモデル未ロードとなり参照されない
    torch = None  # type: ignore[assignment]

from video_motion_extraction import gpu_manager, logger
from video_motion_extraction.config import Converter3DConfig
from video_motion_extraction.errors import ModelNotAvailableError
from video_motion_extraction.joint_mapping import (
    H36M_HIERARCHY,
    H36M_JOINT_NAMES,
    coco_to_h36m_keypoints,
)
from video_motion_extraction.models import (
    Motion3DData,
    Motion3DFrame,
    Pose2DSequence,
)
from video_motion_extraction.pose_refinement import refine_positions_reprojection
from video_motion_extraction.quaternion_utils import estimate_pelvis_rotation, positions_to_quaternions
from video_motion_extraction.validators import validate_output_path
from video_motion_extraction.videopose3d_model import load_videopose3d_model


def _write_output(output_path: str, text: str) -> None:
    """同じディレクトリで書き込みを完了してから出力先を置換する。"""
    created: List[Path] = []
    temporary = None
    try:
        path = Path(output_path)
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            mode = None
        else:
            if stat.S_ISDIR(mode):
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), output_path)
            # 親への書き込み権限だけで読み取り専用ファイルを置換しない。
            if not stat.S_ISREG(mode) or not os.access(path, os.W_OK):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), output_path)

        missing = []
        for parent in path.parents:
            if parent.exists():
                break
            missing.append(parent)
        for parent in reversed(missing):
            try:
                parent.mkdir()
            except FileExistsError:
                if not parent.is_dir():
                    raise
            else:
                created.append(parent)

        candidate = path.parent / f".{uuid4().hex}.tmp"
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if mode is not None else 0o666)
        temporary = candidate
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        if mode is not None:
            temporary.chmod(mode & 0o777)
        temporary.replace(path)
        temporary = None
        created.clear()
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, output_path) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        for parent in reversed(created):
            with suppress(OSError):
                parent.rmdir()


def camera_to_world(positions: np.ndarray) -> np.ndarray:
    """カメラ座標を世界座標（右手系・Y-up）に変換する.

    VideoPose3D の出力はカメラ座標（X=右、Y=下、Z=奥）。X 軸まわりに 180° 回転し
    ``(x, y, z) → (x, -y, -z)`` とする。行列式 +1 の回転なので左右は入れ替わらず、
    カメラに正対した人物の前方が +Z、人物の左が +X になる（要件 8.3, 8.4）。

    Args:
        positions: (..., 3) の関節位置

    Returns:
        変換後の関節位置（入力と同じ形状の新しい配列）
    """
    world = np.array(positions, copy=True)
    world[..., 1] = -world[..., 1]
    world[..., 2] = -world[..., 2]
    return world


def _correct_backward_lean(positions_3d, logger=None, back_limit_deg=10.0):
    """後傾ピッチの解剖学的補正（体幹を支持可能な直立・前傾範囲に収める）.

    矢状面（LHip-RHip の側方軸に垂直な面）で脊柱の後傾ピッチを測り、
    閾値を超えるフレームだけ、低い方の足を支点に側方軸まわりで剛体回転して
    後傾を閾値まで戻す。剛体回転のため関節角・骨長・左右整合は保存され、
    支持脚の位置も不変（滑りを生じない）。前傾は補正しない。

    Args:
        positions_3d: (T, 17, 3) Y-up 世界座標。H36M順。
        logger: ロガー（任意）。
        back_limit_deg: 許容する後傾の上限（度）。

    Returns:
        補正後の positions_3d。
    """
    arr = positions_3d.astype(np.float64).copy()
    t = len(arr)
    HIP, THORAX, NOSE, LHIP, RHIP, LFOOT, RFOOT = 0, 8, 9, 4, 1, 6, 3

    d = arr[: min(30, t), NOSE] - arr[: min(30, t), THORAX]
    fwd = np.array([d[:, 0].mean(), 0.0, d[:, 2].mean()])
    norm = np.linalg.norm(fwd)
    if norm < 1e-9:
        return positions_3d
    fwd = fwd / norm

    corrected = 0
    angles = []
    for fr in range(t):
        lat = arr[fr, LHIP] - arr[fr, RHIP]
        lat = lat / (np.linalg.norm(lat) + 1e-12)
        sp = arr[fr, THORAX] - arr[fr, HIP]
        sp = sp - lat * float(np.dot(sp, lat))
        spn = sp / (np.linalg.norm(sp) + 1e-12)
        back_component = -(spn[0] * fwd[0] + spn[2] * fwd[2])
        pitch_back = math.degrees(math.atan2(float(back_component), float(spn[1])))
        excess = pitch_back - back_limit_deg
        if excess <= 0.5:
            continue
        foot = arr[fr, LFOOT] if arr[fr, LFOOT, 1] < arr[fr, RFOOT, 1] else arr[fr, RFOOT]
        origin = foot.copy()
        angle = math.radians(excess)
        axis = lat
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        K = np.array([
            [0.0, -axis[2], axis[1]],
            [axis[2], 0.0, -axis[0]],
            [-axis[1], axis[0], 0.0],
        ])
        for sign in (1.0, -1.0):
            R = np.eye(3) + (sin_a * sign) * K + (1 - cos_a) * (K @ K)
            cand = origin + (arr[fr] - origin) @ R.T
            sp2 = cand[THORAX] - cand[HIP]
            sp2 = sp2 - lat * float(np.dot(sp2, lat))
            s2 = sp2 / (np.linalg.norm(sp2) + 1e-12)
            new_back = math.degrees(math.atan2(float(-(s2[0] * fwd[0] + s2[2] * fwd[2])), float(s2[1])))
            if new_back < pitch_back:
                arr[fr] = cand
                corrected += 1
                angles.append(excess)
                break

    if corrected:
        y_min = float(min(arr[:, LFOOT, 1].min(), arr[:, RFOOT, 1].min()))
        arr[:, :, 1] -= y_min
    if logger is not None:
        logger.step(
            "backward_lean_correction",
            context={
                "frames_corrected": corrected,
                "mean_excess_deg": round(float(np.mean(angles)), 1) if angles else 0.0,
                "back_limit_deg": back_limit_deg,
            },
            ai_todo=["verify_visual_quality"],
        )
    return arr.astype(positions_3d.dtype)


class Converter3D:
    """2Dポーズデータを3Dモーションデータに変換するクラス."""

    def __init__(self, config: Optional[Converter3DConfig] = None) -> None:
        self._config = config or Converter3DConfig()
        self._device = gpu_manager.resolve_device(self._config.device)
        self._model_available = False
        self._model = None
        self._try_load_model()
        if self._config.strict and not self._model_available:
            raise ModelNotAvailableError(
                "VideoPose3D model could not be loaded in strict mode. "
                "Run scripts/download_weights.py and verify weights_path."
            )
        logger.step(
            "Converter3D.__init__",
            context={
                "config": str(self._config),
                "device": self._device,
                "model_available": self._model_available,
            },
            ai_todo=["initialize_converter"],
        )

    def _try_load_model(self) -> None:
        """VideoPose3Dモデルの遅延ロードを試行."""
        weights_path = self._config.weights_path
        if weights_path is None:
            # デフォルトパス
            default_path = Path(__file__).parent / "weights" / "pretrained_h36m_cpn.bin"
            if default_path.exists():
                weights_path = str(default_path)

        if weights_path is None or not Path(weights_path).exists():
            self._model_available = False
            logger.warning(
                "Converter3D._try_load_model",
                context={"status": "weights_not_found", "weights_path": weights_path},
                ai_todo=["run_download_weights_script"],
            )
            return

        try:
            model = load_videopose3d_model(
                weights_path=weights_path,
                device=self._device,
                receptive_field=self._config.receptive_field,
            )
            if model is not None:
                self._model = model
                self._model_available = True
                logger.step(
                    "Converter3D._try_load_model",
                    context={"status": "loaded", "weights": weights_path, "device": self._device},
                    ai_todo=[],
                )
            else:
                self._model_available = False
        except Exception as exc:
            self._model_available = False
            logger.warning(
                "Converter3D._try_load_model",
                context={"status": "fallback_to_stub", "reason": str(exc)},
                ai_todo=["verify_weights_file"],
            )

    def convert_to_3d(self, pose_2d: Pose2DSequence) -> Motion3DData:
        """2Dポーズを3Dモーションに変換."""
        num_joints = len(pose_2d.joint_names)
        logger.step(
            "convert_to_3d",
            context={
                "num_frames": len(pose_2d.frames),
                "num_joints": num_joints,
                "model_available": self._model_available,
            },
            ai_todo=["lift_2d_to_3d", "compute_rotations", "normalize_quaternions"],
        )

        if self._model_available and num_joints == 17:
            motion = self._convert_real(pose_2d)
        else:
            motion = self._convert_stub(pose_2d)

        motion.quality_score = self._compute_quality_score(pose_2d, motion)
        if motion.quality_score < self._config.quality_threshold:
            logger.warning(
                "convert_to_3d.quality",
                context={
                    "quality_score": round(motion.quality_score, 3),
                    "threshold": self._config.quality_threshold,
                },
                ai_todo=["review_input_video_quality", "adjust_smoothing_params"],
            )
        return motion

    def _compute_quality_score(
        self, pose_2d: Pose2DSequence, motion: Motion3DData
    ) -> float:
        """3D変換の品質スコアを算出（0.0〜1.0）.

        2D信頼度の平均と、フレーム間の骨長一貫性（変動係数）を組み合わせる。
        骨長が時間方向に安定しているほど3D復元の信頼性が高いとみなす。
        """
        # フレームが無い場合は品質評価不能として最低スコアを返す
        if not pose_2d.frames or not motion.frames:
            return 0.0

        # 成分1: 2D信頼度の平均
        confidences = np.concatenate([f.confidence for f in pose_2d.frames])
        conf_score = float(np.mean(confidences)) if confidences.size > 0 else 0.0

        # 成分2: 骨長の時間的一貫性
        hierarchy = motion.joint_hierarchy
        name_to_idx = {name: i for i, name in enumerate(motion.joint_names)}
        consistency_score = 1.0
        if len(motion.frames) >= 2 and hierarchy:
            positions = np.stack([f.positions for f in motion.frames], axis=0)
            cvs: List[float] = []
            for child, parent in hierarchy.items():
                ci = name_to_idx.get(child)
                pi = name_to_idx.get(parent)
                if ci is None or pi is None:
                    continue
                lengths = np.linalg.norm(
                    positions[:, ci, :] - positions[:, pi, :], axis=1
                )
                mean_len = float(np.mean(lengths))
                if mean_len > 1e-8:
                    cvs.append(float(np.std(lengths)) / mean_len)
            if cvs:
                # 変動係数の平均が0なら1.0、大きいほど0に近づく
                consistency_score = 1.0 / (1.0 + float(np.mean(cvs)) * 5.0)

        score = 0.5 * conf_score + 0.5 * consistency_score
        return float(np.clip(score, 0.0, 1.0))

    def _convert_real(self, pose_2d: Pose2DSequence) -> Motion3DData:
        """VideoPose3Dによる本物の2D→3D変換."""
        logger.step(
            "_convert_real",
            context={"num_frames": len(pose_2d.frames)},
            ai_todo=["coco_to_h36m", "normalize", "infer_3d", "compute_rotations"],
        )

        # 1. 2Dキーポイントを(T,17,2)にスタック
        kps_2d = np.stack([f.keypoints for f in pose_2d.frames], axis=0)  # (T, 17, 2)

        # 1.5. 信頼度ベースフィルタリング: 低信頼度関節を前フレームで補間
        if self._config.confidence_filter:
            for t in range(len(pose_2d.frames)):
                conf = pose_2d.frames[t].confidence  # (17,)
                low_conf = conf < 0.3
                if t > 0 and np.any(low_conf):
                    kps_2d[t, low_conf] = kps_2d[t - 1, low_conf]

        # 2. COCO→H36M関節順に変換
        kps_h36m = coco_to_h36m_keypoints(kps_2d)  # (T, 17, 2)

        # 3. 正規化: VideoPose3D公式方式（等方スケーリング）
        # 解像度はbounding_boxから取得（フレームサイズ）
        res_w = pose_2d.frames[0].bounding_box.width if pose_2d.frames[0].bounding_box else 1920.0
        res_h = pose_2d.frames[0].bounding_box.height if pose_2d.frames[0].bounding_box else 1080.0

        # 等方スケーリング: 長辺基準で正規化しアスペクト比を保持
        # VideoPose3Dは歪みのない入力を前提としている
        scale = max(res_w, res_h)
        kps_normalized = kps_h36m.copy()
        kps_normalized[:, :, 0] = kps_h36m[:, :, 0] / scale - res_w / (2.0 * scale)
        kps_normalized[:, :, 1] = kps_h36m[:, :, 1] / scale - res_h / (2.0 * scale)

        # Hip中心化（ルートモーション用に2D Hip軌跡を保存）
        hip_center = kps_normalized[:, 0:1, :]  # (T, 1, 2)
        hip_2d_trajectory = hip_center[:, 0, :].copy()  # (T, 2) ルートモーション復元用
        kps_normalized = kps_normalized - hip_center

        # 4. VideoPose3D推論
        t = kps_normalized.shape[0]
        input_2d = kps_normalized.reshape(1, t, 17 * 2).astype(np.float32)
        input_tensor = torch.from_numpy(input_2d).to(self._device)

        with torch.no_grad():
            output_3d = self._model(input_tensor)  # (1, T, 17, 3)

        positions_3d = output_3d.cpu().numpy()[0]  # (T, 17, 3)

        # 5. 人体スケールに正規化
        # VideoPose3D出力は正規化入力に対する相対座標。
        # Hip(idx=0)→Head(idx=10)距離で身長を推定し、目標スケールに変換。
        # IQRで外れ値を除外し、安定フレームの中央値を使用。
        # ※ルートモーション加算前に行う（平行移動量を身長に含めないため）
        hip_head_dist = np.linalg.norm(
            positions_3d[:, 10, :] - positions_3d[:, 0, :], axis=1
        )
        q1, q3 = np.percentile(hip_head_dist, [25, 75])
        iqr = q3 - q1
        inlier_mask = (hip_head_dist >= q1 - 1.5 * iqr) & (hip_head_dist <= q3 + 1.5 * iqr)
        inlier_dist = hip_head_dist[inlier_mask]
        body_range = np.median(inlier_dist) if len(inlier_dist) > 0 else np.median(hip_head_dist)
        if body_range > 1e-6:
            target_torso = 0.85  # Hip-Head ≈ 身長の半分
            scale_factor = target_torso / body_range
            positions_3d *= scale_factor

        # 5.1. ルートモーション復元
        # VideoPose3DはHip中心化入力のため、出力はHip相対座標。
        # 保存した2D Hip軌跡を3D出力に再注入して絶対位置を復元する。
        # 単眼カメラの視差圧縮を補正するためスケール係数を適用。
        # 2D X → 3D X（横方向移動）、2D Y → 3D Y（上下移動、Y-down）
        rms = self._config.root_motion_scale
        positions_3d[:, :, 0] += hip_2d_trajectory[:, 0:1] * rms
        positions_3d[:, :, 1] += hip_2d_trajectory[:, 1:2] * rms

        # カメラ座標（Y-down・Z-奥）→ 世界座標（右手系 Y-up）。X軸まわり180°回転
        # （Y だけの反転は鏡像になり、左右が入れ替わる）
        positions_3d = camera_to_world(positions_3d)

        # Y軸を上方向に補正: 最小Y=0（足が地面に接地）
        y_min = np.min(positions_3d[:, :, 1])
        positions_3d[:, :, 1] -= y_min

        # 5.3. グローバル傾き補正
        # VideoPose3Dの単眼深度推定はスパイン方向を正確に復元できず、
        # 全身が垂直から大きく傾くことがある。
        # 全フレーム平均のスパイン方向を計算し、垂直に近づける回転を適用する。
        # Hip(idx=0)とThorax(idx=8)の方向ベクトルで判定。
        hip_positions = positions_3d[:, 0, :]      # (T, 3)
        thorax_positions = positions_3d[:, 8, :]   # (T, 3)
        spine_vectors = thorax_positions - hip_positions  # (T, 3)
        avg_spine = spine_vectors.mean(axis=0)
        avg_spine_norm = avg_spine / (np.linalg.norm(avg_spine) + 1e-8)

        vertical = np.array([0.0, 1.0, 0.0])  # Y-up
        cos_tilt = np.dot(avg_spine_norm, vertical)
        tilt_angle = np.arccos(np.clip(cos_tilt, -1.0, 1.0))
        tilt_deg = np.degrees(tilt_angle)

        if tilt_deg > 8.0:
            # 自然傾斜（8°）を超える場合のみ補正
            natural_lean_rad = np.radians(8.0)
            correction_angle = tilt_angle - natural_lean_rad

            # 回転軸 = spine × vertical
            rot_axis = np.cross(avg_spine_norm, vertical)
            rot_axis_norm = np.linalg.norm(rot_axis)
            if rot_axis_norm <= 1e-6:
                logger.step(
                    "global_tilt_correction",
                    context={
                        "skipped": "antiparallel_spine",
                        "tilt_deg": round(tilt_deg, 1),
                    },
                    ai_todo=["investigate_inverted_skeleton"],
                )
            else:
                rot_axis = rot_axis / rot_axis_norm

                # ロドリゲスの回転公式で全関節を回転
                cos_c = np.cos(correction_angle)
                sin_c = np.sin(correction_angle)
                K = np.array([
                    [0, -rot_axis[2], rot_axis[1]],
                    [rot_axis[2], 0, -rot_axis[0]],
                    [-rot_axis[1], rot_axis[0], 0]
                ])
                R = np.eye(3) + sin_c * K + (1 - cos_c) * (K @ K)

                # Hip中心で回転（ベクトル化）
                hip_pos = positions_3d[:, 0:1, :]  # (T, 1, 3)
                rel = positions_3d - hip_pos
                positions_3d = hip_pos + np.einsum('ij,tkj->tki', R, rel)

                # 接地再調整
                y_min2 = np.min(positions_3d[:, :, 1])
                positions_3d[:, :, 1] -= y_min2

                logger.step(
                    "global_tilt_correction",
                    context={
                        "tilt_deg": round(tilt_deg, 1),
                        "correction_deg": round(np.degrees(correction_angle), 1),
                        "remaining_deg": 8.0,
                    },
                    ai_todo=["verify_visual_quality"],
                )

        # 5.4. 解剖学的体幹制約（後傾ピッチの補正）
        # 単眼3D推定は深度方向の曖昧さから、直立しているはずの局面でも
        # 全身が30°級に後傾して出ることがある（実測: セットアップ期の脊柱が鉛直から37°）。
        # 人体は直立または前傾で支持されるため、矢状面での後傾が閾値を超えるフレームは
        # 支持脚まわりの剛体回転で補正する。関節角・骨長は剛体回転で不変であり、
        # 前傾（スイングの自然な前屈）には不干渉。
        positions_3d = _correct_backward_lean(positions_3d, logger)

        # 5.5. 3Dテンポラルスムージング（時間軸のみにガウシアンフィルタ適用）
        if self._config.smooth_3d_sigma > 0:
            positions_3d = gaussian_filter(
                positions_3d, sigma=[self._config.smooth_3d_sigma, 0, 0]
            )
            # スムージングで境界フレームのY座標が負値になる場合があるため再接地
            y_min_post = np.min(positions_3d[:, :, 1])
            if y_min_post < 0:
                positions_3d[:, :, 1] -= y_min_post

        # 5.6. 2D再投影整合・骨長/時間連続性・深度低複雑度事前による最適化精製
        # VideoPose3D単体の出力は深度方向に自由度を持ち、画像平面の姿勢とも
        # 数十ピクセル単位で乖離することがある。フレーム固有の決め打ちを避け、
        # 全フレーム共通の弱透視カメラと時間一定骨長でCPU最適化する。
        if self._config.reprojection_refine:
            confidence = np.stack([f.confidence for f in pose_2d.frames], axis=0)
            refinement = refine_positions_reprojection(
                positions_3d,
                kps_2d,
                confidence,
                res_w,
                res_h,
            )
            positions_3d = refinement.positions.astype(np.float64)
            logger.step(
                "reprojection_pose_refinement",
                context={
                    "success": refinement.optimizer_success,
                    "iterations": refinement.iterations,
                    "weighted_rms_px": round(refinement.metrics["weighted_rms_px"], 3),
                    "mean_absolute_delta": round(refinement.metrics["mean_absolute_delta"], 4),
                },
                ai_todo=["verify_visual_quality"],
            )

        # 6. クォータニオン回転計算
        motion_frames: List[Motion3DFrame] = []
        for frame_idx in range(t):
            pos = positions_3d[frame_idx]  # (17, 3)
            rot = positions_to_quaternions(pos, H36M_JOINT_NAMES, H36M_HIERARCHY)

            motion_frames.append(
                Motion3DFrame(
                    frame_id=frame_idx,
                    positions=pos.astype(np.float32),
                    rotations=rot.astype(np.float32),
                )
            )

        return Motion3DData(
            frames=motion_frames,
            joint_names=list(H36M_JOINT_NAMES),
            joint_hierarchy=dict(H36M_HIERARCHY),
            fps=pose_2d.fps,
        )

    def _convert_stub(self, pose_2d: Pose2DSequence) -> Motion3DData:
        """スタブ実装による2D→3D変換（フォールバック）."""
        num_joints = len(pose_2d.joint_names)
        motion_frames: List[Motion3DFrame] = []

        for frame_2d in pose_2d.frames:
            positions = np.zeros((num_joints, 3), dtype=np.float32)
            positions[:, 0] = frame_2d.keypoints[:, 0]
            positions[:, 1] = frame_2d.keypoints[:, 1]
            # 2D 画像座標（Y-down）を実変換と同じ世界座標（右手系 Y-up）にそろえる（要件 8.3）
            positions = camera_to_world(positions)

            rotations = np.zeros((num_joints, 4), dtype=np.float32)
            rotations[:, 0] = 1.0  # identity quaternion [w, x, y, z]

            motion_frames.append(
                Motion3DFrame(
                    frame_id=frame_2d.frame_id,
                    positions=positions,
                    rotations=rotations,
                )
            )

        joint_hierarchy: Dict[str, str] = {}
        for i, name in enumerate(pose_2d.joint_names):
            if i > 0:
                joint_hierarchy[name] = pose_2d.joint_names[0]

        return Motion3DData(
            frames=motion_frames,
            joint_names=list(pose_2d.joint_names),
            joint_hierarchy=joint_hierarchy,
            fps=pose_2d.fps,
        )

    def export(
        self, motion_data: Motion3DData, output_path: str, format: str
    ) -> None:
        """指定フォーマットでエクスポート."""
        logger.step(
            "export",
            context={"output_path": output_path, "format": format},
            ai_todo=["validate_path", "select_format", "write_file"],
        )
        # 出力パスのパストラバーサル検証
        output_path = str(validate_output_path(output_path))

        motion_data.validate_fps()
        if not motion_data.frames:
            raise ValueError(f"Cannot export motion without frames: {output_path}")
        num_joints = len(motion_data.joint_names)
        for frame in motion_data.frames:
            if frame.positions.shape != (num_joints, 3) or frame.rotations.shape != (num_joints, 4):
                raise ValueError(
                    f"Invalid joint data in frame {frame.frame_id}: expected {num_joints} joints, "
                    f"got positions {frame.positions.shape} and rotations {frame.rotations.shape}: {output_path}"
                )
            if not np.isfinite(frame.positions).all():
                raise ValueError(f"Non-finite joint position in frame {frame.frame_id}: {output_path}")
            if not np.isfinite(frame.rotations).all():
                raise ValueError(f"Non-finite joint rotation in frame {frame.frame_id}: {output_path}")

        fmt = format.lower()
        if fmt == "json":
            self._export_json(motion_data, output_path)
        elif fmt == "bvh":
            self._export_bvh(motion_data, output_path)
        elif fmt == "fbx":
            self._export_fbx(motion_data, output_path)
        else:
            raise ValueError(f"Unsupported export format: {format}")

    def _export_json(self, motion_data: Motion3DData, output_path: str) -> None:
        payload = {
            "coordinate_system": "right-handed-y-up",
            "quality_score": motion_data.quality_score,
            "fps": motion_data.fps,
            "joint_names": motion_data.joint_names,
            "joint_hierarchy": motion_data.joint_hierarchy,
            "frames": [
                {
                    "frame_id": frame.frame_id,
                    "positions": frame.positions.tolist(),
                    "rotations": frame.rotations.tolist(),
                }
                for frame in motion_data.frames
            ],
        }
        _write_output(output_path, json.dumps(payload, indent=2))

    def _export_bvh(self, motion_data: Motion3DData, output_path: str) -> None:
        hierarchy = motion_data.joint_hierarchy
        joint_names = motion_data.joint_names

        # 階層構造が存在するか判定
        has_hierarchy = bool(hierarchy) and any(
            parent != joint_names[0] for parent in hierarchy.values()
        )

        if has_hierarchy:
            if self._config.bvh_mode == "position":
                self._export_bvh_position(motion_data, output_path)
            else:
                self._export_bvh_hierarchical(motion_data, output_path)
        else:
            self._export_bvh_flat(motion_data, output_path)

    def _export_bvh_position(self, motion_data: Motion3DData, output_path: str) -> None:
        """ポジションベースBVH出力（フラット階層）.

        Blenderのimport_bvhは位置チャンネルを以下のように処理する:
          pose_bone.location = bone_rest_matrix_inv @ (bvh_loc - rest_head_local)
        rest_head_local=OFFSET, bone_rest_matrix=ボーンのレスト回転行列。
        全関節をルート直下にOFFSET=0で配置し、End SiteをY方向に統一すれば
        bone_rest_matrix≈単位行列となり、bvh_locがワールド位置として使える。
        """
        joint_names = motion_data.joint_names
        root = joint_names[0]
        name_to_idx = {name: i for i, name in enumerate(joint_names)}
        root_idx = name_to_idx[root]

        lines: List[str] = ["HIERARCHY", f"ROOT {root}", "{"]
        lines.append("  OFFSET 0.000000 0.000000 0.000000")
        lines.append("  CHANNELS 6 Xposition Yposition Zposition Zrotation Xrotation Yrotation")

        # 全子関節をルート直下にOFFSET=0でフラット配置
        for jname in joint_names[1:]:
            lines.append(f"  JOINT {jname}")
            lines.append("  {")
            lines.append("    OFFSET 0.000000 0.000000 0.000000")
            lines.append("    CHANNELS 3 Xposition Yposition Zposition")
            lines.append("    End Site")
            lines.append("    {")
            lines.append("      OFFSET 0.000000 0.100000 0.000000")
            lines.append("    }")
            lines.append("  }")

        lines.append("}")

        # MOTIONセクション
        lines.append("MOTION")
        lines.append(f"Frames: {len(motion_data.frames)}")
        frame_time = 1.0 / motion_data.fps
        lines.append(f"Frame Time: {frame_time:.6f}")

        # OFFSET=0, End Site Y方向 → bone_rest_matrix ≈ I
        # Blender処理: pose_loc = bone_rest_matrix_inv @ (bvh_loc - rest_head_local)
        # → pose_loc = bvh_loc (OFFSET=0, matrix=I)
        # 子ボーンはルートにペアレントされるため:
        #   child_world = root_world + pose_loc = root_world + bvh_loc
        # よって: bvh_loc = child_world - root_world（ルート相対位置）
        for frame in motion_data.frames:
            values: List[str] = []
            # ルート: 絶対位置 + 回転(0固定)。世界座標のまま書く（要件 8.5）
            root_pos = frame.positions[root_idx]
            values.extend([f"{root_pos[0]:.6f}", f"{root_pos[1]:.6f}", f"{root_pos[2]:.6f}"])
            values.extend(["0.000000", "0.000000", "0.000000"])

            # 子関節: ルートからの相対位置
            for jname in joint_names[1:]:
                idx = name_to_idx[jname]
                rel = frame.positions[idx] - root_pos
                values.extend([f"{rel[0]:.6f}", f"{rel[1]:.6f}", f"{rel[2]:.6f}"])

            lines.append(" ".join(values))

        _write_output(output_path, "\n".join(lines))

    def _export_bvh_hierarchical(self, motion_data: Motion3DData, output_path: str) -> None:
        """階層構造付きBVH出力."""
        hierarchy = motion_data.joint_hierarchy
        joint_names = motion_data.joint_names

        # ルートを特定
        root = joint_names[0]

        # 子ノードのマッピングを構築
        children: Dict[str, List[str]] = {name: [] for name in joint_names}
        for child, parent in hierarchy.items():
            if parent in children:
                children[parent].append(child)

        # 関節の順序を定義（BVH出力用）
        ordered_joints: List[str] = []

        def _collect_order(joint: str) -> None:
            ordered_joints.append(joint)
            for child in children.get(joint, []):
                _collect_order(child)

        _collect_order(root)

        name_to_idx = {name: i for i, name in enumerate(joint_names)}
        initial = motion_data.frames[0].positions
        rest = initial
        # 先頭の左右股関節が重なると固定OFFSETから旋回を復元できない。
        # 左右のOFFSETが相殺しないよう、両側が有効な同一姿勢を優先する。
        if (
            root == "Hip"
            and {"LHip", "RHip"}.issubset(children[root])
            and np.array_equal(rest[name_to_idx["LHip"]], rest[name_to_idx["RHip"]])
        ):
            hips = [name_to_idx["LHip"], name_to_idx["RHip"]]
            for frame in motion_data.frames:
                positions = frame.positions
                if estimate_pelvis_rotation(positions, joint_names) is None:
                    continue
                # 両側が揃わない系列でも、最初に推定できた向きは残す。
                if rest is initial:
                    rest = positions
                if all(not np.array_equal(positions[i], positions[name_to_idx[root]]) for i in hips):
                    rest = positions
                    break

        def _bone_offset(child: str, parent: str) -> np.ndarray:
            ci = name_to_idx.get(child, 0)
            pi = name_to_idx.get(parent, 0)
            # 左右股関節だけは別フレームのOFFSETを混ぜない。
            if (
                rest is not initial
                and child not in ("LHip", "RHip")
                and np.array_equal(rest[ci], rest[pi])
            ):
                for frame in motion_data.frames:
                    positions = frame.positions
                    if not np.array_equal(positions[ci], positions[pi]):
                        return positions[ci] - positions[pi]
            # 世界座標のまま（要件 8.5）
            return rest[ci] - rest[pi]

        lines: List[str] = ["HIERARCHY"]

        def _write_joint(joint: str, depth: int, is_root: bool = False) -> None:
            indent = "  " * depth
            if is_root:
                lines.append(f"{indent}ROOT {joint}")
            else:
                lines.append(f"{indent}JOINT {joint}")
            lines.append(f"{indent}{{")

            if is_root:
                lines.append(f"{indent}  OFFSET 0.000000 0.000000 0.000000")
                lines.append(f"{indent}  CHANNELS 6 Xposition Yposition Zposition Zrotation Xrotation Yrotation")
            else:
                parent = hierarchy.get(joint, root)
                offset = _bone_offset(joint, parent)
                lines.append(f"{indent}  OFFSET {offset[0]:.6f} {offset[1]:.6f} {offset[2]:.6f}")
                lines.append(f"{indent}  CHANNELS 3 Zrotation Xrotation Yrotation")

            kids = children.get(joint, [])
            if kids:
                for child in kids:
                    _write_joint(child, depth + 1)
            else:
                lines.append(f"{indent}  End Site")
                lines.append(f"{indent}  {{")
                lines.append(f"{indent}    OFFSET 0.000000 0.050000 0.000000")
                lines.append(f"{indent}  }}")

            lines.append(f"{indent}}}")

        _write_joint(root, 0, is_root=True)

        child_indices = {
            joint: [name_to_idx[child] for child in children[joint]]
            for joint in ordered_joints
        }
        offsets = {
            joint: np.array([_bone_offset(child, joint) for child in children[joint]])
            for joint in ordered_joints if children[joint]
        }
        # 直下の全OFFSETがゼロなら子の方向からルート回転を推定できない。
        use_root_rotation = root in offsets and not offsets[root].any()

        # MOTIONセクション
        lines.append("MOTION")
        lines.append(f"Frames: {len(motion_data.frames)}")
        frame_time = 1.0 / motion_data.fps
        lines.append(f"Frame Time: {frame_time:.6f}")

        for frame in motion_data.frames:
            values: List[str] = []
            # ルートの位置（世界座標のまま。要件 8.5）
            root_idx = name_to_idx.get(root, 0)
            pos = frame.positions[root_idx]
            values.extend([f"{pos[0]:.6f}", f"{pos[1]:.6f}", f"{pos[2]:.6f}"])

            # BVHの回転は自身ではなく子のOFFSETに作用する。
            world: Dict[str, Rotation] = {}
            for joint in ordered_joints:
                parent = Rotation.identity() if joint == root else world[hierarchy[joint]]
                local = Rotation.identity()
                if joint == root and use_root_rotation:
                    # 入力は wxyz、SciPy は xyzw。
                    quat = frame.rotations[root_idx]
                    if np.linalg.norm(quat) > 1e-8:
                        local = Rotation.from_quat(np.roll(quat, -1))
                elif children[joint]:
                    origin = frame.positions[name_to_idx[joint]]
                    vectors = frame.positions[child_indices[joint]] - origin
                    local = self._bvh_local_rotation(offsets[joint], parent.inv().apply(vectors))
                world[joint] = parent * local
                euler = local.as_euler("ZXY", degrees=True)
                values.extend([f"{euler[0]:.6f}", f"{euler[1]:.6f}", f"{euler[2]:.6f}"])

            lines.append(" ".join(values))

        _write_output(output_path, "\n".join(lines))

    def _export_bvh_flat(self, motion_data: Motion3DData, output_path: str) -> None:
        """フラット構造BVH出力（既存互換）."""
        offsets = None
        if self._config.bvh_mode == "position" and motion_data.joint_names:
            # 相対位置が一定なら従来の回転チャンネルと固定OFFSETで表現できる。
            first = motion_data.frames[0].positions
            offsets = first[1:] - first[0]
            for frame in motion_data.frames:
                relative = frame.positions[1:] - frame.positions[0]
                if not np.allclose(relative, offsets, rtol=0, atol=1e-8):
                    self._export_bvh_position(motion_data, output_path)
                    return

        lines = ["HIERARCHY", f"ROOT {motion_data.joint_names[0] if motion_data.joint_names else 'root'}"]
        lines.append("{")
        lines.append("  OFFSET 0.0 0.0 0.0")
        channels = "CHANNELS 6 Xposition Yposition Zposition Xrotation Yrotation Zrotation"
        lines.append(f"  {channels}")

        for i, jname in enumerate(motion_data.joint_names[1:]):
            lines.append(f"  JOINT {jname}")
            lines.append("  {")
            if offsets is None:
                lines.append("    OFFSET 1.0 0.0 0.0")
            else:
                x, y, z = offsets[i]
                lines.append(f"    OFFSET {x:.6f} {y:.6f} {z:.6f}")
            lines.append("    CHANNELS 3 Xrotation Yrotation Zrotation")
            lines.append("    End Site")
            lines.append("    {")
            lines.append("      OFFSET 0.5 0.0 0.0")
            lines.append("    }")
            lines.append("  }")

        if not motion_data.joint_names[1:]:
            lines.append("  End Site")
            lines.append("  {")
            lines.append("    OFFSET 0.5 0.0 0.0")
            lines.append("  }")

        lines.append("}")
        lines.append("MOTION")
        lines.append(f"Frames: {len(motion_data.frames)}")
        frame_time = 1.0 / motion_data.fps
        lines.append(f"Frame Time: {frame_time:.6f}")

        for frame in motion_data.frames:
            pos = frame.positions[0] if frame.positions.shape[0] > 0 else np.zeros(3)
            # 世界座標のまま（要件 8.5）
            precision = 6 if offsets is not None else 4
            values = [f"{value:.{precision}f}" for value in pos]
            for _ in range(frame.rotations.shape[0]):
                values.extend(["0.0000", "0.0000", "0.0000"])
            lines.append(" ".join(values))

        _write_output(output_path, "\n".join(lines))

    @staticmethod
    def _bvh_local_rotation(offsets: np.ndarray, targets: np.ndarray) -> Rotation:
        """初期OFFSETを親座標系の子方向へ合わせる。分岐では全ての子を最小二乗で近似する。"""
        valid = (np.linalg.norm(offsets, axis=1) > 1e-8) & (np.linalg.norm(targets, axis=1) > 1e-8)
        if not valid.any():
            return Rotation.identity()
        rotation, _ = Rotation.align_vectors(targets[valid], offsets[valid])
        return rotation

    def _export_fbx(self, motion_data: Motion3DData, output_path: str) -> None:
        """簡易FBX ASCII出力.

        注意: 完全なFBX SDK互換ではなくメタデータ中心の簡易形式。
        ゲームエンジンやDCCツールへの取り込みにはBVH形式を推奨。
        """
        logger.warning(
            "export.fbx",
            context={"output_path": output_path},
            ai_todo=["fbx_is_simplified_ascii", "prefer_bvh_for_dcc_tools"],
        )
        lines = ["; FBX ASCII 7.4"]
        lines.append(f"; Joints: {len(motion_data.joint_names)}")
        lines.append(f"; Frames: {len(motion_data.frames)}")
        lines.append(f"; FPS: {motion_data.fps}")
        lines.append("")
        lines.append("Objects: {")
        for jname in motion_data.joint_names:
            lines.append(f'  Model: "{jname}", "LimbNode" {{')
            lines.append("  }")
        lines.append("}")
        lines.append("")
        lines.append("AnimationStack: {")
        for frame in motion_data.frames:
            pos = frame.positions.tolist()
            lines.append(f"  Frame {frame.frame_id}: {pos}")
        lines.append("}")

        _write_output(output_path, "\n".join(lines))
