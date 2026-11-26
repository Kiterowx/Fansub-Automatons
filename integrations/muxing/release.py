from __future__ import annotations

import hashlib
import re
import subprocess
import tomllib
import unicodedata
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

GROUPS = {}
VERSION = "1.0.0"

PROPERTY_FIELDS = (
    "Title",
    "Original Script",
    "Original Translation",
    "Original Editing",
    "Original Timing",
    "Synch Point",
    "Script Updated By",
    "Update Details",
)


PROPERTY_NAMES = {name.casefold(): name for name in PROPERTY_FIELDS}


class SubtitleError(ValueError):
    pass


@dataclass
class CleanupStats:
    styles: int = 0


@dataclass(frozen=True)
class Style:
    name: str
    font: str
    weight: int
    italic: bool


def norm(value: str) -> str:
    value = unicodedata.normalize("NFKC", value.replace("\x00", "")).strip()
    if value.startswith("@"):
        value = value[1:]
    return " ".join(value.split()).casefold()


def style_name(value: str) -> str:
    name = value.strip().lstrip("*")
    return "Default" if name.lower() == "default" else name


def section_name(line: str) -> str | None:
    match = re.fullmatch(r"\s*\[([^]]+)]\s*", line)
    return norm(match.group(1)) if match else None


def pair(line: str) -> tuple[str, str] | None:
    if ":" not in line:
        return None
    key, value = line.split(":", 1)
    return key.strip(), value.lstrip(" \t")


def section_ranges(lines: list[str]) -> dict[str, tuple[int, int]]:
    starts: list[tuple[str, int]] = []
    for index, line in enumerate(lines):
        name = section_name(line)
        if name is not None:
            starts.append((name, index))
    result: dict[str, tuple[int, int]] = {}
    for position, (name, start) in enumerate(starts):
        end = starts[position + 1][1] if position + 1 < len(starts) else len(lines)
        if name in result:
            raise SubtitleError(f"Duplicate section [{name}].")
        result[name] = (start, end)
    return result


def parse_format(value: str) -> list[str]:
    return [norm(item).replace(" ", "") for item in value.split(",")]


def split_record(value: str, order: list[str], description: str) -> list[str]:
    parts = value.split(",", len(order) - 1)
    if len(parts) != len(order):
        raise SubtitleError(f"Invalid {description} record: {value}")
    return parts


def visible_blank(text: str) -> bool:
    visible = re.sub(r"\{[^}]*}", "", text)
    visible = re.sub(r"\\[Nnh]", "", visible)
    return not re.sub(r"\s+", "", visible)


def read_properties(text: str) -> dict[str, str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    bounds = section_ranges(lines).get(norm("Script Info"))
    values = {name: "" for name in PROPERTY_FIELDS}
    seen: set[str] = set()
    if not bounds:
        return values
    for line in lines[bounds[0] + 1 : bounds[1]]:
        item = pair(line)
        if not item:
            continue
        canonical = PROPERTY_NAMES.get(item[0].casefold())
        if canonical and canonical not in seen:
            values[canonical] = item[1]
            seen.add(canonical)
    return values


def title_with_episode(title: str, episode: int) -> str:
    base = title.strip()
    if not base:
        raise SubtitleError("Enter a title before adding an episode number.")
    base = re.sub(r"\s+-\s+\d+$", "", base).strip()
    return f"{base} - {episode:02d}"


def parse_styles(
    lines: list[str],
) -> tuple[dict[str, Style], list[str], tuple[int, int]]:
    bounds = section_ranges(lines).get(norm("V4+ Styles"))
    if not bounds:
        raise SubtitleError("Missing [V4+ Styles] section.")
    order: list[str] | None = None
    styles: dict[str, Style] = {}
    for line in lines[bounds[0] + 1 : bounds[1]]:
        item = pair(line)
        if not item:
            continue
        key, value = item
        if key.casefold() == "format":
            order = parse_format(value)
        elif key.casefold() == "style" and order:
            parts = split_record(value, order, "Style")
            values = dict(zip(order, (item.strip() for item in parts), strict=True))
            required = {"name", "fontname", "bold", "italic"}
            if not required.issubset(values):
                raise SubtitleError(
                    "The style format must contain Name, Fontname, Bold and Italic."
                )
            try:
                bold = int(float(values["bold"] or "0"))
                italic = int(float(values["italic"] or "0")) != 0
            except ValueError as exc:
                raise SubtitleError(f"Invalid style: {line}") from exc
            weight = bold if bold >= 100 else (700 if bold else 400)
            style = Style(values["name"], values["fontname"], weight, italic)
            styles[style.name.lstrip("*")] = style
    if not order or not styles:
        raise SubtitleError("The subtitle file contains no valid styles.")
    return styles, order, bounds


def dialogue_records(lines: list[str]) -> list[dict[str, str]]:
    bounds = section_ranges(lines).get(norm("Events"))
    if not bounds:
        raise SubtitleError("Missing [Events] section.")
    order: list[str] | None = None
    records: list[dict[str, str]] = []
    for line in lines[bounds[0] + 1 : bounds[1]]:
        item = pair(line)
        if not item:
            continue
        key, value = item
        if key.casefold() == "format":
            order = parse_format(value)
        elif key.casefold() == "dialogue":
            if order is None:
                raise SubtitleError("A dialogue row precedes the [Events] format.")
            parts = split_record(value, order, "Dialogue")
            records.append(dict(zip(order, parts, strict=True)))
    return records


def reset_styles(text: str) -> set[str]:
    return {
        match.group(1).strip()
        for block in re.finditer(r"\{([^{}]*)\}", text)
        for match in re.finditer(r"\\r([^\\})]+)", block.group(1))
        if match.group(1).strip()
    }


def delete_unused_styles(lines: list[str], stats: CleanupStats) -> list[str]:
    styles, order, bounds = parse_styles(lines)
    records = dialogue_records(lines)
    used = {style_name(record.get("style", "")) for record in records}
    for record in records:
        used.update(reset_styles(record.get("text", "")))
    missing = sorted(name for name in used if name and name not in styles)
    if missing:
        raise SubtitleError(
            "Events reference missing styles: " + ", ".join(missing)
        )
    try:
        name_index = order.index("name")
    except ValueError as exc:
        raise SubtitleError("The style format must contain Name.") from exc
    body: list[str] = []
    for line in lines[bounds[0] + 1 : bounds[1]]:
        item = pair(line)
        if not item or item[0].casefold() != "style":
            body.append(line)
            continue
        parts = split_record(item[1], order, "Style")
        if parts[name_index].strip().lstrip("*") in used:
            body.append(line)
        else:
            stats.styles += 1
    return lines[: bounds[0] + 1] + body + lines[bounds[1] :]


def validate_ass(text: str, values: dict[str, str], episode: int, add_ep: bool) -> None:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ranges = section_ranges(lines)
    for forbidden in ("Aegisub Project Garbage", "Aegisub Extradata"):
        if norm(forbidden) in ranges:
            raise SubtitleError(f"Unexpected [{forbidden}] section in output.")
    actual = read_properties(text)
    expected = dict(values)
    if add_ep:
        expected["Title"] = title_with_episode(expected["Title"], episode)
    for name in PROPERTY_FIELDS:
        if actual[name] != expected.get(name, ""):
            raise SubtitleError(f"Output property differs from the requested value: {name}")
    styles, _, _ = parse_styles(lines)
    for record in dialogue_records(lines):
        references = {style_name(record.get("style", ""))}
        references.update(reset_styles(record.get("text", "")))
        missing = sorted(name for name in references if name and name not in styles)
        if missing:
            raise SubtitleError(
                "Missing styles in output: " + ", ".join(missing)
            )


SONG = re.compile(
    r"^(op|opening|opening theme|オープニング|ed|ending|ending theme|エンディング)(?:[ ._-]*(\d+))?(?:[ ._-]+(?:romaji|romanji|ro|lyrics|karaoke|kfx|tl|translation))?$",
    re.I,
)


SIGNAL = re.compile(
    r"(?i)(?:_retimes(?:_(?:30|40|50|vad|flux|spectrum))?|_envelope|_keyframes|\.waveform)$"
)


SEASON = re.compile(
    r"(?i)(?<!\w)(?:s|t|season|temporada)\s*0*(\d+)\s*[-_. ]*e(?:p(?:isode|isodio)?)?\s*0*(\d+(?:\.\d+)?)(?:v\d+)?(?!\d)"
)


TAGGED = re.compile(
    r"(?i)(?<!\w)(?:ep(?:isode|isodio)?|cap(?:itulo)?|chapter|ch|e)\s*[#.:_ -]*0*(\d+(?:\.\d+)?)(?:v\d+)?(?!\w)"
)


def normalized(value: str) -> str:
    return (
        "".join(
            c
            for c in unicodedata.normalize("NFKD", value)
            if not unicodedata.combining(c)
        )
        .casefold()
        .strip()
    )


def song_kind(value: str) -> str | None:
    match = SONG.fullmatch(normalized(value).strip("{} "))
    if not match:
        return None
    kind = (
        "op" if match[1] in {"op", "opening", "opening theme", "オープニング"} else "ed"
    )
    return kind + (str(int(match[2])) if match[2] else "")


def number(value: str) -> str:
    integer, dot, fraction = value.partition(".")
    return str(int(integer)) + (
        (dot + fraction.rstrip("0")) if fraction.rstrip("0") else ""
    )


def component_identity(value: str) -> tuple[str | None, str | None, str]:
    value = normalized(value)
    if song_kind(value):
        return None, None, "song-name"
    value = re.sub(r"\[\s*(?:[0-9a-f]{8}|16x9|4x3)\s*\]", " ", value)
    value = SIGNAL.sub("", value)
    value = re.sub(r"(?i)^vocals_|_vocals$", "", value)
    value = re.sub(r"(?i)[ ._-]*(?:chapters?|track\d+|attachments?)$", "", value)
    value = value.replace("_", " ")
    match = SEASON.search(value) or re.search(
        r"(?<!\d)(\d{1,2})x(\d+(?:\.\d+)?)(?!\d)", value
    )
    if match:
        return number(match[2]), number(match[1]), "season-episode"
    matches = {number(m[1]) for m in TAGGED.finditer(value)}
    if len(matches) == 1:
        return matches.pop(), None, "episode-label"
    if len(matches) > 1:
        return None, None, "ambiguous"
    if re.fullmatch(r"\d+(?:\.\d+)?(?:v\d+)?", value):
        return number(re.sub(r"v\d+$", "", value)), None, "numbered"
    match = re.search(r"(?:^|\s)[-–—]\s*(\d+(?:\.\d+)?)(?:v\d+)?(?=\s|[\[(]|$)", value)
    if match:
        return number(match[1]), None, "scene-episode"
    clean = re.sub(r"\[[^]]*\]|\([^)]*\)", " ", value)
    clean = re.sub(r"\b(?:19|20)\d{2}[-_.]\d{1,2}[-_.]\d{1,2}\b", " ", clean)
    candidates = []
    for m in re.finditer(r"(?<![\w.])(\d{1,4})(?:v\d+)?(?![\w.])", clean):
        n = int(m[1])
        before, after = clean[: m.start()], clean[m.end() :]
        if n in {360, 480, 576, 720, 1080, 1440, 2160, 4320} or 1900 <= n <= 2099:
            continue
        if re.search(
            r"(?:track|audio|video|pista|crc|season|temporada|s|h|x)[ ._-]*$", before
        ):
            continue
        if re.match(r"[ ._-]*(?:bit|fps|hz|khz|channels?|ch)\b", after):
            continue
        candidates.append(str(n))
    candidates = list(dict.fromkeys(candidates))
    return (
        (candidates[0], None, "filename")
        if len(candidates) == 1
        else (None, None, "ambiguous" if candidates else "unknown")
    )


def identify(path: Path, root: Path | None = None) -> dict:
    episode, season, evidence = component_identity(path.stem)
    if episode is None and evidence not in {"ambiguous", "song-name"} and root:
        for parent in path.parents:
            if parent == root or root not in parent.parents:
                break
            episode, season, evidence = component_identity(parent.name)
            if episode is not None or evidence == "ambiguous":
                evidence = "folder:" + parent.name + ":" + evidence
                break
    if season is None and root:
        for parent in path.parents:
            if parent != root and root not in parent.parents:
                break
            m = re.fullmatch(r"(?i)(?:season|temporada|s|t)[ ._-]*(\d+)", parent.name)
            if m:
                season = number(m[1])
                break
    return {"episode": episode, "season": season, "evidence": evidence}


def _probe_ass(samples: Sequence[dict[str, Any]]) -> str:
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 640",
        "PlayResY: 360",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,"
        "BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,"
        "BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
    ]
    for i, sample in enumerate(samples):
        lines.append(
            f"Style: Probe{i},{sample['family']},16,&H00FFFFFF,&H00FFFFFF,"
            "&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
        )
    lines += [
        "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    for i, sample in enumerate(samples):
        chars = "".join(chr(cp) for cp in sample["codepoints"] if chr(cp) not in "{}\\")
        lines.append(
            f"Dialogue: 0,0:00:00.00,9:59:59.00,Probe{i},,0,0,0,,"
            f"{{\\pos(0,0)\\q2\\b{sample['bold']}\\i{int(sample['italic'])}}}{chars}"
        )
    return "\n".join(lines) + "\n"


FONT_EXTS = {".ttf", ".otf", ".ttc", ".otc"}


RENDER_KEYS = {
    "scripttype", "collisions", "playresx", "playresy", "layoutresx", "layoutresy",
    "timer", "wrapstyle", "scaledborderandshadow", "ycbcr matrix", "kerning",
}


VIDEO_CODECS = {
    "V_MPEG4/ISO/AVC": "H.264", "V_MPEGH/ISO/HEVC": "HEVC", "V_AV1": "AV1",
    "V_VP9": "VP9", "V_VP8": "VP8", "V_MPEG2": "MPEG2", "V_MPEG1": "MPEG1",
    "V_MPEG4/ISO/ASP": "MPEG4", "V_MPEG4/ISO/SP": "MPEG4",
}


AUDIO_CODECS = {
    "A_OPUS": "OPUS", "A_AAC": "AAC", "A_FLAC": "FLAC", "A_AC3": "AC3",
    "A_EAC3": "EAC3", "A_DTS": "DTS", "A_TRUEHD": "TrueHD", "A_VORBIS": "Vorbis",
    "A_ALAC": "ALAC", "A_MPEG/L3": "MP3", "A_MPEG/L2": "MP2",
}


class MuxError(RuntimeError):
    pass


def run(args, state, *, timeout=120, accepted=(0,)):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, encoding="utf-8",
                            errors="replace", timeout=timeout)
    if result.returncode not in accepted:
        raise MuxError((result.stderr or result.stdout).strip() or f"{args[0]} failed.")
    return result.stdout


def hashes(path: Path):
    sha, crc = hashlib.sha256(), 0
    before = path.stat()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            sha.update(chunk)
            crc = zlib.crc32(chunk, crc)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise MuxError(f"The file changed while being read: {path}")
    return {"sha256": sha.hexdigest(), "crc32": f"{crc & 0xffffffff:08X}", "size": after.st_size}


def padded(episode: str):
    integer, dot, fraction = episode.partition(".")
    return f"{int(integer):02d}" + (dot + fraction if dot else "")


def safe_name(value: str):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip().rstrip(". ")
    if not value:
        raise MuxError("Enter an output filename.")
    return value


def chapter_tree(path: Path, duration_ns=None):
    text = path.read_text(encoding="utf-8-sig")
    if "<!ENTITY" in text.upper():
        raise MuxError("The chapter XML contains unsupported entities.")
    root = ET.fromstring(text)
    if root.tag != "Chapters" or not root.findall(".//ChapterAtom"):
        raise MuxError(f"{path.name} contains no Matroska chapters.")
    if root.findall(".//ChapterSegmentUID") or root.findall(".//ChapterTrack"):
        raise MuxError("The chapters reference external segments or tracks.")
    if any((e.text or "").strip() == "1" for e in root.findall(".//EditionFlagOrdered")):
        raise MuxError("The chapter file contains an ordered edition.")
    for atom in root.findall(".//ChapterAtom"):
        start = atom.findtext("ChapterTimeStart", "")
        ns = chapter_time(start)
        if duration_ns and ns >= duration_ns:
            raise MuxError(f"Chapter starts outside the video: {start}")
        end = atom.findtext("ChapterTimeEnd")
        if end and (chapter_time(end) < ns or (duration_ns and chapter_time(end) > duration_ns + 1_000_000)):
            raise MuxError(f"Invalid chapter end: {end}")
    return root


def chapter_time(value):
    if value is None:
        return None
    match = re.fullmatch(r"(\d+):(\d{2}):(\d{2})(?:\.(\d{1,9}))?", value.strip())
    if not match or int(match[2]) >= 60 or int(match[3]) >= 60:
        raise MuxError(f"Invalid chapter time: {value}")
    return ((int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3])) * 10**9
            + int((match[4] or "").ljust(9, "0")))


def chapter_signature(root):
    from langcodes import standardize_tag

    def languages(display):
        tags = [tag.strip() for node in display.findall("ChapLanguageIETF") if (tag := node.text)]
        if not tags:
            tags = [tag.strip() for node in display.findall("ChapterLanguage") if (tag := node.text)]
        return sorted(standardize_tag(tag) for tag in tags) or ["en"]

    def atom(node):
        return {"start": chapter_time(node.findtext("ChapterTimeStart")),
                "end": chapter_time(node.findtext("ChapterTimeEnd")),
                "hidden": node.findtext("ChapterFlagHidden", "0"),
                "enabled": node.findtext("ChapterFlagEnabled", "1"),
                "names": [(n.findtext("ChapterString", ""),
                           languages(n),
                           sorted(x.text.strip() for x in n.findall("ChapterCountry") if x.text))
                          for n in node.findall("ChapterDisplay")],
                "children": [atom(n) for n in node.findall("ChapterAtom")]}
    return [{"hidden": e.findtext("EditionFlagHidden", "0"), "default": e.findtext("EditionFlagDefault", "0"),
             "atoms": [atom(a) for a in e.findall("ChapterAtom")]} for e in root.findall("EditionEntry")]


def font_audit(subtitle: Path, paths):
    from font_collector import AssDocument, FontCollection, FontLoader, FontSelectionStrategyLibass
    collection = FontCollection(use_system_font=False, use_generated_fonts=False,
                                additional_fonts=FontLoader.load_additional_fonts(paths, scan_subdirs=True))
    strategy = FontSelectionStrategyLibass()
    report, problems = [], []
    document = AssDocument.from_file(subtitle)
    for style, usage in document.get_used_style(collect_draw_fonts=True).items():
        match = collection.get_used_font_by_style(style, strategy)
        row = {"family": style.fontname, "weight": style.weight, "italic": style.italic,
               "lines": list(usage.ordered_lines), "characters": sorted(usage.characters_used)}
        if match is None:
            row["error"] = "Missing font"
            problems.append(f"Missing font {style.fontname} on lines {row['lines']}")
        else:
            row["file"] = str(match.font_face.font_file.filename)
            row["faux_bold"] = match.need_faux_bold
            row["mismatch_weight"] = match.mismatch_bold
            row["mismatch_italic"] = match.mismatch_italic
            missing = match.font_face.get_missing_glyphs(usage.characters_used)
            row["missing"] = [f"U+{ord(c):04X} {c} ({unicodedata.name(c, 'unnamed')})" for c in sorted(missing)]
            if missing:
                occurrences = [document.subtitle.events[n - 1] for n in usage.ordered_lines
                               if any(c in document.subtitle.events[n - 1].text for c in missing)]
                row["missing_at"] = [{"start": str(e.start), "end": str(e.end), "text": e.text}
                                     for e in occurrences[:8]]
                where = f" at {occurrences[0].start}" if occurrences else ""
                problems.append(f"{style.fontname} is missing glyphs: " + ", ".join(row["missing"]) + where)
        report.append(row)
    return report, problems


def isolated_render(path, report, tools, state, stage):
    samples = [{"family": r["family"], "bold": r["weight"], "italic": r["italic"],
                "codepoints": [ord(c) for c in r["characters"]]} for r in report if r["characters"]]
    if not samples:
        return
    empty = stage / "empty-fonts"
    empty.mkdir()
    probe, frame, log = stage / "probe.ass", stage / "probe.png", stage / "mpv.log"
    probe.write_text(_probe_ass(samples), encoding="utf-8-sig")
    run([tools["mpv"], "--no-config", "--load-scripts=no", "--osc=no", "--sub-font-provider=none",
         f"--sub-fonts-dir={empty}", "--embeddedfonts=yes", "--sub-auto=no", "--sub-ass-override=no",
         "--osd-level=0", "--audio=no", "--start=0", "--frames=1", "--ovc=png", "--of=image2",
         "--ofopts=update=1", f"--o={frame}", f"--log-file={log}", "--msg-level=all=warn,sub=debug",
         f"--sub-file={probe}", "--sid=2", "--", path], state)
    text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    errors = [line for line in text.splitlines() if "/ass]" in line and not ("fontselect:" in line and " -> " in line) and
              any(s in line.lower() for s in ("failed", "not found", "error", "broken", "no usable"))]
    if errors or not frame.is_file() or "fontselect:" not in text:
        raise MuxError("mpv could not render with the attached fonts: " + "\n".join(errors))


def project_font_directories(root: Path) -> tuple[Path, ...]:
    project = root / "fansub.toml"
    if not project.is_file():
        return ()
    with project.open("rb") as stream:
        config = tomllib.load(stream)
    paths = config.get("mux", {}).get("font_dirs", [])
    if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
        raise ValueError("mux.font_dirs must list directory paths.")
    shared = root if config.get("project", {}).get("layout") == "portable" else root / "shared" / "fonts"
    folders = [shared] if shared.is_dir() else []
    return tuple(dict.fromkeys([*folders, *((root / Path(p).expanduser()).resolve() for p in paths)]))
