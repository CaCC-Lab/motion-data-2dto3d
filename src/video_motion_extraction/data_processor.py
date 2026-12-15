"""DataProcessor: データ補完・加工コンポーネント."""

import fnmatch
from typing import List, Optional

import numpy as np
from scipy.interpolate import CubicSpline
from scipy.ndimage import uniform_filter1d

from video_motion_extraction import logger
from video_motion_extraction.config import ProcessingConfig
from video_motion_extraction.joint_mapping import COCO_HIERARCHY, H36M_HIERARCHY
from video_motion_extraction.models import Pose2DFrame, Pose2DSequence

INTERPOLATED_CONFIDENCE: float = 0.5


class DataProcessor:
    """ポーズデータの補完・フィルタリング・派生データ算出を行うクラス."""

    def __init__(self, config: Optional[ProcessingConfig] = None) -> None:
        self._config = config or ProcessingConfig()
        logger.step(
            "DataProcessor.__init__",
            context={"config": str(self._config)},
            ai_todo=["initialize_processor"],
        )

    def interpolate_missing(self, pose_data: Pose2DSequence) -> Pose2DSequence:
        """欠損データをスプライン補間で補完."""
        logger.step(
            "interpolate_missing",
            context={"num_frames": len(pose_data.frames), "threshold": self._config.confidence_threshold},
            ai_todo=["identify_missing", "interpolate", "mark_interpolated"],
        )
        threshold = self._config.confidence_threshold
        result = _deep_copy_pose_sequence(pose_data)
        num_frames = len(result.frames)
        num_joints = len(result.joint_names)
        if result._valid_keypoints is None:
            result._valid_keypoints = np.ones((num_frames, num_joints), dtype=bool)

        for joint_idx in range(num_joints):
            confidences = np.array(
                [result.frames[f].confidence[joint_idx] for f in range(num_frames)]
            )
            keypoints_x = np.array(
                [result.frames[f].keypoints[joint_idx, 0] for f in range(num_frames)]
            )
            keypoints_y = np.array(
                [result.frames[f].keypoints[joint_idx, 1] for f in range(num_frames)]
            )

            valid_mask = (confidences >= threshold) & result._valid_keypoints[:, joint_idx]
            valid_indices = np.where(valid_mask)[0]
            missing_indices = np.where(~valid_mask)[0]

            if len(missing_indices) == 0:
                continue

            if len(valid_indices) < 2:
                result._valid_keypoints[:, joint_idx] = valid_mask
                logger.warning(
                    "interpolate_missing",
                    context={
                        "joint_idx": joint_idx,
                        "joint_name": result.joint_names[joint_idx],
                        "valid_count": len(valid_indices),
                    },
                    ai_todo=["skip_interpolation", "preserve_original"],
                )
                for mi in missing_indices:
                    result.frames[mi].confidence[joint_idx] = INTERPOLATED_CONFIDENCE
                continue

            cs_x = CubicSpline(valid_indices, keypoints_x[valid_indices])
            cs_y = CubicSpline(valid_indices, keypoints_y[valid_indices])
            result._valid_keypoints[:, joint_idx] = True

            for mi in missing_indices:
                result.frames[mi].keypoints[joint_idx, 0] = float(cs_x(mi))
                result.frames[mi].keypoints[joint_idx, 1] = float(cs_y(mi))
                result.frames[mi].confidence[joint_idx] = INTERPOLATED_CONFIDENCE

        return result

    def remove_joints(
        self, pose_data: Pose2DSequence, joints_to_remove: List[str]
    ) -> Pose2DSequence:
        """不要な関節を削除."""
        logger.step(
            "remove_joints",
            context={"joints_to_remove": joints_to_remove, "current_joints": len(pose_data.joint_names)},
            ai_todo=["match_patterns", "remove_joints", "update_arrays"],
        )
        indices_to_remove = set()
        for pattern in joints_to_remove:
            for idx, name in enumerate(pose_data.joint_names):
                if fnmatch.fnmatch(name, pattern):
                    indices_to_remove.add(idx)

        keep_indices = [i for i in range(len(pose_data.joint_names)) if i not in indices_to_remove]
        new_joint_names = [pose_data.joint_names[i] for i in keep_indices]

        new_frames = []
        for frame in pose_data.frames:
            new_keypoints = frame.keypoints[keep_indices]
            new_confidence = frame.confidence[keep_indices]
            new_frames.append(
                Pose2DFrame(
                    frame_id=frame.frame_id,
                    keypoints=new_keypoints.copy(),
                    confidence=new_confidence.copy(),
                    bounding_box=frame.bounding_box,
                )
            )

        result = Pose2DSequence(
            frames=new_frames,
            joint_names=new_joint_names,
            fps=pose_data.fps,
        )
        if pose_data._valid_keypoints is not None:
            result._valid_keypoints = pose_data._valid_keypoints[:, keep_indices]
        return result

    def smooth_trajectory(
        self, pose_data: Pose2DSequence, window_size: int = 5
    ) -> Pose2DSequence:
        """軌跡のスムージング（均一移動平均フィルタ）."""
        logger.step(
            "smooth_trajectory",
            context={"num_frames": len(pose_data.frames), "window_size": window_size},
            ai_todo=["apply_uniform_filter", "preserve_frame_count"],
        )
        result = _deep_copy_pose_sequence(pose_data)
        num_frames = len(result.frames)
        num_joints = len(result.joint_names)

        if num_frames < 2:
            return result

        for joint_idx in range(num_joints):
            coords_x = np.array(
                [result.frames[f].keypoints[joint_idx, 0] for f in range(num_frames)],
                dtype=np.float64,
            )
            coords_y = np.array(
                [result.frames[f].keypoints[joint_idx, 1] for f in range(num_frames)],
                dtype=np.float64,
            )

            smoothed_x = uniform_filter1d(coords_x, size=window_size, mode="nearest")
            smoothed_y = uniform_filter1d(coords_y, size=window_size, mode="nearest")

            for f in range(num_frames):
                result.frames[f].keypoints[joint_idx, 0] = float(smoothed_x[f])
                result.frames[f].keypoints[joint_idx, 1] = float(smoothed_y[f])

        return result

    def calculate_angular_velocity(
        self, pose_data: Pose2DSequence
    ) -> np.ndarray:
        """角速度を算出する。欠測時の代替0と静止の0は警告でのみ区別できる。"""
        logger.step(
            "calculate_angular_velocity",
            context={"num_frames": len(pose_data.frames)},
            ai_todo=["compute_angles", "compute_velocity", "normalize"],
        )
        num_frames = len(pose_data.frames)
        num_joints = len(pose_data.joint_names)
        velocities = np.zeros((max(num_frames - 1, 0), num_joints), dtype=np.float64)
        if num_frames < 2:
            return velocities

        indices = {name: i for i, name in enumerate(pose_data.joint_names)}
        points = np.asarray([frame.keypoints for frame in pose_data.frames], dtype=np.float64)
        usable = pose_data._valid_keypoints
        if usable is None:
            confidence = np.asarray([frame.confidence for frame in pose_data.frames])
            usable = confidence >= self._config.confidence_threshold
        for hierarchy in (COCO_HIERARCHY, H36M_HIERARCHY):
            for child, parent in hierarchy.items():
                if child not in indices or parent not in indices:
                    continue
                joint = indices[child]
                vectors = points[:, joint] - points[:, indices[parent]]
                valid = np.isfinite(vectors).all(axis=1) & (vectors != 0).any(axis=1)
                valid &= usable[:, joint] & usable[:, indices[parent]]
                pairs = valid[:-1] & valid[1:]
                if not pairs.all():
                    bounds = np.flatnonzero(np.diff(pairs, prepend=True, append=True))
                    for start, end in bounds.reshape(-1, 2):
                        logger.warning(
                            "calculate_angular_velocity",
                            context={
                                "joint_name": child,
                                "parent": parent,
                                "start_frame": pose_data.frames[start].frame_id,
                                "end_frame": pose_data.frames[end].frame_id,
                                "reason": "missing_direction",
                                "fallback": 0.0,
                            },
                        )
                angles = np.arctan2(vectors[:, 1], vectors[:, 0])
                # 境界をまたぐ角度差を補正し、秒換算した角速度も正規化する。
                delta = _normalize_angle(np.diff(angles)[pairs])
                velocities[pairs, joint] = _normalize_angle(delta * pose_data.fps)

        return velocities


def _normalize_angle(angle: np.ndarray) -> np.ndarray:
    """角度を -π 〜 π の範囲に正規化."""
    return (angle + np.pi) % (2 * np.pi) - np.pi


def _deep_copy_pose_sequence(pose_data: Pose2DSequence) -> Pose2DSequence:
    """Pose2DSequenceのディープコピー."""
    new_frames = []
    for frame in pose_data.frames:
        new_frames.append(
            Pose2DFrame(
                frame_id=frame.frame_id,
                keypoints=frame.keypoints.copy(),
                confidence=frame.confidence.copy(),
                bounding_box=frame.bounding_box,
            )
        )
    result = Pose2DSequence(
        frames=new_frames,
        joint_names=list(pose_data.joint_names),
        fps=pose_data.fps,
    )
    if pose_data._valid_keypoints is not None:
        result._valid_keypoints = pose_data._valid_keypoints.copy()
    return result
