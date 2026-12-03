#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod session;
mod doctor;

use std::{
    env,
    ffi::OsString,
    fs::{self, File},
    io::{self, Write},
    path::{Path, PathBuf},
    process::ExitCode,
};

use hephaestus_ui::{Device, Settings};
use serde_json::json;

const USAGE: &str =
    "hephaestus configure --home DIRECTORY [--device auto|cpu|cuda|directml] [--separator DIRECTORY] [--separator-models DIRECTORY] [--output PATH]";
const COMMANDS: &str = "hephaestus doctor --home DIRECTORY [--module MODULE]\nhephaestus install --help\nhephaestus mask --help\nhephaestus configure --home DIRECTORY [--device auto|cpu|cuda|directml] [--separator DIRECTORY] [--separator-models DIRECTORY] [--output PATH]\nhephaestus blur --request INPUT --output OUTPUT\nhephaestus drawing --help\nhephaestus motion --help\nhephaestus muxing --help\nhephaestus timing --help\nhephaestus warp --request INPUT --output OUTPUT";

fn reply_pipe(path: &Path) -> Result<Option<File>, String> {
    let name = path.as_os_str().to_string_lossy();
    let Some(suffix) = name.strip_prefix(r"\\.\pipe\") else {
        return Ok(None);
    };
    let token = suffix.strip_prefix("hephaestus-").unwrap_or("");
    if token.len() != 32 || !token.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("Invalid reply pipe name.".into());
    }
    File::options()
        .write(true)
        .open(path)
        .map(Some)
        .map_err(|error| error.to_string())
}

fn configure(args: &[OsString]) -> Result<(), String> {
    let mut home = None;
    let mut separator = None;
    let mut separator_models = None;
    let mut device = None;
    let mut output = None;
    let mut arguments = args.iter();
    while let Some(option) = arguments.next() {
        let value = arguments.next().ok_or(USAGE)?;
        match option.to_str() {
            Some("--home") if home.is_none() && !value.is_empty() => {
                home = Some(PathBuf::from(value));
            }
            Some("--device") if device.is_none() => {
                device = Some(Device::parse(value.to_str().unwrap_or_default()).ok_or(USAGE)?);
            }
            Some("--separator") if separator.is_none() && !value.is_empty() => separator=Some(PathBuf::from(value)),
            Some("--separator-models") if separator_models.is_none() && !value.is_empty() => separator_models=Some(PathBuf::from(value)),
            Some("--output") if output.is_none() && !value.is_empty() => {
                output = Some(PathBuf::from(value))
            }
            _ => return Err(USAGE.into()),
        }
    }
    let pipe = output.as_deref().map(reply_pipe).transpose()?.flatten();
    let home = home.ok_or(USAGE)?;
    let adapter = hephaestus_motion::cuda_device().ok();
    let mut available = vec![Device::Auto, Device::Cpu];
    if adapter.is_some() { available.push(Device::Cuda); }
    if hephaestus_mask::Models::providers(&home).is_ok_and(|p|p.iter().any(|v|v == "DirectML")) {
        available.push(Device::DirectMl);
    }
    let settings = Settings {
        home,
        separator, separator_models,
        device: device.filter(|v|available.contains(v)).unwrap_or(Device::Auto),
        available, adapter,
    };
    let selection = hephaestus_ui::configure(settings)?;
    let result = selection.map(|s| {
        let mut config=json!({"home": s.home, "device": s.device.as_str()});
        if let Some(path)=s.separator {config["separator"]=json!(path);}
        if let Some(path)=s.separator_models {config["separator_models"]=json!(path);}
        config
    });
    let payload = format!("{}\n", json!(result));
    match (pipe, output) {
        (Some(mut pipe), _) => pipe.write_all(payload.as_bytes()),
        (None, Some(path)) => fs::write(path, payload),
        (None, None) => io::stdout().lock().write_all(payload.as_bytes()),
    }
    .map_err(|error| error.to_string())
}

fn run() -> Result<(), String> {
    #[cfg(windows)]
    {
        use windows_sys::Win32::System::LibraryLoader::{
            LOAD_LIBRARY_SEARCH_SYSTEM32, LOAD_LIBRARY_SEARCH_USER_DIRS, SetDefaultDllDirectories,
        };
        if unsafe {
            SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32 | LOAD_LIBRARY_SEARCH_USER_DIRS)
        } == 0
        {
            return Err(io::Error::last_os_error().to_string());
        }
    }
    let args: Vec<_> = env::args_os().skip(1).collect();
    let args = session::authenticate(&args)?;
    match args.split_first() {
        None => {
            let profile = PathBuf::from(env::var_os("APPDATA").ok_or("Aegisub profile location is unavailable.")?).join("Aegisub");
            let home = hephaestus_package::default_home(&profile).map_err(|e| e.to_string())?;
            hephaestus_ui::install::open(hephaestus_ui::install::InstallWindow::Setup {
                home,
                profile,
            })
        }
        Some((cmd, [flag, rest @ ..])) if cmd == "install" && flag == "--progress-window" => {
            hephaestus_ui::install::open(hephaestus_ui::install::InstallWindow::Progress(
                rest.to_vec(),
            ))
        }
        Some((cmd, rest)) if cmd == "install" => hephaestus_package::run(rest),
        Some((cmd, rest)) if cmd == "open-aegisub" => {
            let profile = PathBuf::from(env::var_os("APPDATA").ok_or("Aegisub profile location is unavailable.")?).join("Aegisub");
            let home = match rest {
                [] => hephaestus_package::default_home(&profile).map_err(|e| e.to_string())?,
                [flag,path] if flag == "--home" => PathBuf::from(path),
                _ => return Err("hephaestus open-aegisub [--home DIRECTORY]".into()),
            };
            hephaestus_package::host::launch(&home,&profile).map_err(|e| e.to_string())
        }
        Some((cmd, rest)) if cmd == "doctor" => doctor::run(rest),
        Some((cmd, rest)) if cmd == "configure" => configure(rest),
        Some((cmd, rest)) if cmd == "blur" => hephaestus_blur::run(rest),
        Some((cmd, rest)) if cmd == "drawing" => hephaestus_drawing::run(rest),
        Some((cmd, rest)) if cmd == "timing" => hephaestus_timing::run(rest),
        Some((cmd, rest)) if cmd == "motion" => hephaestus_motion::run(rest),
        Some((cmd, [flag, pipe])) if cmd == "mask" && flag == "--session" => hephaestus_mask::session(pipe, hephaestus_ui::mask::edit),
        Some((cmd, rest)) if cmd == "mask" => hephaestus_mask::run(rest),
        Some((cmd, rest)) if cmd == "warp" => hephaestus_warp::run(rest),
        Some((cmd, [flag, pipe])) if cmd == "muxing" && flag == "--session" => {
            hephaestus_muxing::session(pipe, hephaestus_ui::muxing::edit)
        }
        Some((cmd, rest)) if cmd == "muxing" => hephaestus_muxing::run(rest),
        Some((cmd, [])) if cmd == "--help" || cmd == "-h" => {
            println!("{COMMANDS}");
            Ok(())
        }
        _ => Err(COMMANDS.into()),
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("{message}");
            if message == "Installation cancelled." {
                ExitCode::from(130)
            } else {
                ExitCode::FAILURE
            }
        }
    }
}
