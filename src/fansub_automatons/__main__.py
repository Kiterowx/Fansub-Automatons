import argparse
import importlib
import json
import sys

from . import __version__
from .runtime import device_preference, home, settings, write_json

MODULES = {"png2ass": "fansub_automatons.drawing", "automask": "fansub_automatons.mask", "automotion": "fansub_automatons.motion", "chrono_audio": "fansub_automatons.audio"}


def main():
    parser = argparse.ArgumentParser(prog="fansub-automatons")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("command", choices=["status", "configure", "preflight", "tools", *MODULES])
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command == "preflight":
        from .doctor import preflight
        if not 1 <= len(args.arguments) <= 2:
            parser.error("preflight requires an automaton and optional capability")
        result = preflight(*args.arguments)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['ready'] else 1
    if args.command == "tools":
        from .media import status
        result = status()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if all(item['ready'] for item in result.values()) else 1
    if args.command == "configure":
        options = argparse.ArgumentParser(prog="olympus configure")
        options.add_argument("--device", required=True, choices=("auto", "cpu", "cuda"))
        chosen = options.parse_args(args.arguments)
        config = settings()
        config.update(version=1, device=chosen.device)
        write_json(home() / "olympus.json", config)
        return 0
    if args.command == "status":
        result = {"version": __version__, "home": str(home()), "python": sys.executable,
                  "device": device_preference(), "modules": {}}
        for name, module in MODULES.items():
            try:
                result["modules"][name] = importlib.import_module(module).package_status()
            except Exception as exc:
                result["modules"][name] = {"ready": False, "error": str(exc)}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    try:
        module = importlib.import_module(MODULES[args.command])
    except ModuleNotFoundError as exc:
        parser.error(f"{args.command} is unavailable: {exc}. Open Hephaestus Fansubber / Install and select this automaton.")
    sys.argv = [MODULES[args.command], *args.arguments]
    if args.command == "chrono_audio":
        return importlib.import_module("fansub_automatons.audio.__main__").main()
    return module.cli()


if __name__ == "__main__":
    raise SystemExit(main())
