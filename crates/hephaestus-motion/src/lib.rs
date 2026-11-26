mod cuda;
mod tracker;
mod video;
mod view;

use hephaestus_frame::SharedFrame;
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    ffi::OsString,
    fmt::Write as _,
    fs::{File, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
};
use tracker::{Map, Point, Quad};

#[derive(Deserialize)]
struct Request {
    version: u32,
    video: PathBuf,
    start_frame: u32,
    reference: usize,
    centers_ms: Vec<f64>,
    fps: f64,
    #[serde(default)]
    name: String,
    quad: Option<Quad>,
    #[serde(default)]
    decode_video: bool,
    #[serde(default)]
    references: BTreeMap<usize, Quad>,
    exclude: Option<[Point; 2]>,
    stability: Option<f64>,
    #[serde(default)]
    device: Option<String>,
    #[serde(default)]
    planar: bool,
}

struct Session {
    source: Source,
    request: Request,
    size: [u32; 2],
    processor: Mutex<Option<String>>,
}

enum Source {
    Aegisub(Mutex<File>),
    Video(Mutex<video::Video>),
}

fn message<T: DeserializeOwned>(r: &File) -> Result<T, String> {
    let mut bytes = Vec::new();
    let n = BufReader::new(r)
        .take(1_048_577)
        .read_until(b'\n', &mut bytes)
        .map_err(|e| e.to_string())?;
    if n == 0 || n > 1_048_576 || bytes.last() != Some(&b'\n') {
        return Err("Incomplete Motion request.".into());
    }
    serde_json::from_slice(&bytes).map_err(|e| e.to_string())
}

fn frame(file: &mut File, id: u32) -> Result<SharedFrame, String> {
    writeln!(file, "@frame {id}").map_err(|e| e.to_string())?;
    message(file)
}

#[derive(Clone)]
struct Selection {
    keys: BTreeMap<usize, Quad>,
    exclude: Option<[Point; 2]>,
    planar: bool,
    stability: f64,
    name: String,
}

#[derive(Clone, Copy)]
struct Row {
    corners: Quad,
    inliers: usize,
    rmse: f64,
}

fn center(quad: Quad) -> Point {
    std::array::from_fn(|k| quad.iter().map(|p| p[k]).sum::<f64>() / 4.)
}

fn similarity(base: Quad, quad: Quad) -> [f64; 4] {
    let origin = center(base);
    let target = center(quad);
    let (mut dot, mut cross, mut norm) = (0., 0., 0.);
    for (p, q) in base.iter().zip(quad) {
        let [x, y] = [p[0] - origin[0], p[1] - origin[1]];
        let [u, v] = [q[0] - target[0], q[1] - target[1]];
        dot += u * x + v * y;
        cross += v * x - u * y;
        norm += x * x + y * y;
    }
    [
        target[0],
        target[1],
        cross.atan2(dot),
        (dot.hypot(cross) / norm).ln(),
    ]
}

fn stabilize(rows: &mut [Row], base: Quad, selection: &Selection) {
    let tolerance = selection.stability;
    if selection.planar || tolerance <= 0. || rows.len() < 5 {
        return;
    }
    let origin = center(base);
    let radius = base
        .iter()
        .map(|p| (p[0] - origin[0]).hypot(p[1] - origin[1]))
        .fold(1., f64::max);
    let mut previous = 0.;
    let values: Vec<_> = rows
        .iter()
        .map(|row| {
            let [x, y, angle, scale] = similarity(base, row.corners);
            previous += (angle - previous + std::f64::consts::PI).rem_euclid(std::f64::consts::TAU)
                - std::f64::consts::PI;
            [x, y, previous * radius, scale * radius]
        })
        .collect();
    for (start, window) in values.windows(5).enumerate() {
        let index = start + 2;
        if selection.keys.contains_key(&index) {
            continue;
        }
        let mut min = f64::INFINITY;
        let mut max: f64 = 0.;
        for pair in window.windows(2) {
            let step = (0..4)
                .map(|k| (pair[1][k] - pair[0][k]).powi(2))
                .sum::<f64>()
                .sqrt();
            min = min.min(step);
            max = max.max(step);
        }
        if min < tolerance * 0.35 && max > 2. * tolerance {
            continue;
        }
        let delta: [f64; 4] = std::array::from_fn(|k| {
            window
                .iter()
                .zip([-3., 12., 17., 12., -3.])
                .map(|(v, a)| a * v[k])
                .sum::<f64>()
                / 35.
                - window[2][k]
        });
        let length = delta.iter().map(|x| x * x).sum::<f64>().sqrt();
        if length == 0. || length > 2. * tolerance {
            continue;
        }
        let [dx, dy, rotation, log_scale] = delta.map(|v| v * (tolerance / length).min(1.));
        let (sin, cos) = (rotation / radius).sin_cos();
        let scale = (log_scale / radius).exp();
        let [x, y, _, _] = window[2];
        for p in &mut rows[index].corners {
            let (u, v) = (p[0] - x, p[1] - y);
            *p = [
                x + dx + scale * (cos * u - sin * v),
                y + dy + scale * (sin * u + cos * v),
            ];
        }
    }
}

impl Session {
    fn read<T>(
        &self,
        i: usize,
        f: impl FnOnce(&SharedFrame) -> Result<T, String>,
    ) -> Result<T, String> {
        let Source::Aegisub(pipe) = &self.source else {
            return Err("Open the viewer from Aegisub.".into());
        };
        let mut pipe = pipe.lock().map_err(|e| e.to_string())?;
        let image = frame(&mut pipe, self.request.start_frame + i as u32)?;
        if [image.width, image.height] != self.size {
            return Err("The video dimensions changed during tracking.".into());
        }
        f(&image)
    }

    fn levels(&self, index: usize) -> Result<Vec<tracker::Image>, String> {
        match &self.source {
            Source::Video(video) => video.lock().map_err(|e| e.to_string())?.levels(index),
            Source::Aegisub(_) => self.read(index, tracker::pyramid),
        }
    }

    fn image(&self, index: usize) -> Result<Arc<gpui::RenderImage>, String> {
        match &self.source {
            Source::Video(video) => video.lock().map_err(|e| e.to_string())?.image(index),
            Source::Aegisub(_) => self.read(index, SharedFrame::render_image),
        }
    }

    fn video(request: Request) -> Result<Self, String> {
        let movie = video::Video::open(
            &request.video,
            request.start_frame,
            request.centers_ms.len(),
        )?;
        Ok(Self {
            size: movie.size,
            source: Source::Video(Mutex::new(movie)),
            request,
            processor: Mutex::new(None),
        })
    }

    fn track(&self, params: &Selection, cancelled: &AtomicBool) -> Result<Vec<Row>, String> {
        let device = self.request.device.as_deref().unwrap_or("auto");
        let mut gpu = match device {
            "cpu" | "directml" => None,
            "cuda" => Some(cuda::Cuda::new(self.size)?),
            "auto" => cuda::Cuda::new(self.size).ok(),
            other => return Err(format!("Unknown Motion device: {other}")),
        };
        let count = self.request.centers_ms.len();
        let keys: Vec<_> = params.keys.iter().map(|(&i, &q)| (i, q)).collect();
        let mut results = vec![None; count];
        for (k, &(index, quad)) in keys.iter().enumerate() {
            if !tracker::valid_region(quad, self.size) {
                return Err("Select four corners in order inside the frame, enclosing at least 64 square pixels.".into());
            }
            let reference = self.levels(index)?;
            if let Some(engine) = &gpu
                && let Err(error) = engine.set_reference(&reference[0])
            {
                if device != "auto" {
                    return Err(error);
                }
                gpu = None;
            }
            let points = tracker::features(&reference[0], quad, params.exclude)?;
            results[index] = Some(Row {
                corners: quad,
                inliers: points.len(),
                rmse: 0.,
            });
            let left = if k == 0 {
                0
            } else {
                (keys[k - 1].0 + index) / 2 + 1
            };
            let right = keys
                .get(k + 1)
                .map_or(count - 1, |(next, _)| (index + next) / 2);
            for reverse in [true, false] {
                let distance = if reverse { index - left } else { right - index };
                let mut prior = Map::IDENTITY;
                for step in 1..=distance {
                    if cancelled.load(Ordering::Relaxed) {
                        return Err("Tracking canceled.".into());
                    }
                    let i = if reverse { index - step } else { index + step };
                    let current = self.levels(i)?;
                    let Some(track) =
                        tracker::measure(&reference, &current, &points, prior, params.planar)
                    else {
                        continue;
                    };
                    let refined = gpu
                        .as_mut()
                        .map(|engine| engine.refine(&current[0], &points, track, params.planar));
                    let track = match refined {
                        Some(Ok(result)) => result,
                        Some(Err(error)) if device != "auto" => return Err(error),
                        _ => {
                            gpu = None;
                            tracker::refine_cpu(
                                &reference[0],
                                &current[0],
                                &points,
                                track,
                                params.planar,
                            )
                        }
                    };
                    let corners = quad.map(|p| track.map.point(p));
                    if !tracker::valid_quad(corners) {
                        continue;
                    }
                    results[i] = Some(Row {
                        corners,
                        inliers: track.inliers,
                        rmse: track.rmse,
                    });
                    prior = track.map;
                }
            }
        }
        let mut i = 0;
        while i < count {
            if results[i].is_some() {
                i += 1;
                continue;
            }
            let start = i;
            while i < count && results[i].is_none() {
                i += 1;
            }
            if start == 0 || i == count || i - start > 5 {
                return Err(format!(
                    "Tracking lost the region at frame {}. Add a reference frame in that interval.",
                    self.request.start_frame + start as u32
                ));
            }
            let a = results[start - 1].unwrap().corners;
            let b = results[i].unwrap().corners;
            for j in start..i {
                let times = &self.request.centers_ms;
                let t = (times[j] - times[start - 1]) / (times[i] - times[start - 1]);
                let corners = std::array::from_fn(|n| {
                    std::array::from_fn(|k| a[n][k] + t * (b[n][k] - a[n][k]))
                });
                if !tracker::valid_quad(corners) {
                    return Err("The tracking region folds over during the occlusion.".into());
                }
                results[j] = Some(Row {
                    corners,
                    inliers: 0,
                    rmse: 0.,
                });
            }
        }
        let mut rows: Vec<_> = results.into_iter().map(Option::unwrap).collect();
        stabilize(&mut rows, params.keys[&self.request.reference], params);
        *self.processor.lock().map_err(|e| e.to_string())? = gpu.as_ref().map(|g| g.name.clone());
        Ok(rows)
    }

    fn record(&self, rows: &[Row], selection: &Selection) -> Result<Value, String> {
        let gpu = self.processor.lock().map_err(|e| e.to_string())?;
        let planar = selection.planar;
        let r = &self.request;
        let [w, h] = self.size;
        let mut ae = format!(
            "Adobe After Effects 6.0 Keyframe Data\n\n\tUnits Per Second\t{:.9}\n\tSource Width\t{w}\n\tSource Height\t{h}\n\tSource Pixel Aspect Ratio\t1\n\tComp Pixel Aspect Ratio\t1\n",
            r.fps
        );
        let base = rows[r.reference].corners;
        if planar {
            for (n, field) in ["Upper Left", "Upper Right", "Lower Right", "Lower Left"]
                .into_iter()
                .enumerate()
            {
                writeln!(
                    ae,
                    "\nEffects\tCorner Pin\t{field}\n\tFrame\tX pixels\tY pixels"
                )
                .unwrap();
                for (i, row) in rows.iter().enumerate() {
                    let [x, y] = row.corners[n];
                    writeln!(ae, "\t{i}\t{x:.6}\t{y:.6}").unwrap();
                }
            }
        } else {
            let values: Vec<_> = rows
                .iter()
                .map(|row| {
                    let [x, y, angle, scale] = similarity(base, row.corners);
                    ([x, y], 100. * scale.exp(), angle.to_degrees())
                })
                .collect();
            ae.push_str("\nPosition\n\tFrame\tX pixels\tY pixels\n");
            for (i, &([x, y], _, _)) in values.iter().enumerate() {
                writeln!(ae, "\t{i}\t{x:.6}\t{y:.6}").unwrap();
            }
            ae.push_str("\nScale\n\tFrame\tX percent\tY percent\n");
            for (i, &(_, s, _)) in values.iter().enumerate() {
                writeln!(ae, "\t{i}\t{s:.6}\t{s:.6}").unwrap();
            }
            ae.push_str("\nRotation\n\tFrame\tdegrees\n");
            let mut previous = 0.;
            for (i, &(_, _, a)) in values.iter().enumerate() {
                let a = previous + (a - previous + 180.).rem_euclid(360.) - 180.;
                writeln!(ae, "\t{i}\t{a:.6}").unwrap();
                previous = a;
            }
        }
        ae.push_str("\nEnd of Keyframe Data\n");
        let mut occluded = Vec::new();
        let mut i = 0;
        while i < rows.len() {
            if rows[i].inliers != 0 {
                i += 1;
                continue;
            }
            let start = i;
            while i < rows.len() && rows[i].inliers == 0 {
                i += 1;
            }
            occluded.push([start + 1, i]);
        }
        Ok(
            json!({"version":1,"status":"ok","name":if selection.name.trim().is_empty() {"Motion"} else {selection.name.trim()},"stability_px":if planar {0.} else {selection.stability},"start_frame":r.start_frame,"count":rows.len(),"reference":r.reference,
                "width":w,"height":h,"fps":r.fps,"quad":base,"ae":ae,"pts_ms":r.centers_ms,"model":if planar{"perspective"}else{"transform"},
                "source":{"name":r.video.file_name().unwrap_or_default().to_string_lossy(),"size":r.video.metadata().map_err(|e|e.to_string())?.len()},
                "settings":{"planar":planar,"stability":selection.stability},
                "summary":{"references":selection.keys.keys().collect::<Vec<_>>(),"occluded_spans":occluded,"inliers":rows.iter().map(|v|v.inliers).collect::<Vec<_>>(),"rmse":rows.iter().map(|v|v.rmse).collect::<Vec<_>>()},
                "gpu":{"device":if gpu.is_some() {"cuda"}else{"cpu"},"name":gpu.as_deref().unwrap_or("CPU"),"refinement_frames":rows.iter().filter(|v|v.inliers>0).count()-selection.keys.len()}
            }),
        )
    }
}

fn validate(request: &Request) -> Result<(), String> {
    let n = request.centers_ms.len();
    if request.version != 1
        || !(2..=5000).contains(&n)
        || request.reference >= n
        || request.references.keys().any(|&i| i >= n)
        || request.start_frame.checked_add(n as u32).is_none()
        || request.centers_ms.windows(2).any(|v| v[0] >= v[1])
        || request.fps <= 0.
        || request.stability.is_some_and(|v| !(0.0..=0.5).contains(&v))
    {
        return Err("Invalid tracking interval.".into());
    }
    Ok(())
}

fn fixed(session: &Session, quad: Quad) -> Result<Value, String> {
    let mut keys = session.request.references.clone();
    keys.insert(session.request.reference, quad);
    let selection = Selection {
        keys,
        planar: session.request.planar,
        stability: session.request.stability.unwrap_or(0.25),
        name: session.request.name.clone(),
        exclude: session.request.exclude,
    };
    session.record(
        &session.track(&selection, &AtomicBool::new(false))?,
        &selection,
    )
}

fn process(file: &mut File) -> Result<Value, String> {
    let request: Request = message(file)?;
    validate(&request)?;
    if request.decode_video {
        let session = Arc::new(Session::video(request)?);
        if let Some(quad) = session.request.quad {
            return fixed(&session, quad);
        }
        let image = session.image(session.request.reference)?;
        return view::edit(session, image);
    }
    let reference = frame(file, request.start_frame + request.reference as u32)?;
    let size = [reference.width, reference.height];
    let session = Arc::new(Session {
        source: Source::Aegisub(Mutex::new(file.try_clone().map_err(|e| e.to_string())?)),
        size,
        processor: Mutex::new(None),
        request,
    });
    if let Some(quad) = session.request.quad {
        fixed(&session, quad)
    } else {
        let image = reference.render_image()?;
        view::edit(session, image)
    }
}

fn batch(input: &Path, output: &Path) -> Result<(), String> {
    let file = File::open(input).map_err(|e| e.to_string())?;
    let request: Request =
        serde_json::from_reader(BufReader::new(file).take(1_048_577)).map_err(|e| e.to_string())?;
    validate(&request)?;
    let quad = request.quad.ok_or("Specify all four corners in quad.")?;
    let session = Session::video(request)?;
    let result = fixed(&session, quad)?;
    let mut out = tempfile::NamedTempFile::new_in(
        output
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new(".")),
    )
    .map_err(|e| e.to_string())?;
    serde_json::to_writer(&mut out, &result).map_err(|e| e.to_string())?;
    out.persist(output).map_err(|e| e.to_string())?;
    Ok(())
}

pub fn cuda_device() -> Result<String, String> {
    cuda::Cuda::new([1, 1]).map(|gpu| gpu.name.clone())
}

pub fn run(args: &[OsString]) -> Result<(), String> {
    const USAGE: &str = "hephaestus motion --request INPUT --output OUTPUT | --session PIPE";
    if args.len() == 1 && args[0] == "--help" {
        println!("{USAGE}");
        return Ok(());
    }
    if let [input_flag, input, output_flag, output] = args
        && input_flag == "--request"
        && output_flag == "--output"
    {
        return batch(Path::new(input), Path::new(output));
    }
    let [flag, path] = args else {
        return Err(USAGE.into());
    };
    let token = path
        .to_str()
        .and_then(|v| v.strip_prefix(r"\\.\pipe\hephaestus-"));
    if flag != "--session"
        || !token.is_some_and(|v| v.len() == 32 && v.bytes().all(|c| c.is_ascii_hexdigit()))
    {
        return Err("Invalid Motion session pipe.".into());
    }
    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)
        .map_err(|e| e.to_string())?;
    match process(&mut file) {
        Ok(value) => file
            .write_all(value.to_string().as_bytes())
            .map_err(|e| e.to_string()),
        Err(err) => {
            let _ = file.write_all(err.as_bytes());
            Err(err)
        }
    }
}
