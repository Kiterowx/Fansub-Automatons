from __future__ import annotations

from fansub_automatons.runtime import torch_device, device_preference, write_json, package_status as runtime_status

import argparse
import json
import math
import os
from pathlib import Path
import sys
import time

import av
import cv2
import numpy as np

VERSION = 1
__version__ = "0.2.0"


class Cancelled(Exception):
    pass


def read_frames(path, centers_ms, max_side=1280):

    times = np.asarray(centers_ms, dtype=float) / 1000
    if not len(times) or not np.isfinite(times).all() or np.any(np.diff(times) <= 0):
        raise ValueError("La lista de tiempos no es válida.")
    frames, pts = [], []
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        origin = float((stream.start_time or 0) * stream.time_base)
        container.seek(int((times[0] + origin) / stream.time_base), stream=stream, backward=True)
        previous, previous_time, next_index = None, None, 0
        width, height = stream.codec_context.width, stream.codec_context.height
        scale = min(1.0, max_side / max(width, height))
        size = (round(width * scale), round(height * scale))
        if len(times) * size[0] * size[1] > 768 * 1024 * 1024:
            raise ValueError("La selección requiere demasiada memoria. Divide el seguimiento en tramos más cortos.")
        for frame in container.decode(stream):
            if frame.pts is None:
                raise ValueError("El vídeo no tiene marcas de tiempo utilizables.")
            timestamp = float(frame.pts * stream.time_base) - origin
            while next_index < len(times) and timestamp > times[next_index] + 1e-7:
                if previous is None:
                    raise ValueError("No se pudo localizar el fotograma inicial exacto.")
                frames.append(previous)
                pts.append(previous_time)
                next_index += 1
            if next_index == len(times):
                break
            gray = frame.to_ndarray(format="gray")
            if gray.shape != (size[1], size[0]):
                gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
            previous, previous_time = gray, timestamp
        if next_index < len(times) and previous is not None:

            duration = float(frame.duration * stream.time_base) if frame.duration else 1 / float(stream.average_rate or 24)
            if next_index + 1 == len(times) and previous_time <= times[next_index] < previous_time + duration:
                frames.append(previous)
                pts.append(previous_time)
        if len(frames) != len(times) or any(b <= a for a, b in zip(pts, pts[1:])):
            raise ValueError("El vídeo no coincide con los fotogramas de Aegisub. Revisa los timecodes y el vídeo cargado.")
    return frames, (width, height), np.array([size[0] / width, size[1] / height]), pts


def reference_image(path, center_ms):
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        origin = float((stream.start_time or 0) * stream.time_base)
        target = center_ms / 1000 + origin
        container.seek(int(target / stream.time_base), stream=stream, backward=True)
        previous = None
        for frame in container.decode(stream):
            if frame.pts is not None and float(frame.pts * stream.time_base) > target + 1e-7:
                break
            previous = frame
        if previous is None:
            raise ValueError("No se pudo leer el fotograma de referencia.")
        return previous.to_ndarray(format="rgb24")


def valid_quad(quad, width, height):
    quad = np.asarray(quad, np.float32)
    return bool(quad.shape == (4, 2) and np.isfinite(quad).all()
            and cv2.isContourConvex(quad) and abs(cv2.contourArea(quad)) >= 64
            and (quad >= 0).all() and (quad[:, 0] < width).all() and (quad[:, 1] < height).all())


def select_area(rgb, request):

    from PySide6 import QtCore, QtGui, QtWidgets

    class Canvas(QtWidgets.QWidget):
        def __init__(self):
            super().__init__()
            self.points = []
            self.setMinimumSize(480, 270)
            self.setCursor(QtCore.Qt.CrossCursor)
            self.bitmap = QtGui.QImage(rgb.data, rgb.shape[1], rgb.shape[0], rgb.strides[0], QtGui.QImage.Format_RGB888).copy()
            self.rect = QtCore.QRectF()

        def paintEvent(self, _event):
            painter = QtGui.QPainter(self)
            painter.fillRect(QtCore.QRectF(0, 0, self.width(), self.height()), QtGui.QColor("#15171b"))
            factor = min(self.width() / rgb.shape[1], self.height() / rgb.shape[0])
            w, h = rgb.shape[1] * factor, rgb.shape[0] * factor
            self.rect = QtCore.QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)
            painter.drawImage(self.rect, self.bitmap)
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            painter.setPen(QtGui.QPen(QtGui.QColor("#ffcd5c"), 2))
            points = [QtCore.QPointF(self.rect.x() + x * factor, self.rect.y() + y * factor) for x, y in self.points]
            if len(points) > 1:
                polygon = QtGui.QPolygonF(points)
                if len(points) == 4:
                    painter.setBrush(QtGui.QColor(255, 205, 92, 30))
                    painter.drawPolygon(polygon)
                else:
                    painter.drawPolyline(polygon)
            for index, point in enumerate(points):
                painter.setBrush(QtGui.QColor("#ffcd5c"))
                painter.drawEllipse(point, 4, 4)
                painter.drawText(point + QtCore.QPointF(7, -7), str(index + 1))

        def mousePressEvent(self, event):
            if event.button() == QtCore.Qt.RightButton and self.points:
                self.points.pop()
            elif event.button() == QtCore.Qt.LeftButton and len(self.points) < 4 and self.rect.contains(event.position()):
                point = event.position() - self.rect.topLeft()
                self.points.append((point.x() * rgb.shape[1] / self.rect.width(), point.y() * rgb.shape[0] / self.rect.height()))
            generate.setEnabled(valid_quad(self.points, rgb.shape[1], rgb.shape[0]))
            self.update()

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["AutoMotion"])
    dialog = QtWidgets.QDialog()
    dialog.setWindowTitle("AutoMotion · Seleccionar área")
    layout = QtWidgets.QVBoxLayout(dialog)
    layout.addWidget(QtWidgets.QLabel("Marca 4 esquinas alrededor de una superficie estable, en orden. Clic derecho: deshacer."))
    layout.addWidget(QtWidgets.QLabel(f"Referencia: frame {request['start_frame'] + request['reference']} · {len(request['centers_ms'])} fotogramas"))
    canvas = Canvas()
    layout.addWidget(canvas, 1)
    row = QtWidgets.QHBoxLayout()
    row.addWidget(QtWidgets.QLabel("Nombre"))
    name = QtWidgets.QLineEdit(request.get("name", "Motion"))
    row.addWidget(name, 1)
    row.addWidget(QtWidgets.QLabel("Reducir vibración"))
    stability = QtWidgets.QComboBox()
    stability.addItems(["Suave (0.25 px)", "Desactivado", "Moderado (0.5 px)"])
    row.addWidget(stability)
    layout.addLayout(row)
    layout.addWidget(QtWidgets.QLabel("Posición + escala uniforme + rotación. Se aplicará a la selección y se guardará en la biblioteca JSON del proyecto."))
    buttons = QtWidgets.QDialogButtonBox()
    generate = buttons.addButton("Generar y aplicar", QtWidgets.QDialogButtonBox.AcceptRole)
    generate.setEnabled(False)
    generate.setDefault(True)
    buttons.addButton("Cancelar", QtWidgets.QDialogButtonBox.RejectRole)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    screen = app.primaryScreen().availableGeometry()
    dialog.resize(min(1250, int(screen.width() * .9)), min(850, int(screen.height() * .9)))
    def show_selector():
        dialog.showNormal()
        if os.name == "nt":


            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.ShowWindow(int(dialog.winId()), 5)
            user32.SetForegroundWindow(int(dialog.winId()))
        dialog.raise_()
        dialog.activateWindow()

    QtCore.QTimer.singleShot(100, show_selector)
    if dialog.exec() != QtWidgets.QDialog.Accepted:
        raise Cancelled()
    return np.asarray(canvas.points, np.float64), name.text().strip() or "Motion", [0.25, 0, 0.5][stability.currentIndex()]


def project(points, matrix):
    return np.asarray(points) @ matrix[:2, :2].T + matrix[:2, 2]


def robust_similarity(source, target):
    if len(source) < 8:
        return None
    matrix, mask = cv2.estimateAffinePartial2D(np.float32(source), np.float32(target), method=cv2.RANSAC,
                                             ransacReprojThreshold=1.5, maxIters=2500, confidence=.999, refineIters=20)
    if matrix is None or mask is None:
        return None
    keep = mask.ravel().astype(bool)
    if keep.sum() < 8 or keep.mean() < .35:
        return None
    a, b = source[keep].astype(float), target[keep].astype(float)

    for _ in range(4):
        errors = np.linalg.norm(project(a, matrix) - b, axis=1)
        cutoff = max(.2, 2.5 * float(np.median(errors)))
        weights = np.minimum(1, cutoff / np.maximum(errors, 1e-8))
        ac, bc = np.average(a, axis=0, weights=weights), np.average(b, axis=0, weights=weights)
        u, v = a - ac, b - bc
        denominator = (weights[:, None] * u ** 2).sum()
        if denominator < 1e-6:
            return None
        real = (weights * (u * v).sum(axis=1)).sum() / denominator
        imag = (weights * (u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0])).sum() / denominator
        matrix = np.array([[real, -imag, 0.], [imag, real, 0.]])
        matrix[:, 2] = bc - matrix[:, :2] @ ac
    error = float(np.median(np.linalg.norm(project(a, matrix) - b, axis=1)))
    if not np.isfinite(matrix).all() or error > 1.25 or not .08 < math.hypot(matrix[0, 0], matrix[1, 0]) < 12:
        return None
    return np.vstack([matrix, [0, 0, 1]]), int(keep.sum()), error


class PhotometricRefiner:

    def __init__(self, reference, quad, device="cuda"):
        import torch
        import torch.nn.functional as functional
        self.torch, self.functional = torch, functional
        if device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA no está disponible en este Python. Selecciona Auto o CPU, o instala el runtime CUDA de Olympus.")
        self.device = torch.device(device)
        self.device_name = torch.cuda.get_device_name(0) if device == "cuda" else "CPU"
        mask = np.zeros(reference.shape, np.uint8)
        cv2.fillConvexPoly(mask, np.rint(quad).astype(np.int32), 255)
        mask = cv2.erode(mask, np.ones((5, 5), np.uint8))
        blurred = cv2.GaussianBlur(reference.astype(np.float32) / 255, (5, 5), .8)
        gx = cv2.Sobel(blurred, cv2.CV_32F, 1, 0, ksize=3) / 8
        gy = cv2.Sobel(blurred, cv2.CV_32F, 0, 1, ksize=3) / 8
        gradient = gx * gx + gy * gy
        ys, xs = np.where((mask > 0) & (gradient > .0001))
        if len(xs) < 80:
            raise ValueError("El área no tiene suficiente textura. Incluye bordes o detalles de la misma superficie.")

        indices = np.linspace(0, len(xs) - 1, min(12000, len(xs))).astype(int)
        xs, ys = xs[indices], ys[indices]
        self.points_np = np.column_stack([xs, ys]).astype(np.float64)
        self.center_np = np.asarray(quad).mean(axis=0)
        self.points = torch.as_tensor(self.points_np - self.center_np, dtype=torch.float32, device=self.device)
        self.values = torch.as_tensor(blurred[ys, xs], device=self.device)
        self.width, self.height = reference.shape[1], reference.shape[0]
        self.eye = torch.eye(6, device=self.device)
        self.calls = 0

    def refine(self, image, initial):
        torch, functional = self.torch, self.functional
        blur = cv2.GaussianBlur(image.astype(np.float32) / 255, (5, 5), .8)
        gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3) / 8
        gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3) / 8
        texture = torch.as_tensor(np.stack([blur, gx, gy])[None], device=self.device)
        center = project(self.center_np[None], initial)[0]
        parameters = torch.tensor([center[0] / self.width, center[1] / self.height,
                                   math.atan2(initial[1, 0], initial[0, 0]),
                                   math.log(math.hypot(initial[0, 0], initial[1, 0])), 1., 0.],
                                  dtype=torch.float32, device=self.device)
        initial_parameters = parameters.clone()
        best, best_loss, initial_loss = parameters.clone(), float("inf"), None
        with torch.inference_mode():
            for iteration in range(18):
                cs, sn, scale = parameters[2].cos(), parameters[2].sin(), parameters[3].exp()
                px, py = self.points[:, 0], self.points[:, 1]
                dx, dy = scale * (cs * px - sn * py), scale * (sn * px + cs * py)
                x, y = dx + parameters[0] * self.width, dy + parameters[1] * self.height
                grid = torch.stack([2 * x / (self.width - 1) - 1, 2 * y / (self.height - 1) - 1], dim=1)[None, None]
                sampled = functional.grid_sample(texture, grid, align_corners=True, padding_mode="zeros")[0, :, 0]
                residual = sampled[0] - parameters[4] * self.values - parameters[5]
                valid = (x > 2) & (x < self.width - 3) & (y > 2) & (y < self.height - 3)
                if int(valid.sum().item()) < max(80, int(len(px) * .45)):
                    break
                absolute = residual.abs()
                cutoff = torch.clamp(2.5 * absolute[valid].median(), min=.015, max=.15)
                weights = torch.minimum(torch.ones_like(absolute), cutoff / absolute.clamp_min(1e-7)) * valid
                loss = float((torch.minimum(absolute, cutoff)[valid].mean()).item())
                if initial_loss is None:
                    initial_loss = loss
                if loss < best_loss:
                    best_loss, best = loss, parameters.clone()
                jx, jy = sampled[1], sampled[2]
                jacobian = torch.stack([jx * self.width, jy * self.height, -jx * dy + jy * dx,
                                        jx * dx + jy * dy, -self.values, -torch.ones_like(px)], dim=1)
                weighted = jacobian * weights[:, None]
                normal = jacobian.T @ weighted
                damping = torch.diag(normal.diagonal().clamp_min(1) * 1e-5)
                delta = torch.linalg.solve(normal + damping, weighted.T @ residual)
                if not bool(torch.isfinite(delta).all().item()):
                    break
                parameters -= delta
                if (float((parameters[:2] - initial_parameters[:2]).abs().max().item()) > .03
                        or float((parameters[2:4] - initial_parameters[2:4]).abs().max().item()) > .05):
                    break
                if iteration > 2 and float(delta[:4].abs().max().item()) < 1e-6:
                    break
        self.calls += 1
        if initial_loss is None or not math.isfinite(best_loss):
            return initial, None
        p = best.cpu().numpy()
        a, b = math.exp(float(p[3])) * math.cos(float(p[2])), math.exp(float(p[3])) * math.sin(float(p[2]))
        matrix = np.array([[a, -b, 0.], [b, a, 0.], [0., 0., 1.]])
        matrix[:2, 2] = p[:2] * [self.width, self.height] - matrix[:2, :2] @ self.center_np

        displacement = np.linalg.norm(project(self.points_np, matrix) - project(self.points_np, initial), axis=1)
        if np.quantile(displacement, .9) > 2.0 or best_loss > initial_loss:
            return initial, initial_loss
        return matrix, best_loss


def features(sift, image, quad=None):
    mask = None
    if quad is not None:
        mask = np.zeros(image.shape, np.uint8)
        cv2.fillConvexPoly(mask, np.rint(quad).astype(np.int32), 255)
    return sift.detectAndCompute(image, mask)


def match_features(reference, current):
    a, da = reference
    b, db = current
    if da is None or db is None or len(db) < 2:
        return np.empty((0, 2)), np.empty((0, 2))
    pairs = cv2.BFMatcher().knnMatch(da, db, k=2)
    good = [first for pair in pairs if len(pair) == 2 for first, second in [pair] if first.distance < .72 * second.distance]

    unique = {}
    for match in sorted(good, key=lambda item: item.distance):
        unique.setdefault(match.trainIdx, match)
    return (np.asarray([a[m.queryIdx].pt for m in unique.values()], dtype=np.float64).reshape(-1, 2),
            np.asarray([b[m.trainIdx].pt for m in unique.values()], dtype=np.float64).reshape(-1, 2))


def stabilize(values, tolerance, radius, reference):

    values = values.copy()
    if tolerance <= 0 or len(values) < 5:
        return values
    metric = np.array([1., 1., radius, radius])
    scaled = values * metric
    output = scaled.copy()
    for i in range(2, len(values) - 2):
        segment = scaled[i - 2:i + 3]
        steps = np.linalg.norm(np.diff(segment, axis=0), axis=1)

        if (steps < tolerance * .35).any() and steps.max() > tolerance * 2:
            continue
        predicted = (-3 * segment[0] + 12 * segment[1] + 17 * segment[2] + 12 * segment[3] - 3 * segment[4]) / 35
        correction = predicted - scaled[i]
        amount = np.linalg.norm(correction)

        if amount <= tolerance * 2:
            output[i] += correction * min(1., tolerance / max(amount, 1e-10))
    output[reference] = scaled[reference]
    return output / metric


def track(frames, quad, reference, device="cuda", progress=lambda *_: None):
    cv2.setRNGSeed(42)
    cv2.setNumThreads(min(6, os.cpu_count() or 1))
    sift = cv2.SIFT_create(nfeatures=4000, contrastThreshold=.025)
    base_features = features(sift, frames[reference], quad)
    if base_features[1] is None or len(base_features[0]) < 12:
        raise ValueError("Muy pocos detalles estables en el área. Selecciona una zona más amplia de la misma superficie.")
    refiner = PhotometricRefiner(frames[reference], quad, device)
    matrices = [None] * len(frames)
    reports = [None] * len(frames)
    matrices[reference] = np.eye(3)
    reports[reference] = {"method": "reference", "inliers": len(base_features[0]), "error": 0.}
    done = 1
    for indices in (range(reference + 1, len(frames)), range(reference - 1, -1, -1)):
        previous_index = reference
        previous_features = base_features
        for index in indices:
            progress(done / len(frames), f"Seguimiento {done + 1}/{len(frames)} · {refiner.device_name}")
            previous_matrix = matrices[previous_index]
            current_features = features(sift, frames[index])
            a, b = match_features(base_features, current_features)
            estimate = robust_similarity(a, b)
            method = "reference"
            if estimate is None:
                a, b = match_features(previous_features, current_features)
                incremental = robust_similarity(a, b)
                if incremental is not None:
                    estimate = (incremental[0] @ previous_matrix, incremental[1], incremental[2])
                    method = "incremental"
            if estimate is None:
                raise ValueError(f"Seguimiento perdido en el fotograma relativo {index + 1}. No se aplicó ni interpoló un movimiento dudoso.")
            seed, inliers, error = estimate
            matrix, photo_error = refiner.refine(frames[index], seed)
            delta = np.linalg.norm(project(quad.mean(axis=0)[None], matrix) - project(quad.mean(axis=0)[None], previous_matrix))
            if delta > .3 * math.hypot(*frames[index].shape):
                raise ValueError(f"Salto de escena o movimiento ambiguo en el fotograma {index + 1}.")
            matrices[index] = matrix
            reports[index] = {"method": method, "inliers": inliers, "error": round(error, 5), "photo_error": photo_error}

            contour = project(quad, matrix).astype(np.float32)
            kp, descriptors = current_features
            indices_inside = [i for i, point in enumerate(kp) if cv2.pointPolygonTest(contour, point.pt, False) >= 0]
            previous_features = ([kp[i] for i in indices_inside], descriptors[indices_inside] if descriptors is not None else None)
            previous_index, done = index, done + 1
    progress(1., "Seguimiento completo")
    return matrices, reports, {"device": str(refiner.device), "name": refiner.device_name, "refinement_frames": refiner.calls}


def ae_text(values, width, height, fps):
    lines = ["Adobe After Effects 6.0 Keyframe Data", "", f"\tUnits Per Second\t{fps:.12g}",
             f"\tSource Width\t{width}", f"\tSource Height\t{height}",
             "\tSource Pixel Aspect Ratio\t1", "\tComp Pixel Aspect Ratio\t1", "",
             "Position", "\tFrame\tX pixels\tY pixels"]
    lines += [f"\t{i}\t{x:.6f}\t{y:.6f}" for i, (x, y, _, _) in enumerate(values)]
    lines += ["", "Scale", "\tFrame\tX percent\tY percent"]
    lines += [f"\t{i}\t{100 * math.exp(s):.6f}\t{100 * math.exp(s):.6f}" for i, (_, _, _, s) in enumerate(values)]
    lines += ["", "Rotation", "\tFrame\tdegrees"]
    lines += [f"\t{i}\t{math.degrees(a):.6f}" for i, (_, _, a, _) in enumerate(values)]
    return "\n".join(lines + ["", "End of Keyframe Data", ""])


def process(request, progress=lambda *_: None):
    if request.get("version") != VERSION:
        raise ValueError("Versión de solicitud no compatible.")
    reference = int(request["reference"])
    centers = request["centers_ms"]
    if not 0 <= reference < len(centers):
        raise ValueError("El fotograma de referencia está fuera de la selección.")
    source = Path(request["video"])
    image = reference_image(source, centers[reference])
    if "quad" in request:
        quad, name, tolerance = np.asarray(request["quad"], float), request.get("name", "Motion"), float(request.get("stability", .25))
    else:
        quad, name, tolerance = select_area(image, request)
    if not valid_quad(quad, image.shape[1], image.shape[0]):
        raise ValueError("El área debe ser un cuadrilátero convexo dentro del fotograma.")
    requested_device = device_preference(request.get("device"))
    device = torch_device(requested_device)
    progress(0., f"Cargando {device.upper()} y fotogramas…")
    started = time.perf_counter()
    frames, size, scaling, pts = read_frames(source, centers)
    fallback = None
    try:
        matrices, reports, gpu = track(frames, quad * scaling, reference, device, progress)
    except RuntimeError as exc:
        if requested_device != "auto" or device != "cuda":
            raise
        fallback = str(exc)
        matrices, reports, gpu = track(frames, quad * scaling, reference, "cpu", progress)
    gpu["requested"] = requested_device
    if fallback:
        gpu["fallback_reason"] = fallback
    center = (quad * scaling).mean(axis=0)
    values = np.asarray([[*(project(center[None], matrix)[0] / scaling), math.atan2(matrix[1, 0], matrix[0, 0]),
                          math.log(math.hypot(matrix[0, 0], matrix[1, 0]))] for matrix in matrices])
    values[:, 2] = np.unwrap(values[:, 2])
    radius = max(1., float(np.linalg.norm(quad - quad.mean(axis=0), axis=1).max()))
    filtered = stabilize(values, tolerance, radius, reference)

    filtered[reference, 2:] = 0
    fps = float(request["fps"])
    return {"version": VERSION, "status": "ok", "name": name, "ae": ae_text(filtered, *size, fps),
            "start_frame": int(request["start_frame"]), "reference": reference, "count": len(frames),
            "width": size[0], "height": size[1], "fps": fps, "quad": quad.tolist(), "gpu": gpu,
            "stability_px": tolerance, "seconds": round(time.perf_counter() - started, 2),
            "summary": {"minimum_inliers": min(r["inliers"] for r in reports),
                        "median_error": float(np.median([r["error"] for r in reports])),
                        "incremental_frames": sum(r["method"] == "incremental" for r in reports)},
            "source": {"name": source.name, "size": source.stat().st_size},
            "pts_ms": [round(p * 1000, 6) for p in pts]}


def package_status(source=None):
    return runtime_status("Fansub Automatons / Auto Motion", ["av", "cv2", "numpy", "PySide6", "torch"], __version__)


def main():
    parser = argparse.ArgumentParser(prog="Fansub Automatons / Auto Motion")
    parser.add_argument("--request", type=Path)
    parser.add_argument("--result", type=Path)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"))
    parser.add_argument("--progress-file", type=Path)
    parser.add_argument("--cancel-file", type=Path)
    args = parser.parse_args()
    if args.device:
        os.environ["KITE_OLYMPUS_DEVICE"] = args.device
    if args.status:
        print(json.dumps(package_status(), ensure_ascii=False))
        return 0
    if not args.request or not args.result:
        parser.error("--request and --result are required")
    def progress(amount, message):
        if args.cancel_file and args.cancel_file.exists():
            raise Cancelled()
        if args.progress_file:
            write_json(args.progress_file, {"progress": amount, "message": message})
    try:
        request = json.loads(args.request.read_text(encoding="utf-8-sig"))
        if args.device:
            request["device"] = args.device
        result = process(request, progress)
    except Cancelled:
        result = {"version": VERSION, "status": "cancelled"}
    except Exception as error:
        result = {"version": VERSION, "status": "error", "message": str(error)}
    write_json(args.result, result)
    return 0 if result["status"] != "error" else 1


def cli():
    return main()


if __name__ == "__main__":
    sys.exit(main())
