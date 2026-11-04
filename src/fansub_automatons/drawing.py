from __future__ import annotations

from fansub_automatons.vector import ConversionError, contour_to_ass, trace_mask, emit_line, quantize
from fansub_automatons.runtime import package_status as runtime_status

import argparse
import importlib
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as XMLTree
from pathlib import Path


__version__ = "1.6.0"

RASTER_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
    ".tga",
)
VECTOR_SUFFIXES = (".svg",)
MASK_MODES = ("alpha", "luma", "dark-matte", "white-matte")
REQUIRED_MODULES = {"Pillow": "PIL", "opencv-python": "cv2", "numpy": "numpy", "svgelements": "svgelements"}
MAX_INPUT_LIST_BYTES = 16 * 1024 * 1024
MAX_INPUT_LINE_CHARS = 32768
HARD_MAX_OUTPUT_LINES = 500000
HARD_MAX_OUTPUT_CHARS = 100000000

TRACE_PROFILES = {
    "balanced": {
        "filter_speckle": 4,
        "color_precision": 5,
        "layer_difference": 24,
        "corner_threshold": 60,
        "length_threshold": 5.0,
        "max_iterations": 8,
        "splice_threshold": 45,
        "path_precision": 3,
    },
    "quality": {
        "filter_speckle": 2,
        "color_precision": 6,
        "layer_difference": 16,
        "corner_threshold": 60,
        "length_threshold": 4.0,
        "max_iterations": 10,
        "splice_threshold": 45,
        "path_precision": 3,
    },
}

OPTIONAL_MODULES = {
    "vtracer": "vtracer",
    "svg2ssa": "svg2ssa",
    "defusedxml": "defusedxml",
}


def package_status(source=None):
    return runtime_status("Fansub Automatons / Auto Drawing", ["PIL", "cv2", "numpy", "svgelements", "defusedxml", "vtracer", "svg2ssa"], __version__)


class CancelledError(ConversionError):
    pass


def bounded_number(name: str, minimum: float, maximum: float, integer: bool = False):
    def parse(value: str):
        try:
            parsed = int(value) if integer else float(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be a number.") from exc
        if not math.isfinite(parsed) or parsed < minimum or parsed > maximum:
            raise argparse.ArgumentTypeError(
                f"{name} must be between {minimum:g} and {maximum:g}."
            )
        return parsed

    return parse


def apply_trace_profile(args: argparse.Namespace) -> None:
    profile_name = getattr(args, "trace_profile", "balanced")
    profile = TRACE_PROFILES[profile_name]
    for name, value in profile.items():
        if getattr(args, name, None) is None:
            setattr(args, name, value)


def check_cancel(args: argparse.Namespace) -> None:
    path = getattr(args, "cancel_file", None)
    if path and Path(path).expanduser().exists():
        raise CancelledError("PNG2ASS conversion cancelled by user.")


def validate_input_path(source: str | Path) -> Path:
    if source is None or str(source).strip() == "":
        raise ConversionError("Input path is empty.")
    path = Path(source).expanduser()
    suffix = path.suffix.lower()
    if suffix not in RASTER_SUFFIXES and suffix not in VECTOR_SUFFIXES:
        supported = ", ".join(RASTER_SUFFIXES + VECTOR_SUFFIXES)
        raise ConversionError(f"Unsupported input extension '{suffix or '(none)'}'. Supported: {supported}")
    if not path.is_file():
        raise ConversionError(f"Input file not found: {path}")
    return path


def load_rgba(path: Path, max_pixels: int, denoise: int = 0):
    import numpy as np
    from PIL import Image, ImageOps

    path = validate_input_path(path)
    if path.suffix.lower() not in RASTER_SUFFIXES:
        raise ConversionError(f"Expected a raster image, got: {path.suffix}")

    try:
        with Image.open(path) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0:
                raise ConversionError("Image has invalid dimensions.")
            if width * height > max_pixels:
                raise ConversionError(
                    f"Image is too large ({width}x{height}). Limit is {max_pixels} pixels. "
                    "Raise --max-pixels to convert it."
                )
            if int(getattr(opened, "n_frames", 1) or 1) != 1:
                raise ConversionError(
                    "Animated or multi-frame images are ambiguous. Export one still frame per file."
                )
            opened.seek(0)
            opened.load()
            image = ImageOps.exif_transpose(opened).convert("RGBA")
            width, height = image.size
            rgba = np.array(image, copy=True)
    except ConversionError:
        raise
    except Exception as exc:
        raise ConversionError(f"Could not read image: {exc}") from exc

    if denoise > 0:
        import cv2

        radius = int(denoise) * 2 + 1
        rgba[:, :, :3] = cv2.medianBlur(rgba[:, :, :3], radius)
    return rgba, width, height


def threshold_to_byte(percent: float) -> int:
    percent = max(0.0, min(100.0, percent))
    return int(round(255.0 * percent / 100.0))


def detect_mode(rgba, threshold: float) -> tuple[str, str]:
    import numpy as np

    alpha = rgba[:, :, 3]
    if int(alpha.min()) < 255:
        return "alpha", "auto mode selected alpha."

    rgb = rgba[:, :, :3].astype(np.float32)
    gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    threshold_byte = threshold_to_byte(threshold)
    low_cut = min(threshold_byte, 64)
    high_cut = max(threshold_byte, 191)
    dark_count = int(np.count_nonzero(gray <= low_cut))
    bright_count = int(np.count_nonzero(gray >= high_cut))
    total = int(gray.size)

    if total > 0 and dark_count > 0 and bright_count > 0:
        binary_ratio = (dark_count + bright_count) / total
        if binary_ratio >= 0.90:
            if bright_count <= dark_count:
                return "white-matte", "auto mode selected white-matte."
            return "dark-matte", "auto mode selected dark-matte."

    return "color", "auto mode selected color."


def build_mask(rgba, mode: str, threshold: float):
    import numpy as np

    threshold_byte = threshold_to_byte(threshold)
    notes: list[str] = []
    warnings: list[str] = []

    if mode == "auto":
        mode, note = detect_mode(rgba, threshold)
        notes.append(note)

    if mode == "alpha":
        alpha = rgba[:, :, 3]
        if int(alpha.max()) == 255 and int(alpha.min()) == 255:
            raise ConversionError(
                "The image alpha is fully opaque. Use auto/white-matte/dark-matte/color "
                "mode or add transparency."
            )
        mask = alpha > max(0, threshold_byte)
    elif mode in {"luma", "dark-matte"}:
        rgb = rgba[:, :, :3].astype(np.float32)
        alpha = rgba[:, :, 3].astype(np.float32) / 255.0
        if np.count_nonzero(alpha < 1.0):
            rgb = rgb * alpha[:, :, None] + 255.0 * (1.0 - alpha[:, :, None])
            notes.append(f"{mode} mode composites transparency over white.")
        gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
        mask = gray <= threshold_byte
    elif mode == "white-matte":
        rgb = rgba[:, :, :3].astype(np.float32)
        alpha = rgba[:, :, 3].astype(np.float32) / 255.0
        rgb *= alpha[:, :, None]
        gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
        mask = gray >= threshold_byte
    elif mode == "color":
        alpha = rgba[:, :, 3]
        if int(alpha.min()) < 255:
            mask = alpha > 0
        else:
            mask = np.ones(alpha.shape, dtype=bool)
            notes.append(
                "color mode traces the whole canvas because the image is opaque."
            )
    else:
        raise ConversionError(f"Unsupported mode: {mode}")

    return (mask.astype(np.uint8) * 255), notes, warnings, mode


def trim_mask(mask):
    import numpy as np

    ys, xs = np.where(mask > 0)
    if xs.size == 0 or ys.size == 0:
        raise ConversionError("The generated mask is empty.")

    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    canvas_area = mask.shape[0] * mask.shape[1]
    bbox_area = (x1 - x0 + 1) * (y1 - y0 + 1)
    visible_area = int(np.count_nonzero(mask))

    notes: list[str] = []
    if bbox_area / canvas_area > 0.98 and visible_area / canvas_area > 0.90:
        notes.append("The mask covers almost the whole canvas.")

    return (x0, y0, x1, y1), notes


def crop_for_trace(rgba, mask, bbox: tuple[int, int, int, int], mode: str):
    import numpy as np
    from PIL import Image

    x0, y0, x1, y1 = bbox
    cropped_rgba = rgba[y0 : y1 + 1, x0 : x1 + 1].copy()
    cropped_mask = mask[y0 : y1 + 1, x0 : x1 + 1]

    if mode in MASK_MODES:
        out = np.zeros(
            (cropped_mask.shape[0], cropped_mask.shape[1], 4), dtype=np.uint8
        )
        out[:, :, :3] = 255
        out[:, :, 3] = cropped_mask
        return Image.fromarray(out, "RGBA")

    cropped_rgba[:, :, 3] = np.minimum(cropped_rgba[:, :, 3], cropped_mask)
    return Image.fromarray(cropped_rgba, "RGBA")


def mask_to_opencv_lines(
    mask,
    bbox: tuple[int, int, int, int],
    p_scale: int,
    simplify: float,
    min_area: float,
    pos_x: float,
    pos_y: float,
    blur: float,
) -> tuple[list[str], dict]:
    x0, y0, x1, y1 = bbox
    cropped = mask[y0 : y1 + 1, x0 : x1 + 1]
    shape, stats = trace_mask(cropped, simplify, min_area, 2 ** (p_scale - 1))
    if not shape:
        raise ConversionError("No contours survived tracing.")

    return [emit_line(shape, p_scale, pos_x + x0, pos_y + y0, blur=blur)], {
        "engine": "opencv",
        "contours": stats["contours"],
        "points": stats["points"],
        "chars": len(shape),
    }


def convert_with_vtracer(image, temp_dir: Path, args: argparse.Namespace) -> Path:
    try:
        import vtracer
    except Exception as exc:
        raise ConversionError(f"vtracer is not available: {exc}") from exc

    png_path = temp_dir / "trace_input.png"
    svg_path = temp_dir / "trace_output.svg"
    image.save(png_path)
    check_cancel(args)
    report_progress(args, "Tracing color image with VTracer", 0.30)

    try:
        vtracer.convert_image_to_svg_py(
            str(png_path),
            str(svg_path),
            colormode="color",
            hierarchical="stacked",
            mode="spline",
            filter_speckle=args.filter_speckle,
            color_precision=args.color_precision,
            layer_difference=args.layer_difference,
            corner_threshold=args.corner_threshold,
            length_threshold=args.length_threshold,
            max_iterations=args.max_iterations,
            splice_threshold=args.splice_threshold,
            path_precision=args.path_precision,
        )
    except Exception as exc:
        raise ConversionError(f"vtracer failed: {exc}") from exc

    check_cancel(args)
    report_progress(args, "Converting VTracer SVG to ASS", 0.70)

    if not svg_path.exists() or svg_path.stat().st_size == 0:
        raise ConversionError("vtracer did not create an SVG.")
    return svg_path


def svg_to_ass(svg_path: Path, p_scale: int) -> list[str]:
    try:
        from defusedxml import ElementTree
        from svg2ssa.document import SVG
    except Exception as exc:
        raise ConversionError(f"svg2ssa is not available: {exc}") from exc

    doc = SVG()
    try:
        doc.from_svg_file(str(svg_path), ElementTree)
        ssa = doc.ssa_repr(
            {
                **doc.ssa_repr_config,
                "magnification_level": p_scale,
                "stroke_preservation": 0,
                "unnecessary_transformations": set(),
            }
        )
    except Exception as exc:
        raise ConversionError(f"svg2ssa failed: {exc}") from exc

    lines = []
    for line in ssa.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            if len(parts) == 10:
                lines.append(parts[9].strip())
    if not lines:
        raise ConversionError("svg2ssa produced no dialogue lines.")
    return lines


def sanitize_vtracer_svg(svg_path: Path) -> tuple[Path, int]:
    try:
        tree = XMLTree.parse(svg_path)
    except (OSError, XMLTree.ParseError) as exc:
        raise ConversionError(f"vtracer produced an invalid SVG: {exc}") from exc

    removed = 0
    for parent in tree.getroot().iter():
        for element in list(parent):
            if element.tag.rsplit("}", 1)[-1] != "path":
                continue
            if (element.get("d") or "").strip():
                continue
            parent.remove(element)
            removed += 1

    if removed == 0:
        return svg_path, 0

    sanitized_path = svg_path.with_name(f"{svg_path.stem}_sanitized.svg")
    try:
        tree.write(sanitized_path, encoding="utf-8", xml_declaration=True)
    except OSError as exc:
        raise ConversionError(f"Could not sanitize VTracer SVG: {exc}") from exc
    return sanitized_path, removed


def clean_svg2ssa_text(
    text: str,
    p_scale: int,
    pos_x: float,
    pos_y: float,
    offset_x: float,
    offset_y: float,
    blur: float,
    keep_color: bool,
) -> str:
    match = re.match(r"^\{([^}]*)\}\s*(.*?)\s*\{\\p0\}\s*$", text.strip())
    if not match:
        raise ConversionError(f"Unsupported svg2ssa dialogue text: {text[:120]}")

    tags, drawing = match.group(1), match.group(2).strip()
    local_x = 0.0
    local_y = 0.0
    pos_match = re.search(
        r"\\pos\(\s*([-+]?\d+(?:\.\d+)?)\s*,\s*([-+]?\d+(?:\.\d+)?)\s*\)", tags
    )
    if pos_match:
        local_x = float(pos_match.group(1))
        local_y = float(pos_match.group(2))
    tags = re.sub(r"\\p\d+", "", tags)
    tags = re.sub(r"\\pos\([^)]*\)", "", tags)
    tags = re.sub(r"\\move\([^)]*\)", "", tags)
    tags = re.sub(r"\\org\([^)]*\)", "", tags)
    tags = re.sub(r"\\an\d+", "", tags)
    if not keep_color:
        tags = re.sub(r"\\(?:\d?c|[1234]c)&H[0-9A-Fa-f]+&", "", tags)

    return emit_line(
        drawing,
        p_scale,
        pos_x + offset_x + local_x,
        pos_y + offset_y + local_y,
        tags=tags,
        blur=blur,
    )


def vtracer_to_lines(
    trace_image, bbox, args: argparse.Namespace
) -> tuple[list[str], dict]:
    with tempfile.TemporaryDirectory(prefix="png2ass_") as temp_name:
        temp_dir = Path(temp_name)
        svg_path = convert_with_vtracer(trace_image, temp_dir, args)
        svg_path, ignored_empty_paths = sanitize_vtracer_svg(svg_path)
        raw_lines = svg_to_ass(svg_path, args.p_scale)

    check_cancel(args)
    report_progress(args, "Validating VTracer ASS layers", 0.82)

    lines = [
        clean_svg2ssa_text(
            line,
            p_scale=args.p_scale,
            pos_x=args.pos_x,
            pos_y=args.pos_y,
            offset_x=bbox[0],
            offset_y=bbox[1],
            blur=args.blur,
            keep_color=args.keep_color,
        )
        for line in raw_lines
    ]
    return lines, {
        "engine": "vtracer+svg2ssa",
        "contours": len(lines),
        "points": None,
        "chars": sum(len(line) for line in lines),
        "ignored_empty_paths": ignored_empty_paths,
    }


def select_engine(requested: str, mode: str) -> str:
    if mode in MASK_MODES:
        if requested == "vtracer":
            raise ConversionError(
                "VTracer is reserved for color tracing. Use auto or opencv for masks/mattes."
            )
        return "opencv"
    if mode == "color":
        if requested == "opencv":
            raise ConversionError(
                "OpenCV is reserved for masks/mattes and cannot preserve source colors. "
                "Use auto or vtracer for color mode."
            )
        return "vtracer"
    return requested if requested != "auto" else "vtracer"


def write_text(path: str | None, text: str) -> None:
    if not path:
        return
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", delete=False,
            dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
    except OSError as exc:
        raise ConversionError(f"Could not write {target}: {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def report_progress(
    args: argparse.Namespace, stage: str, fraction: float
) -> None:
    path = getattr(args, "progress_file", None)
    if not path:
        return
    fraction = max(0.0, min(1.0, float(fraction)))
    current = int(getattr(args, "_sequence_current", 1))
    total = max(1, int(getattr(args, "_sequence_total", 1)))
    overall = ((current - 1) + fraction) / total
    prefix = f"Frame {current}/{total}: " if total > 1 else ""
    payload = {
        "version": 1,
        "stage": prefix + stage,
        "current": current,
        "total": total,
        "percent": round(max(0.0, min(100.0, overall * 100.0)), 2),
    }
    text = json.dumps(payload, ensure_ascii=False)
    for attempt in range(6):
        try:
            write_text(path, text)
            return
        except ConversionError as exc:
            if getattr(exc.__cause__, "winerror", None) not in (5, 32, 33):
                raise
            if attempt == 5:
                return
            time.sleep(min(0.01 * 2 ** attempt, 0.1))


def write_result(args: argparse.Namespace, result: dict) -> None:
    path = getattr(args, "result_file", None)
    if path:
        write_text(path, json.dumps(result, ensure_ascii=False))


def read_input_list(path: str | None) -> list[str]:
    if not path:
        raise ConversionError("--input-list requires a file path.")
    list_path = Path(path).expanduser()
    try:
        with list_path.open("rb") as stream:
            payload = stream.read(MAX_INPUT_LIST_BYTES + 1)
        if len(payload) > MAX_INPUT_LIST_BYTES:
            raise ConversionError(f"Input list exceeds {MAX_INPUT_LIST_BYTES} bytes.")
        content = payload.decode("utf-8-sig")
    except Exception as exc:
        raise ConversionError(f"Could not read input list: {exc}") from exc

    raw_lines = content.splitlines()
    inputs: list[str] = []
    base = list_path.resolve().parent
    for number, raw in enumerate(raw_lines, 1):
        value = raw.strip()
        if not value:
            continue
        if len(value) > MAX_INPUT_LINE_CHARS:
            raise ConversionError(f"Input list row {number} is too long.")
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        inputs.append(str(candidate))
    if not inputs:
        raise ConversionError("Input list is empty.")
    return inputs


def write_sequence(
    path: str | None, results: list[dict], args: argparse.Namespace | None = None
) -> None:
    if not path:
        raise ConversionError("--sequence-out or --out is required with --input-list.")

    lines = ["PNG2ASS_SEQUENCE 1"]
    ass_line_count = 0
    character_count = len(lines[0])
    for index, result in enumerate(results, 1):
        if args is not None:
            check_cancel(args)
        ass_lines = result["ass_lines"]
        ass_line_count += len(ass_lines)
        if ass_line_count > HARD_MAX_OUTPUT_LINES:
            raise ConversionError(
                f"Sequence contains more than {HARD_MAX_OUTPUT_LINES} ASS lines."
            )
        header = (f"FRAME {index}", f"LINES {len(ass_lines)}")
        lines.extend(header)
        lines.extend(ass_lines)
        character_count += sum(len(value) + 1 for value in header)
        character_count += sum(len(value) + 1 for value in ass_lines)
        if character_count > HARD_MAX_OUTPUT_CHARS:
            raise ConversionError(
                f"Sequence output exceeds {HARD_MAX_OUTPUT_CHARS} characters."
            )
    write_text(path, "\n".join(lines))


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert images and SVG files into ASS draw text."
    )
    input_group = parser.add_mutually_exclusive_group()
    input_group.add_argument("--input", help="Input image or SVG path.")
    input_group.add_argument(
        "--input-list", help="UTF-8 text file with one input path per line."
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "alpha", "luma", "dark-matte", "white-matte", "color"),
        default="auto",
    )
    parser.add_argument(
        "--engine", choices=("auto", "vtracer", "opencv"), default="auto"
    )
    parser.add_argument(
        "--trace-profile",
        choices=tuple(TRACE_PROFILES),
        default="balanced",
        help="VTracer speed/quality profile. Explicit VTracer options override it.",
    )
    parser.add_argument("--threshold", type=bounded_number("threshold", 0, 100), default=50.0)
    parser.add_argument("--p-scale", type=int, default=4, choices=range(1, 7))
    parser.add_argument("--simplify", type=bounded_number("simplify", 0, 1000), default=1.0)
    parser.add_argument("--min-area", type=bounded_number("min-area", 0, 1000000000), default=2.0)
    parser.add_argument(
        "--denoise",
        type=bounded_number("denoise", 0, 50, True),
        default=0,
        help="Median filter radius applied before tracing.",
    )
    parser.add_argument("--max-chars", type=bounded_number("max-chars", 1, 100000000, True), default=1000000)
    parser.add_argument(
        "--max-lines",
        type=bounded_number("max-lines", 1, HARD_MAX_OUTPUT_LINES, True),
        default=256,
        help="Warn when generated events exceed this count; conversion still succeeds.",
    )
    parser.add_argument("--max-pixels", type=bounded_number("max-pixels", 1, 250000000, True), default=40000000)
    parser.add_argument("--pos-x", type=bounded_number("pos-x", -10000000, 10000000), default=0.0)
    parser.add_argument("--pos-y", type=bounded_number("pos-y", -10000000, 10000000), default=0.0)
    parser.add_argument("--blur", type=bounded_number("blur", 0, 100), default=0.0)
    parser.add_argument("--keep-color", action="store_true")
    parser.add_argument("--svg-precision", type=int, choices=range(6), default=3,
                        help="Decimal precision for SVG drawing coordinates (0-5).")
    parser.add_argument("--svg-arc-degrees", type=bounded_number("svg-arc-degrees", 1, 90), default=30,
                        help="Maximum SVG arc sweep per cubic Bezier (degrees).")
    parser.add_argument("--filter-speckle", type=bounded_number("filter-speckle", 0, 1024, True))
    parser.add_argument("--color-precision", type=bounded_number("color-precision", 1, 8, True))
    parser.add_argument("--layer-difference", type=bounded_number("layer-difference", 0, 255, True))
    parser.add_argument("--corner-threshold", type=bounded_number("corner-threshold", 0, 180, True))
    parser.add_argument("--length-threshold", type=bounded_number("length-threshold", 0, 1000))
    parser.add_argument("--max-iterations", type=bounded_number("max-iterations", 1, 1000, True))
    parser.add_argument("--splice-threshold", type=bounded_number("splice-threshold", 0, 180, True))
    parser.add_argument("--path-precision", type=bounded_number("path-precision", 0, 12, True))
    parser.add_argument("--out", help="Write ASS override text lines to this file.")
    parser.add_argument(
        "--sequence-out", help="Write grouped ASS override text for --input-list."
    )
    parser.add_argument("--log", help="Write plain error text to this file.")
    parser.add_argument("--result-file", help="Write the final JSON result atomically.")
    parser.add_argument("--progress-file", help="Write atomic JSON progress updates.")
    parser.add_argument("--cancel-file", help="Cancel cooperatively when this file exists.")
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress JSON stdout/stderr."
    )
    parser.add_argument(
        "--check-dependencies",
        action="store_true",
        help="Verify required Python modules.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Report package readiness and whether the public repository has an update.",
    )
    parser.add_argument("--source", help="Configured package source used for update checks.")
    parser.add_argument(
        "--allow-many-lines",
        action="store_true",
        help="Deprecated compatibility flag; max-lines is now always a warning.",
    )
    parser.add_argument("--version", action="store_true", help="Print package version.")
    return parser.parse_args(argv)


def check_dependencies() -> dict:
    required = {}
    for package, module_name in REQUIRED_MODULES.items():
        module = importlib.import_module(module_name)
        required[package] = getattr(module, "__version__", "available")

    optional = {}
    for package, module_name in OPTIONAL_MODULES.items():
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            optional[package] = f"missing ({exc.__class__.__name__})"
            continue
        optional[package] = getattr(module, "__version__", "available")
    return {"required": required, "optional": optional}


def run_svg(args: argparse.Namespace, source: str, write_output: bool = True) -> dict:
    check_cancel(args)
    report_progress(args, "Reading SVG", 0.10)
    path = validate_input_path(source)
    if path.suffix.lower() not in VECTOR_SUFFIXES:
        raise ConversionError(f"Expected SVG input, got: {path.suffix}")

    try:
        from fansub_automatons.svg import convert
        lines, svg_info = convert(
            path, p_scale=args.p_scale, pos_x=args.pos_x, pos_y=args.pos_y,
            blur=args.blur, keep_color=args.keep_color,
            precision=args.svg_precision, arc_degrees=args.svg_arc_degrees,
            check_cancel=lambda: check_cancel(args),
        )
    except (ValueError, ImportError, XMLTree.ParseError) as exc:
        raise ConversionError(f"SVG conversion failed: {exc}") from exc
    check_cancel(args)
    report_progress(args, "Converting SVG to ASS", 0.65)
    chars = sum(len(line) for line in lines)
    budget_warnings = enforce_budget(args, lines, chars)
    if write_output:
        check_cancel(args)
        report_progress(args, "Writing ASS output", 0.92)
        write_text(args.out, "\n".join(lines))

    return {
        "ok": True,
        "mode": "svg",
        "engine": "svgelements",
        "width": svg_info["width"],
        "height": svg_info["height"],
        "bbox": svg_info["bbox"],
        "draw_width": None,
        "draw_height": None,
        "p_scale": args.p_scale,
        "lines": len(lines),
        "contours": len(lines),
        "points": None,
        "chars": chars,
        "notes": [],
        "warnings": svg_info["warnings"] + budget_warnings,
        "engine_errors": [],
        "ass_text": lines[0] if len(lines) == 1 else None,
        "ass_lines": lines,
    }


def enforce_budget(args: argparse.Namespace, lines: list[str] | int, chars: int) -> list[str]:
    warnings: list[str] = []
    line_count = lines if isinstance(lines, int) else len(lines)
    if line_count > HARD_MAX_OUTPUT_LINES:
        raise ConversionError(
            f"ASS output exceeds the emergency limit of {HARD_MAX_OUTPUT_LINES} lines."
        )
    if chars > HARD_MAX_OUTPUT_CHARS:
        raise ConversionError(
            f"ASS output exceeds the emergency limit of {HARD_MAX_OUTPUT_CHARS} characters."
        )
    if line_count > args.max_lines:
        warnings.append(
            f"ASS output has {line_count} lines; the warning threshold is "
            f"{args.max_lines}. Review renderer performance before insertion."
        )
    if chars > args.max_chars:
        warnings.append(
            f"ASS output has {chars} characters; the warning threshold is "
            f"{args.max_chars}. Review subtitle-grid and renderer performance before insertion."
        )
    return warnings


def run(
    args: argparse.Namespace, input_path: str | None = None, write_output: bool = True,
    allow_empty: bool = False,
) -> dict:
    source = input_path or args.input
    check_cancel(args)
    report_progress(args, "Loading image", 0.05)
    path = validate_input_path(source)
    if path.suffix.lower() in VECTOR_SUFFIXES:
        return run_svg(args, str(path), write_output)

    rgba, width, height = load_rgba(path, args.max_pixels, args.denoise)
    check_cancel(args)
    report_progress(args, "Building image mask", 0.18)
    mask, notes, warnings, mode = build_mask(rgba, args.mode, args.threshold)
    if allow_empty and not mask.any():
        return {"ok": True, "mode": mode, "engine": select_engine(args.engine, mode),
                "width": width, "height": height, "lines": 0, "chars": 0,
                "ass_lines": [], "notes": notes + ["Empty mask: no drawing on this frame."],
                "warnings": warnings}
    bbox, trim_notes = trim_mask(mask)
    notes.extend(trim_notes)

    engine = select_engine(args.engine, mode)
    if engine == "vtracer":
        trace_image = crop_for_trace(rgba, mask, bbox, mode)
        lines, stats = vtracer_to_lines(trace_image, bbox, args)
    else:
        check_cancel(args)
        report_progress(args, "Tracing mask with OpenCV", 0.45)
        lines, stats = mask_to_opencv_lines(
            mask,
            bbox,
            p_scale=args.p_scale,
            simplify=args.simplify,
            min_area=args.min_area,
            pos_x=args.pos_x,
            pos_y=args.pos_y,
            blur=args.blur,
        )

    chars = sum(len(line) for line in lines)
    warnings.extend(enforce_budget(args, lines, chars))

    if write_output:
        check_cancel(args)
        report_progress(args, "Writing ASS output", 0.92)
        write_text(args.out, "\n".join(lines))

    x0, y0, x1, y1 = bbox
    return {
        "ok": True,
        "mode": mode,
        "engine": stats["engine"],
        "trace_profile": args.trace_profile if engine == "vtracer" else None,
        "width": width,
        "height": height,
        "bbox": [x0, y0, x1, y1],
        "draw_width": x1 - x0 + 1,
        "draw_height": y1 - y0 + 1,
        "p_scale": args.p_scale,
        "lines": len(lines),
        "contours": stats["contours"],
        "points": stats["points"],
        "chars": chars,
        "notes": notes,
        "warnings": warnings,
        "engine_errors": [],
        "ignored_empty_paths": stats.get("ignored_empty_paths", 0),
        "ass_text": lines[0] if len(lines) == 1 else None,
        "ass_lines": lines,
    }


def run_sequence(args: argparse.Namespace) -> dict:
    inputs = read_input_list(args.input_list)
    results = []
    notes = []
    warnings = []
    total_lines = 0
    total_chars = 0

    args._sequence_total = len(inputs)
    for index, input_path in enumerate(inputs, 1):
        args._sequence_current = index
        check_cancel(args)
        try:
            result = run(args, input_path=input_path, write_output=False, allow_empty=True)
        except CancelledError:
            raise
        except ConversionError as exc:
            name = Path(input_path).name
            raise ConversionError(f"Frame {index} ({name}): {exc}") from exc
        result["input"] = input_path
        results.append(result)
        total_lines += int(result["lines"])
        total_chars += int(result["chars"])
        enforce_budget(args, total_lines, total_chars)
        notes.extend(f"Frame {index}: {note}" for note in result["notes"])
        warnings.extend(f"Frame {index}: {warning}" for warning in result["warnings"])

    check_cancel(args)
    warnings.extend(enforce_budget(args, total_lines, total_chars))
    report_progress(args, "Writing ASS sequence", 0.95)
    write_sequence(args.sequence_out or args.out, results, args)
    peak_lines = max((int(result["lines"]) for result in results), default=0)
    ignored_empty_paths = sum(
        int(result.get("ignored_empty_paths", 0)) for result in results
    )
    engines = {str(result["engine"]) for result in results}
    trace_profiles = {
        str(result["trace_profile"])
        for result in results
        if result.get("trace_profile") is not None
    }
    return {
        "ok": True,
        "engine": next(iter(engines)) if len(engines) == 1 else "mixed",
        "frames": len(results),
        "lines": total_lines,
        "peak_lines": peak_lines,
        "chars": total_chars,
        "ignored_empty_paths": ignored_empty_paths,
        "trace_profile": (
            next(iter(trace_profiles))
            if len(trace_profiles) == 1
            else ("mixed" if trace_profiles else None)
        ),
        "notes": notes,
        "warnings": warnings,
    }


def fail(
    args: argparse.Namespace, message: str, *, exit_code: int = 1, cancelled: bool = False
) -> int:
    write_text(args.log, message)
    write_result(
        args,
        {"ok": False, "cancelled": cancelled, "error": message},
    )
    if getattr(args, "progress_file", None):
        report_progress(args, "Cancelled" if cancelled else "Failed", 1.0)
    if not args.quiet:
        print(
            json.dumps(
                {"ok": False, "cancelled": cancelled, "error": message},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
    return exit_code


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    apply_trace_profile(args)
    if args.version:
        if not args.quiet:
            print(__version__)
        return 0

    if args.status:
        if not args.quiet:
            print(json.dumps(package_status(args.source), ensure_ascii=False))
        return 0

    if args.check_dependencies:
        try:
            versions = check_dependencies()
        except Exception as exc:
            return fail(args, str(exc))
        if not args.quiet:
            print(
                json.dumps({"ok": True, "dependencies": versions}, ensure_ascii=False)
            )
        return 0

    if not args.input and not args.input_list:
        return fail(
            args,
            "--input or --input-list is required unless --check-dependencies or --version is used.",
        )

    started = time.perf_counter()
    try:
        result = run_sequence(args) if args.input_list else run(args)
    except CancelledError as exc:
        return fail(args, str(exc), exit_code=130, cancelled=True)
    except ConversionError as exc:
        return fail(args, str(exc))
    except Exception as exc:
        return fail(args, f"Unexpected conversion error: {exc}")

    result["elapsed_seconds"] = round(time.perf_counter() - started, 6)
    write_text(args.log, "")
    write_result(args, result)
    report_progress(args, "Complete", 1.0)
    if not args.quiet:
        print(json.dumps(result, ensure_ascii=False))
    return 0


def cli() -> None:
    raise SystemExit(main(sys.argv[1:]))


if __name__ == "__main__":
    cli()
