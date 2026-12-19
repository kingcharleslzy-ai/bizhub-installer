from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import shutil
from statistics import fmean, median
import subprocess
import tempfile

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


SEMANTIC_OVERVIEW_MAX_BYTES = 750_000
SEMANTIC_OVERVIEW_MAX_DIMENSION = 1_800
BLUE_LABEL_DETECTION_MAX_DIMENSION = 1_800


def _is_heif_source(source: Path, raw: bytes) -> bool:
    if source.suffix.lower() in {".heic", ".heif"}:
        return True
    return len(raw) >= 12 and raw[4:12] in {
        b"ftypheic",
        b"ftypheix",
        b"ftyphevc",
        b"ftyphevx",
        b"ftypmif1",
        b"ftypmsf1",
    }


def convert_heif_file_to_jpeg_bytes(source: str | Path) -> bytes:
    try:
        from pillow_heif import register_heif_opener
    except ImportError as exc:
        raise RuntimeError("pillow-heif decoder is unavailable") from exc

    register_heif_opener()
    with Image.open(source) as raw_image:
        image = ImageOps.exif_transpose(raw_image)
        if image.mode in {"RGBA", "LA"}:
            background = Image.new("RGB", image.size, (255, 255, 255))
            alpha = (
                image.getchannel("A")
                if "A" in image.getbands()
                else None
            )
            background.paste(image, mask=alpha)
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")
        output = BytesIO()
        image.save(output, format="JPEG", quality=95, optimize=True)
        return output.getvalue()


def prepare_agent_semantic_overview_local_path(
    source_path: str | Path | None,
    *,
    output_dir: str | Path,
    output_stem: str,
    max_bytes: int = SEMANTIC_OVERVIEW_MAX_BYTES,
    max_dimension: int = SEMANTIC_OVERVIEW_MAX_DIMENSION,
) -> str | None:
    """Create a bounded whole-page transport view from an original image.

    The original remains the durable evidence and is used to create Sol focus
    views. This JPEG only keeps a multi-image Terra request below transport
    limits. Unsupported or corrupt transport media fail before the model call
    instead of being mislabeled and sent as invalid image bytes.
    """

    if not source_path:
        return None
    source = Path(source_path)
    if not source.is_file():
        return None
    byte_limit = max(100_000, int(max_bytes))
    dimension_limit = max(768, int(max_dimension))
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    safe_stem = "".join(
        char if char.isalnum() or char in {"-", "_", "."} else "-"
        for char in str(output_stem or "semantic")
    ).strip("-.") or "semantic"
    try:
        prepared_source = prepare_agent_image_local_path(
            source,
            output_dir=output_root,
            output_stem=f"{safe_stem}-transport-source",
        )
        if prepared_source:
            source = Path(prepared_source)
        with Image.open(source) as raw_image:
            source_format = raw_image.format
            image = ImageOps.exif_transpose(raw_image)
            if (
                source.stat().st_size <= byte_limit
                and max(image.size) <= dimension_limit
                and source_format in {"JPEG", "PNG"}
            ):
                return str(source)
            if image.mode in {"RGBA", "LA"}:
                background = Image.new("RGB", image.size, (255, 255, 255))
                alpha = (
                    image.getchannel("A")
                    if "A" in image.getbands()
                    else None
                )
                background.paste(image, mask=alpha)
                image = background
            elif image.mode != "RGB":
                image = image.convert("RGB")
            image.thumbnail(
                (dimension_limit, dimension_limit),
                Image.Resampling.LANCZOS,
            )
            encoded = b""
            working = image
            qualities = (86, 80, 74, 68, 60, 52, 44)
            for attempt in range(14):
                quality = qualities[min(attempt, len(qualities) - 1)]
                output = BytesIO()
                working.save(
                    output,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                )
                encoded = output.getvalue()
                if len(encoded) <= byte_limit:
                    break
                if min(working.size) <= 384:
                    # Extremely noisy images may remain large even at low
                    # JPEG quality. Keep shrinking deterministically until the
                    # transport contract is met; the original remains the
                    # durable evidence and Sol focus source.
                    scale = max(0.5, (byte_limit / len(encoded)) ** 0.5)
                else:
                    scale = 0.88
                working = working.resize(
                    (
                        max(1, int(working.width * scale)),
                        max(1, int(working.height * scale)),
                    ),
                    Image.Resampling.LANCZOS,
                )
            while len(encoded) > byte_limit and working.size != (1, 1):
                scale = min(
                    0.8,
                    max(0.05, (byte_limit / len(encoded)) ** 0.5 * 0.95),
                )
                next_size = (
                    max(1, min(working.width - 1, int(working.width * scale))),
                    max(1, min(working.height - 1, int(working.height * scale))),
                )
                working = working.resize(next_size, Image.Resampling.LANCZOS)
                output = BytesIO()
                working.save(
                    output,
                    format="JPEG",
                    quality=40,
                    optimize=True,
                )
                encoded = output.getvalue()
    except Exception as exc:
        raise RuntimeError(
            f"semantic_image_transport_decode_failed:{source.name}:{exc}"
        ) from exc

    output_path = output_root / f"{safe_stem}-overview.jpg"
    if output_path.is_file() and output_path.stat().st_size == len(encoded):
        return str(output_path)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_root,
            prefix=f".{safe_stem}-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(encoded)
            temporary_path = Path(handle.name)
        temporary_path.replace(output_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return str(output_path)


def find_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return shutil.which("ffmpeg")


def _extract_wxgf_hevc_payload(raw: bytes) -> bytes:
    if raw[:4] != b"wxgf":
        return raw
    vps_sig = b"\x00\x00\x00\x01\x40\x01"
    sps_sig = b"\x00\x00\x00\x01\x42\x01"
    hevc_offset = raw.find(vps_sig)
    if hevc_offset < 0:
        hevc_offset = raw.find(sps_sig)
    if hevc_offset < 0:
        raise RuntimeError("wxgf image missing HEVC VPS/SPS header")
    return raw[hevc_offset:]


def convert_hevc_bytes_to_jpeg_bytes(raw: bytes) -> bytes:
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        raise RuntimeError("ffmpeg not available for hevc conversion")

    tmp_in_path = ""
    tmp_out_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".hevc", delete=False) as tmp_in:
            tmp_in.write(raw)
            tmp_in_path = tmp_in.name
        tmp_out_path = tmp_in_path.replace(".hevc", ".jpg")
        errors: list[str] = []
        strategies = [
            [ffmpeg_path, "-probesize", "100M", "-analyzeduration", "100M", "-i", tmp_in_path, "-frames:v", "1", tmp_out_path, "-y"],
            [ffmpeg_path, "-f", "hevc", "-err_detect", "ignore_err", "-fflags", "+discardcorrupt", "-i", tmp_in_path, "-frames:v", "1", tmp_out_path, "-y"],
        ]
        for command in strategies:
            result = subprocess.run(command, capture_output=True, timeout=30)
            if result.returncode == 0 and Path(tmp_out_path).exists():
                return Path(tmp_out_path).read_bytes()
            errors.append(result.stderr.decode("utf-8", errors="ignore")[:500] if result.stderr else "hevc->jpg failed")
        raise RuntimeError(" | ".join(errors[:2]))
    finally:
        for path in (tmp_in_path, tmp_out_path):
            if not path:
                continue
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass


def maybe_convert_wxgf_base64_to_jpeg_base64(image_base64: str) -> str:
    raw = base64.b64decode(image_base64)
    if raw[:4] != b"wxgf":
        return image_base64
    jpeg_bytes = convert_hevc_bytes_to_jpeg_bytes(_extract_wxgf_hevc_payload(raw))
    return base64.b64encode(jpeg_bytes).decode("ascii")


def prepare_agent_image_local_path(
    source_path: str | Path | None,
    *,
    output_dir: str | Path,
    output_stem: str,
) -> str | None:
    if not source_path:
        return None
    source = Path(source_path)
    if not source.is_file():
        return None

    raw = source.read_bytes()
    is_heif = _is_heif_source(source, raw)
    needs_conversion = (
        source.suffix.lower() in {".hevc", ".h265"}
        or raw[:4] == b"wxgf"
        or is_heif
    )
    if not needs_conversion:
        return str(source)

    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    output_path = output_root / f"{output_stem}.jpg"
    jpeg_bytes = (
        convert_heif_file_to_jpeg_bytes(source)
        if is_heif
        else convert_hevc_bytes_to_jpeg_bytes(
            _extract_wxgf_hevc_payload(raw)
        )
    )
    output_path.write_bytes(jpeg_bytes)
    return str(output_path)


def _ordered_label_candidate_boxes(
    candidates: list[tuple[int, int, int, int]],
    *,
    max_crops: int,
) -> list[tuple[int, int, int, int]]:
    deduplicated: list[tuple[int, int, int, int]] = []
    for candidate in sorted(
        candidates,
        key=lambda item: item[2] * item[3],
        reverse=True,
    ):
        x, y, box_width, box_height = candidate
        left, top, right, bottom = x, y, x + box_width, y + box_height
        duplicate = False
        for existing in deduplicated:
            existing_x, existing_y, existing_width, existing_height = existing
            intersection = max(
                0,
                min(right, existing_x + existing_width) - max(left, existing_x),
            ) * max(
                0,
                min(bottom, existing_y + existing_height) - max(top, existing_y),
            )
            if (
                intersection
                / max(
                    min(
                        box_width * box_height,
                        existing_width * existing_height,
                    ),
                    1,
                )
                >= 0.65
            ):
                duplicate = True
                break
        if not duplicate:
            deduplicated.append(candidate)
    if not deduplicated:
        return []
    median_height = float(median(item[3] for item in deduplicated))
    rows: list[list[tuple[int, int, int, int]]] = []
    for box in sorted(
        deduplicated,
        key=lambda item: (item[1] + item[3] / 2, item[0]),
    ):
        center_y = box[1] + box[3] / 2
        if not rows:
            rows.append([box])
            continue
        row_center = fmean(
            item[1] + item[3] / 2 for item in rows[-1]
        )
        if abs(center_y - row_center) <= median_height * 1.25:
            rows[-1].append(box)
        else:
            rows.append([box])
    return [
        box
        for row in rows
        for box in sorted(row, key=lambda item: item[0])
    ][:max_crops]


def _label_internal_ink_fraction(hsv_roi: object) -> float:
    """Measure label writing/grid evidence without requiring near-black ink.

    Production labels are often photographed under bright light, so blue or
    grey pen strokes can have a value well above the old absolute ``V < 125``
    cutoff.  Ignore the outer border and measure moderately dark pixels inside
    the label instead.  This still rejects blank blue/white reflections while
    retaining lightly written and edge-clipped labels.
    """

    import numpy as np

    if not isinstance(hsv_roi, np.ndarray) or hsv_roi.ndim != 3:
        return 0.0
    roi_height, roi_width = hsv_roi.shape[:2]
    if roi_width <= 0 or roi_height <= 0:
        return 0.0
    inset_x = max(1, round(roi_width * 0.08))
    inset_y = max(1, round(roi_height * 0.10))
    inner = hsv_roi[
        inset_y : max(inset_y + 1, roi_height - inset_y),
        inset_x : max(inset_x + 1, roi_width - inset_x),
    ]
    return float(np.mean(inner[:, :, 2] < 180))


def create_blue_label_verification_views(
    source_path: str | Path | None,
    *,
    output_dir: str | Path,
    output_stem: str,
    max_crops: int = 16,
    expected_label_count: int | None = None,
) -> list[dict[str, object]]:
    """Create ordered, lossless label views for the independent verifier.

    The detector looks for the pale inner rectangle enclosed by a blue label
    border.  That is more selective than treating every blue reflection as a
    label, while the overview image remains the authoritative source.
    """
    if not source_path or max_crops <= 0:
        return []
    source = Path(source_path)
    if not source.is_file():
        return []
    try:
        import cv2
        import numpy as np
    except Exception:
        return []

    try:
        with Image.open(source) as raw_img:
            image = ImageOps.exif_transpose(raw_img).convert("RGB")
    except Exception:
        return []

    width, height = image.size
    if width <= 0 or height <= 0:
        return []
    # Blue-border morphology is expressed in pixels. Running it directly on a
    # 4096px phone original can split one physical label into independent
    # inner-line contours while missing paler labels that are stable in the
    # bounded semantic overview. Detect on a deterministic 1800px analysis
    # copy, then map every box back to the original for the lossless PNG crop.
    # This keeps the visual evidence original-derived without making contour
    # coverage depend on the phone camera resolution.
    analysis_image = image
    if max(width, height) > BLUE_LABEL_DETECTION_MAX_DIMENSION:
        analysis_image = image.copy()
        analysis_image.thumbnail(
            (
                BLUE_LABEL_DETECTION_MAX_DIMENSION,
                BLUE_LABEL_DETECTION_MAX_DIMENSION,
            ),
            Image.Resampling.LANCZOS,
        )
        # Apply the same bounded photographic smoothing used by the semantic
        # overview. A raw Lanczos RGB array preserves high-frequency subject
        # texture that can join a pale label border to the subject and split
        # its inner rectangle. JPEG 95 removes that camera noise without
        # becoming the evidence crop; final crops still come from ``image``.
        analysis_buffer = BytesIO()
        analysis_image.save(
            analysis_buffer,
            format="JPEG",
            quality=95,
            optimize=True,
        )
        analysis_buffer.seek(0)
        with Image.open(analysis_buffer) as encoded_analysis:
            analysis_image = encoded_analysis.convert("RGB")
    analysis_width, analysis_height = analysis_image.size
    rgb = np.array(analysis_image)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    image_area = analysis_width * analysis_height
    mask = cv2.inRange(
        hsv,
        np.array([80, 45, 45], dtype=np.uint8),
        np.array([140, 255, 255], dtype=np.uint8),
    )
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return []

    candidates: list[tuple[int, int, int, int]] = []
    for index, contour in enumerate(contours):
        parent_index = int(hierarchy[0][index][3])
        if parent_index < 0:
            continue
        x, y, box_width, box_height = cv2.boundingRect(contour)
        area = box_width * box_height
        aspect = max(box_width, box_height) / max(min(box_width, box_height), 1)
        if not (image_area * 0.0005 <= area <= image_area * 0.04):
            continue
        if min(box_width, box_height) < min(analysis_width, analysis_height) * 0.025:
            continue
        if not 1.20 <= aspect <= 3.50:
            continue
        roi = hsv[y : y + box_height, x : x + box_width]
        white_fraction = float(np.mean((roi[:, :, 1] < 100) & (roi[:, :, 2] > 105)))
        if white_fraction < 0.52:
            continue
        parent_x, parent_y, parent_width, parent_height = cv2.boundingRect(contours[parent_index])
        if parent_width < box_width or parent_height < box_height:
            continue
        candidates.append((x, y, box_width, box_height))

    if not candidates:
        # Real labels can have a pale, interrupted or perspective-skewed blue
        # border, so the inner white rectangle is not always a child contour.
        # Fall back to the same bounded blue-density evidence used by the
        # historical label cropper, but keep this verifier's lossless PNG
        # output and never emit generic center crops.
        for lower, upper, kernel_size, minimum_density in (
            ((85, 55, 45), (140, 255, 255), 3, 0.07),
            ((85, 55, 45), (140, 255, 255), 9, 0.08),
            ((75, 40, 35), (150, 255, 255), 17, 0.075),
        ):
            raw_mask = cv2.inRange(
                hsv,
                np.array(lower, dtype=np.uint8),
                np.array(upper, dtype=np.uint8),
            )
            kernel = np.ones(
                (kernel_size, kernel_size),
                dtype=np.uint8,
            )
            relaxed_mask = cv2.morphologyEx(
                raw_mask,
                cv2.MORPH_CLOSE,
                kernel,
            )
            relaxed_mask = cv2.dilate(
                relaxed_mask,
                kernel,
                iterations=1,
            )
            relaxed_contours, _ = cv2.findContours(
                relaxed_mask,
                cv2.RETR_EXTERNAL,
                cv2.CHAIN_APPROX_SIMPLE,
            )
            for contour in relaxed_contours:
                x, y, box_width, box_height = cv2.boundingRect(contour)
                area = box_width * box_height
                if area < max(4_000, round(image_area * 0.00075)):
                    continue
                if box_width < 45 or box_height < 35:
                    continue
                if area > image_area * 0.12:
                    continue
                aspect = max(
                    box_width / max(box_height, 1),
                    box_height / max(box_width, 1),
                )
                if aspect > 4.5:
                    continue
                blue_density = float(
                    np.count_nonzero(
                        raw_mask[
                            y : y + box_height,
                            x : x + box_width,
                        ]
                    )
                    / max(area, 1)
                )
                if blue_density < minimum_density:
                    continue
                relaxed_roi = hsv[
                    y : y + box_height,
                    x : x + box_width,
                ]
                pale_inner_fraction = float(
                    np.mean(
                        (relaxed_roi[:, :, 1] < 100)
                        & (relaxed_roi[:, :, 2] > 105)
                    )
                )
                if pale_inner_fraction < 0.35:
                    continue
                candidates.append((x, y, box_width, box_height))
            if candidates:
                break

    ordered = _ordered_label_candidate_boxes(
        candidates,
        max_crops=max_crops,
    )
    expected = (
        max(1, min(int(expected_label_count), max_crops))
        if expected_label_count is not None and int(expected_label_count) > 0
        else None
    )
    if expected is not None and len(ordered) > expected:
        # Glossy item facets and blue trays can produce several nested blue/white
        # contours around the two real handwritten labels.  Do not truncate
        # to Terra's announced count: that could hide genuinely omitted
        # labels.  Instead, discard only boxes that lack the dark handwritten
        # ink every production item label must contain.  If the remaining
        # complete-label count still differs from the announced item count,
        # the verifier keeps the mismatch visible as Review.
        handwritten_boxes = []
        for x, y, box_width, box_height in ordered:
            roi = hsv[y : y + box_height, x : x + box_width]
            internal_ink_fraction = _label_internal_ink_fraction(roi)
            if internal_ink_fraction >= 0.025:
                handwritten_boxes.append((x, y, box_width, box_height))
        if handwritten_boxes:
            ordered = handwritten_boxes
    if expected is not None and len(ordered) != expected:
        # A strict inner-border detector can miss skewed or interrupted labels.
        # When the candidate itself supplies a bounded announced/item count,
        # try a stricter density-based whole-label pass. A count supplied by
        # Terra is only an expectation, never permission to turn a blue item
        # reflection into a label. Keep the largest bounded label-like set not
        # exceeding that expectation and expose incomplete coverage explicitly.
        relaxed_candidates: list[tuple[int, int, int, int]] = []
        # Nested inner-border contours can over-count one crisp label while
        # missing paler siblings.  If the current set already exceeds the
        # announced item count, do not make that over-count the baseline for
        # the external whole-label pass; prefer the largest independently
        # bounded set that does not exceed the expectation.
        best_relaxed_ordered = ordered if len(ordered) <= expected else []
        for lower, upper, kernel_size, minimum_density in (
            ((85, 55, 45), (140, 255, 255), 3, 0.07),
            ((85, 55, 45), (140, 255, 255), 9, 0.08),
            ((75, 40, 35), (150, 255, 255), 17, 0.075),
        ):
            raw_mask = cv2.inRange(
                hsv,
                np.array(lower, dtype=np.uint8),
                np.array(upper, dtype=np.uint8),
            )
            kernel = np.ones((kernel_size, kernel_size), dtype=np.uint8)
            relaxed_mask = cv2.morphologyEx(
                raw_mask,
                cv2.MORPH_CLOSE,
                kernel,
            )
            relaxed_mask = cv2.dilate(relaxed_mask, kernel, iterations=1)
            relaxed_contours, _ = cv2.findContours(
                relaxed_mask,
                cv2.RETR_EXTERNAL,
                cv2.CHAIN_APPROX_SIMPLE,
            )
            for contour in relaxed_contours:
                x, y, box_width, box_height = cv2.boundingRect(contour)
                area = box_width * box_height
                if area < max(4_000, round(image_area * 0.002)):
                    continue
                if box_width < 45 or box_height < 35:
                    continue
                if area > image_area * 0.12:
                    continue
                aspect = max(
                    box_width / max(box_height, 1),
                    box_height / max(box_width, 1),
                )
                if not 1.2 <= aspect <= 3.5:
                    continue
                blue_density = float(
                    np.count_nonzero(
                        raw_mask[y : y + box_height, x : x + box_width]
                    )
                    / max(area, 1)
                )
                if blue_density < minimum_density:
                    continue
                roi = hsv[y : y + box_height, x : x + box_width]
                pale_inner_fraction = float(
                    np.mean((roi[:, :, 1] < 100) & (roi[:, :, 2] > 105))
                )
                if pale_inner_fraction < 0.35:
                    continue
                # A real handwritten label contains dark pen strokes.  This
                # rejects thin blue item reflections that otherwise sit
                # directly above a label and look like a fourth nested box.
                internal_ink_fraction = _label_internal_ink_fraction(roi)
                if internal_ink_fraction < 0.025:
                    continue
                relaxed_candidates.append((x, y, box_width, box_height))
            relaxed_ordered = _ordered_label_candidate_boxes(
                relaxed_candidates,
                max_crops=max_crops,
            )
            if len(best_relaxed_ordered) < len(relaxed_ordered) <= expected:
                best_relaxed_ordered = relaxed_ordered
            if len(relaxed_ordered) == expected:
                break
        if best_relaxed_ordered:
            ordered = best_relaxed_ordered

    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    views: list[dict[str, object]] = []
    for position, (x, y, box_width, box_height) in enumerate(ordered, start=1):
        scale_x = width / analysis_width
        scale_y = height / analysis_height
        source_x = round(x * scale_x)
        source_y = round(y * scale_y)
        source_box_width = max(1, round(box_width * scale_x))
        source_box_height = max(1, round(box_height * scale_y))
        pad_x = max(round(35 * scale_x), round(source_box_width * 0.25))
        pad_y = max(round(28 * scale_y), round(source_box_height * 0.35))
        crop_box = (
            max(0, source_x - pad_x),
            max(0, source_y - pad_y),
            min(width, source_x + source_box_width + pad_x),
            min(height, source_y + source_box_height + pad_y),
        )
        crop = image.crop(crop_box)
        if source_box_height > source_box_width:
            crop = crop.rotate(90, expand=True)
        long_edge = max(crop.size)
        if 0 < long_edge < 1_200:
            scale = 1_200 / long_edge
            crop = crop.resize(
                (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
                Image.Resampling.LANCZOS,
            )
        output_path = output_root / f"{output_stem}-label-position-{position}.png"
        crop.save(output_path, format="PNG", optimize=False)
        views.append(
            {
                "path": str(output_path),
                "view_kind": "detected_label_focus",
                "position_hint": position,
                "crop_box_normalized": [
                    round(crop_box[0] / width, 4),
                    round(crop_box[1] / height, 4),
                    round(crop_box[2] / width, 4),
                    round(crop_box[3] / height, 4),
                ],
                "detected_label_count": len(ordered),
                "expected_label_count": expected,
                "label_coverage_complete": (
                    expected is None or len(ordered) == expected
                ),
            }
        )
    return views


def create_blue_label_verification_atlas_views(
    source_path: str | Path | None,
    *,
    output_dir: str | Path,
    output_stem: str,
    max_pages: int = 2,
    labels_per_page: int = 8,
    expected_label_count: int | None = None,
) -> list[dict[str, object]]:
    """Pack every detected label into at most two ordered verifier pages.

    Sol previously received only the first two label crops even when a photo
    contained eight or fourteen labeled items. The atlas preserves every detected
    original-derived crop in spatial order without multiplying model calls.
    """

    page_limit = max(1, int(max_pages))
    per_page = max(1, int(labels_per_page))
    labels = create_blue_label_verification_views(
        source_path,
        output_dir=output_dir,
        output_stem=output_stem,
        max_crops=page_limit * per_page,
        expected_label_count=expected_label_count,
    )
    if len(labels) <= page_limit:
        return labels
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 28)
    except OSError:
        font = ImageFont.load_default()
    views: list[dict[str, object]] = []
    cell_width = 900
    cell_height = 520
    header_height = 48
    page_count = min(page_limit, len(labels))
    balanced_page_size = max(
        1,
        (len(labels) + page_count - 1) // page_count,
    )
    for page_index in range(page_count):
        page_labels = labels[
            page_index * balanced_page_size :
            (page_index + 1) * balanced_page_size
        ]
        if not page_labels:
            break
        columns = 1 if len(page_labels) == 1 else 2
        rows = (len(page_labels) + columns - 1) // columns
        canvas = Image.new(
            "RGB",
            (cell_width * columns, cell_height * rows),
            "white",
        )
        draw = ImageDraw.Draw(canvas)
        positions: list[int] = []
        for index, label in enumerate(page_labels):
            position = int(label.get("position_hint") or index + 1)
            positions.append(position)
            column = index % columns
            row = index // columns
            left = column * cell_width
            top = row * cell_height
            draw.rectangle(
                (left, top, left + cell_width - 1, top + cell_height - 1),
                outline=(175, 180, 185),
                width=2,
            )
            draw.text(
                (left + 18, top + 10),
                f"Position {position}",
                fill=(20, 20, 20),
                font=font,
            )
            with Image.open(str(label["path"])) as raw_crop:
                crop = ImageOps.exif_transpose(raw_crop).convert("RGB")
                crop.thumbnail(
                    (cell_width - 36, cell_height - header_height - 24),
                    Image.Resampling.LANCZOS,
                )
                paste_left = left + (cell_width - crop.width) // 2
                paste_top = top + header_height + (
                    cell_height - header_height - crop.height
                ) // 2
                canvas.paste(crop, (paste_left, paste_top))
        output_path = output_root / (
            f"{output_stem}-label-atlas-{page_index + 1}.jpg"
        )
        canvas.save(output_path, format="JPEG", quality=94, optimize=True)
        views.append(
            {
                "path": str(output_path),
                "view_kind": "detected_label_atlas",
                "position_hint": (
                    f"ordered label positions {positions[0]}-{positions[-1]}"
                ),
                "label_positions": positions,
                "crop_box_normalized": None,
                "detected_label_count": len(labels),
                "expected_label_count": expected_label_count,
                "label_coverage_complete": (
                    expected_label_count is None
                    or len(labels) == int(expected_label_count)
                ),
            }
        )
    return views


def create_complete_source_window_atlas_views(
    source_path: str | Path | None,
    *,
    output_dir: str | Path,
    output_stem: str,
    expected_label_count: int | None = None,
    detected_label_count: int | None = None,
) -> list[dict[str, object]]:
    """Create two overlapping pages covering every source-image pixel.

    Blue-label contour detection is deliberately fail closed, but real labels
    can touch a blue tray or item reflection and therefore cease to be an
    independent contour.  When an exact item count is available, these six
    overlapping windows let the blind verifier inspect the complete original
    without pretending that deterministic label detection succeeded.
    """

    if not source_path or (
        expected_label_count is not None
        and int(expected_label_count) <= 0
    ):
        return []
    source = Path(source_path)
    if not source.is_file():
        return []
    try:
        with Image.open(source) as raw_img:
            image = ImageOps.exif_transpose(raw_img).convert("RGB")
    except Exception:
        return []
    width, height = image.size
    if width <= 0 or height <= 0:
        return []

    # Each page covers one overlapping horizontal band.  Three overlapping
    # columns are stacked vertically so every crop retains enough resolution
    # for handwritten label characters instead of becoming a tiny contact
    # sheet cell.
    x_ranges = ((0.0, 0.42), (0.29, 0.71), (0.58, 1.0))
    y_ranges = ((0.0, 0.58), (0.42, 1.0))
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    views: list[dict[str, object]] = []
    render_width = 1_200
    header_height = 42
    gap = 12
    font = ImageFont.load_default()
    for page_index, (top_fraction, bottom_fraction) in enumerate(
        y_ranges,
        start=1,
    ):
        rendered: list[tuple[Image.Image, tuple[float, float, float, float]]] = []
        for left_fraction, right_fraction in x_ranges:
            crop_box = (
                max(0, round(width * left_fraction)),
                max(0, round(height * top_fraction)),
                min(width, round(width * right_fraction)),
                min(height, round(height * bottom_fraction)),
            )
            crop = image.crop(crop_box)
            scale = render_width / max(crop.width, 1)
            crop = crop.resize(
                (
                    render_width,
                    max(1, round(crop.height * scale)),
                ),
                Image.Resampling.LANCZOS,
            )
            rendered.append(
                (
                    crop,
                    (
                        left_fraction,
                        top_fraction,
                        right_fraction,
                        bottom_fraction,
                    ),
                )
            )
        page_height = sum(
            header_height + crop.height for crop, _ in rendered
        ) + gap * (len(rendered) - 1)
        page = Image.new("RGB", (render_width, page_height), "white")
        cursor_y = 0
        crop_boxes: list[list[float]] = []
        for window_index, (crop, normalized_box) in enumerate(
            rendered,
            start=1,
        ):
            crop_boxes.append([round(value, 4) for value in normalized_box])
            draw = ImageDraw.Draw(page)
            draw.text(
                (12, cursor_y + 12),
                f"Source window {page_index}.{window_index}",
                fill="black",
                font=font,
            )
            cursor_y += header_height
            page.paste(crop, (0, cursor_y))
            cursor_y += crop.height + gap
        output_path = output_root / (
            f"{output_stem}-source-window-atlas-{page_index}.png"
        )
        page.save(output_path, format="PNG", optimize=False)
        view: dict[str, object] = {
            "path": str(output_path),
            "view_kind": "source_window_atlas",
            "position_hint": f"complete source windows page {page_index}/2",
            "window_crop_boxes_normalized": crop_boxes,
            "window_page_index": page_index,
            "window_page_count": len(y_ranges),
            "source_window_coverage_complete": True,
            "detected_label_count": detected_label_count,
            "label_coverage_complete": False,
        }
        if expected_label_count is not None:
            view["expected_label_count"] = int(expected_label_count)
        views.append(view)
    return views


def pick_best_agent_image_source(candidates: list[str | Path | None]) -> str | None:
    """Pick the best cached source image for agent input.

    A message can first cache a tiny thumbnail and later append the original
    wxgf/hevc file after preheat. Prefer the largest readable image, or a
    convertible wxgf/hevc candidate over a tiny JPEG thumbnail.
    """
    scored: list[tuple[int, int, str]] = []
    for index, candidate in enumerate(candidates):
        if not candidate:
            continue
        path = Path(candidate)
        if not path.is_file():
            continue

        try:
            raw = path.read_bytes()
        except OSError:
            continue

        size = len(raw)
        suffix = path.suffix.lower()
        is_convertible = (
            suffix in {".hevc", ".h265", ".heic", ".heif"}
            or raw[:4] == b"wxgf"
            or _is_heif_source(path, raw)
        )
        score = size

        if is_convertible:
            score += 2_000_000
        else:
            try:
                with Image.open(path) as img:
                    width, height = img.size
            except Exception:
                width = 0
                height = 0
            area = width * height
            score += area
            if max(width, height) <= 360:
                score -= 1_000_000
            elif max(width, height) >= 800:
                score += 3_000_000

        scored.append((score, -index, str(path)))

    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][2]


async def pick_best_agent_image_source_async(candidates: list[str | Path | None]) -> str | None:
    return await asyncio.to_thread(pick_best_agent_image_source, candidates)
