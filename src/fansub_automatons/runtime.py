import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from . import __version__


def home():
    explicit = os.environ.get("FANSUB_AUTOMATONS_HOME") or os.environ.get("KITE_OLYMPUS_HOME")
    if explicit:
        return Path(explicit).expanduser().resolve()
    prefix = Path(sys.prefix)
    for parent in (prefix.parent, prefix.parent.parent):
        if (parent / "olympus.json").is_file():
            return parent
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share"))
    return base / "Kiterow" / "Fansub Automatons"


def settings():
    path = home() / "olympus.json"
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError("Unsupported Fansub Automatons configuration.")
    return value


def device_preference(value=None):
    value = value or os.environ.get("KITE_OLYMPUS_DEVICE") or settings().get("device", "auto")
    if value not in ("auto", "cpu", "cuda"):
        raise ValueError("Device must be auto, cpu or cuda.")
    return value


def torch_device(value=None):
    import torch
    requested = device_preference(value)
    if requested == "cpu":
        return "cpu"
    try:
        if torch.cuda.is_available():
            probe = torch.ones(2, device="cuda")
            (probe + probe).sum().item()
            return "cuda"
    except (RuntimeError, OSError):
        if requested == "cuda":
            raise
    if requested == "cuda":
        raise RuntimeError("CUDA was requested but is unavailable. Install the CUDA runtime or select CPU/Auto.")
    return "cpu"


def onnx_providers(value=None):
    requested = device_preference(value)
    if requested != "cpu":
        try:
            import torch
        except ImportError:
            pass
    import onnxruntime as ort
    if requested == "cpu":
        return ["CPUExecutionProvider"]
    if hasattr(ort, "preload_dlls"):
        try:
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()):
                ort.preload_dlls()
        except (ImportError, OSError, RuntimeError):
            pass
    if "CUDAExecutionProvider" in ort.get_available_providers():
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    if requested == "cuda":
        raise RuntimeError("CUDA was requested but ONNX Runtime CUDA is unavailable.")
    return ["CPUExecutionProvider"]


def write_json(path, value):
    path = Path(path)
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", delete=False,
                                         dir=path.parent, prefix="." + path.name, suffix=".tmp") as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(15):
            try:
                os.replace(temporary, path)
                break
            except PermissionError as error:
                if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 14:
                    raise
                time.sleep(0.1)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def package_status(name, modules, version):
    result = {"ok": True, "package": name, "installed_version": version,
              "latest_version": None, "update_available": None,
              "update_error": "Updates are installed through Hephaestus Fansubber.",
              "ready": True, "dependencies": {}, "automatons": __version__,
              "python": sys.executable, "device": device_preference()}
    for name in modules:
        try:
            module = importlib.import_module(name)
            result["dependencies"][name] = str(getattr(module, "__version__", "available"))
        except Exception as exc:
            result["ready"] = False
            result["dependencies"][name] = str(exc)
    if "torch" in modules and result["ready"]:
        try:
            result["active_device"] = torch_device()
        except Exception as exc:
            result["ready"] = False
            result["device_error"] = str(exc)
    for variants in (("opencv-python", "opencv-python-headless", "opencv-contrib-python", "opencv-contrib-python-headless"),
                     ("onnxruntime", "onnxruntime-gpu")):
        installed = []
        for name in variants:
            try:
                importlib.metadata.version(name)
                installed.append(name)
            except importlib.metadata.PackageNotFoundError:
                pass
        if len(installed) > 1:
            result["ready"] = False
            result.setdefault("conflicts", []).append(installed)
    return result
