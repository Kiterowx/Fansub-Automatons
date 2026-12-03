use hephaestus_mask::{Models, Settings};
use serde_json::{Map, Value, json};
use std::{
    ffi::OsString,
    fs::OpenOptions,
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
};

fn collect(home: &Path, module: &str, device: &str) -> Result<Value, String> {
    let all = module == "all";
    if hephaestus_ui::Device::parse(device).is_none() {
        return Err("Unknown compute device.".into());
    }
    if !all
        && ![
            "blur", "drawing", "mask", "motion", "muxing", "timing", "warp",
        ]
        .contains(&module)
    {
        return Err("Unknown module.".into());
    }
    let mut checks = Map::new();
    let mut add = |label: &str, result: Result<String, String>| {
        checks.insert(
            label.to_owned(),
            match result {
                Ok(detail) => json!({"ready":true,"detail":detail}),
                Err(detail) => json!({"ready":false,"detail":detail}),
            },
        );
    };
    if all || ["blur", "drawing", "mask", "warp"].contains(&module) {
        add(
            "libass",
            hephaestus_ass::Renderer::installed(64, 64).map(|_| "Renderer loaded".into()),
        );
    }
    if all || module == "motion" {
        add(
            "Motion CPU",
            std::thread::available_parallelism()
                .map(|n| format!("Native tracker, {n} logical processors available"))
                .map_err(|e| e.to_string()),
        );
        add("Motion CUDA", hephaestus_motion::cuda_device());
    }
    if all || module == "mask" {
        add(
            "ONNX Runtime",
            Models::providers(home).map(|p| p.join(", ")),
        );
        let mut models = Models::new(Settings {
            home: home.to_owned(),
            device: device.into(),
        });
        for (name, segment) in [("EfficientSAM", true), ("LaMa", false)] {
            add(
                name,
                models
                    .check(segment)
                    .map(|_| "Model verified and session loaded".into()),
            );
        }
    }
    if all || module == "timing" {
        add("Vocal separation runtime", hephaestus_timing::check_vocal_runtime(home));
        add(
            "Silero VAD",
            hephaestus_timing::check_voice(home)
                .map(|_| "Model verified and session loaded".into()),
        );
    }
    if all || module == "muxing" {
        add("MKVToolNix", hephaestus_muxing::versions());
    }
    let mut ready = true;
    for (name, check) in &mut checks {
        let required = match name.as_str() {
            "Motion CUDA" => device == "cuda",
            "Vocal separation runtime" => {
                !hephaestus_package::installed_vocal_profiles(home).is_empty()
            }
            _ => true,
        };
        check["required"] = json!(required);
        ready &= !required || check["ready"] == true;
    }
    Ok(json!({"version":env!("CARGO_PKG_VERSION"),"device":device,"ready":ready,"checks":checks}))
}
pub fn run(args: &[OsString]) -> Result<(), String> {
    const USAGE: &str = "hephaestus doctor --home DIRECTORY [--module all|blur|drawing|mask|motion|muxing|timing|warp] [--device auto|cpu|cuda|directml]";
    if let [flag, path] = args
        && flag == "--session"
    {
        let label = path.to_string_lossy();
        let token = label.strip_prefix(r"\\.\pipe\hephaestus-").unwrap_or("");
        if token.len() != 32 || !token.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err("Invalid diagnostics session.".into());
        }
        let mut pipe = OpenOptions::new()
            .read(true)
            .write(true)
            .open(path)
            .map_err(|e| e.to_string())?;
        let result = (|| -> Result<Value, String> {
            let mut bytes = Vec::new();
            BufReader::new(&pipe)
                .take(65537)
                .read_until(b'\n', &mut bytes)
                .map_err(|e| e.to_string())?;
            if bytes.len() > 65536 {
                return Err("Diagnostics request exceeds 64 KiB.".into());
            }
            let v: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
            collect(
                Path::new(v["home"].as_str().ok_or(USAGE)?),
                v["module"].as_str().unwrap_or("all"),
                v["device"].as_str().unwrap_or("auto"),
            )
        })().unwrap_or_else(|error| json!({"ready":false,"error":error}));
        return pipe
            .write_all(result.to_string().as_bytes())
            .map_err(|e| e.to_string());
    }
    let mut home: Option<PathBuf> = None;
    let mut module = "all";
    let mut device = "auto";
    let mut iter = args.iter();
    while let Some(key) = iter.next() {
        if key == "--help" {
            println!("{USAGE}");
            return Ok(());
        }
        let value = iter.next().ok_or(USAGE)?;
        match key.to_str() {
            Some("--home") => home = Some(PathBuf::from(value)),
            Some("--module") => module = value.to_str().ok_or(USAGE)?,
            Some("--device") => device = value.to_str().ok_or(USAGE)?,
            _ => return Err(USAGE.into()),
        }
    }
    let result = collect(&home.ok_or(USAGE)?, module, device)?;
    println!(
        "{}",
        serde_json::to_string_pretty(&result).map_err(|e| e.to_string())?
    );
    if result["ready"] == true {
        Ok(())
    } else {
        Err("Required components are unavailable.".into())
    }
}
