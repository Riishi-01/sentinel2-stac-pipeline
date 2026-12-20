"""RunConfig: the single validated input shared by every stage and runtime."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

COLLECTION = "sentinel-2-l2a"
ALLOWED_BANDS = ("red", "green", "blue", "nir")
DEFAULT_INVALID_SCL_CLASSES = (0, 1, 2, 3, 8, 9, 10)
SCL_CLASS_RANGE = range(0, 12)
MAX_CHIP_PX_LIMIT = 4096
PIXEL_SIZE_M = 10.0


def _parse_aoi(value: Any) -> list[float]:
    """Accept a bbox or a GeoJSON Polygon/MultiPolygon and return its WGS84 envelope."""
    if isinstance(value, dict):
        geometry = value.get("geometry", value)
        geo_type = geometry.get("type")
        coordinates = geometry.get("coordinates")
        if geo_type == "Polygon":
            rings = coordinates
        elif geo_type == "MultiPolygon":
            rings = [ring for polygon in coordinates for ring in polygon]
        else:
            raise ValueError("aoi geometry must be Polygon or MultiPolygon")
        points = [point for ring in rings for point in ring]
        if not points:
            raise ValueError("aoi geometry has no coordinates")
        xs = [float(point[0]) for point in points]
        ys = [float(point[1]) for point in points]
        value = [min(xs), min(ys), max(xs), max(ys)]

    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("aoi must be a bbox [minx, miny, maxx, maxy] or a GeoJSON Polygon/MultiPolygon")
    minx, miny, maxx, maxy = (float(item) for item in value)
    if not (-180 <= minx < maxx <= 180 and -90 <= miny < maxy <= 90):
        raise ValueError("aoi bbox is outside valid lon/lat bounds or not ordered minx,miny,maxx,maxy")
    return [round(minx, 6), round(miny, 6), round(maxx, 6), round(maxy, 6)]


def _parse_instant(value: str, *, end_of_day: bool) -> datetime:
    text = str(value).strip()
    if len(text) == 10:
        parsed = datetime.fromisoformat(text)
        if end_of_day:
            parsed = parsed.replace(hour=23, minute=59, second=59)
    else:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def format_instant(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aoi: list[float]
    start: str
    end: str
    collection: Literal["sentinel-2-l2a"] = COLLECTION
    bands: list[str] = Field(default_factory=lambda: list(ALLOWED_BANDS))
    valid_fraction_min: float = Field(default=0.80, ge=0.0, le=1.0)
    invalid_scl_classes: set[int] = Field(default_factory=lambda: set(DEFAULT_INVALID_SCL_CLASSES))
    max_chip_px: int = Field(default=1024, ge=1, le=MAX_CHIP_PX_LIMIT)
    output_prefix: str = "out"
    force: bool = False
    dry_run: bool = False

    @field_validator("aoi", mode="before")
    @classmethod
    def _validate_aoi(cls, value: Any) -> list[float]:
        return _parse_aoi(value)

    @field_validator("start", mode="before")
    @classmethod
    def _validate_start(cls, value: Any) -> str:
        return format_instant(_parse_instant(str(value), end_of_day=False))

    @field_validator("end", mode="before")
    @classmethod
    def _validate_end(cls, value: Any) -> str:
        return format_instant(_parse_instant(str(value), end_of_day=True))

    @field_validator("bands")
    @classmethod
    def _validate_bands(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("bands must not be empty")
        if len(set(value)) != len(value):
            raise ValueError("bands must not contain duplicates")
        allowed = ", ".join(ALLOWED_BANDS)
        for band in value:
            if band not in ALLOWED_BANDS:
                raise ValueError(f"unsupported band {band!r}; choose from: {allowed}")
        return value

    @field_validator("invalid_scl_classes")
    @classmethod
    def _validate_invalid_classes(cls, value: set[int]) -> set[int]:
        if not value:
            raise ValueError("invalid_scl_classes must not be empty")
        for code in value:
            if code not in SCL_CLASS_RANGE:
                raise ValueError(f"SCL class {code} is outside 0..11")
        if set(SCL_CLASS_RANGE) <= value:
            raise ValueError("invalid_scl_classes cannot mark every SCL class invalid")
        return value

    @field_validator("output_prefix")
    @classmethod
    def _validate_output_prefix(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("output_prefix must not be empty")
        return value.strip()

    @model_validator(mode="after")
    def _validate_consistency(self) -> "RunConfig":
        start = datetime.fromisoformat(self.start.replace("Z", "+00:00"))
        end = datetime.fromisoformat(self.end.replace("Z", "+00:00"))
        if start > end:
            raise ValueError("start must not be after end")

        minx, miny, maxx, maxy = self.aoi
        mean_lat = math.radians((miny + maxy) / 2)
        width_km = (maxx - minx) * 111.32 * math.cos(mean_lat)
        height_km = (maxy - miny) * 110.57
        cap_km = self.max_chip_px * PIXEL_SIZE_M / 1000
        if width_km > cap_km or height_km > cap_km:
            raise ValueError(
                f"aoi_too_large: AOI is about {width_km:.1f} x {height_km:.1f} km, "
                f"limit at 10 m is {cap_km:.2f} km per side (max_chip_px={self.max_chip_px})"
            )
        return self

    @property
    def datetime_range(self) -> str:
        return f"{self.start}/{self.end}"

    @classmethod
    def load(cls, path: str | Path | None = None, overrides: dict[str, Any] | None = None) -> "RunConfig":
        data: dict[str, Any] = {}
        if path is not None:
            loaded = json.loads(Path(path).read_text())
            if not isinstance(loaded, dict):
                raise ValueError("config file must contain a JSON object")
            data.update(loaded)
        if overrides:
            data.update({key: value for key, value in overrides.items() if value is not None})
        return cls.model_validate(data)
