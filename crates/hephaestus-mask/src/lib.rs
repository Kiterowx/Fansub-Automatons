mod contour;
pub use contour::{contour, contour_with_error};
pub mod guide;
mod inpaint;
pub mod lasso;
mod models;
mod palette;
pub mod surface;
pub mod telea;
pub use inpaint::restore;
pub use models::{Models, Settings};
pub use palette::profile_patch;

use hephaestus_frame::SharedFrame;
use image::{GrayImage, Rgb, RgbImage, RgbaImage};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    ffi::{OsStr, OsString},
    fs,
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
};

pub(crate) fn coord(pos: u32, out: u32, input: u32) -> (usize, usize, f32) {
    let x = (((pos as f64 + 0.5) * input as f64 / out as f64) - 0.5)
        .clamp(0., input.saturating_sub(1) as f64);
    let i = x.floor() as usize;
    (i, (i + 1).min(input as usize - 1), (x - i as f64) as f32)
}

pub(crate) fn resize(image: &RgbImage, w: u32, h: u32) -> RgbImage {
    let (iw, ih) = image.dimensions();
    if iw == w && ih == h {
        return image.clone();
    }
    if iw > w || ih > h {
        return RgbImage::from_fn(w, h, |x, y| {
            let x0 = x as f64 * iw as f64 / w as f64;
            let x1 = (x + 1) as f64 * iw as f64 / w as f64;
            let y0 = y as f64 * ih as f64 / h as f64;
            let y1 = (y + 1) as f64 * ih as f64 / h as f64;
            let mut rgb = [0.; 3];
            let area = (x1 - x0) * (y1 - y0);
            for sy in (y0.floor() as u32)..(y1.ceil() as u32).min(ih) {
                for sx in (x0.floor() as u32)..(x1.ceil() as u32).min(iw) {
                    let weight = ((x1.min((sx + 1) as f64) - x0.max(sx as f64))
                        * (y1.min((sy + 1) as f64) - y0.max(sy as f64)))
                        / area;
                    let p = image.get_pixel(sx, sy);
                    for ch in 0..3 {
                        rgb[ch] += p[ch] as f64 * weight;
                    }
                }
            }
            Rgb(rgb.map(|v| v.round_ties_even().clamp(0., 255.) as u8))
        });
    }
    RgbImage::from_fn(w, h, |x, y| {
        let xx = (((x as f64 + 0.5) * iw as f64 / w as f64) - 0.5) as f32;
        let yy = (((y as f64 + 0.5) * ih as f64 / h as f64) - 0.5) as f32;
        let x0 = xx.floor() as i32;
        let y0 = yy.floor() as i32;
        let a = x0.clamp(0, iw as i32 - 1) as usize;
        let b = (x0 + 1).clamp(0, iw as i32 - 1) as usize;
        let c = y0.clamp(0, ih as i32 - 1) as usize;
        let d = (y0 + 1).clamp(0, ih as i32 - 1) as usize;
        let fx = if a == b { 0. } else { xx - x0 as f32 };
        let fy = yy - y0 as f32;
        Rgb(std::array::from_fn(|k| {
            let horizontal = (fx * 2048.).round_ties_even() as i32;
            let vertical = (fy * 2048.).round_ties_even() as i32;
            let row = |r: usize| {
                (i32::from(image.get_pixel(a as u32, r as u32)[k]) * (2048 - horizontal)
                    + i32::from(image.get_pixel(b as u32, r as u32)[k]) * horizontal)
                    >> 4
            };
            ((((row(c) * (2048 - vertical)) >> 16) + ((row(d) * vertical) >> 16) + 2) >> 2) as u8
        }))
    })
}


pub struct Region {
    pub order: usize,
    pub mask: GrayImage,
    pub guide: Option<GrayImage>,
    pub prompts: Vec<[i32; 3]>,
    pub bounds: Option<[i32; 4]>,
    pub repaired: Option<RgbImage>,
    pub patch: Option<RgbaImage>,
    pub rendered: Option<hephaestus_ass::Overlay>,
    pub ink: Option<GrayImage>,
    engine: &'static str,
    bands: Vec<[u8; 3]>,
}

pub struct Editor {
    pub frame: RgbImage,
    pub regions: Vec<Region>,
    pub models: Models,
    pub profile: String,
    pub immediate: bool,
    pub sensitivity: u8,
    pub simplify: f64,
    pub contour_error: f64,
}

impl Editor {
    pub fn refine(&mut self, i: usize) -> Result<(), String> {
        let region = &mut self.regions[i];
        region.mask = self.models.segment(
            &self.frame,
            &region.prompts,
            region.bounds,
            region.guide.as_ref(),
        )?;
        if let Some(g) = &region.guide {
            for (p, &v) in region.mask.iter_mut().zip(g.iter()) {
                if v == 0 {
                    *p = 0;
                }
            }
        }
        region.repaired = None;
        region.ink = None;
        region.patch = None;
        Ok(())
    }

    pub fn repair(&mut self, i: usize) -> Result<(), String> {
        let r = &mut self.regions[i];
        if r.repaired.is_none() {
            r.rendered = None;
            r.bands.clear();
            if r.mask.iter().all(|&v| v == 0) {
                return Err("Select an area to inpaint.".into());
            }
            if self.profile == "direct" {
                let repaired = restore(&mut self.models, &self.frame, &r.mask)?;
                r.patch = Some(palette::patch(&repaired, &r.mask));
                r.repaired = Some(repaired);
                r.engine = "LaMa";
            } else {
                let fit = surface::analyze(
                    &self.frame,
                    &r.mask,
                    self.profile == "autogrask-classic",
                    f64::from(self.sensitivity),
                )?;
                if self.profile == "autogrask"
                    || self.profile == "autogrask-classic"
                    || (self.profile == "auto" && fit.texture <= 14.)
                {
                    r.engine = if self.profile == "autogrask-classic" {
                        "autogrask-classic"
                    } else {
                        "autogrask"
                    };
                    let (image, bands) = surface::gradient(&fit, &r.mask);
                    r.bands = bands;
                    r.patch = Some(image);
                    r.ink.get_or_insert(fit.ink);
                    r.repaired = Some(fit.fill);
                } else {
                    let ink = r.ink.get_or_insert(fit.ink);
                    let (w, h) = ink.dimensions();
                    let inpaint = GrayImage::from_fn(w, h, |x, y| {
                        let present = r.mask[(x, y)][0] != 0
                            && (-2i32..=2).any(|dy| {
                                let k = if dy.abs() == 2 { 0 } else { 2 };
                                (-k..=k).any(|dx| {
                                    let (i, j) =
                                        (x as i64 + i64::from(dx), y as i64 + i64::from(dy));
                                    i >= 0
                                        && j >= 0
                                        && i < i64::from(w)
                                        && j < i64::from(h)
                                        && ink[(i as u32, j as u32)][0] != 0
                                })
                            });
                        image::Luma([255 * u8::from(present)])
                    });
                    let (repaired, engine) = match restore(&mut self.models, &self.frame, &inpaint)
                    {
                        Ok(image) => (image, "LaMa"),
                        Err(_) => (telea::restore(&self.frame, &inpaint)?, "Telea"),
                    };
                    r.patch = Some(profile_patch(&repaired, &r.mask));
                    r.repaired = Some(repaired);
                    r.engine = engine;
                }
            }
        }
        Ok(())
    }

    pub fn detect_ink(&mut self, i: usize) -> Result<(), String> {
        let r = &mut self.regions[i];
        r.ink = Some(
            surface::analyze(
                &self.frame,
                &r.mask,
                self.profile == "autogrask-classic",
                f64::from(self.sensitivity),
            )?
            .ink,
        );
        r.repaired = None;
        r.patch = None;
        Ok(())
    }
    pub fn guide_mode(&mut self, i: usize, inside: bool) -> Result<(), String> {
        let r = &mut self.regions[i];
        let g = r.guide.as_ref().ok_or("This region has no ASS guide.")?;
        r.mask = if inside {
            surface::inside(&self.frame, g)?
        } else {
            g.clone()
        };
        r.ink = None;
        r.repaired = None;
        r.patch = None;
        Ok(())
    }

    fn lines(
        &mut self,
        i: usize,
        paint: impl Fn(RgbaImage) -> Result<Vec<String>, String>,
    ) -> Result<Vec<String>, String> {
        self.repair(i)?;
        let image = self.regions[i].patch.as_ref().unwrap();
        if self.profile == "direct" {
            paint(image.clone())
        } else {
            surface::patch_lines(image, self.simplify, &self.regions[i].bands)
        }
    }

    pub fn render_patch(
        &mut self,
        i: usize,
        paint: impl Fn(RgbaImage) -> Result<Vec<String>, String>,
    ) -> Result<(), String> {
        let lines = self.lines(i, paint)?;
        let (w, h) = self.frame.dimensions();
        let ass = hephaestus_ass::drawing_script(w, h, lines);
        self.regions[i].rendered = hephaestus_ass::Renderer::installed(w, h)?.render(&ass, 0)?;
        Ok(())
    }

    pub fn finish(
        &mut self,
        mode: &str,
        paint: impl Fn(RgbaImage) -> Result<Vec<String>, String>,
    ) -> Result<Value, String> {
        let mut groups = Vec::new();
        for i in 0..self.regions.len() {
            let tolerance = if mode == "fill" { 0. } else { self.contour_error };
            let path = contour_with_error(&self.regions[i].mask, tolerance)
                .map_err(|e| format!("Region {}: {e}", self.regions[i].order))?;
            let mut group = json!({"order":self.regions[i].order,"path":path});
            if mode == "fill" {
                group["lines"] = json!(self.lines(i, &paint)?);
                group["stats"] = json!({"engine":self.regions[i].engine});
            }
            groups.push(group);
        }
        let reply = json!({"version":1,"status":"ok","output_mode":mode,"regions":groups});
        if reply.to_string().len() > 7_900_000 {
            return Err("The combined mask output exceeds the ASS transfer limit.".into());
        }
        Ok(reply)
    }
}

#[derive(Deserialize)]
struct GuiRegion {
    order: usize,
    text: String,
    style: Option<guide::DrawingStyle>,
}

#[derive(Deserialize)]
struct GuiRequest {
    settings: Settings,
    frame: SharedFrame,
    playres: [u32; 2],
    regions: Vec<GuiRegion>,
    #[serde(default)]
    profile: Option<String>,
    #[serde(default)]
    inside: bool,
    #[serde(default)]
    immediate: bool,
}

fn dimensions(w: u32, h: u32) -> Result<(), String> {
    if w == 0 || h == 0 || u64::from(w) * u64::from(h) > 40_000_000 {
        return Err("Invalid mask canvas dimensions.".into());
    }
    Ok(())
}

fn compose(
    request: GuiRequest,
    edit: impl FnOnce(Editor) -> Result<Option<Value>, String>,
) -> Result<Value, String> {
    let [w, h] = request.playres;
    dimensions(w, h)?;
    if request.regions.is_empty()
        || u64::from(w) * u64::from(h) * request.regions.len() as u64 > 128 * 1024 * 1024
    {
        return Err("Too many mask regions for this canvas.".into());
    }
    let f = &request.frame;
    dimensions(f.width, f.height)?;
    let raw = f.with_bytes(|p| {
        RgbImage::from_fn(f.width, f.height, |x, y| {
            let row = if f.flipped { f.height - 1 - y } else { y };
            let i = row as usize * f.pitch + x as usize * 4;
            Rgb([p[i + 2], p[i + 1], p[i]])
        })
    })?;
    let frame = if raw.width() == w && raw.height() == h {
        raw
    } else {
        resize(&raw, w, h)
    };
    let regions = request
        .regions
        .into_iter()
        .map(|r| {
            let mask = match &r.style {
                Some(style) => guide::from_style(&r.text, w, h, style)?,
                None => guide::from_line(&r.text, w, h)?,
            };
            let guide = mask.iter().any(|&v| v != 0).then(|| mask.clone());
            Ok::<_, String>(Region {
                order: r.order,
                mask,
                guide,
                prompts: Vec::new(),
                bounds: None,
                repaired: None,
                patch: None,
                rendered: None,
                ink: None,
                engine: "",
                bands: Vec::new(),
            })
        })
        .collect::<Result<Vec<_>, _>>()?;
    let profile = request.profile.unwrap_or("direct".into());
    if ![
        "direct",
        "auto",
        "automask",
        "autogrask",
        "autogrask-classic",
    ]
    .contains(&profile.as_str())
    {
        return Err("Unknown surface profile.".into());
    }
    let mut editor = Editor {
        frame,
        models: Models::new(request.settings),
        regions,
        profile,
        immediate: request.immediate,
        sensitivity: 18,
        simplify: 0.8,
        contour_error: 0.,
    };
    if request.inside {
        for i in 0..editor.regions.len() {
            editor.guide_mode(i, true)?;
        }
    }
    if editor.profile != "direct" {
        let missing: Vec<_> = editor
            .regions
            .iter()
            .enumerate()
            .filter(|(_, r)| r.guide.is_none())
            .map(|(i, _)| i)
            .collect();
        if !missing.is_empty() {
            for (i, mask) in missing
                .iter()
                .zip(surface::global(&editor.frame, missing.len())?)
            {
                editor.regions[*i].mask = mask;
            }
        }
    }
    Ok(edit(editor)?.unwrap_or(Value::Null))
}

pub fn session(
    pipe: &OsStr,
    edit: impl FnOnce(Editor) -> Result<Option<Value>, String>,
) -> Result<(), String> {
    if !pipe
        .to_str()
        .and_then(|s| s.strip_prefix(r"\\.\pipe\hephaestus-"))
        .is_some_and(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err("Invalid mask session name.".into());
    }
    let mut file = fs::File::options()
        .read(true)
        .write(true)
        .open(pipe)
        .map_err(|e| e.to_string())?;
    let response = (|| {
        let mut bytes = Vec::new();
        BufReader::new(&file)
            .take(9 * 1024 * 1024)
            .read_until(b'\n', &mut bytes)
            .map_err(|e| e.to_string())?;
        if !bytes.ends_with(b"\n") {
            return Err("Incomplete mask request.".into());
        }
        compose(
            serde_json::from_slice(&bytes).map_err(|e| e.to_string())?,
            edit,
        )
    })();
    match response {
        Ok(v) => file
            .write_all(v.to_string().as_bytes())
            .map_err(|e| e.to_string()),
        Err(e) => {
            let _ = file.write_all(e.as_bytes());
            Err(e)
        }
    }
}

#[derive(Deserialize)]
struct Operation {
    settings: Settings,
    image: PathBuf,
    action: String,
    #[serde(default)]
    points: Vec<[i32; 3]>,
    #[serde(rename = "box")]
    bounds: Option<[i32; 4]>,
    mask: Option<PathBuf>,
    #[serde(default)]
    profile: Option<String>,
    #[serde(default)]
    sensitivity: Option<u8>,
}

pub fn run(args: &[OsString]) -> Result<(), String> {
    let usage = "hephaestus mask --request <json> --output <png>\nActions: segment (points or box), find, inpaint, inside, ink, surface (mask PNG).";
    if args.len() == 1 && args[0] == "--help" {
        println!("{usage}");
        return Ok(());
    }
    let [a, spec, b, dest] = args else {
        return Err(usage.into());
    };
    if a != "--request" || b != "--output" {
        return Err(usage.into());
    }
    let input = Path::new(spec);
    let root = input.parent().unwrap_or(Path::new("."));
    let dest = Path::new(dest);
    if dest.exists() {
        return Err("Choose a new output file.".into());
    }
    let r: Operation = serde_json::from_slice(&fs::read(input).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    let path = root.join(&r.image);
    let (w, h) = image::image_dimensions(&path).map_err(|e| e.to_string())?;
    dimensions(w, h)?;
    let image = image::open(path).map_err(|e| e.to_string())?.to_rgb8();
    let mut models = Models::new(r.settings);
    let result = match r.action.as_str() {
        "find" => image::DynamicImage::ImageLuma8(
            surface::global(&image, 1)?
                .into_iter()
                .next()
                .ok_or("No area detected.")?,
        ),
        "segment" => {
            image::DynamicImage::ImageLuma8(models.segment(&image, &r.points, r.bounds, None)?)
        }
        "inpaint" | "inside" | "ink" | "surface" => {
            let path = root.join(r.mask.ok_or("Supply a mask PNG.")?);
            if image::image_dimensions(&path).map_err(|e| e.to_string())? != (w, h) {
                return Err("Mask and image dimensions differ.".into());
            }
            let mask = image::open(path).map_err(|e| e.to_string())?.to_luma8();
            match r.action.as_str() {
                "inpaint" => image::DynamicImage::ImageRgb8(restore(&mut models, &image, &mask)?),
                "inside" => image::DynamicImage::ImageLuma8(surface::inside(&image, &mask)?),
                _ => {
                    let fit = surface::analyze(
                        &image,
                        &mask,
                        r.profile.as_deref() == Some("autogrask-classic"),
                        f64::from(r.sensitivity.unwrap_or(18)),
                    )?;
                    if r.action == "ink" {
                        image::DynamicImage::ImageLuma8(fit.ink)
                    } else {
                        image::DynamicImage::ImageRgb8(fit.fill)
                    }
                }
            }
        }
        _ => return Err(usage.into()),
    };
    let dir = dest
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut pending = tempfile::NamedTempFile::new_in(dir).map_err(|e| e.to_string())?;
    result
        .write_to(&mut pending, image::ImageFormat::Png)
        .map_err(|e| e.to_string())?;
    pending.persist_noclobber(dest).map_err(|e| e.to_string())?;
    Ok(())
}
