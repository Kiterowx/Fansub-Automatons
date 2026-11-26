use crate::{Asset, Result, copy_limited, load_object, release_id, verify};
use flate2::read::DeflateDecoder;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::{self, BufReader, Read},
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};
use tempfile::NamedTempFile;

pub fn pack_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() < 96
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

pub fn valid_url(url: &str) -> bool {
    if url.bytes().any(|b| b <= 32 || b >= 127) || url.contains(['\\', '#', '@']) {
        return false;
    }
    if let Some(tail) = url.strip_prefix("https://") {
        return tail
            .split_once('/')
            .is_some_and(|(server, path)| !server.is_empty() && !path.is_empty());
    }
    url.strip_prefix("http://127.0.0.1:")
        .and_then(|tail| tail.split_once('/'))
        .is_some_and(|(port, path)| port.parse::<u16>().is_ok() && !path.is_empty())
}

fn fetch(url: &str, receive: impl FnOnce(&mut dyn Read) -> Result<()>) -> Result<()> {
    let mut path = [0u16; 32768];
    let n = unsafe {
        windows_sys::Win32::System::SystemInformation::GetSystemDirectoryW(
            path.as_mut_ptr(),
            path.len() as u32,
        )
    } as usize;
    if n == 0 || n >= path.len() {
        return Err("Windows system directory is unavailable.".into());
    }
    let curl = PathBuf::from(String::from_utf16(&path[..n])?).join("curl.exe");
    let mut child = Command::new(curl)
        .creation_flags(0x08000000)
        .args([
            "--disable",
            "--globoff",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--proto",
            if url.starts_with("https:") {
                "=https"
            } else {
                "=http"
            },
            "--proto-redir",
            "=https",
            "--connect-timeout",
            "25",
            "--speed-limit",
            "1",
            "--speed-time",
            "90",
            "--",
            url,
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut body = BufReader::with_capacity(
        128 * 1024,
        child.stdout.take().ok_or("Missing download stream.")?,
    );
    let result = receive(&mut body).and_then(|()| {
        if body.read(&mut [0u8; 1])? != 0 {
            return Err("Unexpected data after the release resource.".into());
        }
        Ok(())
    });
    drop(body);
    let interrupted = result.is_err() && child.try_wait()?.is_none();
    if interrupted {
        let _ = child.kill();
    }
    let status = child.wait()?;
    if !interrupted && !status.success() {
        return Err(format!("Download failed ({status}).").into());
    }
    result?;
    Ok(())
}

fn save(cache: &Path, work: &Path, a: &Asset, write: impl FnOnce(&mut File) -> Result<()>) -> Result<()> {
    let mut temp = NamedTempFile::new_in(work)?;
    write(temp.as_file_mut())?;
    if !verify(temp.path(), a)? {
        return Err(format!("Checksum mismatch: {}", a.path).into());
    }
    temp.as_file().sync_all()?;
    temp.persist(cache.join(&a.hash))?;
    Ok(())
}

pub(super) struct Existing {
    home: PathBuf,
    release: Option<PathBuf>,
    models: Vec<PathBuf>,
}

impl Existing {
    pub fn new(home: &Path, profile: &Path, previous: &serde_json::Value) -> Self {
        let mut models = vec![home.join("models/audio")];
        for name in ["config/kite.Automatons.json", "config/kite.Olympus.json"] {
            if let Ok(v) = load_object(&profile.join(name)) {
                if let Some(p) = v["separator_models"].as_str() {
                    models.push(p.into());
                }
                if let Some(p) = v["separator"].as_str() {
                    models.push(Path::new(p).join("models"));
                }
            }
        }
        if let Ok(v) = load_object(&home.join("olympus.json"))
            && let Some(paths) = v["audio_models"].as_object()
        {
            models.extend(paths.values().filter_map(|v| v.as_str()).map(PathBuf::from));
        }
        Self {
            home: home.into(),
            release: release_id(previous).map(|id| home.join("releases").join(id)),
            models,
        }
    }

    pub fn candidates(&self, a: &Asset) -> Vec<PathBuf> {
        let mut paths = vec![self.home.join(&a.path)];
        if let Some(release) = &self.release {
            paths.push(release.join(&a.path));
        }
        if let Some(name) = a.path.strip_prefix("models/")
            && let Some(dir) = std::env::var_os("KITE_AUTOMASK_MODEL_DIR")
        {
            paths.push(PathBuf::from(dir).join(name));
        }
        if let Some(tail) = a.path.strip_prefix("providers/separator/models/") {
            let old = match tail {
                "fast/mdx-net.onnx" => "fast/UVR-MDX-NET-Inst_HQ_5.onnx",
                "quality/bs-roformer.ckpt" => "quality/model_bs_roformer_ep_317_sdr_12.9755.ckpt",
                "quality/bs-roformer.yaml" => "quality/model_bs_roformer_ep_317_sdr_12.9755.yaml",
                _ => tail,
            };
            let managed = self.home.join("providers/separator/models");
            for root in self.models.iter().chain([&managed]) {
                for relative in [tail, old] {
                    paths.push(root.join(relative));
                    if let Some(name) = Path::new(relative).file_name() {
                        paths.push(root.join(name));
                    }
                }
            }
            if let Some(release) = &self.release {
                paths.push(release.join("providers/separator/models").join(old));
            }
        }
        paths
    }

    pub fn restore(&self, cache: &Path, work: &Path, a: &Asset) -> Result<bool> {
        if verify(&cache.join(&a.hash), a)? {
            return Ok(true);
        }
        for p in self.candidates(a) {
            if verify(&p, a)? {
                if a.path.starts_with("providers/separator/models/")
                    && crate::legacy_assets::ordinary(&self.home, &p)?
                    && std::fs::hard_link(&p, cache.join(&a.hash)).is_ok()
                {
                    let linked = cache.join(&a.hash);
                    if verify(&linked, a)? {
                        return Ok(true);
                    }
                    std::fs::remove_file(linked)?;
                    continue;
                }
                save(cache, work, a, |f| copy_limited(File::open(&p)?, f, a.size))?;
                return Ok(true);
            }
        }
        Ok(false)
    }
}

pub(super) fn receive(
    packs: &BTreeMap<String, String>,
    all: &[Asset],
    selected: &[&Asset],
    missing: &mut BTreeSet<String>,
    cache: &Path,
    work: &Path,
) -> Result<()> {
    let groups: BTreeSet<_> = selected
        .iter()
        .filter(|f| missing.contains(&f.hash))
        .filter_map(|a| a.pack.as_deref())
        .collect();
    for group in groups {
        let entries: Vec<_> = all
            .iter()
            .filter(|f| f.pack.as_deref() == Some(group))
            .collect();
        if !entries.iter().any(|a| missing.contains(&a.hash)) {
            continue;
        }
        fetch(&packs[group], |stream| {
            for a in &entries {
                let mut segment = (&mut *stream).take(a.packed);
                if missing.contains(&a.hash) {
                    save(cache, work, a, |file| {
                        copy_limited(DeflateDecoder::new(&mut segment), file, a.size)
                    })?;
                    missing.remove(&a.hash);
                }
                io::copy(&mut segment, &mut io::sink())?;
                if segment.limit() != 0 {
                    return Err("Incomplete release archive.".into());
                }
            }
            Ok(())
        })
        .map_err(|e| format!("Could not install {group}: {e}"))?;
    }
    for a in selected {
        if let Some(url) = &a.url
            && missing.contains(&a.hash)
        {
            save(cache, work, a, |file| {
                fetch(url, |stream| {
                    if let Some(member) = &a.member {
                        crate::member::extract(
                            stream,
                            file,
                            work,
                            member,
                            a.archive_size,
                            &a.archive_sha256,
                            a.size,
                        )
                    } else {
                        copy_limited(stream, file, a.size)
                    }
                })
            })
            .map_err(|e| format!("Could not install {}: {e}", a.path))?;
            missing.remove(&a.hash);
        }
    }
    Ok(())
}
