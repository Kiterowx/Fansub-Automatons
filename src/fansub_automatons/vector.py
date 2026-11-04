import math


class ConversionError(RuntimeError):
    pass


def contour_to_ass(points, coord_scale: int) -> str | None:
    if len(points) < 3:
        return None

    coords = []
    for point in points:
        x = int(round(float(point[0][0]) * coord_scale))
        y = int(round(float(point[0][1]) * coord_scale))
        coords.append((x, y))

    first_x, first_y = coords[0]
    parts = [f"m {first_x} {first_y}", "l"]
    parts.extend(f"{x} {y}" for x, y in coords[1:])
    if coords[-1] != coords[0]:
        parts.append(f"{first_x} {first_y}")
    return " ".join(parts)


def trace_mask(
    mask,
    simplify: float = 1.0,
    min_area: float = 1.0,
    coord_scale: int = 1,
) -> tuple[str, dict]:
    import cv2
    import numpy as np

    binary = np.ascontiguousarray(mask)
    if binary.dtype != np.uint8:
        binary = (binary > 0).astype(np.uint8) * 255
    contours, _ = cv2.findContours(
        binary, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE
    )
    if not contours:
        return "", {"contours": 0, "points": 0}

    entries = []
    for contour in contours:
        area = abs(float(cv2.contourArea(contour)))
        if area < min_area:
            continue

        approx = cv2.approxPolyDP(contour, max(0.0, simplify), True)
        if len(approx) < 3:
            continue

        draw = contour_to_ass(approx, coord_scale)
        if draw:
            entries.append((area, draw, len(approx)))

    if not entries:
        return "", {"contours": 0, "points": 0}

    entries.sort(key=lambda item: item[0], reverse=True)
    shape = " ".join(item[1] for item in entries)
    return shape, {"contours": len(entries), "points": sum(item[2] for item in entries)}


def emit_line(
    shape: str,
    p_scale: int = 1,
    pos_x: float = 0.0,
    pos_y: float = 0.0,
    tags: str = "",
    blur: float = 0.0,
) -> str:
    if not all(math.isfinite(value) for value in (pos_x, pos_y, blur)):
        raise ConversionError("Drawing position and blur must be finite.")
    pos_x_text = f"{pos_x:.6f}".rstrip("0").rstrip(".") or "0"
    pos_y_text = f"{pos_y:.6f}".rstrip("0").rstrip(".") or "0"
    blur_tag = "" if blur <= 0 else f"\\blur{blur:g}"
    return (
        f"{{\\an7\\pos({pos_x_text},{pos_y_text})\\bord0\\shad0{blur_tag}{tags}"
        f"\\p{p_scale}}}{shape}{{\\p0}}"
    )


def quantize(image, mask, max_clusters: int = 48, attempts: int = 2) -> list[tuple]:
    import cv2
    import numpy as np

    selection = mask > 0
    pixels = image[selection].astype(np.float32)
    if not pixels.size:
        raise ConversionError("The region contains no pixels to quantize.")
    if max_clusters < 1:
        raise ConversionError("The palette must contain at least one color.")
    variance = float(np.mean(np.std(pixels, axis=0)))
    if variance == 0:
        return [(pixels[0], selection)]
    clusters = int(np.clip(round(4.0 + variance / 3.0), 4, max_clusters))
    clusters = min(clusters, int(pixels.shape[0]))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 0.5)
    cv2.setRNGSeed(0)
    _, labels, centers = cv2.kmeans(
        pixels, clusters, None, criteria, max(1, int(attempts)), cv2.KMEANS_PP_CENTERS
    )

    label_map = np.full(selection.shape, -1, dtype=np.int16)
    label_map[selection] = labels.ravel()
    layers = []
    for index, center in enumerate(centers):
        layer = selection & (label_map == index)
        area = int(layer.sum())
        if area < 2:
            continue
        layers.append((area, center, layer))
    layers.sort(key=lambda item: item[0], reverse=True)
    return [(center, layer) for _, center, layer in layers]
