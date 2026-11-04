from __future__ import annotations

import fansub_automatons

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import shutil
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import cv2
import numpy as np
from fansub_automatons.vector import emit_line, quantize, trace_mask
from fansub_automatons.runtime import home, device_preference, onnx_providers, package_status as runtime_status, write_json as atomic_json


class AutoMaskError(RuntimeError):
    pass


VERSION = 1
PACKAGE_VERSION = "0.5.1"
P_SCALE = 2
COORD_SCALE = 2 ** (P_SCALE - 1)
PALETTE_COLORS = 48
GRADIENT_COLOR_STEP = 2.5
HISTORY_MASK_BYTES = 64 * 1024 * 1024
SAM_PROMPT_SLOTS = 6
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_REGION_TEXT_CHARS = 262144
MAX_FRAME_BYTES = 512 * 1024 * 1024
MAX_FRAME_PIXELS = 67108864
MAX_MODEL_BYTES = 2 * 1024 * 1024 * 1024
MAX_DRAWING_TOKENS = 200000
MAX_POLYGONS = 20000
PROFILES = ("auto", "automask", "autogrask", "autogrask-classic")
GUIDE_MODES = ("whole", "inside")


def package_status(source=None):
    result = runtime_status("Fansub Automatons / Auto Mask", ["cv2", "numpy", "onnxruntime", "PySide6"], PACKAGE_VERSION)
    result["models"] = {name: model_ready(name) for name in MODEL_SPECS}
    result["models_ready"] = all(result["models"].values())
    return result


def default_model_dir():
    configured = os.environ.get("KITE_AUTOMASK_MODEL_DIR")
    return Path(configured).expanduser() if configured else home() / "models"


MODEL_DIR = default_model_dir()
MODEL_SPECS = {
    "efficientsam": {
        "filename": "image_segmentation_efficientsam_ti_2025april_int8.onnx",
        "url": (
            "https://huggingface.co/opencv/image_segmentation_efficientsam/"
            "resolve/main/image_segmentation_efficientsam_ti_2025april_int8.onnx"
        ),
        "sha256": "5ecc8d59a2802c32246e68553e1cf8ce74cf74ba707b84f206eb9181ff774b4e",
    },
    "lama": {
        "filename": "inpainting_lama_2025jan.onnx",
        "url": (
            "https://huggingface.co/opencv/inpainting_lama/"
            "resolve/main/inpainting_lama_2025jan.onnx"
        ),
        "sha256": "7df918ac3921d3daf0aae1d219776cf0dc4e4935f035af81841b40adcf74fdf2",
    },
}
LUMA = np.array([0.299, 0.587, 0.114], dtype=np.float64)


def positive_integer(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise AutoMaskError(f"{label} must be a positive integer.")
    return value


def validate_request(value: dict) -> dict:
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != VERSION:
        raise AutoMaskError("Unsupported request version.")
    frame_path = value.get("frame_path")
    if not isinstance(frame_path, str) or not frame_path.strip() or len(frame_path) > 32768:
        raise AutoMaskError("The request has an invalid frame_path.")
    playres = value.get("playres")
    if playres is not None:
        if not isinstance(playres, (list, tuple)) or len(playres) != 2:
            raise AutoMaskError("playres must contain width and height.")
        width, height = [positive_integer(number, "playres") for number in playres]
        if width <= 0 or height <= 0 or width * height > MAX_FRAME_PIXELS:
            raise AutoMaskError("playres is outside the supported frame budget.")
    regions = value.get("regions")
    if not isinstance(regions, list) or not regions:
        raise AutoMaskError("The request contains no selected lines.")
    orders: set[int] = set()
    source_indices: set[int] = set()
    for ordinal, raw in enumerate(regions, 1):
        if not isinstance(raw, dict):
            raise AutoMaskError(f"Region {ordinal} is not an object.")
        order = positive_integer(raw.get("order", ordinal), f"Region {ordinal} order")
        source_index = positive_integer(raw.get("source_index", order), f"Region {ordinal} source_index")
        if order in orders:
            raise AutoMaskError(f"Duplicate region order: {order}.")
        if source_index in source_indices:
            raise AutoMaskError(f"Duplicate source_index: {source_index}.")
        orders.add(order)
        source_indices.add(source_index)
        text = raw.get("text") or ""
        if not isinstance(text, str) or len(text) > MAX_REGION_TEXT_CHARS:
            raise AutoMaskError(f"Region {ordinal} has invalid or oversized ASS text.")
    return value


def read_json(path: Path) -> dict:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise AutoMaskError(f"Could not inspect the JSON request: {exc}") from exc
    if size > MAX_REQUEST_BYTES:
        raise AutoMaskError(
            f"The JSON request is {size} bytes; limit is {MAX_REQUEST_BYTES}."
        )
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AutoMaskError(f"Could not read the JSON request: {exc}") from exc
    return validate_request(value)


def write_json(path, value):
    try:
        atomic_json(path, value)
    except (OSError, ValueError, TypeError) as exc:
        raise AutoMaskError(f"Could not write JSON output: {exc}") from exc


def validate_model_name(name: str) -> str:
    value = str(name or "").strip().lower()
    if value not in MODEL_SPECS:
        raise AutoMaskError(f"Unknown model: {name}.")
    return value


def model_path(name):
    name = validate_model_name(name)
    filename = str(MODEL_SPECS[name]["filename"])
    target = MODEL_DIR / filename
    if not target.is_file() and not os.environ.get("KITE_AUTOMASK_MODEL_DIR"):
        legacy = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "Kiterow" / "AutoMask" / "models" / filename
        if legacy.is_file():
            return legacy
    return target


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_verified_models = {}


def model_ready(name, verify=False):
    name = validate_model_name(name)
    path = model_path(name)
    if not path.is_file():
        return False
    status = path.stat()
    key = (str(path), status.st_size, status.st_mtime_ns, status.st_ctime_ns)
    if not verify and _verified_models.get(name) == key:
        return True
    if file_sha256(path) != MODEL_SPECS[name]["sha256"]:
        return False
    _verified_models[name] = key
    return True


def install_models(
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, str]:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    installed: dict[str, str] = {}
    for raw_name, spec in MODEL_SPECS.items():
        name = validate_model_name(raw_name)
        target = model_path(name)
        if model_ready(name, verify=True):
            installed[name] = "available"
            continue
        temporary: Path | None = None
        source_url = str(spec["url"])
        if urllib.parse.urlparse(source_url).scheme.lower() != "https":
            raise AutoMaskError(f"Model URL is not HTTPS: {source_url}")
        try:
            request = urllib.request.Request(source_url, headers={"User-Agent": "kite-automask/0.4"})
            with urllib.request.urlopen(request, timeout=60) as response:
                final_url = response.geturl()
                if urllib.parse.urlparse(final_url).scheme.lower() != "https":
                    raise AutoMaskError(f"Model redirect is not HTTPS: {final_url}")
                header = response.headers.get("Content-Length")
                total = int(header) if header else 0
                if total < 0 or total > MAX_MODEL_BYTES:
                    raise AutoMaskError(f"Model download exceeds {MAX_MODEL_BYTES} bytes.")
                if shutil.disk_usage(target.parent).free < (total or MAX_MODEL_BYTES) + 2*1024**3:
                    raise AutoMaskError("Not enough free space for the model and the 2 GiB reserve.")
                digest = hashlib.sha256()
                done = 0
                with tempfile.NamedTemporaryFile(
                    mode="wb", delete=False, dir=target.parent,
                    prefix=f".{target.name}.", suffix=".part"
                ) as stream:
                    temporary = Path(stream.name)
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        done += len(chunk)
                        if done > MAX_MODEL_BYTES:
                            raise AutoMaskError(f"Model download exceeds {MAX_MODEL_BYTES} bytes.")
                        if shutil.disk_usage(target.parent).free < len(chunk) + 2*1024**3:
                            raise AutoMaskError("Model download stopped to preserve 2 GiB of free space.")
                        stream.write(chunk)
                        digest.update(chunk)
                        if progress:
                            progress(name, done, total)
                    stream.flush()
                    os.fsync(stream.fileno())
                if total and done != total:
                    raise AutoMaskError(
                        f"Incomplete model download: expected {total} bytes, received {done}."
                    )
                actual = digest.hexdigest()
                if actual != spec["sha256"]:
                    raise AutoMaskError(f"Wrong hash for {spec['filename']}: {actual}")
            os.replace(temporary, target)
            temporary = None
            installed[name] = "installed"
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return installed

def available_provider():
    return onnx_providers()[0]


def design_matrix(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    return np.column_stack((np.ones_like(x), x, y, x * x, x * y, y * y))


def evaluate_surface(
    coefficients: np.ndarray,
    height: int,
    width: int,
    center: tuple[float, float],
    spans: tuple[float, float],
) -> np.ndarray:
    center_x, center_y = center
    span_x, span_y = spans
    xs = ((np.arange(width, dtype=np.float64) - center_x) / span_x)[None, :, None]
    ys = ((np.arange(height, dtype=np.float64) - center_y) / span_y)[:, None, None]
    surface = (
        coefficients[0]
        + coefficients[1] * xs
        + coefficients[2] * ys
        + coefficients[3] * (xs * xs)
        + coefficients[4] * (xs * ys)
        + coefficients[5] * (ys * ys)
    )
    return np.clip(surface, 0.0, 255.0)


def _lab_rows(colors: np.ndarray) -> np.ndarray:
    image = np.clip(colors, 0, 255).astype(np.uint8).reshape(-1, 1, 3)
    return cv2.cvtColor(image, cv2.COLOR_BGR2LAB).reshape(-1, 3).astype(np.float64)


def robust_surface(
    bgr: np.ndarray, valid: np.ndarray
) -> tuple[np.ndarray, np.ndarray, tuple[float, float], np.ndarray, dict]:
    height, width = valid.shape
    min_dim = max(1, min(height, width))
    radius = max(2, min(7, int(round(min_dim * 0.015))))
    kernel = np.ones((radius * 2 + 1, radius * 2 + 1), np.uint8)
    interior = cv2.erode(valid.astype(np.uint8), kernel) > 0
    if int(interior.sum()) < 256:
        interior = valid.copy()

    ys, xs = np.where(interior)
    if xs.size < 64:
        raise AutoMaskError("The region is too small to reconstruct.")

    if xs.size > 80000:
        indices = np.linspace(0, xs.size - 1, 80000, dtype=np.int64)
        ys = ys[indices]
        xs = xs[indices]

    center_x = (float(xs.min()) + float(xs.max())) / 2.0
    center_y = (float(ys.min()) + float(ys.max())) / 2.0
    span_x = max(1.0, float(xs.max() - xs.min()))
    span_y = max(1.0, float(ys.max() - ys.min()))
    nx = (xs.astype(np.float64) - center_x) / span_x
    ny = (ys.astype(np.float64) - center_y) / span_y
    matrix = design_matrix(nx, ny)
    samples = bgr[ys, xs].astype(np.float64)

    lab_image = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    gx = cv2.Sobel(lab_image.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(lab_image.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3)
    gradient = np.sqrt(np.sum(gx * gx + gy * gy, axis=2))[ys, xs]
    gradient_cutoff = float(np.percentile(gradient, 72.0))
    base = gradient <= max(4.0, gradient_cutoff)
    minimum = max(64, int(samples.shape[0] * 0.18))
    if int(base.sum()) < minimum:
        base = np.ones(samples.shape[0], dtype=bool)

    weights = base.astype(np.float64)
    coefficients = None
    prediction = None
    residual = np.zeros(samples.shape[0], dtype=np.float64)
    for _ in range(7):
        active = weights > 0.02
        if int(active.sum()) < minimum:
            break
        root = np.sqrt(weights[active])
        coefficients = np.linalg.lstsq(
            matrix[active] * root[:, None],
            samples[active] * root[:, None],
            rcond=None,
        )[0]
        prediction = matrix @ coefficients
        residual = np.linalg.norm(_lab_rows(samples) - _lab_rows(prediction), axis=1)
        center = float(np.median(residual[active]))
        mad = float(np.median(np.abs(residual[active] - center)))
        scale = max(2.5, 1.4826 * mad)
        cutoff = max(8.0, center + 3.2 * scale)
        normalized = residual / cutoff
        robust = np.square(np.maximum(0.0, 1.0 - normalized * normalized))
        weights = robust * base.astype(np.float64)

    if coefficients is None or prediction is None:
        raise AutoMaskError("Not enough visible surface remained.")

    surface = evaluate_surface(
        coefficients, height, width, (center_x, center_y), (span_x, span_y)
    )

    valid_residual = np.zeros((height, width), dtype=np.float32)
    all_y, all_x = np.where(valid)
    observed = bgr[all_y, all_x].astype(np.float64)
    expected = surface[all_y, all_x]
    valid_residual[all_y, all_x] = np.linalg.norm(
        _lab_rows(observed) - _lab_rows(expected), axis=1
    ).astype(np.float32)

    kept = weights > 0.10
    stats = {
        "median_error": float(np.median(residual[kept])),
        "p90_error": float(np.percentile(residual[kept], 90.0)),
        "texture_score": float(np.percentile(valid_residual[valid], 65.0)),
        "outlier_ratio": 1.0 - float(kept.sum()) / float(max(1, kept.size)),
    }
    return surface, coefficients, (span_x, span_y), valid_residual, stats


def classic_surface(
    bgr: np.ndarray, valid: np.ndarray
) -> tuple[np.ndarray, np.ndarray, tuple[float, float], np.ndarray, dict]:
    height, width = valid.shape
    min_dim = max(1, min(height, width))
    radius = max(2, min(7, int(round(min_dim * 0.015))))
    kernel = np.ones((radius * 2 + 1, radius * 2 + 1), np.uint8)
    interior = cv2.erode(valid.astype(np.uint8), kernel) > 0
    if int(interior.sum()) < 256:
        interior = valid.copy()

    ys, xs = np.where(interior)
    if xs.size < 64:
        raise AutoMaskError("The region is too small for classic AutoGrask.")
    if xs.size > 80000:
        indices = np.linspace(0, xs.size - 1, 80000, dtype=np.int64)
        ys = ys[indices]
        xs = xs[indices]

    center_x = (float(xs.min()) + float(xs.max())) / 2.0
    center_y = (float(ys.min()) + float(ys.max())) / 2.0
    span_x = max(1.0, float(xs.max() - xs.min()))
    span_y = max(1.0, float(ys.max() - ys.min()))
    matrix = design_matrix(
        (xs.astype(np.float64) - center_x) / span_x,
        (ys.astype(np.float64) - center_y) / span_y,
    )
    samples = bgr[ys, xs].astype(np.float64)
    gray = samples @ LUMA[::-1]
    otsu, _ = cv2.threshold(
        np.clip(gray, 0, 255).astype(np.uint8),
        0,
        255,
        cv2.THRESH_BINARY + cv2.THRESH_OTSU,
    )
    base = gray > float(otsu)
    minimum = max(64, int(samples.shape[0] * 0.20))
    if int(base.sum()) < minimum:
        base = gray >= float(np.percentile(gray, 35.0))

    keep = base.copy()
    coefficients = None
    prediction = None
    for _ in range(5):
        if int(keep.sum()) < minimum:
            break
        coefficients = np.linalg.lstsq(matrix[keep], samples[keep], rcond=None)[0]
        prediction = matrix @ coefficients
        color_residual = np.linalg.norm(samples - prediction, axis=1)
        luma_residual = gray - prediction @ LUMA[::-1]
        next_keep = base & (color_residual < 18.0) & (luma_residual > -10.0)
        if int(next_keep.sum()) < minimum:
            break
        keep = next_keep
    if coefficients is None or prediction is None:
        raise AutoMaskError(
            "Classic AutoGrask found no bright paper left after excluding ink."
        )

    surface = evaluate_surface(
        coefficients, height, width, (center_x, center_y), (span_x, span_y)
    )
    residual_map = np.zeros((height, width), dtype=np.float32)
    all_y, all_x = np.where(valid)
    residual_map[all_y, all_x] = np.linalg.norm(
        bgr[all_y, all_x].astype(np.float64) - surface[all_y, all_x], axis=1
    ).astype(np.float32)
    kept_residual = np.abs(samples[keep] - prediction[keep])
    stats = {
        "median_error": float(np.median(kept_residual)),
        "p90_error": float(np.percentile(kept_residual, 90.0)),
        "texture_score": float(np.percentile(residual_map[valid], 65.0)),
        "outlier_ratio": 1.0 - float(keep.sum()) / float(max(1, keep.size)),
        "classic": True,
    }
    return surface, coefficients, (span_x, span_y), residual_map, stats


def angle_delta(left: float, right: float) -> float:
    return abs((left - right + 180.0) % 360.0 - 180.0)


def gradient_scalar(
    surface: np.ndarray,
    valid: np.ndarray,
    coefficients: np.ndarray,
    spans: tuple[float, float],
) -> tuple[np.ndarray, float, str, float]:
    colors = surface[valid]
    mean = colors.mean(axis=0)
    centered = colors - mean
    covariance = np.cov(centered.T)
    values, vectors = np.linalg.eigh(covariance)
    axis = vectors[:, int(np.argmax(values))]
    if float(axis @ LUMA[::-1]) < 0.0:
        axis = -axis

    scalar = (surface - mean) @ axis
    scalar_coefficients = coefficients @ axis
    span_x, span_y = spans

    def gradient_at(x: float, y: float) -> tuple[float, float]:
        gx = (
            scalar_coefficients[1]
            + 2.0 * scalar_coefficients[3] * x
            + scalar_coefficients[4] * y
        ) / span_x
        gy = (
            scalar_coefficients[2]
            + scalar_coefficients[4] * x
            + 2.0 * scalar_coefficients[5] * y
        ) / span_y
        return float(gx), float(gy)

    probes = ((0.0, 0.0), (-0.4, -0.4), (0.4, -0.4), (-0.4, 0.4), (0.4, 0.4))
    gradients = [gradient_at(x, y) for x, y in probes]
    strongest = max(gradients, key=lambda item: math.hypot(item[0], item[1]))
    center_gradient = gradients[0]
    if math.hypot(*center_gradient) < 1e-8:
        center_gradient = strongest
    angle = math.degrees(math.atan2(center_gradient[1], center_gradient[0])) % 360.0
    probe_angles = [
        math.degrees(math.atan2(gy, gx)) % 360.0
        for gx, gy in gradients
        if math.hypot(gx, gy) >= 1e-8
    ]
    spread = max((angle_delta(value, angle) for value in probe_angles), default=0.0)
    return scalar, angle, "curved" if spread > 12.0 else "linear", spread


def ass_color(bgr: np.ndarray) -> str:
    blue, green, red = [int(np.clip(round(float(value)), 0, 255)) for value in bgr]
    return f"&H{blue:02X}{green:02X}{red:02X}&"


def mask_to_path(mask: np.ndarray, simplify: float = 0.75, scale: int = 1) -> str:
    shape, _ = trace_mask(mask, simplify, 1.0, scale)
    return shape


def vectorize_gradient(
    surface: np.ndarray,
    scalar: np.ndarray,
    valid: np.ndarray,
    offset_x: int = 0,
    offset_y: int = 0,
) -> tuple[list[str], np.ndarray, int]:
    values = scalar[valid]
    low = float(np.percentile(values, 0.5))
    high = float(np.percentile(values, 99.5))
    color_range = max(0.0, high - low)
    band_count = (
        1
        if color_range < 1.0
        else max(4, int(math.ceil(color_range / GRADIENT_COLOR_STEP)))
    )
    if band_count == 1:
        labels = np.zeros(valid.shape, dtype=np.int16)
    else:
        normalized = np.clip((scalar - low) / max(1e-8, high - low), 0.0, 1.0)
        labels = np.minimum(
            band_count - 1, np.floor(normalized * band_count).astype(np.int16)
        )

    lines: list[str] = []
    preview = np.zeros(surface.shape, dtype=np.uint8)
    overlap_kernel = np.ones((3, 3), np.uint8)
    for band in range(band_count):
        core = valid & (labels == band)
        if not np.any(core):
            continue
        color = surface[core].mean(axis=0)
        expanded = cv2.dilate(core.astype(np.uint8), overlap_kernel) > 0
        expanded &= valid
        drawing = mask_to_path(expanded, 0.65, COORD_SCALE)
        if not drawing:
            continue
        lines.append(
            emit_line(
                drawing,
                P_SCALE,
                offset_x,
                offset_y,
                tags=f"\\fscx100\\fscy100\\1a&H00&\\1c{ass_color(color)}",
            )
        )
        preview[core] = np.clip(color, 0, 255).astype(np.uint8)
    if not lines:
        raise AutoMaskError("Gradient vectorization produced no drawings.")
    return lines, preview, len(lines)


def vectorize_palette(
    image: np.ndarray,
    valid: np.ndarray,
    simplify: float,
    offset_x: int = 0,
    offset_y: int = 0,
) -> tuple[list[str], np.ndarray, int]:
    try:
        layers = quantize(image, valid, PALETTE_COLORS)
    except Exception as exc:
        raise AutoMaskError(f"Color quantization failed: {exc}") from exc

    preview = np.zeros(image.shape, dtype=np.uint8)
    lines: list[str] = []
    kernel = np.ones((3, 3), np.uint8)
    for center, core in layers:
        expanded = cv2.dilate(core.astype(np.uint8), kernel) > 0
        expanded &= valid
        drawing = mask_to_path(expanded, simplify, COORD_SCALE)
        if not drawing:
            continue
        lines.append(
            emit_line(
                drawing,
                P_SCALE,
                offset_x,
                offset_y,
                tags=f"\\fscx100\\fscy100\\1a&H00&\\1c{ass_color(center)}",
            )
        )
        preview[core] = np.clip(center, 0, 255).astype(np.uint8)
    if not lines:
        raise AutoMaskError("The palette produced no ASS drawings.")
    return lines, preview, len(lines)


TOKEN_RE = re.compile(r"[mnlbspc]|[-+]?(?:\d+(?:\.\d*)?|\.\d+)", re.I)
NUMBER_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)")
GEOMETRY_UNSUPPORTED_RE = re.compile(
    r"\\(?:t|move|org|fr(?:x|y|z)?|fscx|fscy|fax|fay|r)(?=[(\d+\-.&\\}]|$)",
    re.I,
)


def _distance_to_line(
    point: tuple[float, float], start: tuple[float, float], end: tuple[float, float]
) -> float:
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    if dx == 0 and dy == 0:
        return math.hypot(point[0] - start[0], point[1] - start[1])
    return abs(dy * point[0] - dx * point[1] + end[0] * start[1] - end[1] * start[0]) / math.hypot(dx, dy)


def _sample_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    tolerance: float = 0.75,
    depth: int = 0,
) -> list[tuple[float, float]]:
    flatness = max(_distance_to_line(p1, p0, p3), _distance_to_line(p2, p0, p3))
    if depth >= 12 or flatness <= tolerance:
        return [p3]
    p01 = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
    p12 = ((p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0)
    p23 = ((p2[0] + p3[0]) / 2.0, (p2[1] + p3[1]) / 2.0)
    p012 = ((p01[0] + p12[0]) / 2.0, (p01[1] + p12[1]) / 2.0)
    p123 = ((p12[0] + p23[0]) / 2.0, (p12[1] + p23[1]) / 2.0)
    middle = ((p012[0] + p123[0]) / 2.0, (p012[1] + p123[1]) / 2.0)
    return _sample_cubic(p0, p01, p012, middle, tolerance, depth + 1) + _sample_cubic(
        middle, p123, p23, p3, tolerance, depth + 1
    )


def _bspline_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    start = ((p0[0] + 4 * p1[0] + p2[0]) / 6.0, (p0[1] + 4 * p1[1] + p2[1]) / 6.0)
    control1 = ((2 * p1[0] + p2[0]) / 3.0, (2 * p1[1] + p2[1]) / 3.0)
    control2 = ((p1[0] + 2 * p2[0]) / 3.0, (p1[1] + 2 * p2[1]) / 3.0)
    end = ((p1[0] + 4 * p2[0] + p3[0]) / 6.0, (p1[1] + 4 * p2[1] + p3[1]) / 6.0)
    return start, control1, control2, end


def drawing_polygons(text: str, scale: float = 1.0) -> list[np.ndarray]:
    if not math.isfinite(scale) or scale <= 0:
        raise AutoMaskError("ASS drawing scale must be finite and positive.")
    if TOKEN_RE.sub("", text).strip():
        raise AutoMaskError("ASS drawing contains unsupported tokens.")
    tokens = TOKEN_RE.findall(text)
    if len(tokens) > MAX_DRAWING_TOKENS:
        raise AutoMaskError(f"ASS drawing exceeds {MAX_DRAWING_TOKENS} tokens.")
    polygons: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    spline: list[tuple[float, float]] | None = None
    index = 0

    def flush() -> None:
        nonlocal current
        if len(current) >= 3:
            polygons.append(current)
            if len(polygons) > MAX_POLYGONS:
                raise AutoMaskError(f"ASS drawing exceeds {MAX_POLYGONS} subpaths.")
        current = []

    def finish_spline(closed: bool) -> None:
        nonlocal spline, current
        if spline is None:
            return
        points = list(spline)
        if closed and len(points) >= 4:
            points.extend(points[:3])
        for offset in range(0, max(0, len(points) - 3)):
            start, control1, control2, end = _bspline_cubic(*points[offset : offset + 4])
            if not current:
                current.append(start)
            elif math.hypot(current[-1][0] - start[0], current[-1][1] - start[1]) > 0.01:
                current.append(start)
            current.extend(_sample_cubic(start, control1, control2, end))
        spline = None

    while index < len(tokens):
        command = tokens[index].lower()
        if not command.isalpha():
            raise AutoMaskError("ASS drawing coordinates require a command.")
        index += 1
        numbers: list[float] = []
        while index < len(tokens) and not tokens[index].isalpha():
            numbers.append(float(tokens[index]) / scale)
            index += 1
        if len(numbers) % 2 or not all(math.isfinite(value) and abs(value) < np.iinfo(np.int32).max for value in numbers):
            raise AutoMaskError("ASS drawing contains incomplete or out-of-range coordinates.")
        if command == "b" and (not numbers or len(numbers) % 6):
            raise AutoMaskError("ASS cubic curves require groups of three control points.")
        if command in {"m", "n", "l", "s", "p"} and not numbers:
            raise AutoMaskError(f"ASS drawing command {command} requires coordinates.")
        if command == "c" and numbers:
            raise AutoMaskError("ASS spline closure does not take coordinates.")
        points = list(zip(numbers[0::2], numbers[1::2]))
        if command not in {"p", "c"}:
            finish_spline(False)
        if command in {"m", "n"}:
            for point in points:
                flush()
                current = [point]
        elif command == "l":
            if current:
                current.extend(points)
        elif command == "b":
            if current:
                for offset in range(0, len(points) - 2, 3):
                    current.extend(_sample_cubic(current[-1], points[offset], points[offset + 1], points[offset + 2]))
        elif command == "s":
            if current and len(points) >= 3:
                spline = [current[-1], *points]
        elif command == "p":
            if spline is not None:
                spline.extend(points)
        elif command == "c":
            finish_spline(True)
    finish_spline(False)
    flush()
    return [np.round(points).astype(np.int32) for points in polygons]


def _override_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    cursor = 0
    while True:
        start = text.find("{", cursor)
        if start < 0:
            break
        end = text.find("}", start + 1)
        if end < 0:
            raise AutoMaskError("The ASS line contains an unclosed override block.")
        blocks.append(text[start + 1 : end])
        cursor = end + 1
    return blocks


def _function_tags(text: str, names: tuple[str, ...]) -> list[tuple[str, str]]:
    pattern = re.compile(r"\\(" + "|".join(re.escape(name) for name in names) + r")\s*\(", re.I)
    output: list[tuple[str, str]] = []
    for block in _override_blocks(text):
        cursor = 0
        while True:
            match = pattern.search(block, cursor)
            if not match:
                break
            depth = 1
            index = match.end()
            while index < len(block) and depth:
                if block[index] == "(":
                    depth += 1
                elif block[index] == ")":
                    depth -= 1
                index += 1
            if depth:
                raise AutoMaskError(f"Unclosed \\{match.group(1)} tag.")
            output.append((match.group(1).lower(), block[match.end() : index - 1]))
            cursor = index
    return output


def _geometry_guard(text: str) -> None:
    for block in _override_blocks(text):
        block = re.sub(r"\\fsc[xy]100(?:\.0+)?(?=\\|$)", "", block, flags=re.I)
        match = GEOMETRY_UNSUPPORTED_RE.search(block)
        if match:
            raise AutoMaskError(
                f"The guide uses unsupported geometry tag {match.group(0)}. "
                "Bake transforms, movement, rotation, scale, shear, origin and style resets first."
            )


def _xor_polygons(
    polygons: list[np.ndarray], width: int, height: int, offset: tuple[float, float] = (0.0, 0.0)
) -> np.ndarray:
    output = np.zeros((height, width), dtype=np.uint8)
    shift = np.array([round(offset[0]), round(offset[1])], dtype=np.int32)
    for polygon in polygons:
        if len(polygon) < 3:
            continue
        temporary = np.zeros_like(output)
        cv2.fillPoly(temporary, [polygon.astype(np.int32) + shift], 255)
        output = cv2.bitwise_xor(output, temporary)
    return output


def _vector_clip(payload: str, width: int, height: int) -> np.ndarray:
    values = re.fullmatch(
        r"\s*([-+\d.]+)\s*,\s*([-+\d.]+)\s*,\s*([-+\d.]+)\s*,\s*([-+\d.]+)\s*",
        payload,
    )
    if values:
        x1, y1, x2, y2 = [float(value) for value in values.groups()]
        left, right = sorted((int(round(x1)), int(round(x2))))
        top, bottom = sorted((int(round(y1)), int(round(y2))))
        mask = np.zeros((height, width), dtype=np.uint8)
        mask[max(0, top):max(0, min(height, bottom)), max(0, left):max(0, min(width, right))] = 255
        return mask
    drawing_scale = 1.0
    scale_match = re.match(r"^\s*(\d+)\s*,\s*(.*)$", payload, re.S)
    if scale_match and re.search(r"[mnlbspc]", scale_match.group(2), re.I):
        drawing_scale = float(2 ** (max(1, int(scale_match.group(1))) - 1))
        payload = scale_match.group(2)
    polygons = drawing_polygons(payload, drawing_scale)
    if not polygons:
        raise AutoMaskError("The vector clip contains no valid subpaths.")
    return _xor_polygons(polygons, width, height)


def _raw_drawing_mask(text: str, width: int, height: int) -> np.ndarray:
    pos_calls = _function_tags(text, ("pos",))
    if len(pos_calls) != 1:
        raise AutoMaskError("A raw ASS drawing guide requires exactly one \\pos tag.")
    numbers = NUMBER_RE.findall(pos_calls[0][1])
    if len(numbers) != 2:
        raise AutoMaskError("The \\pos tag must contain exactly two coordinates.")
    offset_x, offset_y = float(numbers[0]), float(numbers[1])
    alignments: list[int] = []
    for block in _override_blocks(text):
        alignments.extend(int(value) for value in re.findall(r"\\an\s*([1-9])", block, re.I))
    if not alignments or alignments[-1] != 7:
        raise AutoMaskError("A raw ASS drawing guide must end with explicit \\an7 alignment.")
    output = np.zeros((height, width), dtype=np.uint8)
    drawing_scale = 0
    pbo = 0.0
    cursor = 0
    while cursor < len(text):
        start = text.find("{", cursor)
        if start < 0:
            segment = text[cursor:]
            if drawing_scale > 0 and segment.strip():
                polygons = drawing_polygons(segment, float(2 ** (max(1, drawing_scale) - 1)))
                output = cv2.bitwise_xor(output, _xor_polygons(polygons, width, height, (offset_x, offset_y + pbo)))
            break
        segment = text[cursor:start]
        if drawing_scale > 0 and segment.strip():
            polygons = drawing_polygons(segment, float(2 ** (max(1, drawing_scale) - 1)))
            output = cv2.bitwise_xor(output, _xor_polygons(polygons, width, height, (offset_x, offset_y + pbo)))
        end = text.find("}", start + 1)
        if end < 0:
            raise AutoMaskError("The ASS line contains an unclosed override block.")
        block = text[start + 1 : end]
        events: list[tuple[int, str, float]] = []
        for match in re.finditer(r"\\pbo\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))", block, re.I):
            events.append((match.start(), "pbo", float(match.group(1))))
        for match in re.finditer(r"\\p(?![A-Za-z])\s*(\d+)", block, re.I):
            events.append((match.start(), "p", float(match.group(1))))
        for _, kind, value in sorted(events):
            if kind == "pbo":
                pbo = value
            else:
                drawing_scale = int(value)
        cursor = end + 1
    if not np.any(output):
        raise AutoMaskError("The raw ASS drawing guide contains no visible region.")
    return output


def mask_from_line(text: str, width: int, height: int) -> np.ndarray:
    if width <= 0 or height <= 0 or width * height > MAX_FRAME_PIXELS:
        raise AutoMaskError("The frame dimensions exceed the supported budget.")
    payload_text = str(text or "")
    for _, transform in _function_tags(payload_text, ("t",)):
        if re.search(r"\\i?clip\s*\(", transform, re.I):
            raise AutoMaskError("Bake the animated clip at the current frame before using it as a guide.")
    clips = _function_tags(payload_text, ("iclip", "clip"))
    if len(clips) > 1:
        raise AutoMaskError("The guide contains multiple clip tags and is geometrically ambiguous.")
    if clips:
        name, payload = clips[0]
        mask = _vector_clip(payload.strip(), width, height)
        if name == "iclip":
            mask = cv2.bitwise_not(mask)
        if not np.any(mask):
            raise AutoMaskError("The clip contains no visible guide area in this frame.")
        return mask
    if not re.search(r"\\p(?![A-Za-z])\s*[1-9]", payload_text, re.I):
        return np.zeros((height, width), dtype=np.uint8)
    _geometry_guard(payload_text)
    return _raw_drawing_mask(payload_text, width, height)

def clean_components(mask: np.ndarray, minimum: int = 3) -> np.ndarray:
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    output = np.zeros(mask.shape, dtype=np.uint8)
    for label in range(1, count):
        if int(stats[label, cv2.CC_STAT_AREA]) >= minimum:
            output[labels == label] = 255
    return output


def detect_surface_in_guide(
    image: np.ndarray, guide_mask: np.ndarray
) -> tuple[np.ndarray, dict]:
    guide = (guide_mask > 0).astype(np.uint8) * 255
    ys, xs = np.where(guide > 0)
    if xs.size < 256:
        raise AutoMaskError("The clip is too small to search for a surface.")

    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    local_guide = guide[y0:y1, x0:x1]
    crop = image[y0:y1, x0:x1]
    height, width = local_guide.shape
    minimum_dimension = max(1, min(height, width))
    border_start = max(3, min(10, int(round(minimum_dimension * 0.02))))
    border_end = max(
        border_start + 4,
        min(24, int(round(minimum_dimension * 0.06))),
    )

    padded_guide = cv2.copyMakeBorder(
        local_guide, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0
    )
    distance = cv2.distanceTransform(padded_guide, cv2.DIST_L2, 5)[1:-1, 1:-1]
    border_band = (
        (distance >= float(border_start))
        & (distance <= float(border_end))
        & (local_guide > 0)
    )
    band_y, band_x = np.where(border_band)
    if band_x.size < 64:
        raise AutoMaskError("The clip needs a small margin around the surface.")
    if band_x.size > 30000:
        sample_indices = np.linspace(0, band_x.size - 1, 30000, dtype=np.int64)
        band_y = band_y[sample_indices]
        band_x = band_x[sample_indices]

    lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB).astype(np.float32)
    sample_matrix = np.column_stack(
        (
            np.ones(band_x.size, dtype=np.float64),
            band_x.astype(np.float64) / max(1, width - 1),
            band_y.astype(np.float64) / max(1, height - 1),
        )
    )
    samples = lab[band_y, band_x].astype(np.float64)
    keep = np.ones(band_x.size, dtype=bool)
    coefficients = None
    for _ in range(4):
        if int(keep.sum()) < 64:
            break
        coefficients = np.linalg.lstsq(sample_matrix[keep], samples[keep], rcond=None)[
            0
        ]
        residual = np.linalg.norm(samples - sample_matrix @ coefficients, axis=1)
        center = float(np.median(residual[keep]))
        mad = float(np.median(np.abs(residual[keep] - center)))
        cutoff = max(3.0, center + 3.0 * max(1.0, 1.4826 * mad))
        keep = residual <= cutoff
    if coefficients is None:
        raise AutoMaskError("Could not model the background around the clip.")

    grid_y, grid_x = np.indices(local_guide.shape, dtype=np.float64)
    grid_matrix = np.column_stack(
        (
            np.ones(local_guide.size, dtype=np.float64),
            grid_x.ravel() / max(1, width - 1),
            grid_y.ravel() / max(1, height - 1),
        )
    )
    background = (grid_matrix @ coefficients).reshape(height, width, 3)
    delta = np.linalg.norm(lab.astype(np.float64) - background, axis=2)
    band_delta = delta[band_y, band_x]
    threshold = max(6.0, float(np.percentile(band_delta, 98.0)) + 2.0)

    foreground = np.zeros(local_guide.shape, dtype=np.uint8)
    eligible = (local_guide > 0) & (distance >= max(2, border_start - 1))
    foreground[eligible & (delta >= threshold)] = 255
    close_radius = max(2, min(8, int(round(minimum_dimension * 0.02))))
    open_radius = max(1, min(4, int(round(minimum_dimension * 0.01))))
    foreground = cv2.morphologyEx(
        foreground,
        cv2.MORPH_CLOSE,
        np.ones((close_radius * 2 + 1, close_radius * 2 + 1), np.uint8),
        iterations=2,
    )
    foreground = cv2.morphologyEx(
        foreground,
        cv2.MORPH_OPEN,
        np.ones((open_radius * 2 + 1, open_radius * 2 + 1), np.uint8),
    )

    count, labels, component_stats, _ = cv2.connectedComponentsWithStats(foreground, 8)
    guide_area = int(np.count_nonzero(local_guide))
    ranked: list[tuple[float, int, int]] = []
    for label in range(1, count):
        area = int(component_stats[label, cv2.CC_STAT_AREA])
        coverage = area / float(max(1, guide_area))
        if not 0.04 <= coverage <= 0.96:
            continue
        component = labels == label
        boundary_contact = int(
            np.count_nonzero(component & (distance <= border_start + 1))
        )
        score = area - boundary_contact * 8.0
        ranked.append((score, label, area))
    if not ranked:
        raise AutoMaskError("No surface separated from the clip border was found.")
    ranked.sort(reverse=True)
    _, selected_label, selected_area = ranked[0]
    component = (labels == selected_label).astype(np.uint8) * 255

    blurred = cv2.GaussianBlur(lab.astype(np.uint8), (5, 5), 0)
    edges = np.zeros(local_guide.shape, dtype=np.uint8)
    for channel in cv2.split(blurred):
        edges |= cv2.Canny(channel, 12, 42)
    edges[(local_guide == 0) | (distance <= border_start)] = 0
    edges = cv2.morphologyEx(
        edges,
        cv2.MORPH_CLOSE,
        np.ones((3, 3), np.uint8),
        iterations=2,
    )
    edge_contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    rectangles: list[tuple[float, float, float, np.ndarray]] = []
    for contour in edge_contours:
        area = abs(float(cv2.contourArea(contour)))
        if not selected_area * 0.70 <= area <= selected_area * 1.15:
            continue
        rectangle = cv2.minAreaRect(contour)
        rectangle_area = float(rectangle[1][0] * rectangle[1][1])
        rectangularity = area / max(1.0, rectangle_area)
        if rectangularity < 0.72:
            continue
        box = np.round(cv2.boxPoints(rectangle)).astype(np.int32)
        box_mask = np.zeros(local_guide.shape, dtype=np.uint8)
        cv2.fillConvexPoly(box_mask, box, 255)
        box_mask[local_guide == 0] = 0
        box_area = int(np.count_nonzero(box_mask))
        overlap = int(np.count_nonzero((box_mask > 0) & (component > 0)))
        overlap_ratio = overlap / float(max(1, min(box_area, selected_area)))
        if overlap_ratio < 0.72:
            continue
        rectangles.append((area, rectangularity, overlap_ratio, box))

    local_result = np.zeros(local_guide.shape, dtype=np.uint8)
    method = "color"
    if rectangles:
        largest = max(entry[0] for entry in rectangles)
        close_rectangles = [
            entry
            for entry in rectangles
            if entry[0] >= largest * 0.80 and entry[1] >= 0.85 and entry[2] >= 0.80
        ]
        choice = min(
            close_rectangles or rectangles,
            key=lambda entry: entry[0],
        )
        cv2.fillConvexPoly(local_result, choice[3], 255)
        method = "edge-rectangle"
    else:
        contours, _ = cv2.findContours(
            component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        if not contours:
            raise AutoMaskError("The detected surface produced no contour.")
        contour = max(contours, key=cv2.contourArea)
        rectangle = cv2.minAreaRect(contour)
        rectangle_area = float(rectangle[1][0] * rectangle[1][1])
        rectangularity = selected_area / max(1.0, rectangle_area)
        if rectangularity >= 0.82:
            box = np.round(cv2.boxPoints(rectangle)).astype(np.int32)
            cv2.fillConvexPoly(local_result, box, 255)
            method = "color-rectangle"
        else:
            cv2.fillConvexPoly(local_result, cv2.convexHull(contour), 255)
            method = "color-hull"

    local_result[local_guide == 0] = 0
    result_area = int(np.count_nonzero(local_result))
    coverage = result_area / float(max(1, guide_area))
    if not 0.03 <= coverage <= 0.97:
        raise AutoMaskError(
            "The detected surface covers too little or almost all of the clip."
        )
    result = np.zeros(guide.shape, dtype=np.uint8)
    result[y0:y1, x0:x1] = local_result
    return result, {
        "guide_mode": "inside",
        "guide_method": method,
        "guide_coverage": coverage,
        "guide_threshold": threshold,
    }


class ModelRuntime:
    def __init__(self) -> None:
        self._provider: str | None = None
        self.efficientsam_session = None
        self.lama_session = None
        self.diagnostics: list[str] = []

    @property
    def provider(self) -> str:
        if self._provider is None:
            self._provider = available_provider()
        return self._provider

    def loaded_provider(self) -> str:
        return self._provider or "not loaded"

    def _ort_session(self, path: Path):
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.log_severity_level = 3
        requested = device_preference()
        providers = onnx_providers()
        if providers[0] == "CUDAExecutionProvider":
            options.add_session_config_entry("session.disable_quant_qdq", "1")
        try:
            session = ort.InferenceSession(str(path), sess_options=options, providers=providers)
        except Exception:
            if requested != "auto" or providers == ["CPUExecutionProvider"]:
                raise
            session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        active = session.get_providers()[0]
        if requested == "cuda" and active != "CUDAExecutionProvider":
            raise AutoMaskError("ONNX Runtime could not activate CUDA. Select CPU or Auto.")
        self._provider = active
        return session

    def _forward(self, model: str, feeds: dict[str, np.ndarray]) -> list[np.ndarray]:
        path = model_path(model)
        session_name = f"{model}_session"
        session = getattr(self, session_name)
        if session is None:
            try:
                session = self._ort_session(path)
            except Exception as exc:
                if device_preference() == "cuda":
                    raise AutoMaskError(f"CUDA inference could not start: {exc}") from exc
                self._provider = "CPUExecutionProvider"
                self.diagnostics.append(
                    f"ONNX Runtime could not open {model}: {exc}. Falling back to cv2.dnn."
                )
                session = cv2.dnn.readNetFromONNX(str(path))
            setattr(self, session_name, session)
        if hasattr(session, "run"):
            try:
                return session.run(None, feeds)
            except Exception as exc:
                if device_preference() != "auto" or "CUDAExecutionProvider" not in session.get_providers():
                    raise
                import onnxruntime as ort
                options = ort.SessionOptions()
                options.log_severity_level = 3
                session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
                setattr(self, session_name, session)
                self._provider = "CPUExecutionProvider"
                self.diagnostics.append(f"{model} switched to CPU after a CUDA error: {exc}")
                return session.run(None, feeds)
        for name, value in feeds.items():
            session.setInput(value, name)
        names = (
            ["output_masks", "iou_predictions"]
            if model == "efficientsam"
            else session.getUnconnectedOutLayersNames()
        )
        output = session.forward(names) if len(names) > 1 else [session.forward()]
        return list(output) if isinstance(output, (list, tuple)) else [output]

    def refine_sam(
        self,
        image: np.ndarray,
        points: list[tuple[int, int, int]],
        box: tuple[int, int, int, int] | None,
    ) -> np.ndarray:
        if not model_ready("efficientsam"):
            raise AutoMaskError("EfficientSAM is not installed. Open Hephaestus Fansubber / Install / Auto Mask models.")
        height, width = image.shape[:2]
        resized = (
            cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2RGB), (1024, 1024)).astype(
                np.float32
            )
            / 255.0
        )
        image_blob = np.transpose(resized, (2, 0, 1))[None, ...]
        prompt_points: list[tuple[float, float]] = []
        labels: list[float] = []
        negatives: list[tuple[int, int]] = []
        if box:
            x1, y1, x2, y2 = box
            prompt_points.extend(
                [
                    (x1 * 1024.0 / width, y1 * 1024.0 / height),
                    (x2 * 1024.0 / width, y2 * 1024.0 / height),
                ]
            )
            labels.extend([2.0, 3.0])
        for x, y, label in points:
            if label <= 0:
                negatives.append((x, y))
            prompt_points.append((x * 1024.0 / width, y * 1024.0 / height))
            labels.append(1.0 if label > 0 else 0.0)
        if not prompt_points:
            raise AutoMaskError("Add a point or a box before refining.")
        if len(prompt_points) > SAM_PROMPT_SLOTS:
            raise AutoMaskError(f"This EfficientSAM model accepts {SAM_PROMPT_SLOTS} prompts; a box uses two slots. Remove excess points before refining.")
        pad = SAM_PROMPT_SLOTS - len(prompt_points)
        coords = np.array(prompt_points + [(0.0, 0.0)] * pad, dtype=np.float32)
        label_values = np.array(labels + [-1.0] * pad, dtype=np.float32)
        feeds = {
            "batched_images": image_blob,
            "batched_point_coords": coords.reshape(1, 1, SAM_PROMPT_SLOTS, 2),
            "batched_point_labels": label_values.reshape(1, 1, SAM_PROMPT_SLOTS),
        }
        masks, ious = self._forward("efficientsam", feeds)
        candidates = masks[0, 0] >= 0
        scores = ious[0, 0]
        for index in np.argsort(scores)[::-1]:
            mask = cv2.resize(
                candidates[int(index)].astype(np.uint8) * 255,
                (width, height),
                interpolation=cv2.INTER_NEAREST,
            )
            if not any(
                0 <= x < width and 0 <= y < height and mask[y, x] > 0
                for x, y in negatives
            ):
                return mask
        return cv2.resize(
            candidates[int(np.argmax(scores))].astype(np.uint8) * 255,
            (width, height),
            interpolation=cv2.INTER_NEAREST,
        )

    def inpaint_lama(self, image: np.ndarray, mask: np.ndarray) -> np.ndarray:
        if not model_ready("lama"):
            raise AutoMaskError("LaMa is not installed. Open Hephaestus Fansubber / Install / Auto Mask models.")
        ys, xs = np.where(mask > 0)
        if xs.size == 0:
            return image.copy()
        height, width = image.shape[:2]
        pad = 32
        x0 = max(0, int(xs.min()) - pad)
        x1 = min(width, int(xs.max()) + pad + 1)
        y0 = max(0, int(ys.min()) - pad)
        y1 = min(height, int(ys.max()) + pad + 1)
        crop = image[y0:y1, x0:x1]
        crop_mask = mask[y0:y1, x0:x1]

        crop_height, crop_width = crop.shape[:2]
        side = max(crop_height, crop_width)
        square = cv2.copyMakeBorder(
            crop, 0, side - crop_height, 0, side - crop_width, cv2.BORDER_REPLICATE
        )
        square_mask = cv2.copyMakeBorder(
            crop_mask,
            0,
            side - crop_height,
            0,
            side - crop_width,
            cv2.BORDER_CONSTANT,
            value=0,
        )
        image_blob = np.ascontiguousarray(
            np.transpose(
                cv2.resize(square, (512, 512), interpolation=cv2.INTER_AREA).astype(
                    np.float32
                )
                / 255.0,
                (2, 0, 1),
            )[None]
        )
        mask_blob = np.ascontiguousarray(
            (
                cv2.resize(square_mask, (512, 512), interpolation=cv2.INTER_NEAREST) > 0
            ).astype(np.float32)[None, None]
        )
        output = self._forward("lama", {"image": image_blob, "mask": mask_blob})[0]
        result = np.transpose(output[0], (1, 2, 0))
        if float(result.max()) <= 1.5:
            result *= 255.0
        result = cv2.resize(
            np.clip(result, 0, 255).astype(np.uint8),
            (side, side),
            interpolation=cv2.INTER_CUBIC,
        )[:crop_height, :crop_width]
        completed = image.copy()
        destination = completed[y0:y1, x0:x1]
        destination[crop_mask > 0] = result[crop_mask > 0]
        return completed

    @staticmethod
    def _opencv_candidates(image: np.ndarray, maximum: int) -> list[np.ndarray]:
        height, width = image.shape[:2]
        scale = min(1.0, 1280.0 / max(height, width))
        small = cv2.resize(
            image,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_AREA,
        )
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 35, 105)
        edges = cv2.morphologyEx(
            edges,
            cv2.MORPH_CLOSE,
            np.ones((5, 5), np.uint8),
            iterations=2,
        )
        contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
        total = float(gray.size)
        ranked: list[tuple[float, np.ndarray]] = []
        for contour in contours:
            area = float(cv2.contourArea(contour))
            if not 0.003 * total <= area <= 0.35 * total:
                continue
            x, y, box_width, box_height = cv2.boundingRect(contour)
            if box_width < 35 or box_height < 35:
                continue
            perimeter = cv2.arcLength(contour, True)
            if perimeter <= 0:
                continue
            corners = cv2.approxPolyDP(contour, 0.02 * perimeter, True)
            hull_area = float(cv2.contourArea(cv2.convexHull(contour)))
            solidity = area / max(1.0, hull_area)
            rectangularity = area / max(1.0, float(box_width * box_height))
            if not 4 <= len(corners) <= 12:
                continue
            if solidity < 0.72 or rectangularity < 0.45:
                continue
            mask = np.zeros(gray.shape, dtype=np.uint8)
            cv2.drawContours(mask, [contour], -1, 255, cv2.FILLED)
            values = lab[mask > 0].astype(np.float32)
            median = np.median(values, axis=0)
            deviation = float(np.median(np.linalg.norm(values - median, axis=1)))
            if deviation > 35.0:
                continue
            score = area * solidity / (1.0 + deviation / 20.0)
            ranked.append((score, mask))

        ranked.sort(key=lambda entry: entry[0], reverse=True)
        selected: list[np.ndarray] = []
        for _, candidate in ranked:
            duplicate = False
            candidate_area = int(np.count_nonzero(candidate))
            for accepted in selected:
                intersection = int(np.count_nonzero((candidate > 0) & (accepted > 0)))
                union = int(np.count_nonzero((candidate > 0) | (accepted > 0)))
                accepted_area = int(np.count_nonzero(accepted))
                if (
                    intersection / max(1, union) >= 0.55
                    or intersection / max(1, min(candidate_area, accepted_area)) >= 0.88
                ):
                    duplicate = True
                    break
            if duplicate:
                continue
            selected.append(candidate)
            if len(selected) >= maximum:
                break

        output = [
            cv2.resize(mask, (width, height), interpolation=cv2.INTER_NEAREST)
            for mask in selected
        ]
        output.sort(
            key=lambda mask: (
                int(np.where(mask > 0)[0].mean()),
                int(np.where(mask > 0)[1].mean()),
            )
        )
        return output

    def global_candidates(self, image: np.ndarray, maximum: int) -> list[np.ndarray]:
        return self._opencv_candidates(image, maximum)


@dataclass
class RegionState:
    order: int
    source_index: int
    guide_mask: np.ndarray
    region_mask: np.ndarray
    ink_mask: np.ndarray
    source_guided: bool
    fill: np.ndarray | None = None
    vector_preview: np.ndarray | None = None
    lines: list[str] = field(default_factory=list)
    path: str = ""
    stats: dict = field(default_factory=dict)
    engine: str = ""
    history: list[dict] = field(default_factory=list)
    future: list[dict] = field(default_factory=list)
    points: list[tuple[int, int, int]] = field(default_factory=list)
    box: tuple[int, int, int, int] | None = None
    guide_mode: str = "whole"
    guide_stats: dict = field(default_factory=dict)
    ink_ready: bool = False

    def invalidate_output(self) -> None:
        self.fill = None
        self.vector_preview = None
        self.lines = []
        self.path = ""
        self.engine = ""
        self.stats.pop("lines", None)
        self.stats.pop("engine", None)

    def invalidate_region(self, reset_ink: bool = True) -> None:
        for key in [key for key in self.stats if key.startswith("_")]:
            self.stats.pop(key, None)
        self.stats.pop("ink_ratio", None)
        if reset_ink:
            self.ink_ready = False
        self.invalidate_output()

    def capture(self) -> dict:
        return {"region": np.packbits(self.region_mask > 0),
                "ink": np.packbits(self.ink_mask > 0), "ink_ready": self.ink_ready,
                "points": list(self.points), "box": self.box,
                "guide_mode": self.guide_mode, "guide_stats": dict(self.guide_stats)}

    def restore(self, saved: dict) -> None:
        shape = self.region_mask.shape
        size = self.region_mask.size
        self.region_mask = np.unpackbits(saved["region"], count=size).reshape(shape) * 255
        self.ink_mask = np.unpackbits(saved["ink"], count=size).reshape(shape) * 255
        self.ink_ready = saved["ink_ready"]
        self.points, self.box = saved["points"], saved["box"]
        self.guide_mode, self.guide_stats = saved["guide_mode"], saved["guide_stats"]
        self.invalidate_region(reset_ink=False)

    def snapshot(self) -> None:
        self.history.append(self.capture())
        self.future.clear()
        mask_bytes = sum(item["region"].nbytes + item["ink"].nbytes for item in self.history)
        while len(self.history) > 1 and mask_bytes > HISTORY_MASK_BYTES:
            oldest = self.history.pop(0)
            mask_bytes -= oldest["region"].nbytes + oldest["ink"].nbytes

    def undo(self) -> None:
        if self.history:
            self.future.append(self.capture())
            self.restore(self.history.pop())

    def redo(self) -> None:
        if self.future:
            self.history.append(self.capture())
            self.restore(self.future.pop())


def validate_frame_path(path: Path) -> tuple[int, int]:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise AutoMaskError(f"Could not inspect the frame: {path}: {exc}") from exc
    if size <= 0 or size > MAX_FRAME_BYTES:
        raise AutoMaskError(f"Frame file size is outside the limit of {MAX_FRAME_BYTES} bytes.")
    try:
        from PIL import Image

        with Image.open(path) as image:
            width, height = image.size
            if int(getattr(image, "n_frames", 1) or 1) != 1:
                raise AutoMaskError("The frame must be a single still image.")
    except AutoMaskError:
        raise
    except Exception as exc:
        raise AutoMaskError(f"Could not inspect the frame header: {exc}") from exc
    if width <= 0 or height <= 0 or width * height > MAX_FRAME_PIXELS:
        raise AutoMaskError(
            f"Frame dimensions {width}x{height} exceed {MAX_FRAME_PIXELS} pixels."
        )
    return width, height


class AutoMaskEngine:
    def __init__(self, request: dict) -> None:
        request = validate_request(request)
        self.request = request
        self.profile = str(request.get("profile") or "auto").strip().lower()
        if self.profile not in PROFILES:
            raise AutoMaskError(
                f"Unknown profile: {self.profile}. Use one of: {', '.join(PROFILES)}."
            )
        self.guide_mode = str(request.get("guide_mode") or "whole").strip().lower()
        if self.guide_mode not in GUIDE_MODES:
            raise AutoMaskError(
                f"Unknown guide mode: {self.guide_mode}. "
                f"Use one of: {', '.join(GUIDE_MODES)}."
            )
        frame_path = Path(str(request.get("frame_path") or "")).expanduser()
        expected_width, expected_height = validate_frame_path(frame_path)
        self.frame = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
        if self.frame is None:
            raise AutoMaskError(f"Could not read the frame: {frame_path}")
        height, width = self.frame.shape[:2]
        if (width, height) != (expected_width, expected_height):
            raise AutoMaskError("The decoded frame dimensions differ from its image header.")
        playres = request.get("playres")
        if isinstance(playres, (list, tuple)) and len(playres) == 2:
            expected_x, expected_y = (int(playres[0]), int(playres[1]))
            if (expected_x, expected_y) != (width, height):
                raise AutoMaskError(
                    f"The frame is {width}x{height} but the script uses "
                    f"{expected_x}x{expected_y}. Capture the frame again."
                )
        self.runtime = ModelRuntime()
        self.abort = False
        self.states: list[RegionState] = []
        for ordinal, raw in enumerate(request.get("regions") or [], start=1):
            order = int(raw.get("order") or ordinal)
            source_index = int(raw.get("source_index") or order)
            try:
                mask = mask_from_line(str(raw.get("text") or ""), width, height)
            except AutoMaskError as exc:
                raise AutoMaskError(f"Line {source_index}: {exc}") from exc
            source_guided = bool(np.any(mask))
            self.states.append(
                RegionState(
                    order=order,
                    source_index=source_index,
                    guide_mask=mask.copy(),
                    region_mask=mask.copy(),
                    ink_mask=np.zeros(mask.shape, dtype=np.uint8),
                    source_guided=source_guided,
                    guide_mode=self.guide_mode if source_guided else "auto",
                    guide_stats={
                        "guide_mode": self.guide_mode if source_guided else "auto",
                        "guide_method": "clip" if source_guided else "global",
                        "guide_coverage": 1.0 if source_guided else 0.0,
                    },
                )
            )
        if not self.states:
            raise AutoMaskError("The request contains no selected lines.")

    def detect_missing_regions(self) -> int:
        missing = [state for state in self.states if not np.any(state.region_mask)]
        if not missing:
            return 0
        candidates = self.runtime.global_candidates(self.frame, len(missing))
        for state, candidate in zip(missing, candidates):
            state.snapshot()
            state.region_mask = candidate
            state.guide_mode = "auto"
            state.guide_stats = {
                "guide_mode": "auto",
                "guide_method": "global",
                "guide_coverage": 1.0,
            }
        return len(candidates)

    def apply_guide_mode(self, state: RegionState, mode: str | None = None) -> bool:
        if not state.source_guided or not np.any(state.guide_mask):
            return False
        selected_mode = str(mode or self.guide_mode).strip().lower()
        if selected_mode not in GUIDE_MODES:
            raise AutoMaskError(f"Unknown guide mode: {selected_mode}.")
        if selected_mode == "whole":
            state.region_mask = state.guide_mask.copy()
            state.guide_stats = {
                "guide_mode": "whole",
                "guide_method": "clip",
                "guide_coverage": 1.0,
            }
        else:
            state.region_mask, state.guide_stats = detect_surface_in_guide(
                self.frame, state.guide_mask
            )
        state.guide_mode = selected_mode
        state.ink_mask[state.region_mask == 0] = 0
        state.invalidate_region()
        return True

    def apply_guide_mode_to_guided(self, snapshot: bool = False) -> int:
        changed = 0
        for state in self.states:
            if not state.source_guided:
                continue
            if snapshot:
                state.snapshot()
            self.apply_guide_mode(state)
            changed += 1
        return changed

    @staticmethod
    def region_bbox(mask: np.ndarray) -> tuple[int, int, int, int]:
        ys, xs = np.where(mask > 0)
        if xs.size == 0:
            raise AutoMaskError("The region mask is empty.")
        return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1

    def fit_region(self, state: RegionState) -> dict:
        if "_surface" in state.stats:
            return state.stats
        x0, y0, x1, y1 = self.region_bbox(state.region_mask)
        valid = state.region_mask[y0:y1, x0:x1] > 0
        crop = self.frame[y0:y1, x0:x1]
        fitter = (
            classic_surface if self.profile == "autogrask-classic" else robust_surface
        )
        surface, coefficients, spans, residual, stats = fitter(crop, valid)
        state.stats = stats
        state.stats.update(state.guide_stats)
        state.stats["_surface"] = surface
        state.stats["_coefficients"] = coefficients
        state.stats["_spans"] = spans
        state.stats["_residual"] = residual
        state.stats["_interior"] = (
            cv2.erode(valid.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        )
        state.stats["_valid_area"] = int(np.count_nonzero(valid))
        state.stats["_bbox"] = (x0, y0, x1, y1)
        return state.stats

    def threshold_ink(self, state: RegionState, sensitivity: float) -> dict:
        stats = self.fit_region(state)
        x0, y0, x1, y1 = stats["_bbox"]
        ink = stats["_interior"] & (stats["_residual"] >= float(sensitivity))
        ink = cv2.morphologyEx(
            ink.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8)
        )
        ink = cv2.dilate(ink, np.ones((3, 3), np.uint8), iterations=1)
        ink = clean_components(ink, 3)
        state.ink_mask[:] = 0
        state.ink_mask[y0:y1, x0:x1] = (ink > 0).astype(np.uint8) * 255
        state.invalidate_output()
        state.ink_ready = True
        state.stats["ink_ratio"] = float(np.count_nonzero(ink)) / float(
            max(1, stats["_valid_area"])
        )
        return stats

    def detect_ink(self, state: RegionState, sensitivity: float) -> dict:
        return self.threshold_ink(state, sensitivity)

    def reconstruct(
        self, state: RegionState, sensitivity: float = 18.0, simplify: float = 0.8
    ) -> None:
        valid = state.region_mask > 0
        if int(valid.sum()) < 64:
            raise AutoMaskError(f"Region {state.order}: empty or very small mask.")
        self.fit_region(state)
        if not state.ink_ready:
            self.threshold_ink(state, sensitivity)
        x0, y0, x1, y1 = state.stats["_bbox"]
        valid_crop = valid[y0:y1, x0:x1]
        surface = state.stats["_surface"]
        coefficients = state.stats["_coefficients"]
        spans = state.stats["_spans"]
        texture_score = float(state.stats.get("texture_score") or 0.0)
        fill = self.frame.copy()

        force_gradient = self.profile in {"autogrask", "autogrask-classic"}
        force_inpaint = self.profile == "automask"
        if force_gradient or (not force_inpaint and texture_score <= 14.0):
            fill_crop = fill[y0:y1, x0:x1]
            fill_crop[valid_crop] = np.clip(surface[valid_crop], 0, 255).astype(
                np.uint8
            )
            scalar, angle, shape, spread = gradient_scalar(
                surface, valid_crop, coefficients, spans
            )
            lines, preview_crop, count = vectorize_gradient(
                surface, scalar, valid_crop, x0, y0
            )
            preview = np.zeros(self.frame.shape, dtype=np.uint8)
            preview[y0:y1, x0:x1] = preview_crop
            state.engine = (
                "autogrask-classic"
                if self.profile == "autogrask-classic"
                else "autogrask"
            )
            state.stats.update(
                {"angle": angle, "shape": shape, "spread": spread, "lines": count}
            )
        else:
            inpaint_mask = state.ink_mask
            try:
                completed = self.runtime.inpaint_lama(self.frame, inpaint_mask)
                state.engine = "lama"
            except Exception as exc:
                self.runtime.diagnostics.append(f"LaMa unavailable: {exc}")
                completed = cv2.inpaint(
                    self.frame,
                    inpaint_mask.astype(np.uint8),
                    3.0,
                    cv2.INPAINT_TELEA,
                )
                state.engine = "opencv"
            fill[valid] = completed[valid]
            lines, preview_crop, count = vectorize_palette(
                fill[y0:y1, x0:x1], valid_crop, simplify, x0, y0
            )
            preview = np.zeros(self.frame.shape, dtype=np.uint8)
            preview[y0:y1, x0:x1] = preview_crop
            state.stats.update(
                {"angle": 0.0, "shape": "palette", "spread": 0.0, "lines": count}
            )

        state.fill = fill
        state.vector_preview = preview
        state.lines = lines
        state.path = mask_to_path(valid, simplify, 1)
        if not state.path:
            raise AutoMaskError(f"Region {state.order}: empty contour.")
        state.stats["provider"] = self.runtime.loaded_provider()
        state.stats["engine"] = state.engine

    def prepare_output(self, state: RegionState, output_mode: str, sensitivity: float = 18.0, simplify: float = 0.8) -> None:
        if output_mode == "fill":
            self.reconstruct(state, sensitivity, simplify)
        elif output_mode in {"shape", "clip", "iclip"}:
            state.path = mask_to_path(state.region_mask > 0, simplify, 1)
            if not state.path:
                raise AutoMaskError(f"Region {state.order}: empty contour.")
        else:
            raise AutoMaskError(f"Unknown output mode: {output_mode}.")

    def result(self, output_mode: str) -> dict:
        regions = []
        for state in self.states:
            public_stats = {
                key: value
                for key, value in state.stats.items()
                if not key.startswith("_")
            }
            regions.append(
                {
                    "order": state.order,
                    "source_index": state.source_index,
                    "lines": state.lines,
                    "path": state.path,
                    "stats": public_stats,
                }
            )
        return {
            "version": VERSION,
            "status": "ok",
            "profile": self.profile,
            "guide_mode": self.guide_mode,
            "output_mode": output_mode,
            "limits": {
                "max_frame_pixels": MAX_FRAME_PIXELS,
            },
            "diagnostics": list(self.runtime.diagnostics),
            "regions": regions,
        }


def run_editor(engine: AutoMaskEngine) -> tuple[bool, str]:
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
    except Exception as exc:
        raise AutoMaskError(f"PySide6 is not available: {exc}") from exc

    class MaskCanvas(QtWidgets.QGraphicsView):
        def __init__(self, window):
            super().__init__()
            self.window = window
            self.scene_object = QtWidgets.QGraphicsScene(self)
            self.setScene(self.scene_object)
            self.pixmap_item = self.scene_object.addPixmap(QtGui.QPixmap())
            self.setBackgroundBrush(QtGui.QColor("#17191d"))
            self.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, False)
            self.setTransformationAnchor(
                QtWidgets.QGraphicsView.ViewportAnchor.AnchorUnderMouse
            )
            self.drag_start = None
            self.painting = False
            self.panning = False
            self.last_pan = None

        def set_image(self, bgr: np.ndarray) -> None:
            rgb = cv2.cvtColor(np.ascontiguousarray(bgr), cv2.COLOR_BGR2RGB)
            height, width = rgb.shape[:2]
            image = QtGui.QImage(
                rgb.data,
                width,
                height,
                int(rgb.strides[0]),
                QtGui.QImage.Format.Format_RGB888,
            ).copy()
            self.pixmap_item.setPixmap(QtGui.QPixmap.fromImage(image))
            self.scene_object.setSceneRect(0, 0, width, height)

        def wheelEvent(self, event):
            factor = 1.18 if event.angleDelta().y() > 0 else 1.0 / 1.18
            self.scale(factor, factor)

        def _point(self, event) -> tuple[int, int]:
            point = self.mapToScene(event.position().toPoint())
            height, width = engine.frame.shape[:2]
            return (
                int(np.clip(round(point.x()), 0, width - 1)),
                int(np.clip(round(point.y()), 0, height - 1)),
            )

        def mousePressEvent(self, event):
            if event.button() == QtCore.Qt.MouseButton.MiddleButton:
                self.panning = True
                self.last_pan = event.position()
                self.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
                return
            state = self.window.state()
            if state is None:
                return
            x, y = self._point(event)
            tool = self.window.tool.currentData()
            if tool == "box":
                state.snapshot()
                self.drag_start = (x, y)
            elif tool in {"point+", "point-"}:
                state.snapshot()
                state.points.append((x, y, 1 if tool.endswith("+") else -1))
                self.window.refresh()
            else:
                state.snapshot()
                self.painting = True
                self.window.paint_at(
                    x, y, subtract=event.button() == QtCore.Qt.MouseButton.RightButton
                )

        def mouseMoveEvent(self, event):
            if self.panning and self.last_pan is not None:
                delta = event.position() - self.last_pan
                self.last_pan = event.position()
                self.horizontalScrollBar().setValue(
                    self.horizontalScrollBar().value() - int(delta.x())
                )
                self.verticalScrollBar().setValue(
                    self.verticalScrollBar().value() - int(delta.y())
                )
                return
            if self.painting:
                x, y = self._point(event)
                self.window.paint_at(
                    x,
                    y,
                    subtract=bool(event.buttons() & QtCore.Qt.MouseButton.RightButton),
                )

        def mouseReleaseEvent(self, event):
            if event.button() == QtCore.Qt.MouseButton.MiddleButton:
                self.panning = False
                self.last_pan = None
                self.unsetCursor()
                return
            state = self.window.state()
            if state is None:
                return
            if self.drag_start is not None:
                x, y = self._point(event)
                x1, x2 = sorted((self.drag_start[0], x))
                y1, y2 = sorted((self.drag_start[1], y))
                state.region_mask[:] = 0
                cv2.rectangle(state.region_mask, (x1, y1), (x2, y2), 255, -1)
                state.box = (x1, y1, x2, y2)
                state.ink_mask[state.region_mask == 0] = 0
                state.invalidate_region()
                self.drag_start = None
                self.window.refresh()
            self.painting = False

    class Editor(QtWidgets.QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("AutoMask")
            available = self.screen().availableGeometry()
            self.resize(min(1320, available.width()), min(820, available.height()))
            self.accepted_result = False
            self._bootstrap_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="automask",
            )
            self._bootstrap_future = None
            self._bootstrap_done = 0
            self.processing_widgets = []

            central = QtWidgets.QWidget()
            self.setCentralWidget(central)
            layout = QtWidgets.QHBoxLayout(central)
            self.canvas = MaskCanvas(self)
            layout.addWidget(self.canvas, 1)

            panel = QtWidgets.QWidget()
            panel.setMinimumWidth(330)
            controls = QtWidgets.QVBoxLayout(panel)
            scroll = QtWidgets.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(panel)
            scroll.setMinimumWidth(panel.minimumWidth() + scroll.verticalScrollBar().sizeHint().width())
            layout.addWidget(scroll)

            self.region_errors: dict[int, str] = {}

            controls.addWidget(QtWidgets.QLabel("Regions"))
            self.regions = QtWidgets.QListWidget()
            for state in engine.states:
                self.regions.addItem(f"{state.order} · line {state.source_index}")
            self.regions.setCurrentRow(0)
            self.regions.currentRowChanged.connect(lambda _row: self.refresh())
            controls.addWidget(self.regions)
            self.processing_widgets.append(self.regions)

            self.view = self._choice(
                ("Mask", "mask"),
                ("Original", "original"),
                ("Fill", "fill"),
                ("Vector", "vector"),
            )
            self.view.currentIndexChanged.connect(lambda _index: self.refresh())
            controls.addWidget(self._row("View", self.view))
            self.processing_widgets.append(self.view)

            self.output = self._choice(
                ("ASS fill", "fill"),
                ("Shape", "shape"),
                ("\\clip", "clip"),
                ("\\iclip", "iclip"),
            )
            controls.addWidget(self._row("Output", self.output))
            self.processing_widgets.append(self.output)

            self.guide_mode_box = self._choice(
                ("Whole clip", "whole"),
                ("Find surface inside", "inside"),
            )
            self.guide_mode_box.setCurrentIndex(
                max(0, self.guide_mode_box.findData(engine.guide_mode))
            )
            self.guide_mode_box.currentIndexChanged.connect(self.guide_mode_changed)
            controls.addWidget(self._row("Clip usage", self.guide_mode_box))
            self.processing_widgets.append(self.guide_mode_box)

            self.profile_box = self._choice(
                ("Automatic", "auto"),
                ("Full AutoMask", "automask"),
                ("Improved AutoGrask", "autogrask"),
                ("Classic AutoGrask", "autogrask-classic"),
            )
            self.profile_box.setCurrentIndex(
                max(0, self.profile_box.findData(engine.profile))
            )
            self.profile_box.currentIndexChanged.connect(self.profile_changed)
            controls.addWidget(self._row("Engine", self.profile_box))
            self.processing_widgets.append(self.profile_box)

            self.tool = self._choice(
                ("Ink +", "ink+"),
                ("Ink -", "ink-"),
                ("Region +", "region+"),
                ("Region -", "region-"),
                ("Box", "box"),
                ("Point +", "point+"),
                ("Point -", "point-"),
            )
            controls.addWidget(self._row("Tool", self.tool))
            self.processing_widgets.append(self.tool)

            self.brush = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self.brush.setRange(1, 80)
            self.brush.setValue(14)
            controls.addWidget(self._row("Brush", self.brush))
            self.processing_widgets.append(self.brush)

            self.sensitivity = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self.sensitivity.setRange(6, 50)
            self.sensitivity.setValue(18)
            self.sensitivity.valueChanged.connect(self.preview_sensitivity)
            self.sensitivity.sliderReleased.connect(self.reconstruct_current)
            controls.addWidget(self._row("Sensitivity", self.sensitivity))
            self.processing_widgets.append(self.sensitivity)

            self.simplify = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self.simplify.setRange(0, 50)
            self.simplify.setValue(8)
            self.simplify_readout = QtWidgets.QLabel("0.8")
            self.simplify.valueChanged.connect(
                lambda value: self.simplify_readout.setText(f"{value / 10.0:.1f}")
            )
            simplify_row = QtWidgets.QWidget()
            simplify_layout = QtWidgets.QHBoxLayout(simplify_row)
            simplify_layout.setContentsMargins(0, 0, 0, 0)
            simplify_layout.addWidget(QtWidgets.QLabel("Simplify"))
            simplify_layout.addWidget(self.simplify, 1)
            simplify_layout.addWidget(self.simplify_readout)
            controls.addWidget(simplify_row)
            self.processing_widgets.append(self.simplify)

            grid = QtWidgets.QGridLayout()
            buttons = [
                ("Find area", self.auto_area),
                ("Refine with SAM", self.refine),
                ("Detect ink", self.detect_ink),
                ("Rebuild", self.reconstruct_current),
                ("Expand", lambda: self.morph(1)),
                ("Shrink", lambda: self.morph(-1)),
                ("Undo", self.undo),
                ("Redo", self.redo),
            ]
            for index, (label, callback) in enumerate(buttons):
                button = QtWidgets.QPushButton(label)
                button.clicked.connect(callback)
                grid.addWidget(button, index // 2, index % 2)
                self.processing_widgets.append(button)
            controls.addLayout(grid)

            self.progress = QtWidgets.QProgressBar()
            self.progress.setRange(0, len(engine.states))
            self.progress.setVisible(False)
            controls.addWidget(self.progress)

            self.status = QtWidgets.QLabel("Preparing…")
            self.status.setWordWrap(True)
            self._selectable_status = False
            self.status.setMinimumHeight(72)
            self.status.setAlignment(
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop
            )
            controls.addWidget(self.status)
            controls.addStretch(1)

            actions = QtWidgets.QHBoxLayout()
            self.cancel_button = QtWidgets.QPushButton("Cancel")
            self.cancel_button.clicked.connect(self.reject)
            self.apply_button = QtWidgets.QPushButton("Apply")
            self.apply_button.setDefault(True)
            self.apply_button.clicked.connect(self.apply)
            actions.addWidget(self.cancel_button)
            actions.addWidget(self.apply_button)
            self.processing_widgets.append(self.apply_button)
            controls.addLayout(actions)

            for sequence, callback in (
                ("Ctrl+Z", self.undo),
                ("Ctrl+Y", self.redo),
                ("Ctrl+Shift+Z", self.redo),
                ("Ctrl+Return", self.apply),
                ("Ctrl+Enter", self.apply),
                ("Esc", self.reject),
                ("Space", self.toggle_view),
                ("D", self.detect_ink),
                ("R", self.reconstruct_current),
                ("A", self.auto_area),
                ("S", self.refine),
            ):
                QtGui.QShortcut(QtGui.QKeySequence(sequence), self,
                                lambda action=callback: action() if action == self.reject or not self.busy() else None)
            for index in range(self.tool.count()):
                QtGui.QShortcut(
                    QtGui.QKeySequence(str(index + 1)),
                    self,
                    lambda row=index: self.tool.setCurrentIndex(row) if not self.busy() else None,
                )
            QtCore.QTimer.singleShot(0, self.bootstrap)

        def _row(self, label: str, widget):
            container = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(QtWidgets.QLabel(label))
            row.addWidget(widget, 1)
            return container

        @staticmethod
        def _choice(*entries: tuple[str, str]):
            box = QtWidgets.QComboBox()
            for label, key in entries:
                box.addItem(label, key)
            return box

        def say(self, text: str) -> None:
            self.status.setText(str(text))

        def report(self, text: str) -> None:
            if not self._selectable_status:
                self.status.setTextInteractionFlags(
                    QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
                )
                self._selectable_status = True
            self.status.setText(str(text))

        def simplify_value(self) -> float:
            return self.simplify.value() / 10.0

        def busy(self) -> bool:
            return self._bootstrap_future is not None and not self._bootstrap_future.done()

        def state(self) -> RegionState | None:
            if self.busy():
                return None
            row = self.regions.currentRow()
            return engine.states[row] if 0 <= row < len(engine.states) else None

        def toggle_view(self):
            count = self.view.count()
            self.view.setCurrentIndex((self.view.currentIndex() + 1) % count)

        def preview_sensitivity(self, _value: int = 0):
            state = self.state()
            if state is None or not np.any(state.region_mask):
                return
            try:
                engine.threshold_ink(state, float(self.sensitivity.value()))
            except Exception as exc:
                self.report(str(exc))
                return
            self.view.setCurrentIndex(max(0, self.view.findData("mask")))
            self.canvas.set_image(self.display_image())

        def region_label(self, state: RegionState) -> str:
            if state.order in self.region_errors:
                marker = "!"
            elif state.lines:
                marker = "✓"
            else:
                marker = "·"
            return f"{marker} {state.order} · line {state.source_index}"

        def refresh_region_list(self):
            for row, state in enumerate(engine.states):
                item = self.regions.item(row)
                if item is not None:
                    item.setText(self.region_label(state))

        def profile_changed(self, _index: int = -1):
            engine.profile = str(self.profile_box.currentData())
            for state in engine.states:
                state.stats.clear()
                state.invalidate_region()
            self.say(f"Engine: {self.profile_box.currentText()}")
            self.refresh()

        def guide_mode_changed(self, _index: int = -1):
            engine.guide_mode = str(self.guide_mode_box.currentData())
            changed = 0
            errors = []
            for state in engine.states:
                if not state.source_guided:
                    continue
                state.snapshot()
                try:
                    engine.apply_guide_mode(state)
                    changed += 1
                except Exception as exc:
                    errors.append(f"Region {state.order}: {exc}")
            state = self.state()
            if state is not None and np.any(state.region_mask):
                try:
                    engine.detect_ink(state, float(self.sensitivity.value()))
                    engine.reconstruct(
                        state,
                        float(self.sensitivity.value()),
                        self.simplify_value(),
                    )
                except Exception as exc:
                    errors.append(f"Region {state.order}: {exc}")
            self.refresh()
            if errors:
                self.report("\n".join(errors))
            else:
                self.say(f"Clip usage applied to {changed} regions.")

        def bootstrap(self):
            missing = sum(not np.any(state.region_mask) for state in engine.states)
            sensitivity = float(self.sensitivity.value())
            simplify = self.simplify_value()
            self.canvas.set_image(engine.frame)
            self.canvas.fitInView(
                self.canvas.sceneRect(),
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            )
            self.canvas.setEnabled(False)
            for widget in self.processing_widgets:
                widget.setEnabled(False)
            self._bootstrap_done = 0
            self.progress.setValue(0)
            self.progress.setVisible(True)
            self.say(
                "Searching for candidates in the background…"
                if missing
                else (
                    "Detecting surfaces inside the clips…"
                    if engine.guide_mode == "inside"
                    else "Rebuilding regions in the background…"
                )
            )

            def work():
                errors = {}
                if engine.guide_mode == "inside":
                    for state in engine.states:
                        if engine.abort:
                            return 0, errors
                        if not state.source_guided:
                            continue
                        try:
                            engine.apply_guide_mode(state)
                        except Exception as exc:
                            errors[state.order] = str(exc)
                if engine.abort:
                    return 0, errors
                found = engine.detect_missing_regions() if missing else 0
                for state in engine.states:
                    if engine.abort:
                        return found, errors
                    if np.any(state.region_mask):
                        try:
                            engine.threshold_ink(state, sensitivity)
                            engine.reconstruct(state, sensitivity, simplify)
                        except Exception as exc:
                            errors[state.order] = str(exc)
                    self._bootstrap_done += 1
                return found, errors

            self._bootstrap_future = self._bootstrap_executor.submit(work)
            QtCore.QTimer.singleShot(40, lambda: self.poll_bootstrap(missing))

        def poll_bootstrap(self, missing: int):
            future = self._bootstrap_future
            if future is None:
                return
            self.progress.setValue(self._bootstrap_done)
            if not future.done():
                QtCore.QTimer.singleShot(40, lambda: self.poll_bootstrap(missing))
                return
            self.progress.setVisible(False)
            for widget in self.processing_widgets:
                widget.setEnabled(True)
            self.canvas.setEnabled(True)
            try:
                found, errors = future.result()
                self.region_errors = errors
                self.refresh()
                if errors:
                    self.report(
                        "\n".join(
                            f"Region {order}: {message}"
                            for order, message in sorted(errors.items())
                        )
                    )
                elif missing:
                    self.say(
                        f"{found}/{missing} areas detected. "
                        "Use Box or Region + to complete or correct them."
                    )
            except Exception as exc:
                self.report(str(exc))

        def display_image(self) -> np.ndarray:
            state = self.state()
            base = engine.frame.copy()
            if state is None:
                return base
            view = self.view.currentData()
            region = state.region_mask > 0
            ink = state.ink_mask > 0
            if view == "original":
                output = base
            elif view == "fill" and state.fill is not None:
                output = base.copy()
                output[region] = state.fill[region]
            elif view == "vector" and state.vector_preview is not None:
                output = base.copy()
                output[region] = state.vector_preview[region]
            else:
                output = (base.astype(np.float32) * 0.55).astype(np.uint8)
                overlay = output.copy()
                overlay[region] = (255, 150, 40)
                output = cv2.addWeighted(output, 0.55, overlay, 0.45, 0)
                overlay = output.copy()
                overlay[ink] = (40, 40, 255)
                output = cv2.addWeighted(output, 0.55, overlay, 0.45, 0)
            for x, y, label in state.points:
                cv2.circle(
                    output,
                    (x, y),
                    5,
                    (40, 220, 40) if label > 0 else (40, 40, 240),
                    -1,
                )
            return output

        def refresh(self):
            self.canvas.set_image(self.display_image())
            self.refresh_region_list()
            state = self.state()
            if state and state.stats:
                total = sum(len(item.lines) for item in engine.states)
                self.say(
                    f"{state.engine or 'mask'} · "
                    f"{int(state.stats.get('lines', 0))} lines · "
                    f"p90 error {float(state.stats.get('p90_error', 0)):.1f} · "
                    f"{engine.runtime.loaded_provider()}\n"
                    f"Total {total} lines"
                )

        def paint_at(self, x: int, y: int, subtract: bool = False):
            state = self.state()
            if state is None:
                return
            tool = self.tool.currentData()
            target = state.region_mask if tool.startswith("region") else state.ink_mask
            value = 0 if subtract or tool.endswith("-") else 255
            cv2.circle(target, (x, y), int(self.brush.value()), value, -1)
            if target is state.region_mask:
                state.invalidate_region()
            else:
                state.ink_ready = True
                state.invalidate_output()
            state.ink_mask[state.region_mask == 0] = 0
            self.refresh()

        def morph(self, direction: int):
            state = self.state()
            if state is None:
                return
            state.snapshot()
            target = (
                state.region_mask
                if self.tool.currentData().startswith("region")
                else state.ink_mask
            )
            kernel = np.ones((3, 3), np.uint8)
            if direction > 0:
                target[:] = cv2.dilate(target, kernel)
            else:
                target[:] = cv2.erode(target, kernel)
            if target is state.region_mask:
                state.invalidate_region()
            else:
                state.ink_ready = True
                state.invalidate_output()
            state.ink_mask[state.region_mask == 0] = 0
            self.refresh()

        def undo(self):
            state = self.state()
            if state:
                state.undo()
                self.refresh()

        def redo(self):
            state = self.state()
            if state:
                state.redo()
                self.refresh()

        def auto_area(self):
            state = self.state()
            if state is None:
                return
            self.say("Searching for an area…")
            if state.source_guided:
                try:
                    state.snapshot()
                    engine.apply_guide_mode(state)
                    self.detect_ink()
                except Exception as exc:
                    QtWidgets.QMessageBox.warning(self, "AutoMask", str(exc))
                return
            candidates = engine.runtime.global_candidates(engine.frame, 1)
            if not candidates:
                self.report("No candidate found. Use Box or Region +.")
                return
            state.snapshot()
            state.region_mask = candidates[0]
            state.invalidate_region()
            state.ink_mask[state.region_mask == 0] = 0
            self.detect_ink()

        def refine(self):
            state = self.state()
            if state is None:
                return
            try:
                state.snapshot()
                refined = engine.runtime.refine_sam(
                    engine.frame, state.points, state.box
                )
                if state.source_guided:
                    refined[state.guide_mask == 0] = 0
                state.region_mask = refined
                state.invalidate_region()
                state.ink_mask[state.region_mask == 0] = 0
                self.detect_ink()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, "AutoMask", str(exc))

        def detect_ink(self):
            state = self.state()
            if state is None:
                return
            try:
                state.snapshot()
                engine.detect_ink(state, float(self.sensitivity.value()))
                self.reconstruct_current()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, "AutoMask", str(exc))

        def reconstruct_current(self):
            state = self.state()
            if state is None:
                return
            try:
                engine.reconstruct(
                    state,
                    float(self.sensitivity.value()),
                    self.simplify_value(),
                )
                self.refresh()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, "AutoMask", str(exc))

        def apply(self):
            if self.busy():
                return
            try:
                for state in engine.states:
                    if not np.any(state.region_mask):
                        raise AutoMaskError(
                            f"Region {state.order}: draw or detect an area."
                        )
                    engine.prepare_output(
                        state, str(self.output.currentData()),
                        float(self.sensitivity.value()), self.simplify_value(),
                    )
                self.accepted_result = True
                self.close()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, "AutoMask", str(exc))

        def reject(self):
            self.accepted_result = False
            self.close()

        def closeEvent(self, event):
            engine.abort = True
            if self._bootstrap_future is not None and not self._bootstrap_future.done():
                self.say("Cancelling the work in progress…")
                QtWidgets.QApplication.processEvents()
            self._bootstrap_executor.shutdown(wait=False, cancel_futures=True)
            event.accept()

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    editor = Editor()
    editor.show()
    app.exec()
    return editor.accepted_result, str(editor.output.currentData() or "fill")


def process_request(request: dict, gui: bool) -> dict:
    engine = AutoMaskEngine(request)
    if gui:
        accepted, output_mode = run_editor(engine)
        if not accepted:
            return {"version": VERSION, "status": "cancelled"}
        return engine.result(output_mode)

    if engine.guide_mode == "inside":
        engine.apply_guide_mode_to_guided()
    engine.detect_missing_regions()
    for state in engine.states:
        if not np.any(state.region_mask):
            raise AutoMaskError(f"Region {state.order}: no area detected.")
        engine.detect_ink(state, 18.0)
        engine.reconstruct(state, 18.0, 0.8)
    return engine.result("fill")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="Fansub Automatons / Auto Mask")
    parser.add_argument("--version", action="version", version=PACKAGE_VERSION)
    parser.add_argument("--request")
    parser.add_argument("--output")
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--guide-mode", choices=GUIDE_MODES)
    parser.add_argument("--no-gui", action="store_true")
    parser.add_argument("--install-models", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--source")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.device:
        os.environ["KITE_OLYMPUS_DEVICE"] = args.device
    if args.status:
        print(json.dumps(package_status(args.source), ensure_ascii=False))
        return 0
    if args.install_models:
        print(json.dumps(install_models(), ensure_ascii=False))
        return 0
    if args.check:

        status = {
            "version": VERSION,
            "package_version": PACKAGE_VERSION,
            "opencv": cv2.__version__,
            "numpy": np.__version__,
            "olympus": fansub_automatons.__version__,
            "pyside6": None,
            "provider": available_provider(),
            "model_dir": str(MODEL_DIR),
            "models": {name: model_ready(name, verify=True) for name in MODEL_SPECS},
            "limits": {"max_frame_pixels": MAX_FRAME_PIXELS},
        }
        try:
            import PySide6

            status["pyside6"] = PySide6.__version__
        except Exception as exc:
            status["pyside6"] = f"missing ({exc.__class__.__name__})"
        print(json.dumps(status, ensure_ascii=False))
        return 0
    if not args.request or not args.output:
        raise AutoMaskError("--request and --output are required.")
    request = read_json(Path(args.request))
    if args.profile:
        request["profile"] = args.profile
    if args.guide_mode:
        request["guide_mode"] = args.guide_mode
    result = process_request(request, not args.no_gui)
    write_json(Path(args.output), result)
    return 0


def cli() -> int:
    try:
        return main()
    except AutoMaskError as exc:
        print(f"AutoMask: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(cli())
