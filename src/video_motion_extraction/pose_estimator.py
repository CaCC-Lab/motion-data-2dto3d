"""PoseEstimator: 2Dポーズ推定コンポーネント."""

from typing import Iterator, List, Optional

import numpy as np

from video_motion_extraction import gpu_manager, logger
from video_motion_extraction.config import PoseModelConfig
from video_motion_extraction.errors import ModelNotAvailableError
from video_motion_extraction.models import BoundingBox, Pose2DFrame, Pose2DSequence

DEFAULT_JOINT_NAMES = [
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle",
]

MAX_CONSECUTIVE_FAILURES = 3


class PoseEstimator:
    """MMPoseを使用して2D人体ポーズを推定するクラス."""

    def __init__(self, config: Optional[PoseModelConfig] = None) -> None:
        self._config = config or PoseModelConfig()
        self._device = gpu_manager.resolve_device(self._config.device)
        self._joint_names = list(DEFAULT_JOINT_NAMES)
        self._model_available = False
        self._inferencer = None
        self._fps = 30.0
        self._try_load_model()
        if self._config.strict and not self._model_available:
            raise ModelNotAvailableError(
                "MMPose model could not be loaded in strict mode. "
                "Install the [gpu] extras and verify checkpoint availability."
            )
        logger.step(
            "PoseEstimator.__init__",
            context={
                "config": str(self._config),
                "device": self._device,
                "model_available": self._model_available,
            },
            ai_todo=["initialize_model"],
        )

    def _try_load_model(self) -> None:
        """MMPoseInferencerの遅延ロードを試行."""
        try:
            from mmpose.apis import MMPoseInferencer
            inferencer = MMPoseInferencer(
                pose2d=self._config.checkpoint_path or "human",
                device=self._device,
            )
            self._inferencer = inferencer
            self._model_available = True
            logger.step(
                "PoseEstimator._try_load_model",
                context={"status": "loaded", "device": self._device},
                ai_todo=[],
            )
        except Exception as exc:
            self._model_available = False
            logger.warning(
                "PoseEstimator._try_load_model",
                context={"status": "fallback_to_stub", "reason": str(exc)},
                ai_todo=["install_gpu_extras_for_production"],
            )

    def detect_person(self, frame: np.ndarray) -> List[BoundingBox]:
        """フレーム内の人物を検出."""
        logger.step(
            "detect_person",
            context={"frame_shape": frame.shape},
            ai_todo=["detect_bbox"],
        )
        h, w = frame.shape[:2]
        return [BoundingBox(x=0.0, y=0.0, width=float(w), height=float(h))]

    def estimate_2d_pose(
        self,
        frames: List[np.ndarray],
        batch_size: int = 32,
        fps: float = 30.0,
    ) -> Pose2DSequence:
        """フレームシーケンスから2Dポーズを推定."""
        logger.step(
            "estimate_2d_pose",
            context={"num_frames": len(frames), "batch_size": batch_size, "fps": fps},
            ai_todo=["detect_persons", "run_inference", "handle_gpu_retry"],
        )
        self._fps = fps if fps > 0 else 30.0

        return gpu_manager.run_with_batch_retry(
            lambda bs: self._infer_batch(frames, bs),
            batch_size,
        )

    def _infer_batch(
        self, frames: List[np.ndarray], batch_size: int
    ) -> Pose2DSequence:
        """事前検出と推論の未検出を元のフレーム順で判定する。"""
        detected = [bool(self.detect_person(frame)) for frame in frames]
        valid_frames = [frame for frame, found in zip(frames, detected) if found]
        if self._model_available:
            poses = self._infer_batch_real(valid_frames, batch_size)
        else:
            poses = iter(self._infer_batch_stub(valid_frames, batch_size).frames)

        pose_frames: List[Pose2DFrame] = []
        consecutive_failures = 0
        num_joints = len(self._joint_names)
        for i, found in enumerate(detected):
            pose = next(poses) if found else None
            if pose is not None:
                pose.frame_id = i
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                logger.warning(
                    "estimate_2d_pose",
                    context={"frame_index": i, "consecutive_failures": consecutive_failures},
                    ai_todo=["mark_missing", "check_threshold"],
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    logger.error(
                        "estimate_2d_pose",
                        what="Consecutive person detection failures",
                        why=f"{consecutive_failures} consecutive frames without person",
                        how="Check input video quality or adjust detection threshold",
                    )
                    raise RuntimeError(
                        f"Person detection failed for {consecutive_failures} consecutive frames"
                    )
                pose = Pose2DFrame(
                    frame_id=i,
                    keypoints=np.zeros((num_joints, 2), dtype=np.float32),
                    confidence=np.zeros(num_joints, dtype=np.float32),
                    bounding_box=None,
                )
            pose_frames.append(pose)

        if not valid_frames:
            raise RuntimeError("No persons detected in any frame")

        return Pose2DSequence(
            frames=pose_frames,
            joint_names=list(self._joint_names),
            fps=self._fps,
        )

    def _infer_batch_real(
        self, frames: List[np.ndarray], batch_size: int
    ) -> Iterator[Optional[Pose2DFrame]]:
        """MMPoseによる本物のバッチ推論."""
        logger.step(
            "_infer_batch_real",
            context={"num_frames": len(frames), "batch_size": batch_size},
            ai_todo=["run_mmpose_inference"],
        )
        for batch_start in range(0, len(frames), batch_size):
            batch = frames[batch_start:batch_start + batch_size]
            try:
                samples = self._run_pose_model_batch(batch, batch_size)
            except (AttributeError, TypeError) as exc:
                logger.warning(
                    "_infer_batch_real",
                    context={"status": "fallback_to_mmpose_inferencer", "reason": str(exc)},
                    ai_todo=["check_mmpose_version_compatibility"],
                )
                samples = None

            if samples is None:
                yield from self._run_mmpose_inferencer_batch(batch, batch_start, batch_size)
                continue

            for i, (image, sample) in enumerate(zip(batch, samples)):
                pred_instances = getattr(sample, "pred_instances", None)
                keypoints_value = getattr(pred_instances, "keypoints", None)
                if keypoints_value is None:
                    yield None
                    continue

                keypoints = np.asarray(self._tensor_to_numpy(keypoints_value), dtype=np.float32)
                if not keypoints.size:
                    yield None
                    continue
                scores_value = getattr(pred_instances, "keypoint_scores", None)
                if scores_value is None:
                    scores = np.ones(17, dtype=np.float32) * 0.5
                else:
                    scores = np.asarray(self._tensor_to_numpy(scores_value), dtype=np.float32)

                if keypoints.ndim == 3:
                    keypoints = keypoints[0]
                if scores.ndim == 2:
                    scores = scores[0]

                h, w = image.shape[:2]
                yield Pose2DFrame(
                    frame_id=batch_start + i,
                    keypoints=keypoints[:17, :2],
                    confidence=np.clip(scores[:17], 0.0, 1.0),
                    bounding_box=BoundingBox(0.0, 0.0, float(w), float(h)),
                )

    def _run_pose_model_batch(
        self, frames: List[np.ndarray], batch_size: int
    ) -> List[object]:
        """人物検出とポーズ推定をフレーム単位でバッチ実行する."""
        pose_inferencer = getattr(self._inferencer, "inferencer", self._inferencer)
        detector = pose_inferencer.detector
        pipeline = pose_inferencer.pipeline
        collate_fn = pose_inferencer.collate_fn
        model = pose_inferencer.model

        from mmpose.evaluation.functional import nms

        try:
            detection_results = detector(
                frames,
                batch_size=batch_size,
                return_datasamples=True,
            )["predictions"]
        except ValueError as exc:
            if "return_datasamples" not in str(exc):
                raise
            detection_results = detector(
                frames,
                batch_size=batch_size,
                return_datasample=True,
            )["predictions"]
        if len(detection_results) != len(frames):
            raise RuntimeError(
                f"Detection result count mismatch: {len(detection_results)} != {len(frames)}"
            )

        data_infos = []
        for index, (frame, detection) in enumerate(zip(frames, detection_results)):
            pred_instance = detection.pred_instances.cpu().numpy()
            detected_bboxes = np.concatenate(
                (pred_instance.bboxes, pred_instance.scores[:, None]),
                axis=1,
            )
            label_mask = np.zeros(len(detected_bboxes), dtype=np.uint8)
            for cat_id in pose_inferencer.det_cat_ids:
                label_mask = np.logical_or(label_mask, pred_instance.labels == cat_id)
            detected_bboxes = detected_bboxes[
                np.logical_and(label_mask, pred_instance.scores > 0.3)
            ]
            detected_bboxes = detected_bboxes[nms(detected_bboxes, 0.3)]

            data_info = dict(img=frame, img_path=f"{index}.jpg".rjust(10, "0"))
            data_info.update(model.dataset_meta)
            if len(detected_bboxes) > 0:
                bbox = detected_bboxes[0]
                data_info["bbox"] = bbox[None, :4]
                data_info["bbox_score"] = bbox[4:5]
            else:
                h, w = frame.shape[:2]
                data_info["bbox"] = np.array([[0, 0, w, h]], dtype=np.float32)
                data_info["bbox_score"] = np.ones(1, dtype=np.float32)
            data_infos.append(pipeline(data_info))

        if not data_infos:
            return []
        batch = collate_fn(data_infos)
        samples = list(pose_inferencer.forward(batch, merge_results=False))
        if len(samples) != len(data_infos):
            raise RuntimeError(
                f"Pose result count mismatch: {len(samples)} != {len(data_infos)}"
            )
        return samples

    def _run_mmpose_inferencer_batch(
        self, frames: List[np.ndarray], batch_start: int, batch_size: int
    ) -> Iterator[Optional[Pose2DFrame]]:
        results = iter(self._inferencer(frames, return_vis=False, batch_size=batch_size))
        for i, image in enumerate(frames):
            result = next(results, None)
            person = result.get("predictions", result) if result else None
            while isinstance(person, list) and person:
                person = person[0]
            if not isinstance(person, dict) or person.get("keypoints") is None:
                yield None
                continue

            keypoints = np.array(person["keypoints"], dtype=np.float32)
            if not keypoints.size:
                yield None
                continue
            scores = np.array(
                person.get("keypoint_scores", np.ones(17) * 0.5),
                dtype=np.float32,
            )

            if keypoints.ndim == 3:
                keypoints = keypoints[0]
            if scores.ndim == 2:
                scores = scores[0]

            h, w = image.shape[:2]
            yield Pose2DFrame(
                frame_id=batch_start + i,
                keypoints=keypoints[:17, :2],
                confidence=np.clip(scores[:17], 0.0, 1.0),
                bounding_box=BoundingBox(0.0, 0.0, float(w), float(h)),
            )

    @staticmethod
    def _tensor_to_numpy(value):
        if hasattr(value, "detach"):
            return value.detach().cpu().numpy()
        return value

    def _infer_batch_stub(
        self, frames: List[np.ndarray], batch_size: int
    ) -> Pose2DSequence:
        """スタブ実装によるバッチ推論（フォールバック）.

        MMPose未導入環境でのテスト・動作確認用。出力はランダム値であり、
        本番利用には strict=True でモデル必須化すること。
        """
        logger.warning(
            "_infer_batch_stub",
            context={"num_frames": len(frames), "batch_size": batch_size},
            ai_todo=["stub_output_is_random", "enable_strict_mode_for_production"],
        )
        num_joints = len(self._joint_names)
        pose_frames: List[Pose2DFrame] = []

        for i, frame in enumerate(frames):
            h, w = frame.shape[:2]
            keypoints = np.random.rand(num_joints, 2).astype(np.float32)
            keypoints[:, 0] *= w
            keypoints[:, 1] *= h
            confidence = np.clip(
                np.random.rand(num_joints).astype(np.float32) * 0.5 + 0.5,
                0.0,
                1.0,
            )
            pose_frames.append(
                Pose2DFrame(
                    frame_id=i,
                    keypoints=keypoints,
                    confidence=confidence,
                    bounding_box=BoundingBox(0.0, 0.0, float(w), float(h)),
                )
            )

        return Pose2DSequence(
            frames=pose_frames,
            joint_names=list(self._joint_names),
            fps=self._fps,
        )
