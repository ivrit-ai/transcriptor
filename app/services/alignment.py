import base64
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field, FiniteFloat

from app.config import settings
from app.storage import resolve_image_url

# The service's default request limit is 32 MiB, including base64 and JSON.
_MAX_IMAGE_BYTES = 23 * 1024 * 1024
Rotation = Literal[0, 90, 180, 270]
Point = tuple[FiniteFloat, FiniteFloat]


class _Cutout(BaseModel):
    polygon_px: list[Point] = Field(min_length=3)


class _CutoutsResponse(BaseModel):
    schemaVersion: Literal["line-cutouts/1.0"]
    rot_cw_deg: Rotation
    image_size: tuple[int, int]
    lines: list[_Cutout]


def _read_page_image(client: httpx.Client, image_path: str) -> bytes | bytearray:
    image_url = resolve_image_url(image_path)
    if image_url.startswith(("http://", "https://")):
        content = bytearray()
        with client.stream("GET", image_url, follow_redirects=True, timeout=30.0) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                content.extend(chunk)
                if len(content) > _MAX_IMAGE_BYTES:
                    raise ValueError("Page image exceeds the Align size limit")
    else:
        root = Path(settings.local_data_dir).resolve()
        path = (root / image_path).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Page image is outside the local image directory")
        with path.open("rb") as image_file:
            content = image_file.read(_MAX_IMAGE_BYTES + 1)

    if not 0 < len(content) <= _MAX_IMAGE_BYTES:
        raise ValueError("Page image is empty or exceeds the Align size limit")
    return content


def suggest_alignment(image_path: str, width: int, height: int) -> dict:
    api_url = settings.orli_align_api_url.strip().rstrip("/")
    api_key = settings.orli_api_key.get_secret_value().strip()
    with httpx.Client(timeout=httpx.Timeout(115.0, connect=10.0)) as client:
        image = _read_page_image(client, image_path)
        response = client.post(
            f"{api_url}/v1/cutouts",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "image_base64": base64.b64encode(image).decode("ascii"),
                "include_crops": False,
                # The browser also honors EXIF when it displays the source image.
                "apply_exif": True,
            },
        )
        response.raise_for_status()

    cutouts = _CutoutsResponse.model_validate_json(response.content)
    rotation = cutouts.rot_cw_deg
    expected_size = (height, width) if rotation in (90, 270) else (width, height)
    if cutouts.image_size != expected_size:
        raise ValueError("Aligned image dimensions do not match the stored page")

    lines = []
    for line in cutouts.lines:
        xs, ys = zip(*line.polygon_px)
        x, y = min(xs), min(ys)
        w, h = max(xs) - x, max(ys) - y
        if w <= 0 or h <= 0:
            raise ValueError("Align returned a degenerate line polygon")
        lines.append({"bbox": {"x": x, "y": y, "w": w, "h": h}, "polygon": line.polygon_px})

    return {"rotation": rotation, "lines": lines}
