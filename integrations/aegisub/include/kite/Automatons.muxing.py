import os
import sys


def windows_path(path):
    path = os.path.normpath(path)
    if not os.path.isabs(path) or path.startswith(('\\\\?\\', '\\\\.\\')):
        return path
    if path.startswith('\\\\'):
        return '\\\\?\\UNC\\' + path[2:]
    return '\\\\?\\' + path


if os.name == "nt":
    sys.path[:] = [windows_path(path) for path in sys.path]

import contextlib
import ctypes
import hashlib
import importlib.metadata
import importlib.util
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

import langcodes
from find_system_fonts_filename import get_system_fonts_filename


def execute_tool(args, timeout=None):
    deadline = time.monotonic() + timeout if timeout is not None else None
    cancelled()
    with subprocess.Popen(args, executable=windows_path(str(args[0])), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace") as process:
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=0.25)
                    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    cancelled()
                    if deadline is not None and time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(args, timeout) from None
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


def run_tool(args, state, *, timeout=120, accepted=(0,)):
    result = execute_tool(args, timeout)
    if result.returncode not in accepted:
        raise ValueError((result.stderr or result.stdout).strip() or f"{args[0]} failed.")
    return result.stdout


def language(track):
    p = track["properties"]
    return langcodes.standardize_tag(p.get("language_ietf") or p.get("language") or "und")


def tracks(info, kind):
    return [t for t in info.get("tracks", []) if t["type"] == kind]


def has_embedded_chapters(info):
    return info["container"]["type"] == "Matroska" and any(c["num_entries"] for c in info.get("chapters", []))


def inspect_media(request, tools):
    video, audio = (Path(request[k]).resolve(strict=True) for k in ("video", "audio"))
    video_info = json.loads(engine.run([tools["mkvmerge"], "-J", video], Log()))
    audio_info = video_info if video == audio else json.loads(engine.run([tools["mkvmerge"], "-J", audio], Log()))
    return video, audio, video_info, audio_info


class Log:
    def log(self, message):
        pass


def cancelled():
    marker = cancel_path or os.environ.get("KITE_PROCESS_CANCEL")
    if marker and os.path.isfile(marker):
        raise InterruptedError("Muxing cancelled.")


def inspect_project(request, tools):
    video, audio, vi, ai = inspect_media(request, tools)
    vs, aus = tracks(vi, "video"), tracks(ai, "audio")
    if not vs or not aus:
        raise ValueError("The selected files must contain a video track and an audio track.")
    parents = list(dict.fromkeys([video.parent, Path(request.get("script_dir") or video.parent)]))
    names = [video, Path(request.get("script_name") or video.name)]
    episodes = {e for p in names if (e := engine.identify(p)["episode"])}
    episode = episodes.pop() if len(episodes) == 1 else ""
    chapter_names = [video.stem, video.stem + "_Chapters"]
    if episode:
        chapter_names += [episode, episode + "_Chapters", engine.padded(episode), engine.padded(episode) + "_Chapters"]
    xml = list(dict.fromkeys(p / (n + ".xml") for p in parents for n in chapter_names if (p / (n + ".xml")).is_file()))
    series = video.parent.name if episode else video.stem
    for p in names:
        stem = re.sub(r"^\s*\[[^]]+\]\s*", "", p.stem)
        match = re.match(r"(.+?)\s+(?:[-â€“â€”]\s*\d|S\d+E\d+)", stem, re.I)
        if match:
            series = match[1].strip()
            break
    answers = {}
    for parent in parents:
        settings = parent / "kitemux_datos.txt"
        if settings.is_file():
            try:
                saved = json.loads(settings.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(saved, dict) and saved.get("version") == 1 and isinstance(saved.get("answers"), dict):
                answers = {k: v for k, v in saved["answers"].items() if isinstance(v, str)}
                break
    credit = request.get("credit") or answers.get("property:Original Script", "")
    last_group = (request.get("last_group") or "").strip()
    groups = list(engine.GROUPS)
    if last_group and last_group not in groups:
        groups.append(last_group)
    group = answers.get("group", "").strip() or next((g for g, full in engine.GROUPS.items() if full.casefold() == credit.casefold()), "")
    if not group:
        group = last_group or next((g for g in engine.GROUPS if any(p.stem.casefold().startswith(f"[{g}]".casefold()) for p in names)), "")
    if not group:
        group = next((match[1].strip() for p in names if (match := re.match(r"^\[([^\]]+)\]", p.stem))), "")
    sub_lang = next((value for value in (request.get("sub_lang"), answers.get("sub_lang"))
                     if value and langcodes.tag_is_valid(value.strip())), "und")
    bd = answers["bd"] == "SÃ­" if "bd" in answers else any(re.search(r"\bBD(?:Rip)?\b", p.stem, re.I) for p in names)
    previous = video.parent / "_KiteMux" / "finales"
    output = previous if answers and previous.is_dir() else video.parent / "releases"
    return {"videos": vs, "audios": aus, "audio_languages": {str(t["id"]): language(t) for t in aus},
            "series": series, "episode": episode, "credit": credit, "group": group, "groups": groups, "bd": bd,
            "font_dirs": answers.get("font_dirs", ""), "sub_lang": langcodes.standardize_tag(sub_lang.strip()),
            "chapter": str(xml[0]) if len(xml) == 1 else "", "has_embedded_chapters": has_embedded_chapters(vi),
            "stamp": stamps([video, audio]), "output": str(output)}


def stamps(paths):
    result = {}
    for p in paths:
        s = p.stat()
        result[str(p)] = [str(s.st_size), str(s.st_mtime_ns), str(s.st_ino)]
    return result


def prepare(source, destination, title, credit):
    sections = engine.section_ranges(lines := source.read_text(encoding="utf-8-sig").splitlines())
    def section(name):
        a, b = sections[name]
        return lines[a + 1:b]
    info = [line for line in section("script info") if line.partition(":")[0].strip().lower() in engine.RENDER_KEYS]
    body = ["[Script Info]", *info, "Title: " + title]
    if credit:
        body.append("Original Script: " + credit)
    body.extend(["", "[V4+ Styles]", *section("v4+ styles"), "", "[Events]"])
    events = engine.dialogue_records(lines)
    fields = ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
    body.append("Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text")
    count = 0
    for event in events:
        text = re.sub(r"\{([^{}]*)\}", lambda m: m[0] if "\\" in m[1] else "", event["text"])
        if engine.visible_blank(text):
            continue
        event.update(name="", text=text)
        if not re.match(r"^(?:banner|scroll up|scroll down)(?:;|$)", event["effect"].strip(), re.I):
            event["effect"] = ""
        body.append("Dialogue: " + ",".join(event[k] for k in fields))
        count += 1
    if not count:
        raise ValueError("The subtitle file contains no visible events.")
    cleaned = "\n".join(cleanup.delete_unused_styles(body, cleanup.CleanupStats())).rstrip() + "\n"
    cleanup.validate_ass(cleaned, {"Title": title, "Original Script": credit}, 0, False)
    destination.write_text(cleaned, encoding="utf-8-sig")


def release_filename(title, config, video, audio, crc):
    vp, ap = video["properties"], audio["properties"]
    dimensions = re.fullmatch(r"\d+x(\d+)", vp.get("pixel_dimensions", ""))
    if not dimensions:
        raise ValueError("Could not determine the video resolution.")
    video_id, audio_id = vp.get("codec_id", ""), ap.get("codec_id", "")
    vc, ac = engine.VIDEO_CODECS.get(video_id), engine.AUDIO_CODECS.get(audio_id)
    if not ac and audio_id.startswith(("A_AAC/", "A_PCM/")):
        ac = audio_id.split("/", 1)[0][2:]
    if not vc or not ac:
        raise ValueError(f"Unknown codec name: {video_id} / {audio_id}")
    resolution = dimensions[1] + ("i" if vp.get("interlaced") == 1 else "p")
    tags = (["BD"] if config["bd"] else []) + [resolution, vc, ac]
    return engine.safe_name(f"[{config['group']}] {title} [{' '.join(tags)}] [{crc}].mkv")


def extract(tools, source, targets, mode="attachments"):
    if targets:
        engine.run([tools["mkvextract"], source, mode, *(f"{i}:{path}" for i, path in targets)], Log(), timeout=None)


def embedded_fonts(source, info, stage, tools):
    targets = []
    for attachment in info.get("attachments", []):
        name = Path(attachment["file_name"]).name
        ext = Path(name).suffix.lower()
        if ext not in engine.FONT_EXTS:
            continue
        ident = int(attachment["id"])
        if re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or Path(name).is_reserved() or name.endswith((" ", ".")):
            name = f"attachment-{ident}{ext}"
        target = stage / str(ident) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        targets.append((ident, target))
    extract(tools, source, targets)
    return [p for _, p in targets]


def system_candidates(subtitle, system, cache):
    from font_collector import AssDocument, FontLoader
    styles = AssDocument.from_file(subtitle).get_used_style(collect_draw_fonts=True)
    families = {style.fontname.lower() for style in styles}
    cache = Path(cache)
    version = importlib.metadata.version("fontcollector")
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(cache / f"names-{version}.sqlite", timeout=1)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS fonts (digest TEXT PRIMARY KEY, names TEXT NOT NULL)")
            known = dict(db.execute("SELECT digest, names FROM fonts"))
            matches, new = [], []
            for path in system:
                cancelled()
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest in known:
                    names = json.loads(known[digest])
                else:
                    names = sorted({n.value.lower() for font in FontLoader.load_additional_fonts([path])
                                    for face in font.font_faces for n in [*face.family_names, *face.exact_names]})
                    known[digest] = json.dumps(names)
                    new.append((digest, known[digest]))
                if families.intersection(names):
                    matches.append(path)
            with db:
                db.executemany("INSERT OR IGNORE INTO fonts VALUES (?, ?)", new)
            return matches
    except InterruptedError:
        raise
    except (OSError, sqlite3.Error, ValueError):
        return system


def collect(subtitle, roots, extra, embedded, stage, cache):
    from muxtools import Setup, SubFile
    local = []
    for root in roots:
        for directory, subdirs, names in os.walk(root):
            subdirs[:] = sorted(d for d in subdirs if d.lower() not in {"releases", "_kitemux", ".git", ".venv"} and not d.startswith(".auto-mux-"))
            local.extend(Path(directory) / n for n in sorted(names) if Path(n).suffix.lower() in engine.FONT_EXTS)
    for root in roots:
        for folder in engine.project_font_directories(root):
            extra.append(folder)
    if any(not p.is_dir() for p in extra):
        raise ValueError("A font folder does not exist.")
    system = [Path(p) for p in sorted(get_system_fonts_filename()) if Path(p).suffix.lower() in engine.FONT_EXTS]
    candidates = list(dict.fromkeys([*local, *extra, *embedded, *system_candidates(subtitle, system, cache)]))
    report, errors = engine.font_audit(subtitle, candidates)
    if errors:
        raise ValueError("\n".join(errors))
    selected = {Path(row["file"]) for row in report}
    ordered = []
    for p in candidates:
        if p in selected:
            ordered.append(p)
        elif p.is_dir():
            ordered.extend(sorted(f for f in selected if f.is_relative_to(p)))
    Setup(config_file=None, work_dir=str(stage), allow_binary_download=False, clean_work_dirs=False, error_on_danger=True)
    files = SubFile(subtitle).collect_fonts(use_system_fonts=False, search_current_dir=False,
                                            additional_fonts=list(dict.fromkeys(ordered)), collect_draw_fonts=True)
    by_hash = {}
    for f in files:
        p = Path(f.file)
        by_hash.setdefault(engine.hashes(p)["sha256"], p)
    return list(by_hash.values())


def attachment_names(fonts):
    names = {}
    used = set()
    for font in fonts:
        name = font.name
        index = 2
        while name.casefold() in used:
            name = f"{font.stem}-{index}{font.suffix}"
            index += 1
        names[name] = font
        used.add(name.casefold())
    return names


def track_options(t, lang):
    tid = t["id"]
    args = ["--language", f"{tid}:{lang}", "--track-name", f"{tid}:", "--default-track-flag", f"{tid}:yes",
            "--forced-display-flag", f"{tid}:no", "--track-enabled-flag", f"{tid}:yes", "--compression", f"{tid}:none"]
    for flag in ("hearing-impaired", "visual-impaired", "text-descriptions", "commentary", "original"):
        args.extend([f"--{flag}-flag", f"{tid}:no"])
    return args


def merge(tools, path, video, audio, v, a, subtitle, chapter, fonts, req, seed):
    separate = video != audio
    args = [tools["mkvmerge"], "--quiet", "-o", path, "--deterministic", seed, "--title", "", "--no-date", "--disable-track-statistics-tags",
            "--track-order", f"0:{v['id']},{int(separate)}:{a['id']},{1+int(separate)}:0"]
    if chapter:
        args.extend(["--chapters", chapter])
    discard = ["--no-buttons", "--no-attachments", "--no-global-tags", "--no-track-tags"]
    if req["chapter_source"] != "embedded":
        args.append("--no-chapters")
    args.extend([*discard, "--no-subtitles", "--video-tracks", str(v["id"]), *track_options(v, "und")])
    if separate:
        args.extend(["--no-audio", video, *discard, "--no-chapters", "--no-video", "--no-subtitles"])
    args.extend(["--audio-tracks", str(a["id"]), *track_options(a, req["audio_lang"]), audio])
    args.extend([*discard, "--no-chapters", "--no-video", "--no-audio", "--language", "0:" + req["sub_lang"],
                 "--track-name", "0:" + engine.GROUPS.get(req["group"], req["group"]), "--default-track-flag", "0:yes",
                 "--forced-display-flag", "0:no", "--compression", "0:none", subtitle])
    for name, f in fonts.items():
        mime = "application/vnd.ms-opentype" if f.suffix.lower() in {".otf", ".otc"} else "application/x-truetype-font"
        args.extend(["--attachment-name", name, "--attachment-mime-type", mime, "--attachment-description", "", "--attach-file", f])
    result = execute_tool(args)
    message = "\n".join(value.strip() for value in (result.stdout, result.stderr) if value.strip())
    if result.returncode not in (0, 1):
        raise ValueError(message or "mkvmerge failed.")
    return (message or "mkvmerge completed with warnings.") if result.returncode == 1 else ""


def verify(path, v, a, subtitle, chapter, fonts, req, tools, stage):
    info = json.loads(engine.run([tools["mkvmerge"], "-J", path], Log()))
    out = info["tracks"]
    if [t["type"] for t in out] != ["video", "audio", "subtitles"]:
        raise ValueError("Unexpected tracks in the output MKV.")
    for expected, actual in zip((v, a), out):
        for key in ("uid", "codec_id", "pixel_dimensions", "display_dimensions", "audio_channels",
                    "audio_sampling_frequency", "audio_bits_per_sample", "color_primaries",
                    "color_transfer_characteristics", "color_matrix_coefficients", "color_range"):
            if key in expected["properties"] and actual["properties"].get(key) != expected["properties"][key]:
                raise ValueError("Track property differs from the selected input: " + key)
    for t, lang, name in zip(out, ("und", req["audio_lang"], req["sub_lang"]), ("", "", engine.GROUPS.get(req["group"], req["group"])), strict=True):
        p = t["properties"]
        if language(t) != lang or p.get("track_name", "") != name or not p.get("default_track") or p.get("forced_track") or not p.get("enabled_track", True):
            raise ValueError("The track language, name or flags differ from the requested values.")
    if out[2]["properties"]["codec_id"] != "S_TEXT/ASS" or info.get("global_tags") or info.get("track_tags") or any(info["container"]["properties"].get(k) for k in ("title", "date_utc")):
        raise ValueError("The output contains unexpected metadata.")
    attachments = info.get("attachments", [])
    originals = fonts
    if sorted(a["file_name"] for a in attachments) != sorted(originals):
        raise ValueError("Unexpected attachments in the output.")
    folder = stage / "attachments"
    folder.mkdir()
    targets = [(a["id"], folder / a["file_name"]) for a in attachments]
    extracted = stage / "mux.ass"
    extract(tools, path, targets)
    extract(tools, path, [(out[2]["id"], extracted)], "tracks")
    for _, f in targets:
        if engine.hashes(f) != engine.hashes(originals[f.name]):
            raise ValueError("Font attachment differs from the source: " + f.name)
    def content(p):
        lines = p.read_text(encoding="utf-8-sig").splitlines()
        return engine.dialogue_records(lines), [line for line in lines if line.startswith("Style:")]
    if content(extracted) != content(subtitle):
        raise ValueError("Subtitle events or styles changed during muxing.")
    if req["chapter_source"] == "embedded":
        def chapters_from(mkv):
            xml = engine.run([tools["mkvextract"], mkv, "chapters"], Log())
            return ElementTree.canonicalize(xml)
        if not has_embedded_chapters(info) or chapters_from(req["video"]) != chapters_from(path):
            raise ValueError("Output chapters differ from the source video.")
    elif chapter:
        xml = engine.run([tools["mkvextract"], path, "chapters"], Log())
        if engine.chapter_signature(ElementTree.fromstring(xml)) != engine.chapter_signature(engine.chapter_tree(chapter)):
            raise ValueError("Chapters changed during muxing.")
    elif info.get("chapters"):
        raise ValueError("Unexpected chapters in the output.")
    report, errors = engine.font_audit(extracted, [folder])
    if errors:
        raise ValueError("\n".join(errors))
    engine.isolated_render(path, report, tools, Log(), stage)
    return out


def run_project(req, tools):
    if os.name != "nt":
        raise ValueError("Release muxing requires Windows.")
    source = req.get("chapter_source")
    if source is None:
        source = "xml" if req.get("chapter") else "none" if req.get("no_chapters") else None
    if source not in {"xml", "embedded", "none"}:
        raise ValueError("Choose a chapter source or select No chapters.")
    if source == "xml" and not req.get("chapter"):
        raise ValueError("Select a chapter XML file.")
    req = dict(req, chapter_source=source, chapter=req.get("chapter") if source == "xml" else "")
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_read = kernel.CreateFileW
    open_read.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_read.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    with contextlib.ExitStack() as locks:
        paths = {Path(req[k]).resolve(strict=True) for k in ("video", "audio", "snapshot", "chapter") if req.get(k)}
        for p in paths:
            handle = open_read(windows_path(str(p)), 0x80000000, 1, None, 3, 0, None)
            if handle == wintypes.HANDLE(-1).value:
                raise OSError(f"Could not open {p} for reading while denying writes: {ctypes.WinError(ctypes.get_last_error())}")
            locks.callback(kernel.CloseHandle, handle)
        return mux_locked(req, tools)


def mux_locked(req, tools):
    video, audio, vi, ai = inspect_media(req, tools)
    if req["stamp"] != stamps([video, audio]):
        raise ValueError("The input files changed after track selection. Reopen Muxing.")
    v = next(t for t in tracks(vi, "video") if t["id"] == req["video_id"])
    a = next(t for t in tracks(ai, "audio") if t["id"] == req["audio_id"])
    for field in ("audio_lang", "sub_lang"):
        if not langcodes.tag_is_valid(req[field]):
            raise ValueError("Invalid language code: " + req[field])
        req[field] = langcodes.standardize_tag(req[field])
    episode, series = req["episode"].strip(), req["series"].strip()
    credit = req["credit"].strip()
    if episode and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", episode):
        raise ValueError("Enter an episode number or leave it blank for a film.")
    if not series or any(c in series + credit for c in "\r\n"):
        raise ValueError("Check the title and credit.")
    title = f"{series} - {engine.padded(episode)}" if episode else series
    group = req["group"].strip()
    if not group:
        raise ValueError("Enter a release group.")
    if re.search(r'[<>:"/\\|?*\[\]\x00-\x1f]', group):
        raise ValueError('Remove control characters and any of [ ] < > : " / \\ | ? * from the release group.')
    req["group"] = group
    chapter = Path(req["chapter"]).resolve(strict=True) if req["chapter"] else None
    if chapter:
        engine.chapter_tree(chapter, vi["container"]["properties"].get("duration"))
    elif req["chapter_source"] == "embedded" and not has_embedded_chapters(vi):
        raise ValueError("The selected video contains no Matroska chapters.")
    sources = list(dict.fromkeys([video, audio] + ([chapter] if chapter else [])))
    output = Path(req["output"]).resolve()
    output.mkdir(exist_ok=True, parents=True)
    if shutil.disk_usage(output).free < sum(p.stat().st_size for p in set((video, audio))) + 64 * 1024**2:
        raise ValueError("There is not enough space for the temporary MKV.")
    with tempfile.TemporaryDirectory(prefix=".auto-mux-", dir=output) as tmp:
        cancelled()
        stage = Path(tmp)
        prepared, pending = stage / "release.ass", stage / "pending.mkv"
        prepare(Path(req["snapshot"]), prepared, title, credit)
        embedded = embedded_fonts(video, vi, stage / "video-fonts", tools)
        if audio != video:
            embedded += embedded_fonts(audio, ai, stage / "audio-fonts", tools)
        roots = list(dict.fromkeys([video.parent, Path(req.get("script_dir") or video.parent).resolve()]))
        extra = [Path(p.strip()).resolve() for p in req["font_dirs"].split(";") if p.strip()]
        with contextlib.chdir(stage):
            fonts = collect(prepared, roots, extra, embedded, stage / "fonts", req["cache"])
        identity = [engine.hashes(p)["sha256"] for p in [*sources, prepared, *fonts]]
        identity.extend([str(v["id"]), str(a["id"]), req["audio_lang"], req["sub_lang"], group])
        if req["chapter_source"] == "embedded":
            identity.append("embedded-chapters")
        seed = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        fonts = attachment_names(fonts)
        warning = merge(tools, pending, video, audio, v, a, prepared, chapter, fonts, req, seed)
        out = verify(pending, v, a, prepared, chapter, fonts, req, tools, stage)
        sums = engine.hashes(pending)
        destination = output / release_filename(title, req, out[0], out[1], sums["crc32"])
        cancelled()
        if destination in sources:
            raise ValueError("The output path matches an input file.")
        try:
            pending.rename(destination)
        except FileExistsError:
            if engine.hashes(destination) != sums:
                raise ValueError("A different output file already exists with this name.")
        return {"path": str(destination), **sums, "fonts": len(fonts), "warning": warning}


def write_atomic(path: Path, payload: dict):
    encoded = json.dumps(payload, ensure_ascii=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", delete=False, dir=path.parent, prefix="." + path.name, suffix=".tmp") as stream:
            tmp = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main():
    if len(sys.argv) != 4:
        sys.stderr.write("Usage: Automatons.muxing.py <action> <request_json> <result_json>\n")
        return 2
    action, request_file, result_file = sys.argv[1:]
    result = Path(result_file)
    try:
        global engine, cleanup, cancel_path
        req = json.loads(Path(request_file).read_text(encoding="utf-8-sig"))
        cancel_path = req.get("cancel_path")
        legacy = Path(sys.prefix).parent / "kite_mux.py"
        path = Path(req.get("engine") or legacy).resolve(strict=True)
        custom = req.get("custom_engine", path == legacy)
        spec = importlib.util.spec_from_file_location("mux_engine", path)
        engine = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = engine
        if custom:
            sys.path.append(str(path.parent))
        spec.loader.exec_module(engine)
        engine.run = run_tool
        if custom:
            from fansub_assistant import final_cleanup as cleanup
        else:
            cleanup = engine
        tools = dict(req.get("tools") or {})
        for name in ("mkvmerge", "mkvextract", "mpv"):
            if custom and name not in tools:
                tools[name] = engine.find_tool(name)
            if not tools.get(name) or not Path(tools[name]).is_file():
                raise ValueError(f"Missing {name}. Open the Hephaestus installer and select Muxing.")
        req.setdefault("cache", str(Path(os.environ["LOCALAPPDATA"]) / "Kiterow" / "Auto Muxing" / "cache"))
        if action == "check":
            import muxtools
            import font_collector
            data = {"version": engine.VERSION, "tools": tools}
        else:
            data = {"inspect": inspect_project, "mux": run_project}[action](req, tools)
        write_atomic(result, data)
    except Exception as exc:
        write_atomic(result, {"error": str(exc) or type(exc).__name__})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
