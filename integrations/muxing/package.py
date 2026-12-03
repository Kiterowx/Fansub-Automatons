import argparse
import hashlib
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path


SOURCE = Path(__file__).resolve().parent
MPV = "https://github.com/shinchiro/mpv-winbuild-cmake/releases/download/20261111/mpv-x86_64-20261111-git-bcde6b93cc.7z"
COPYRIGHT = "https://raw.githubusercontent.com/mpv-player/mpv/bcde6b93cca4d128d84e1a60d1a6db2cd81c889e/"
VC_RUNTIME = {"msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"}
INSTALLED_SHA256 = "e6a3cbcc769940db0178cac6140a4e3d1961cb7c744024a4c7601696a8822570"
TMDB_MODULE = "muxtools/muxing/tmdb.py"
PROJECT_FILES = {
    "providers/muxing/release.py": SOURCE / "release.py",
    "licenses/muxing/LICENSE": SOURCE / "LICENSE",
    "licenses/muxing/ass-tag-analyzer.txt": SOURCE / "ass-tag-analyzer.txt",
    "licenses/mpv/sources.txt": SOURCE / "sources.txt",
}
DOWNLOADS = {
    "python-3.13.7-embed-amd64.zip": ("https://www.python.org/ftp/python/3.13.7/python-3.13.7-embed-amd64.zip", "f6cca216a359be84797cabb54149ce5e062afb16cc7567eb7fc51cacb2d86b65"),
    "mpv.7z": (MPV, "f259b5fd4b5c395617c948a4fadcdf55bba1c5282fb7c13e88626b3f71072baf"),
    "vulkan-runtime.zip": ("https://sdk.lunarg.com/sdk/download/1.4.363.0/windows/VulkanRT-X64-1.4.363.0-Components.zip", "a25a927aa8b9f0371048f1861cf88ac3b9bc9b1fb332c42d897c8ab32695769a"),
    "Copyright": (COPYRIGHT + "Copyright", "bfe9ee4cceabcb8ecbfadf208d04156f73d801e6a57369a5606bb8341e204a23"),
    "LICENSE.GPL": (COPYRIGHT + "LICENSE.GPL", "edaef632cbb643e4e7a221717a6c441a4c1a7c918e6e4d56debc3d8739b233f6"),
    "LICENSE.LGPL": (COPYRIGHT + "LICENSE.LGPL", "72b672113d642cbb8ef5dcc76938db801983c56e50b1400ab930f1a64d6dc8d9"),
}


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tmdb_module(source, output):
    digest = sha256(source)
    expected = "06ba021640d7e3089f5a1f0a63ae019ddbc45beb66f9ca9ce0fc8440101966c3"
    if digest == expected:
        return source
    if digest != "66dcf848f7b16239d21c48ce3478b7c521b2a29735f4293d5af1ee7eb9c6e890":
        raise ValueError("Unrecognized muxtools TMDB module.")
    data = re.sub(rb"(?m)^(?:#[^\n]*\n)*API_KEY = [^\n]+\n", b"", source.read_bytes())
    data = b"from os import environ\n" + data.replace(
        b'f"Bearer {API_KEY}"', b'"Bearer " + environ["TMDB_READ_ACCESS_TOKEN"]')
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("TMDB module checksum mismatch.")
    target = output.resolve().with_name(output.name + ".tmdb.py")
    target.write_bytes(data)
    return target


def python_library(source, output):
    expected = "ae5fb6781d24df38bdf64863311ac6defcbd5bc115309bde5f6c45e293b161e9"
    digest = sha256(source)
    if digest == expected:
        return source
    if digest != "56ac04066d302e9ffe247af4f3333cfe55044fba163e5bcc5ef8698d9c54f9d5":
        raise ValueError("Unrecognized Python standard library.")
    target = output.resolve().with_name(output.name + ".python313.zip")
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        packed = Path(work) / "python313.zip"
        with zipfile.ZipFile(source) as library, zipfile.ZipFile(packed, "w") as result:
            for entry in library.infolist():
                if entry.filename in {"__hello__.pyc", "antigravity.pyc", "this.pyc"} or entry.filename.startswith("__phello__/"):
                    continue
                result.writestr(entry, library.read(entry), compresslevel=9)
        if sha256(packed) != expected:
            raise ValueError("Python standard library checksum mismatch.")
        packed.replace(target)
    return target


def fetch(cache, name):
    url, digest = DOWNLOADS[name]
    path = cache / name
    if not path.is_file():
        partial = path.with_suffix(".part")
        with urllib.request.urlopen(url, timeout=90) as response, partial.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if sha256(partial) != digest:
            partial.unlink()
            raise ValueError(f"Download checksum mismatch: {name}")
        partial.replace(path)
    elif sha256(path) != digest:
        raise ValueError(f"Cached checksum mismatch: {name}")
    return path


def package_files(distribution):
    files = {}
    excluded = {"__pycache__", "tests", "test", "testing_data", "benchmarks", "examples"}
    for relative in distribution.files or ():
        if relative.is_absolute() or ".." in relative.parts or any(p.lower() in excluded for p in relative.parts):
            continue
        if relative.suffix in {".pyc", ".pyo", ".pyi"} or relative.name in {"RECORD", "INSTALLER", "direct_url.json", "REQUESTED", "test_cases.py", "benchmark.py"}:
            continue
        source = Path(distribution.locate_file(relative))
        if source.is_file():
            files[relative.as_posix()] = source
    return files


def distribution_hash(files):
    digest = hashlib.sha256()
    for path, source in sorted(files.items()):
        digest.update(path.encode("utf-8") + b"\0" + bytes.fromhex(sha256(source)))
    return digest.hexdigest()


def installed_files(root, output):
    root = root.resolve(strict=True)
    files = {f"tools/bin/{name}": root / "tools/bin" / name for name in ("mpv.exe", "vulkan-1.dll")}
    for folder in ("providers/muxing", "licenses/muxing", "licenses/mpv"):
        for path in (root / folder).rglob("*"):
            if path.parent == root / "providers/muxing/runtime" and path.name.lower() in VC_RUNTIME:
                continue
            if path.is_file() and "__pycache__" not in path.parts:
                files[path.relative_to(root).as_posix()] = path
    for path in PROJECT_FILES:
        files.pop(path, None)
    stdlib = "providers/muxing/runtime/python313.zip"
    files[stdlib] = python_library(files[stdlib], output)
    tmdb = f"providers/muxing/runtime/Lib/site-packages/{TMDB_MODULE}"
    files[tmdb] = tmdb_module(files[tmdb], output)
    if distribution_hash(files) != INSTALLED_SHA256:
        raise ValueError("The installed muxing component differs from the release inventory.")
    files.update(PROJECT_FILES)
    return [{"source": str(files[path]), "path": path, "modules": ["muxing"],
             "pack": "mux-player" if path.startswith(("licenses/mpv/", "tools/")) else "mux-runtime"}
            for path in sorted(files)]


def main():
    parser = argparse.ArgumentParser(description="Prepare the Windows x64 release muxing component.")
    parser.add_argument("output", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--cache", type=Path)
    source.add_argument("--installed", type=Path, help="Release directory containing the installed muxing component.")
    parser.add_argument("--packages", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args()
    if args.installed:
        if args.packages or args.wheelhouse:
            parser.error("--installed uses the runtime in the release directory.")
        args.output.write_text(json.dumps(installed_files(args.installed, args.output), indent=2), encoding="utf-8")
        return
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    packages = json.loads((SOURCE / "packages.json").read_text(encoding="utf-8"))
    site = args.packages
    if site is None:
        if sys.version_info[:2] != (3, 13) or sys.platform != "win32" or sys.maxsize < 2**32:
            parser.error("Build the muxing runtime with 64-bit Python 3.13 on Windows.")
        site = cache / "packages"
        site.mkdir(exist_ok=True)
        if not any(site.iterdir()):
            command = [sys.executable, "-m", "pip", "install", "--no-compile", "--no-deps", "--target", str(site)]
            if args.wheelhouse:
                command += ["--no-index", "--find-links", str(args.wheelhouse)]
            subprocess.run([*command, *(f"{name}=={info['version']}" for name, info in packages.items())], check=True)
    entries = {}

    def add(path, source, pack="mux-runtime"):
        entries[path] = {"source": str(source.resolve(strict=True)), "path": path, "modules": ["muxing"], "pack": pack}

    runtime = "providers/muxing/runtime/"
    distributions = {re.sub(r"[-_.]+", "-", d.metadata["Name"]).lower(): d
                     for d in importlib.metadata.distributions(path=[str(site)])}
    for name, expected in packages.items():
        dist = distributions.get(name)
        if dist is None or dist.version != expected["version"]:
            raise ValueError(f"Expected {name} {expected['version']} in {site}.")
        files = package_files(dist)
        if distribution_hash(files) != expected["sha256"]:
            raise ValueError(f"Package contents differ from the release: {name}")
        for path, source in files.items():
            if name == "muxtools" and path == TMDB_MODULE:
                source = tmdb_module(source, args.output)
            add(runtime + "Lib/site-packages/" + path, source)

    python = cache / "python"
    python.mkdir(exist_ok=True)
    with zipfile.ZipFile(fetch(cache, "python-3.13.7-embed-amd64.zip")) as archive:
        for name in archive.namelist():
            if name in {"pythonw.exe", "python.cat"} or name.lower() in VC_RUNTIME:
                continue
            archive.extract(name, python)
            source = python_library(python / name, args.output) if name == "python313.zip" else python / name
            add(runtime + name, source)
    (python / "python313._pth").write_text("python313.zip\n.\nLib/site-packages\n", encoding="ascii", newline="\n")
    player = cache / "player"
    player.mkdir(exist_ok=True)
    subprocess.run(["tar.exe", "-xf", fetch(cache, "mpv.7z"), "-C", player, "mpv.exe"], check=True)
    add("tools/bin/mpv.exe", player / "mpv.exe", "mux-player")
    vulkan_root = "VulkanRT-X64-1.4.363.0-Components"
    with zipfile.ZipFile(fetch(cache, "vulkan-runtime.zip")) as archive:
        for member, target in (("x64/vulkan-1.dll", "tools/bin/vulkan-1.dll"),
                               ("VulkanRT-License.txt", "licenses/mpv/VulkanRT-License.txt")):
            source = player / Path(member).name
            source.write_bytes(archive.read(f"{vulkan_root}/{member}"))
            add(target, source, "mux-player")
    for name in ("Copyright", "LICENSE.GPL", "LICENSE.LGPL"):
        add("licenses/mpv/" + name, fetch(cache, name), "mux-player")
    for path, source in PROJECT_FILES.items():
        add(path, source, "mux-player" if path.startswith("licenses/mpv/") else "mux-runtime")
    args.output.write_text(json.dumps([entries[p] for p in sorted(entries)], indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
