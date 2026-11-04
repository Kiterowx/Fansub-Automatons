import io
import math
import re
import xml.etree.ElementTree as ET

from defusedxml import ElementTree as SafeET
from svgelements import (
    SVG, Group, Shape, Path, Matrix, Move, Close, Line,
    CubicBezier, QuadraticBezier,
)


def number(value, precision=3):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("SVG contains a non-finite coordinate.")
    return f"{value:.{precision}f}".rstrip("0").rstrip(".") if precision else str(round(value))


def drawing(path, scale, precision, offset=(0, 0)):
    def point(p):
        return " ".join(number((v + d) * scale, precision)
                        for v, d in zip((p.x, p.y), offset))
    commands = []
    for segment in path:
        if isinstance(segment, Move):
            commands.append("m " + point(segment.end))
        elif isinstance(segment, (Line, Close)):
            commands.append("l " + point(segment.end))
        elif isinstance(segment, CubicBezier):
            commands.append("b " + " ".join(point(p) for p in
                            (segment.control1, segment.control2, segment.end)))
        elif isinstance(segment, QuadraticBezier):
            a = segment.start + (segment.control - segment.start) * (2 / 3)
            b = segment.end + (segment.control - segment.end) * (2 / 3)
            commands.append("b " + " ".join(point(p) for p in (a, b, segment.end)))
        else:
            raise ValueError(f"Unsupported SVG path segment: {type(segment).__name__}")
    return " ".join(commands)


def path_of(shape, arc_degrees):
    path = Path(shape)
    path.approximate_arcs_with_cubics(arc_degrees / 360)
    return path.reify()


def convert(svg_path, p_scale=4, pos_x=0, pos_y=0, blur=0, keep_color=True,
            precision=3, arc_degrees=30, check_cancel=None):
    root = SafeET.parse(svg_path).getroot()
    local = lambda tag: tag.rsplit("}", 1)[-1]
    if local(root.tag) != "svg":
        raise ValueError("The input document is not an SVG.")
    definitions = {e.get("id"): e for e in root.iter() if e.get("id")}
    for e in root.iter():
        tag = local(e.tag)
        if tag in {"image", "text", "tspan", "textPath", "foreignObject", "script",
                   "animate", "animateTransform", "set", "switch", "symbol"}:
            raise ValueError(f"SVG <{tag}> is not supported. Convert text/objects to paths first.")
        if tag == "use":
            raise ValueError("SVG <use> must be unlinked to paths/groups before conversion.")
    doc = SVG.parse(io.StringIO(ET.tostring(root, encoding="unicode")),
                    reify=False, on_error="raise")
    warnings, lines, bounds = [], [], []
    scale = 2 ** (p_scale - 1)

    def warn(message):
        if message not in warnings:
            warnings.append(message)

    def reference(value):
        match = re.fullmatch(r"url\(\s*['\"]?#([^)'\"]+)['\"]?\s*\)", value)
        if not match or match[1] not in definitions:
            raise ValueError(f"Missing or external SVG reference: {value}")
        return definitions[match[1]]

    def clip_for(value, owner):
        element = reference(value)
        if local(element.tag) != "clipPath" or element.get("clipPathUnits", "userSpaceOnUse") != "userSpaceOnUse":
            raise ValueError("Only userSpaceOnUse SVG clip paths are supported; flatten this clip first.")
        wrapper = ET.Element("svg", width=str(doc.width), height=str(doc.height))
        group = ET.SubElement(wrapper, "g", transform=element.get("transform", ""))
        group.extend(list(element))
        clip_doc = SVG.parse(io.StringIO(ET.tostring(wrapper, encoding="unicode")), reify=False)
        paths = []
        for child in clip_doc.elements():
            if isinstance(child, Shape):
                if child.values.get("clip-rule", "nonzero") != "nonzero":
                    raise ValueError("Convert evenodd clip paths to nonzero contours first.")
                path = path_of(child, arc_degrees)
                path *= Matrix(owner.values.get("transform", ""))
                path.reify()
                paths.append(drawing(path, scale, precision, (pos_x, pos_y)))
        if not paths:
            raise ValueError("The SVG clip path has no supported geometry.")
        return f"\\clip({p_scale},{' '.join(paths)})"

    def filter_blur(value, owner):
        element = reference(value)
        children = list(element)
        if local(element.tag) != "filter" or len(children) != 1 or local(children[0].tag) != "feGaussianBlur":
            raise ValueError("Only single Gaussian blur filters are supported. Flatten other SVG filters first.")
        deviations = [float(x) for x in re.split(r"[ ,]+", children[0].get("stdDeviation", "0").strip())]
        if len(deviations) not in (1, 2) or min(deviations) < 0 or (len(deviations) == 2 and deviations[0] != deviations[1]):
            raise ValueError("Anisotropic SVG blur must be flattened before conversion.")
        matrix = Matrix(owner.values.get("transform", ""))
        factor = math.sqrt(abs(matrix.determinant))
        warn("SVG Gaussian blur is approximated with ASS blur; filter bounds and group compositing can differ.")
        return deviations[0] * factor

    def walk(element, opacity=1.0, clip="", inherited_blur=0.0):
        if check_cancel:
            check_cancel()
        values = element.values
        own = values.get("attributes", {})
        if values.get("display") == "none":
            return
        for key in ("mask", "marker-start", "marker-mid", "marker-end", "stroke-dasharray"):
            if values.get(key, "none") != "none":
                raise ValueError(f"SVG {key} must be converted to paths before conversion.")
        opacity *= min(1.0, max(0.0, float(own.get("opacity", 1))))
        if opacity == 0:
            return
        own_clip = own.get("clip-path", "none")
        if own_clip != "none":
            if clip:
                raise ValueError("Intersect nested SVG clip paths before conversion.")
            clip = clip_for(own_clip, element)
        own_filter = own.get("filter", "none")
        if own_filter != "none":
            if inherited_blur:
                raise ValueError("Flatten nested SVG filters before conversion.")
            inherited_blur = filter_blur(own_filter, element)
        if isinstance(element, Group):
            if own.get("opacity") not in (None, "1", "1.0"):
                warn("Group opacity is applied per shape; overlapping translucent shapes may differ from SVG compositing.")
            for child in element:
                walk(child, opacity, clip, inherited_blur)
            return
        if not isinstance(element, Shape):
            if values.get("tag") not in {"title", "desc", "metadata", "style"}:
                raise ValueError(f"Unsupported SVG element: {values.get('tag')}")
            return
        if values.get("visibility") in {"hidden", "collapse"}:
            return
        if values.get("fill-rule", "nonzero") != "nonzero":
            raise ValueError("Convert evenodd fills to nonzero contours before conversion.")
        for key in ("fill", "stroke"):
            if str(values.get(key, "")).startswith("url("):
                raise ValueError("SVG gradients/patterns must be expanded into solid-color paths first.")
        path = path_of(element, arc_degrees)
        if not path:
            return
        fill, stroke = element.fill, element.stroke
        has_fill = fill.value is not None and fill.opacity > 0
        has_stroke = stroke.value is not None and stroke.opacity > 0 and path.stroke_width > 0
        if not has_fill and not has_stroke:
            return
        bbox = path.bbox()
        if bbox:
            bounds.append(bbox)
        tags = f"\\an7\\pos({number(pos_x)},{number(pos_y)})\\fscx100\\fscy100\\frz0\\frx0\\fry0\\fax0\\fay0\\pbo0\\shad0\\bord0\\blur{number(blur + inherited_blur)}"
        def paint(color, channel, visible):
            alpha = 255 - round(255 * opacity * color.opacity) if visible else 255
            result = f"\\{channel}a&H{alpha:02X}&"
            if visible and keep_color:
                result += f"\\{channel}c&H{color.blue:02X}{color.green:02X}{color.red:02X}&"
            return result
        tags += paint(fill, 1, has_fill) + paint(stroke, 3, has_stroke)
        if has_stroke:
            tags += "\\bord" + number(path.stroke_width / 2)
            warn("SVG strokes use ASS borders; open paths, joins, caps and nonuniform stroke transforms may differ. Outline strokes for exact geometry.")
        lines.append("{" + tags + clip + f"\\p{p_scale}" + "}" + drawing(path, scale, precision) + r"{\p0}")

    walk(doc)
    if not lines:
        raise ValueError("SVG produced no visible vector shapes.")
    bbox = [float(min(b[i] for b in bounds) if i < 2 else max(b[i] for b in bounds)) for i in range(4)] if bounds else None
    return lines, {"width": float(doc.width), "height": float(doc.height), "bbox": bbox, "warnings": warnings}
