use super::{Chapters, Request, Track, has_chapters, identify, package_request};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    ffi::OsStr,
    fs::{File, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
};

#[derive(Clone)]
pub struct Row {
    pub source: PathBuf,
    pub source_label: String,
    pub id: u64,
    pub kind: String,
    pub codec: String,
    pub name: String,
    pub language: String,
    pub default: bool,
    pub forced: bool,
    pub hearing_impaired: bool,
    pub selected: bool,
}

#[derive(Clone)]
pub struct Composer {
    pub rows: Vec<Row>,
    pub output: PathBuf,
    pub chapters: Option<Chapters>,
    pub chapter_sources: Vec<PathBuf>,
    pub font_dirs: Vec<PathBuf>,
    pub attachments: Vec<PathBuf>,
    leases: Vec<std::sync::Arc<File>>,
}

impl Composer {
    pub fn add_source(&mut self, source: &Path) -> Result<(), String> {
        let path = source
            .canonicalize()
            .map_err(|e| format!("{}: {e}", source.display()))?;
        if self.rows.iter().any(|r| r.source == path) {
            return Ok(());
        }
        let lease = super::lock_input(&path)?;
        let info = identify(&path)?;
        self.leases.push(std::sync::Arc::new(lease));
        let label = path.file_name().unwrap_or_default().to_string_lossy();
        for t in info["tracks"].as_array().unwrap() {
            let kind = t["type"].as_str().unwrap_or("");
            if !matches!(kind, "video" | "audio" | "subtitles") {
                continue;
            }
            let p = &t["properties"];
            self.rows.push(Row {
                source: path.clone(),
                source_label: label.to_string(),
                id: t["id"].as_u64().ok_or("Missing track ID")?,
                kind: kind.into(),
                codec: t["codec"].as_str().unwrap_or("").into(),
                name: p["track_name"].as_str().unwrap_or("").into(),
                language: p["language_ietf"]
                    .as_str()
                    .or_else(|| p["language"].as_str())
                    .unwrap_or("und")
                    .into(),
                selected: true,
                default: p["default_track"].as_bool().unwrap_or(true),
                forced: p["forced_track"].as_bool().unwrap_or(false),
                hearing_impaired: p["flag_hearing_impaired"].as_bool().unwrap_or(false),
            });
        }
        if has_chapters(&info) {
            self.chapter_sources.push(path);
        }
        Ok(())
    }
}

#[derive(Deserialize)]
struct Input {
    video: PathBuf,
    audio: PathBuf,
    snapshot: PathBuf,
    script_name: String,
    script_path: Option<PathBuf>,
}

fn compose(
    input: Input,
    edit: impl FnOnce(Composer) -> Result<Option<Composer>, String>,
) -> Result<Value, String> {
    let video = input.video.canonicalize().map_err(|e| e.to_string())?;
    let audio = input.audio.canonicalize().map_err(|e| e.to_string())?;
    let snapshot = input.snapshot.canonicalize().map_err(|e| e.to_string())?;
    let stem = video
        .file_stem()
        .ok_or("Missing video filename")?
        .to_string_lossy();
    let mut project = Composer {
        rows: Vec::new(),
        output: video.with_file_name(format!("{stem} - mux.mkv")),
        chapters: None,
        chapter_sources: Vec::new(),
        font_dirs: Vec::new(),
        attachments: Vec::new(),
        leases: Vec::new(),
    };
    for source in [&video, &audio, &snapshot] {
        project.add_source(source)?;
    }
    for row in &mut project.rows {
        row.selected = (row.source == video && row.kind == "video")
            || (row.source == audio && row.kind == "audio")
            || row.source == snapshot;
        if row.source == snapshot {
            row.source_label = if input.script_name.is_empty() {
                "Current ASS".into()
            } else {
                format!("Current ASS · {}", input.script_name)
            };
            row.language = "und".into();
        }
    }
    if project.chapter_sources.contains(&video) {
        project.chapters = Some(Chapters::Source(video));
    }
    let Some(project) = edit(project)? else {
        return Ok(Value::Null);
    };
    let tracks = project
        .rows
        .into_iter()
        .filter(|r| r.selected)
        .map(|r| Track {
            source: r.source,
            id: r.id,
            language: (!r.language.trim().is_empty()).then(|| r.language.trim().to_owned()),
            name: Some(r.name),
            default: Some(r.default),
            forced: Some(r.forced),
            hearing_impaired: Some(r.hearing_impaired),
        })
        .collect();
    let warning = package_request(
        Request {
            tracks,
            chapters: project.chapters,
            fonts: Vec::new(),
            attachments: project.attachments,
            font_dirs: project.font_dirs,
            system_fonts: Some(true),
        },
        Path::new("."),
        &project.output,
        input
            .script_path
            .as_deref()
            .filter(|path| super::is_ass(path))
            .map(|path| (snapshot.as_path(), path)),
    )?;
    Ok(json!({"path":project.output,"warning":warning}))
}

#[cfg(windows)]
thread_local! { static ACTIVE_PIPE: std::cell::Cell<usize> = const { std::cell::Cell::new(0) }; }

pub(super) fn check_cancel() -> Result<(), String> {
    #[cfg(windows)]
    {
        use std::ptr::null_mut;
        use windows_sys::Win32::System::Pipes::PeekNamedPipe;
        let handle = ACTIVE_PIPE.get();
        if handle != 0
            && unsafe {
                PeekNamedPipe(
                    handle as _,
                    null_mut(),
                    0,
                    null_mut(),
                    null_mut(),
                    null_mut(),
                )
            } == 0
        {
            return Err("Muxing cancelled.".into());
        }
    }
    Ok(())
}

#[cfg(windows)]
pub(super) fn child_job(
    child: &std::process::Child,
) -> Result<std::os::windows::io::OwnedHandle, String> {
    use std::{
        mem::size_of,
        os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
        ptr::null,
    };
    use windows_sys::Win32::System::JobObjects::*;
    let job = unsafe { CreateJobObjectW(null(), null()) };
    if job.is_null() {
        return Err(std::io::Error::last_os_error().to_string());
    }
    let handle = unsafe { OwnedHandle::from_raw_handle(job) };
    let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if unsafe {
        SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
    } == 0
        || unsafe { AssignProcessToJobObject(job, child.as_raw_handle()) } == 0
    {
        return Err(std::io::Error::last_os_error().to_string());
    }
    Ok(handle)
}

pub fn session(
    path: &OsStr,
    edit: impl FnOnce(Composer) -> Result<Option<Composer>, String>,
) -> Result<(), String> {
    if !path
        .to_str()
        .and_then(|s| s.strip_prefix(r"\\.\pipe\hephaestus-"))
        .is_some_and(|token| token.len() == 32 && token.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err("Invalid muxing session name.".into());
    }
    let mut stream = OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)
        .map_err(|e| e.to_string())?;
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        ACTIVE_PIPE.set(stream.as_raw_handle() as usize);
    }
    let response = read_input(&stream).and_then(|input| compose(input, edit));
    #[cfg(windows)]
    ACTIVE_PIPE.set(0);
    match response {
        Ok(value) => stream
            .write_all(value.to_string().as_bytes())
            .map_err(|e| e.to_string()),
        Err(message) => {
            let _ = stream.write_all(message.as_bytes());
            Err(message)
        }
    }
}

fn read_input(stream: &File) -> Result<Input, String> {
    let mut data = Vec::new();
    BufReader::new(stream)
        .take(1024 * 1024)
        .read_until(b'\n', &mut data)
        .map_err(|e| e.to_string())?;
    if !data.ends_with(b"\n") {
        return Err("Incomplete mux request".into());
    }
    serde_json::from_slice(&data).map_err(|e| e.to_string())
}
