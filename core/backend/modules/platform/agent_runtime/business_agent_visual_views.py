"""Deterministic original-image views shared by semantic visual verification."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .local_image_normalize_service import (
    create_blue_label_verification_atlas_views,
    create_complete_source_window_atlas_views,
)


def create_role_verification_views(
    *,
    role: str,
    source_path: Path,
    output_dir: Path,
    output_stem: str,
    max_crops: int,
    allow_trade_sales_sheet_focus: bool = True,
    expected_label_count: int | None = None,
    complete_label_manifest: bool = False,
) -> list[dict[str, Any]]:
    """Create only completeness views that cannot safely be requested ad hoc.

    Ordinary Growth, Processing and Trade images stay whole-page by default.
    Fixed role/template crops previously clipped valid characters and are no
    longer generated here. Complete label/window atlases remain deterministic
    because they prove that every physical label was inspected exactly once.
    """

    if complete_label_manifest:
        window_views = create_complete_source_window_atlas_views(
            source_path,
            output_dir=output_dir,
            output_stem=output_stem,
            expected_label_count=None,
        )
        if window_views:
            return window_views[:max_crops]

    # A blue bank UI, logo or worksheet line is not a crystal label.  The
    # caller supplies an expected count only when the selected visual targets
    # are item-scoped crystal_id/weight_g fields, so label detection is gated
    # by that semantic shape rather than run against every business image.
    if expected_label_count is not None:
        label_views = create_blue_label_verification_atlas_views(
            source_path,
            output_dir=output_dir,
            output_stem=output_stem,
            max_pages=max_crops,
            expected_label_count=expected_label_count,
        )
        if label_views:
            if all(
                view.get("label_coverage_complete") is True
                for view in label_views
            ):
                return label_views[:max_crops]
            detected_counts = {
                int(view["detected_label_count"])
                for view in label_views
                if view.get("detected_label_count") is not None
            }
            window_views = create_complete_source_window_atlas_views(
                source_path,
                output_dir=output_dir,
                output_stem=output_stem,
                expected_label_count=expected_label_count,
                detected_label_count=(
                    next(iter(detected_counts))
                    if len(detected_counts) == 1
                    else None
                ),
            )
            if window_views:
                return window_views[:max_crops]
            return label_views[:max_crops]
    return []


def create_model_requested_region_view(
    *,
    source_path: Path,
    output_dir: Path,
    output_stem: str,
    crop_box_normalized: list[float],
    padding_fraction: float = 0.025,
) -> dict[str, Any]:
    """Create one bounded, padded, lossless view requested by the blind model."""

    if len(crop_box_normalized) != 4 or not all(
        isinstance(value, (int, float)) and math.isfinite(float(value))
        for value in crop_box_normalized
    ):
        raise ValueError("model_requested_region_box_invalid")
    left, top, right, bottom = [float(value) for value in crop_box_normalized]
    if not (
        0 <= left < right <= 1
        and 0 <= top < bottom <= 1
        and right - left >= 0.03
        and bottom - top >= 0.03
    ):
        raise ValueError("model_requested_region_box_out_of_bounds")
    padding = max(0.01, min(float(padding_fraction), 0.08))
    expanded = [
        max(0.0, left - padding),
        max(0.0, top - padding),
        min(1.0, right + padding),
        min(1.0, bottom + padding),
    ]
    try:
        with Image.open(source_path) as raw_image:
            image = ImageOps.exif_transpose(raw_image).convert("RGB")
    except Exception as exc:
        raise ValueError("model_requested_region_source_unreadable") from exc
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("model_requested_region_source_empty")
    pixel_box = (
        max(0, int(width * expanded[0])),
        max(0, int(height * expanded[1])),
        min(width, max(1, math.ceil(width * expanded[2]))),
        min(height, max(1, math.ceil(height * expanded[3]))),
    )
    crop = image.crop(pixel_box)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{output_stem}-model-requested.png"
    crop.save(output_path, format="PNG", optimize=False)
    return {
        "path": str(output_path),
        "view_kind": "model_requested_region",
        "position_hint": output_stem,
        "crop_box_normalized": [round(value, 4) for value in expanded],
        "requested_crop_box_normalized": [
            round(value, 4) for value in (left, top, right, bottom)
        ],
    }
