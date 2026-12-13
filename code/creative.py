"""Read actual supplied media and validate copy/frame-grounded observations."""

from __future__ import annotations

import base64
import hashlib
import io
from dataclasses import asdict, dataclass, replace
import re
from pathlib import Path

from data import Ad, CaseEvidence, visible_as_of, current_ad_limits
from model import ModelCallError, ModelGateway, canonical


@dataclass(frozen=True)
class Frame:
    frame_id: str
    source_id: str
    timestamp_ms: int | None
    asset_sha256: str
    frame_sha256: str
    data_url: str
    timestamp_basis: str = "nominal_frame_index"
    timestamp_certainty: str = "approximate"


@dataclass(frozen=True)
class CreativeObservation:
    ad_id: str
    source_id: str
    description: str
    quote: str | None
    frame_id: str | None
    timestamp_ms: int | None
    timestamp_basis: str = "not_applicable"
    timestamp_certainty: str = "not_applicable"


@dataclass(frozen=True)
class CreativeReview:
    ad_id: str
    clearance: str
    reason: str
    observations: tuple[CreativeObservation, ...]
    asset_sha256: str | None
    coverage_gaps: tuple[str, ...] = ()
    requirement: str = "observations_only"
    inspection_scope: str = "supplied_copy_or_still"
    unassessed: tuple[str, ...] = ()
    requirement_id: str | None = None
    resolved_restriction_ids: tuple[str, ...] = ()


def _asset_path(evidence: CaseEvidence, ad: Ad, dataset: Path) -> Path | None:
    if not ad.media_path:
        return None
    root = (dataset / "media").resolve()
    raw = Path(ad.media_path.replace("\\", "/"))
    candidates = (dataset / raw, dataset / "media" / raw, root / raw.name)
    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            return candidate
    raise ModelCallError("ad media path does not resolve inside supplied media")


def _image_frame(path: Path, ad_id: str) -> Frame:
    from PIL import Image

    raw = path.read_bytes()
    asset_hash = hashlib.sha256(raw).hexdigest()
    try:
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            image = source.convert("RGB")
            image.thumbnail((1024, 1024))
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=85)
            frame = output.getvalue()
    except Exception:
        raise ModelCallError("image asset cannot be decoded") from None
    frame_hash = hashlib.sha256(frame).hexdigest()
    return Frame("image:" + ad_id + ":" + frame_hash[:12], ad_id, None, asset_hash,
                 frame_hash, "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii"),
                 "not_applicable", "not_applicable")


def _video_frames(path: Path, ad_id: str, evidence: CaseEvidence) -> tuple[Frame, ...]:
    try:
        import cv2
    except ImportError:
        raise ModelCallError("video decoder unavailable") from None
    raw_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    capture = cv2.VideoCapture(str(path))
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        frames = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        if not capture.isOpened() or fps <= 0 or frames <= 0:
            raise ModelCallError("video duration cannot be verified")
        last_decodable_ms = int((frames - 1) / fps * 1000)
        delivery_ids = {row.delivery_id for row in evidence.deliveries
                        if row.ad_id == ad_id and visible_as_of(row, evidence.request.as_of).visible}
        segments = [row for row in evidence.video_segments
                    if row.delivery_id in delivery_ids and visible_as_of(row, evidence.request.as_of).visible]
        positions: list[tuple[int, str, int, int]] = []
        for segment in segments:
            if not 0 <= segment.segment_start_ms <= segment.segment_end_ms or segment.segment_start_ms > last_decodable_ms:
                raise ModelCallError("served video segment has no decodable overlap with asset")
            verified_end_ms = min(segment.segment_end_ms, last_decodable_ms)
            positions.append(((segment.segment_start_ms + verified_end_ms) // 2,
                              segment.segment_report_id, segment.segment_start_ms,
                              verified_end_ms))
        if not positions:
            positions = [(0, ad_id, 0, last_decodable_ms),
                         (last_decodable_ms // 2, ad_id, 0, last_decodable_ms)]
        result: list[Frame] = []
        for timestamp, source_id, start_ms, end_ms in positions[:4]:
            frame_index = min(int(timestamp * fps / 1000), int(frames) - 1)
            capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
            ok, pixels = capture.read()
            if not ok:
                raise ModelCallError("video frame cannot be decoded")
            actual_index = capture.get(cv2.CAP_PROP_POS_FRAMES) - 1
            actual_ms = int(actual_index / fps * 1000)
            if actual_index < 0 or not start_ms <= actual_ms <= end_ms:
                raise ModelCallError("decoded video frame falls outside cited served interval")
            ok, encoded = cv2.imencode(".jpg", pixels)
            if not ok:
                raise ModelCallError("video frame cannot be encoded")
            frame = encoded.tobytes()
            frame_hash = hashlib.sha256(frame).hexdigest()
            result.append(Frame("video:" + ad_id + ":" + str(actual_ms) + ":" + frame_hash[:10],
                                source_id, actual_ms, raw_hash, frame_hash,
                                "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii")))
        return tuple(result)
    finally:
        capture.release()


def prepare_creative(evidence: CaseEvidence, ad: Ad, dataset: Path) -> tuple[tuple[Frame, ...], str | None]:
    path = _asset_path(evidence, ad, dataset)
    if path is None:
        return (), None
    if path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        frame = _image_frame(path, ad.ad_id)
        return (frame,), frame.asset_sha256
    if path.suffix.lower() in (".mp4", ".mov"):
        frames = _video_frames(path, ad.ad_id, evidence)
        return frames, frames[0].asset_sha256
    raise ModelCallError("unsupported creative asset format")


def validate_creative(value: dict, ad: Ad, frames: tuple[Frame, ...], *, check=None) -> CreativeReview:
    # The same decoded frame can be served in more than one delivery segment.
    # Its frame ID alone is insufficient provenance for a segment citation.
    indexed = {(frame.frame_id, frame.source_id): frame for frame in frames}
    observations: list[CreativeObservation] = []
    if not value["reason"]:
        raise ModelCallError("creative clearance lacks a reason")
    copy = (ad.ad_copy or "") + "\n" + (ad.cta or "")
    for item in value["observations"]:
        if item["ad_id"] != ad.ad_id or not item["description"]:
            raise ModelCallError("creative observation cites wrong ad or lacks detail")
        frame_id, quote = item["frame_id"], item["quote"]
        if frame_id is not None:
            frame = indexed.get((frame_id, item["source_id"]))
            if frame is None or quote is not None:
                raise ModelCallError("creative frame citation is unsupported")
            timestamp = frame.timestamp_ms
        else:
            if item["source_id"] != ad.ad_id or not quote or quote not in copy:
                raise ModelCallError("creative copy citation is unsupported")
            timestamp = None
        observations.append(CreativeObservation(ad.ad_id, item["source_id"], item["description"],
                                                quote, frame_id, timestamp,
                                                frame.timestamp_basis if frame_id else "not_applicable",
                                                frame.timestamp_certainty if frame_id else "not_applicable"))
    if value["clearance"] != "uncertain" and not observations:
        raise ModelCallError("decisive creative clearance has no grounded observation")
    if (value["clearance"] != "uncertain" and any(frame.timestamp_ms is not None for frame in frames)
            and not any(frame.source_id != ad.ad_id for frame in frames)):
        raise ModelCallError("decisive video judgment lacks a verified served interval")
    requirement = check.requirement if check else "observations_only"
    gaps = []
    if requirement == "audio" or (check and re.search(r"\b(?:audio|spoken|voice|soundtrack)\b",
                                                     check.authority.quote, re.I)):
        gaps.append("audio is not inspected")
    if requirement == "video_interval":
        gaps.append("sparse frames do not establish continuous interval coverage")
    if requirement == "video_frame" and not any(
            item.timestamp_ms == check.start_ms == check.end_ms and item.frame_id for item in observations):
        gaps.append("required video timestamp was not inspected")
    if requirement == "video_interval" and check.strict_time and any(
            frame.timestamp_basis != "verified_pts" or frame.timestamp_certainty != "verified" for frame in frames):
        gaps.append("nominal timing cannot certify exact interval timestamps")
    if requirement == "video_frame" and check.strict_time and not any(
            frame.timestamp_ms == check.start_ms == check.end_ms and
            frame.timestamp_basis == "verified_pts" and frame.timestamp_certainty == "verified" and
            any(item.frame_id == frame.frame_id for item in observations) for frame in frames):
        gaps.append("strict exact playback time requires verified presentation timing; nominal timing is insufficient")
    if requirement == "copy" and not any(item.quote for item in observations):
        gaps.append("required copy was not cited")
    if requirement == "image" and not any(item.frame_id and item.timestamp_ms is None for item in observations):
        gaps.append("required still image was not inspected")
    if requirement == "observations_only" and any(frame.timestamp_ms is not None for frame in frames):
        gaps.append("sampled video frames provide observations, not whole-video clearance")
    if requirement == "visual_frames" and not any(
            item.frame_id and item.timestamp_ms is not None and check.start_ms <= item.timestamp_ms <= check.end_ms
            for item in observations):
        gaps.append("no inspected frame supports the requested served window")
    clearance = ("uncertain" if gaps and value["clearance"] != "blocked" else value["clearance"])
    return CreativeReview(ad.ad_id, clearance, value["reason"], tuple(observations),
                          frames[0].asset_sha256 if frames else None, tuple(gaps), requirement,
                          "sampled_frames_only" if any(f.timestamp_ms is not None for f in frames)
                          else "supplied_copy_or_still",
                          ("unseen video intervals", "audio") if any(f.timestamp_ms is not None for f in frames) else ())


def inspect_creative(evidence: CaseEvidence, ad: Ad, dataset: Path,
                     gateway: ModelGateway, *, check=None) -> CreativeReview:
    deliveries = tuple(d for d in evidence.deliveries if d.ad_id == ad.ad_id and
                       visible_as_of(d, evidence.request.as_of).visible and
                       (not check or check.target.matches((d.scope_id, ad.ad_id))) and
                       (not check or not check.target.scope_id or check.target.scope_id == d.scope_id))
    placements = {(d.scope_id, d.ad_id) for d in deliveries}
    inventory = [asdict(row) for key, rows in current_ad_limits(evidence) if key in placements for row in rows]
    segments = tuple(s for s in evidence.video_segments if s.delivery_id in {d.delivery_id for d in deliveries}
                     and visible_as_of(s, evidence.request.as_of).visible and
                     (not check or not check.time_record_ids or s.segment_report_id in check.time_record_ids))
    local = replace(evidence, deliveries=deliveries, video_segments=segments)
    frames, asset_hash = prepare_creative(local, ad, dataset)
    # Execution identity is bound locally after validation. The role sees and
    # hashes every semantic requirement field, as in existing cache entries.
    requirement = asdict(check) if check else None
    if requirement is not None:
        requirement.pop("requirement_id")
    payload = {"request_question": evidence.request.question,
               "brief_sha256": evidence.brief.sha256, "brief_text": evidence.brief.text,
               "ad_id": ad.ad_id, "active_inventory": inventory,
               "served_segments": [asdict(s) for s in segments],
               "requirement": requirement,
               "coverage": {"audio_inspected": False, "continuous_video_inspected": False},
               "ad_copy": ad.ad_copy, "cta": ad.cta,
               "frames": [{"frame_id": frame.frame_id, "source_id": frame.source_id,
                           "timestamp_ms": frame.timestamp_ms, "asset_sha256": frame.asset_sha256,
                           "timestamp_basis": frame.timestamp_basis,
                           "timestamp_certainty": frame.timestamp_certainty,
                           "frame_sha256": frame.frame_sha256} for frame in frames]}
    content = [{"type": "input_text", "text": canonical(payload).decode("utf-8")}]
    content.extend({"type": "input_image", "image_url": frame.data_url, "detail": "auto"}
                   for frame in frames)
    role = "creative_video" if any(frame.timestamp_ms is not None for frame in frames) else "creative_image"
    parsed: CreativeReview | None = None
    def validate(value: dict) -> None:
        nonlocal parsed
        parsed = replace(validate_creative(value, ad, frames, check=check),
                         requirement_id=check.requirement_id if check else None)
    gateway.call(role, payload, content=content, asset_hashes=tuple(
        [evidence.brief.sha256, asset_hash] if asset_hash else [evidence.brief.sha256])
        + tuple(frame.frame_sha256 for frame in frames), validator=validate)
    assert parsed is not None
    return parsed
