"""VideoExtractor: 動画フレーム抽出コンポーネント."""

import os
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO, List, Optional, Tuple

import cv2
import numpy as np

from video_motion_extraction import logger
from video_motion_extraction.config import ExtractorConfig
from video_motion_extraction.errors import VideoLoadError
from video_motion_extraction.models import VideoMetadata
from video_motion_extraction.validators import (
    enforce_video_resource_limits,
    validate_video_format,
    validate_video_path,
)


def _fps_ratio(fps: float) -> Fraction:
    """浮動小数点に戻して一致する場合だけ、24000/1001 などの元の比を復元する。"""
    decimal = Fraction(str(fps))
    ratio = decimal.limit_denominator()
    return ratio if float(ratio) == fps else decimal


def _check_avi_extent(stream: BinaryIO, path: Path, length: int) -> None:
    """最上位チャンクの境界をたどり、先頭 AVI と後続 AVIX の宣言終端を確認する。"""
    offset = 0
    while offset + 12 <= length:
        stream.seek(offset)
        header = stream.read(12)
        if len(header) < 12:
            return
        riff = header[:4] == b"RIFF"
        if offset == 0 and not (riff and header[8:] == b"AVI "):
            return
        size = int.from_bytes(header[4:8], "little")
        # RIFF の長さが未確定なら次の境界を推測しない。
        if size == 0xFFFFFFFF or (riff and size < 4):
            return
        end = offset + 8 + size
        if riff and (offset == 0 or header[8:] == b"AVIX") and end > length:
            raise VideoLoadError(
                f"Truncated AVI: {path} (RIFF ends at {end}, file size {length})"
            )
        # 奇数長チャンク直後のパディングは宣言サイズに含まれない。
        offset = end + size % 2


def _read_ebml_header(stream: BinaryIO) -> Optional[Tuple[bytes, Optional[int]]]:
    """EBML の要素 ID とデータ長を読み取る。全ビットが1のサイズ値は未確定。"""
    first = stream.read(1)
    if not first or first[0] < 0x10:
        return None
    id_width = 9 - first[0].bit_length()
    element_id = first + stream.read(id_width - 1)
    first = stream.read(1)
    if not first or not first[0]:
        return None
    width = 9 - first[0].bit_length()
    encoded = first + stream.read(width - 1)
    if len(encoded) != width:
        return None
    # ID と異なり、サイズからは幅を示す先頭のマーカービットを除く。
    mask = (1 << (7 * width)) - 1
    size = int.from_bytes(encoded, "big") & mask
    return element_id, None if size == mask else size


def _check_cluster_extent(stream: BinaryIO, path: Path, length: int) -> None:
    """Segment 直下の明示サイズ付き Cluster のみを検査する。"""
    if stream.read(4) != b"\x1a\x45\xdf\xa3":
        return
    stream.seek(0)
    segment_end = None
    while stream.tell() < length:
        header = _read_ebml_header(stream)
        if header is None:
            return
        element_id, size = header
        start = stream.tell()
        if segment_end is None and element_id == b"\x18\x53\x80\x67":
            segment_end = float("inf") if size is None else start + size
            if segment_end == start:
                return
            continue
        is_cluster = element_id == b"\x1f\x43\xb6\x75"
        if size is None:
            # 未確定長の Cluster は子要素を宣言長で飛ばし、次の Cluster 境界を探す。
            if is_cluster and segment_end is not None and start < segment_end:
                continue
            return
        end = start + size
        if segment_end is not None:
            if end > segment_end:
                return
            if is_cluster and end > length:
                container = "WebM" if path.suffix.lower() == ".webm" else "MKV"
                raise VideoLoadError(
                    f"Truncated {container}: {path} (Cluster ends at {end}, file size {length})"
                )
            if end == segment_end:
                return
        if end >= length:
            return
        stream.seek(end)


def _check_flv_extent(stream: BinaryIO, path: Path, length: int) -> None:
    """PreviousTagSize で境界を確認し、映像タグのデータ終端を検査する。"""
    header = stream.read(9)
    if len(header) != 9 or header[:4] != b"FLV\x01":
        return
    offset = int.from_bytes(header[5:], "big")
    if offset < len(header):
        return

    previous_size = 0
    while offset + 8 <= length:
        stream.seek(offset)
        # PreviousTagSize (4) と種別 (1)・DataSize (3) だけで終端を計算できる。
        tag = stream.read(8)
        if len(tag) != 8 or int.from_bytes(tag[:4], "big") != previous_size:
            return
        previous_size = 11 + int.from_bytes(tag[5:8], "big")
        offset += 4 + previous_size
        if tag[4] & 0x1F == 9 and offset > length:
            raise VideoLoadError(
                f"Truncated FLV: {path} (video tag ends at {offset}, file size {length})"
            )


def _check_media_data_extent(path: Path) -> None:
    """映像データを含むコンテナ要素の宣言終端を確認する。"""
    suffix = path.suffix.lower()
    if suffix not in {".avi", ".mp4", ".mov", ".mkv", ".webm", ".flv"}:
        return

    try:
        with path.open("rb") as stream:
            length = os.fstat(stream.fileno()).st_size
            if suffix == ".flv":
                _check_flv_extent(stream, path, length)
                return
            if suffix in {".mkv", ".webm"}:
                _check_cluster_extent(stream, path, length)
                return
            if suffix == ".avi":
                _check_avi_extent(stream, path, length)
                return

            offset = 0
            while offset + 8 <= length:
                stream.seek(offset)
                header = stream.read(8)
                size = int.from_bytes(header[:4], "big")
                header_size = 8
                if size == 1:
                    extended_size = stream.read(8)
                    if len(extended_size) != 8:
                        return
                    size = int.from_bytes(extended_size, "big")
                    header_size = 16
                # サイズ0はEOFまで。境界が不明な場合も次のボックスを推測しない。
                if size < header_size:
                    return
                offset += size
                if header[4:] == b"mdat" and offset > length:
                    raise VideoLoadError(
                        f"Truncated media data: {path} (mdat ends at {offset}, file size {length})"
                    )
    except OSError as exc:
        raise VideoLoadError(f"Cannot check media data: {path} ({exc})") from exc


def _check_video_integrity(path: str, duration: float) -> None:
    """OpenCV が正常な EOF と区別できない破損を、利用可能な FFmpeg で確認する。"""
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-v", "level+info",
                "-xerror", "-err_detect", "explode",
                "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,avi,flv",
                "-an", "-sn", "-dn", "-i", path, "-map", "0:v:0", "-vsync", "0",
                "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=max(10, duration),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("video_integrity_unavailable", reason=str(exc))
        return

    # ストリーム割当後もフィルターや出力が失敗するため、入力側のデコーダを特定する。
    diagnostics = result.stderr.replace(os.fsencode(path), b"")
    decoder = None
    for line in diagnostics.splitlines():
        mapping = re.match(rb"\[info\]\s+Stream #\d+:\d+ -> #\d+:\d+ \((\S+) \(([^)]+)\)", line)
        if mapping:
            codec, implementation = mapping.groups()
            decoder = codec if implementation == b"native" else implementation
            continue
        error = re.match(rb"(?:\[([^] ]+)(?: @ [^]]+)?\] )?\[(?:error|fatal|panic)\] (.+)", line)
        if not error:
            continue
        source, message = error.groups()
        reason = message.lstrip(b": ")
        # 切断は入力解析中にも報告され、FFmpeg が成功終了する場合もある。
        truncated = b"file ended prematurely" in reason.lower() or b"partial file" in reason.lower()
        decode_error = decoder is not None and source == decoder
        packet_error = reason.lower().startswith(
            (b"corrupt input packet", b"corrupt decoded frame", b"error while decoding stream")
        )
        if truncated or (result.returncode > 0 and (decode_error or packet_error)):
            detail = reason[:240].decode(errors="replace")
            raise VideoLoadError(f"Video decoding failed: {path} ({detail})")
    if result.returncode:
        logger.warning("video_integrity_inconclusive", path=path, returncode=result.returncode)


class VideoExtractor:
    """動画からフレームを抽出するクラス."""

    def __init__(self, config: Optional[ExtractorConfig] = None) -> None:
        self._config = config or ExtractorConfig()
        logger.step(
            "VideoExtractor.__init__",
            context={"config": str(self._config)},
            ai_todo=["initialize_extractor"],
        )

    def extract_frames(
        self, video_path: str, target_fps: Optional[float] = None
    ) -> List[np.ndarray]:
        """動画からフレームを抽出."""
        logger.step(
            "extract_frames",
            context={"video_path": video_path, "target_fps": target_fps},
            ai_todo=["validate_input", "open_video", "extract_at_fps"],
        )
        validated_path = validate_video_path(video_path)
        if not validated_path.exists():
            raise VideoLoadError(f"File not found: {video_path}")

        validate_video_format(video_path)

        cap = cv2.VideoCapture(str(validated_path))
        if not cap.isOpened():
            raise VideoLoadError(f"Cannot open video: {video_path}")

        try:
            video_fps = cap.get(cv2.CAP_PROP_FPS)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

            if video_fps <= 0 or total_frames <= 0:
                raise VideoLoadError(f"Invalid video metadata: fps={video_fps}, frames={total_frames}")

            effective_fps = target_fps if target_fps and target_fps > 0 else video_fps
            duration = total_frames / video_fps

            # リソース上限チェック（ファイルサイズ・動画長）
            enforce_video_resource_limits(str(validated_path), duration_sec=duration)
            # 間引き時は末尾まで読まない場合もあるため、出力枚数にかかわらず確認する。
            _check_video_integrity(str(validated_path), duration)
            _check_media_data_extent(validated_path)

            if target_fps is None:
                # 可変FPSではフレーム番号でシークすると途中の画像が飛ぶため、EOFまで順に読む。
                frames = []
                while True:
                    ret, frame = cap.read()
                    if not ret:
                        break
                    frames.append(self._downscale_if_needed(frame))
            else:
                frames = self._read_at_fps(cap, total_frames, video_fps, effective_fps)

            if not frames:
                raise VideoLoadError(f"No frames extracted from: {video_path}")

            logger.step(
                "extract_frames_done",
                context={"num_frames": len(frames), "target_fps": effective_fps},
                ai_todo=["return_frames"],
            )
            return frames
        finally:
            cap.release()

    def _read_at_fps(
        self, cap: cv2.VideoCapture, total_frames: int, video_fps: float, effective_fps: float
    ) -> List[np.ndarray]:
        # 秒数を経由せず、枚数の整数境界と抽出位置の中点を正確に保つ。
        frame_interval = _fps_ratio(video_fps) / _fps_ratio(effective_fps)
        expected_frame_count = total_frames // frame_interval
        frames: List[np.ndarray] = []
        previous_idx = -1

        for i in range(expected_frame_count):
            frame_idx = min(round(i * frame_interval), total_frames - 1)
            if frame_idx == previous_idx:
                frames.append(frames[-1].copy())
                continue
            # 可変FPSでのシークずれを避け、間引くフレームも順に進める。
            for _ in range(previous_idx + 1, frame_idx):
                if not cap.grab():
                    return frames
            ret, frame = cap.read()
            if not ret:
                break
            frames.append(self._downscale_if_needed(frame))
            previous_idx = frame_idx
        return frames

    def _downscale_if_needed(self, frame: np.ndarray) -> np.ndarray:
        """長辺が max_resolution を超えるフレームをアスペクト比維持で縮小."""
        max_res = self._config.max_resolution
        if max_res <= 0:
            return frame
        h, w = frame.shape[:2]
        long_side = max(h, w)
        if long_side <= max_res:
            return frame
        scale = max_res / long_side
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        return cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)

    def get_video_metadata(self, video_path: str) -> VideoMetadata:
        """動画のメタデータを取得."""
        logger.step(
            "get_video_metadata",
            context={"video_path": video_path},
            ai_todo=["open_video", "read_properties"],
        )
        validated_path = validate_video_path(video_path)
        if not validated_path.exists():
            raise VideoLoadError(f"File not found: {video_path}")

        cap = cv2.VideoCapture(str(validated_path))
        if not cap.isOpened():
            raise VideoLoadError(f"Cannot open video: {video_path}")

        try:
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = cap.get(cv2.CAP_PROP_FPS)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            fourcc_int = int(cap.get(cv2.CAP_PROP_FOURCC))
            codec = "".join(chr((fourcc_int >> 8 * i) & 0xFF) for i in range(4))
            duration = total_frames / fps if fps > 0 else 0.0

            try:
                return VideoMetadata(
                    width=width,
                    height=height,
                    fps=fps,
                    total_frames=total_frames,
                    duration=duration,
                    codec=codec,
                )
            except ValueError as exc:
                raise VideoLoadError(
                    f"Invalid video metadata for {video_path}: {exc}"
                ) from exc
        finally:
            cap.release()
