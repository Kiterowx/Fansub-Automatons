use crate::Result;
use ring::digest::{Context, SHA256};
use std::{
    ffi::OsString,
    fs::File,
    io::{Read, Write},
    os::windows::{ffi::OsStringExt, process::CommandExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
};
use windows_sys::Win32::System::SystemInformation::GetSystemDirectoryW;

pub(super) fn extract(
    reader: &mut dyn Read,
    file: &mut File,
    work: &Path,
    member: &str,
    archive_size: u64,
    archive_sha256: &str,
    output_size: u64,
) -> Result<()> {
    if member != "scxvid.exe" || archive_size > 16 << 20 {
        return Err("Unsupported external archive.".into());
    }
    let directory = tempfile::tempdir_in(work)?;
    let path = directory.path().join("keyframes.7z");
    let mut archive = File::create(&path)?;
    let mut hash = Context::new(&SHA256);
    let mut copied = 0;
    let mut buffer = [0; 32 * 1024];
    loop {
        let count = reader.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        copied += count as u64;
        if copied > archive_size {
            return Err("Unexpected archive length.".into());
        }
        hash.update(&buffer[..count]);
        archive.write_all(&buffer[..count])?;
    }
    drop(archive);
    if copied != archive_size
        || !hex::encode(hash.finish().as_ref()).eq_ignore_ascii_case(archive_sha256)
    {
        return Err("The keyframe utility archive did not match the release.".into());
    }
    let mut wide = [0u16; 32768];
    let len = unsafe { GetSystemDirectoryW(wide.as_mut_ptr(), wide.len() as u32) } as usize;
    if len == 0 || len >= wide.len() {
        return Err("Windows system directory is unavailable.".into());
    }
    let tar = PathBuf::from(OsString::from_wide(&wide[..len])).join("tar.exe");
    let mut child = Command::new(tar)
        .creation_flags(0x08000000)
        .arg("-xOf")
        .arg(path)
        .arg(member)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let result = crate::copy_limited(child.stdout.take().unwrap(), file, output_size);
    let interrupted = result.is_err() && child.try_wait()?.is_none();
    if interrupted {
        let _ = child.kill();
    }
    let status = child.wait()?;
    if !interrupted && !status.success() {
        return Err("Windows could not extract the keyframe utility.".into());
    }
    result?;
    Ok(())
}
