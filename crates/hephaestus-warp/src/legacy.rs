use crate::{Point, Projection, Quad, mesh::UNIT};
use serde::Deserialize;

#[derive(Deserialize)]
pub struct Data {
    source: Vec<Quad>,
    mode: String,
    path: String,
    factor: f64,
}

fn mix(a: Point, b: Point, t: f64) -> Point {
    std::array::from_fn(|i| a[i] + (b[i] - a[i]) * t)
}
fn delta(a: Point, b: Point) -> Point {
    [a[0] - b[0], a[1] - b[1]]
}
fn cross(a: Point, b: Point) -> f64 {
    a[0] * b[1] - a[1] * b[0]
}
fn length(a: Point) -> f64 {
    a[0].hypot(a[1])
}
fn straight(a: Point, b: Point) -> Quad {
    [a, mix(a, b, 1. / 3.), mix(a, b, 2. / 3.), b]
}
fn bezier(q: Quad, t: f64) -> Point {
    let a = mix(q[0], q[1], t);
    let b = mix(q[1], q[2], t);
    let c = mix(q[2], q[3], t);
    mix(mix(a, b, t), mix(b, c, t), t)
}

struct Cell {
    source: Quad,
    edges: [Quad; 4],
    uv: Projection,
    extension: Option<Projection>,
}

impl Cell {
    fn distance(&self, p: Point) -> f64 {
        if (0..4).all(|i| {
            let start = self.source[i];
            cross(delta(self.source[(i + 1) % 4], start), delta(p, start)) >= -0.01
        }) {
            0.
        } else {
            self.source
                .iter()
                .map(|&v| length(delta(v, p)))
                .fold(f64::INFINITY, f64::min)
        }
    }
    fn sample(&self, p: Point, mvc: bool) -> Result<Point, String> {
        let target = self.edges.map(|e| e[0]);
        let points = self.source.map(|v| delta(v, p));
        let radii = points.map(length);
        for i in 0..4 {
            let j = (i + 1) % 4;
            let edge = length(delta(self.source[i], self.source[j]));
            if (radii[i] + radii[j] - edge).abs() < 1e-7 {
                return Ok(if mvc {
                    mix(target[i], target[j], radii[i] / edge)
                } else {
                    bezier(self.edges[i], radii[i] / edge)
                });
            }
        }
        if mvc {
            let angles: [f64; 4] = std::array::from_fn(|i| {
                let (a, b) = (points[i], points[(i + 1) % 4]);
                (0.5 * cross(a, b).atan2(a[0] * b[0] + a[1] * b[1])).tan()
            });
            let w: [f64; 4] =
                std::array::from_fn(|i| (angles[i] + angles[(i + 3) % 4]) / radii[i].max(1e-14));
            let total = w.iter().sum::<f64>();
            if total.abs() < 1e-15 {
                return Err("Invalid mean value coordinates.".into());
            }
            return Ok(std::array::from_fn(|k| {
                (0..4).map(|i| w[i] * target[i][k]).sum::<f64>() / total
            }));
        }
        let [a, b, c, d] = self.source;
        let [mut u, mut v] = self.uv.point(p)?;
        for _ in 0..5 {
            let tw: Point = std::array::from_fn(|i| a[i] - b[i] + c[i] - d[i]);
            let err = delta(mix(mix(a, b, u), mix(d, c, u), v), p);
            let du = std::array::from_fn(|i| b[i] - a[i] + v * tw[i]);
            let dv = std::array::from_fn(|i| d[i] - a[i] + u * tw[i]);
            let det = cross(du, dv);
            if det.abs() < 1e-12 {
                return Err("Degenerate mesh cell.".into());
            }
            u -= cross(err, dv) / det;
            v -= cross(du, err) / det;
        }
        let [a, b, c, d] = self.edges;
        let h = mix(bezier(a, u), bezier(c, 1. - u), v);
        let vcurve = mix(bezier(d, 1. - v), bezier(b, v), u);
        let bilinear = mix(mix(a[0], b[0], u), mix(d[0], c[0], u), v);
        Ok(std::array::from_fn(|i| h[i] + vcurve[i] - bilinear[i]))
    }
}

pub struct Mesh {
    cells: Vec<Cell>,
    mvc: bool,
}

impl Data {
    pub fn build(&self) -> Result<Mesh, String> {
        if !self.factor.is_finite()
            || self.factor <= 0.
            || self.source.is_empty()
            || self.source.len() > 16384
        {
            return Err("Invalid mesh controls.".into());
        }
        let mut contours: Vec<Vec<Quad>> = Vec::new();
        let mut position = [0., 0.];
        let mut start = [0., 0.];
        let text = self.path.to_ascii_lowercase();
        let mut words = hephaestus_ass::drawing_tokens(&text)?
            .into_iter()
            .peekable();
        while let Some(cmd) = words.next() {
            let mut coords = Vec::new();
            while let Some(x) = words.peek().and_then(|s| s.parse::<f64>().ok()) {
                words.next();
                let y = words
                    .next()
                    .and_then(|s| s.parse::<f64>().ok())
                    .ok_or("Invalid mesh control point.")?;
                let p = [x / self.factor, y / self.factor];
                if !p.iter().all(|v| v.is_finite() && v.abs() < 1e8) {
                    return Err("Invalid mesh control point.".into());
                }
                coords.push(p);
            }
            match (cmd, coords.as_slice()) {
                ("m", [p]) => {
                    start = *p;
                    position = *p;
                    contours.push(Vec::new());
                }
                ("l", p) if !p.is_empty() => {
                    for &q in p {
                        contours
                            .last_mut()
                            .ok_or("Missing cell origin.")?
                            .push(straight(position, q));
                        position = q;
                    }
                }
                ("b", p) if !p.is_empty() && p.len() % 3 == 0 => {
                    for q in p.chunks_exact(3) {
                        contours
                            .last_mut()
                            .ok_or("Missing cell origin.")?
                            .push([position, q[0], q[1], q[2]]);
                        position = q[2];
                    }
                }
                ("c", []) if length(delta(position, start)) < 0.03 => {}
                _ => return Err("Invalid mesh control edge.".into()),
            }
        }
        if contours.len() != self.source.len() {
            return Err("The cell count changed.".into());
        }
        let mut cells = Vec::new();
        for (&source, mut edges) in self.source.iter().zip(contours) {
            if edges.len() == 3 {
                edges.push(straight(edges[2][3], edges[0][0]));
            }
            let edges: [Quad; 4] = edges.try_into().map_err(|_| "A cell needs four edges.")?;
            if length(delta(edges[3][3], edges[0][0])) > 0.03 {
                return Err("Open mesh cell.".into());
            }
            let uv = Projection::new(source, UNIT)?;
            cells.push(Cell {
                source,
                edges,
                uv,
                extension: Projection::new(source, edges.map(|e| e[0])).ok(),
            });
        }
        Ok(Mesh {
            cells,
            mvc: self.mode == "Recta / MVC",
        })
    }
}

impl Mesh {
    fn point(&self, p: Point) -> Result<Point, String> {
        let mut best = None;
        let mut d = f64::INFINITY;
        for cell in &self.cells {
            let value = cell.distance(p);
            if value == 0. {
                return cell.sample(p, self.mvc);
            }
            if value < d {
                best = Some(cell);
                d = value;
            }
        }
        best.and_then(|c| c.extension.as_ref())
            .ok_or("The point lies outside a folded mesh.")?
            .point(p)
    }
    pub fn contour(&self, points: &[Point]) -> Result<Vec<Point>, String> {
        let mut out = Vec::new();
        for (i, &a) in points.iter().enumerate() {
            let b = points[(i + 1) % points.len()];
            let steps = (length(delta(b, a)) / 2.).ceil().max(1.) as usize;
            if steps > 300000usize.saturating_sub(out.len()) {
                return Err("The mesh contour is too large.".into());
            }
            for j in 0..steps {
                out.push(self.point(mix(a, b, j as f64 / steps as f64))?);
            }
        }
        Ok(out)
    }
}
