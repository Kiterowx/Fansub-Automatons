use super::{Point, Quad, Row, Selection, Session, tracker};
use gpui::{
    App, Application, Bounds, ContentMask, Context, FocusHandle, KeyDownEvent, MouseButton,
    PathBuilder, Pixels, RenderImage, Window, WindowBounds, WindowOptions, canvas, div, fill,
    point, prelude::*, px, rgb, size,
};
use serde_json::Value;
use std::{
    cell::{Cell, RefCell},
    collections::BTreeMap,
    rc::Rc,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
};

type Output = Rc<RefCell<Result<Value, String>>>;
type Screen = gpui::Point<Pixels>;
struct View {
    session: Arc<Session>,
    frame: Arc<RenderImage>,
    index: usize,
    quad: Quad,
    selection: Selection,
    rows: Option<Arc<Vec<Row>>>,
    viewport: Rc<Cell<Bounds<Pixels>>>,
    timeline: Rc<Cell<Bounds<Pixels>>>,
    handle: Option<usize>,
    picked: Option<Vec<Point>>,
    excluding: bool,
    busy: bool,
    cancelled: Arc<AtomicBool>,
    error: String,
    focus: FocusHandle,
    editing_name: Option<String>,
    select_name: bool,
    result: Output,
}
impl Drop for View {
    fn drop(&mut self) {
        self.cancelled.store(true, Ordering::Relaxed);
    }
}

fn button(label: &'static str, active: bool) -> gpui::Stateful<gpui::Div> {
    div()
        .id(label)
        .px_3()
        .py_1()
        .rounded_md()
        .cursor_pointer()
        .bg(rgb(if active { 0x86562a } else { 0x343a40 }))
        .child(label)
}
fn fit(bounds: Bounds<Pixels>, size: [u32; 2]) -> (Screen, f32) {
    let scale = (f32::from(bounds.size.width) / size[0] as f32)
        .min(f32::from(bounds.size.height) / size[1] as f32);
    (
        point(
            bounds.center().x - px(size[0] as f32 * scale * 0.5),
            bounds.center().y - px(size[1] as f32 * scale * 0.5),
        ),
        scale,
    )
}
fn screen(origin: Screen, scale: f32, p: Point) -> Screen {
    point(
        origin.x + px(p[0] as f32 * scale),
        origin.y + px(p[1] as f32 * scale),
    )
}
fn stroke(points: impl IntoIterator<Item = Screen>, closed: bool, color: u32, window: &mut Window) {
    let mut path = PathBuilder::stroke(px(1.5));
    let mut points = points.into_iter();
    if let Some(p) = points.next() {
        path.move_to(p);
    } else {
        return;
    }
    for p in points {
        path.line_to(p);
    }
    if closed {
        path.close();
    }
    if let Ok(path) = path.build() {
        window.paint_path(path, rgb(color));
    }
}
impl View {
    fn key(&mut self, event: &KeyDownEvent, cx: &mut Context<Self>) {
        let Some(text) = &mut self.editing_name else {
            if self.picked.is_some() {
                match event.keystroke.key.as_str() {
                    "escape" => self.picked = None,
                    "backspace" => {
                        self.picked.as_mut().unwrap().pop();
                    }
                    "enter" => self.compute(cx),
                    _ => return,
                }
                self.error.clear();
                cx.notify();
            }
            return;
        };
        let key = &event.keystroke;
        match key.key.as_str() {
            "enter" => self.selection.name = self.editing_name.take().unwrap(),
            "escape" => self.editing_name = None,
            "a" if key.modifiers.control => self.select_name = true,
            "backspace" => {
                if self.select_name {
                    text.clear()
                } else {
                    text.pop();
                }
                self.select_name = false;
            }
            keycode => {
                let insert = if key.modifiers.control && keycode == "v" {
                    cx.read_from_clipboard().and_then(|value| value.text())
                } else if !key.modifiers.control && !key.modifiers.alt {
                    key.key_char.clone()
                } else {
                    None
                };
                if let Some(insert) = insert {
                    if self.select_name {
                        text.clear();
                        self.select_name = false
                    }
                    let remaining = 160_usize.saturating_sub(text.chars().count());
                    text.extend(insert.chars().filter(|c| !c.is_control()).take(remaining));
                }
            }
        }
        cx.notify();
    }
    fn locate(&self, p: Screen) -> Point {
        let (origin, scale) = fit(self.viewport.get(), self.session.size);
        let delta = [f32::from(p.x - origin.x), f32::from(p.y - origin.y)];
        std::array::from_fn(|i| {
            f64::from(delta[i] / scale.max(0.001)).clamp(0., f64::from(self.session.size[i] - 1))
        })
    }
    fn seek(&mut self, index: usize, cx: &mut Context<Self>) {
        if self.busy || index == self.index {
            return;
        }
        match self.session.image(index) {
            Ok(frame) => {
                self.frame = frame;
                self.index = index;
                self.picked = None;
                if let Some(q) = self.selection.keys.get(&index) {
                    self.quad = *q;
                } else if let Some(rows) = &self.rows {
                    self.quad = rows[index].corners;
                }
                self.error.clear();
            }
            Err(e) => self.error = e,
        }
        cx.notify();
    }
    fn compute(&mut self, cx: &mut Context<Self>) {
        if self.busy {
            return;
        }
        if let Some(points) = &self.picked {
            let Ok(quad) = points.as_slice().try_into() else {
                return;
            };
            self.quad = quad;
            self.selection.keys.insert(self.index, quad);
            self.picked = None;
            self.rows = None;
        }
        self.busy = true;
        self.error.clear();
        let (session, selection, cancelled) = (
            self.session.clone(),
            self.selection.clone(),
            self.cancelled.clone(),
        );
        let job = cx
            .background_executor()
            .spawn(async move { session.track(&selection, &cancelled) });
        cx.spawn(async move |view, cx| {
            let result = job.await;
            let _ = view.update(cx, |v, cx| {
                v.busy = false;
                match result {
                    Ok(rows) => {
                        v.quad = rows[v.index].corners;
                        v.rows = Some(Arc::new(rows));
                    }
                    Err(e) => {
                        v.rows = None;
                        v.error = e;
                    }
                }
                cx.notify();
            });
        })
        .detach();
        cx.notify();
    }
}

impl Render for View {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let dims = self.session.size;
        let frame = self.frame.clone();
        let quad = self.quad;
        let handles = self.picked.clone().unwrap_or_else(|| quad.to_vec());
        let loupes_at = handles.clone();
        let viewport = self.viewport.clone();
        let exclude = self.selection.exclude;
        let track = self.rows.clone();
        let image = canvas(
            move |bounds, _, _| viewport.set(bounds),
            move |bounds, _, window, _| {
                let (origin, scale) = fit(bounds, dims);
                let area = Bounds::new(
                    origin,
                    size(px(dims[0] as f32 * scale), px(dims[1] as f32 * scale)),
                );
                let _ = window.paint_image(area, Default::default(), frame, 0, false);
                if let Some(rows) = track {
                    for corner in 0..4 {
                        stroke(
                            rows.iter()
                                .map(|row| screen(origin, scale, row.corners[corner])),
                            false,
                            0x4ab7c3,
                            window,
                        );
                    }
                }
                stroke(
                    handles.iter().map(|&p| screen(origin, scale, p)),
                    handles.len() == 4,
                    0xffb75d,
                    window,
                );
                for p in handles {
                    let s = screen(origin, scale, p);
                    window.paint_quad(fill(
                        Bounds::new(point(s.x - px(4.), s.y - px(4.)), size(px(8.), px(8.))),
                        rgb(0xffb75d),
                    ));
                }
                if let Some([a, b]) = exclude {
                    stroke(
                        [a, [a[0], b[1]], b, [b[0], a[1]]].map(|p| screen(origin, scale, p)),
                        true,
                        0xf16869,
                        window,
                    );
                }
            },
        )
        .size_full();
        let mut loupes = div().flex().gap_1().min_h(px(54.));
        for p in loupes_at {
            let frame = self.frame.clone();
            loupes = loupes.child(
                canvas(
                    |_, _, _| (),
                    move |bounds, _, w, _| {
                        w.with_content_mask(Some(ContentMask { bounds }), |w| {
                            let c = bounds.center();
                            let area = Bounds::new(
                                point(c.x - px(p[0] as f32 * 16.), c.y - px(p[1] as f32 * 16.)),
                                size(px(dims[0] as f32 * 16.), px(dims[1] as f32 * 16.)),
                            );
                            let _ = w.paint_image(area, Default::default(), frame, 0, false);
                            for (x, y) in [(6., 0.), (0., 6.)] {
                                stroke(
                                    [
                                        point(c.x - px(x), c.y - px(y)),
                                        point(c.x + px(x), c.y + px(y)),
                                    ],
                                    false,
                                    0xffb75d,
                                    w,
                                );
                            }
                        })
                    },
                )
                .w(px(70.))
                .h(px(54.)),
            );
        }
        let bar = self.timeline.clone();
        let (count, index, keys) = (
            self.session.request.centers_ms.len(),
            self.index,
            self.selection.keys.keys().copied().collect::<Vec<_>>(),
        );
        let rows = self.rows.clone();
        let timeline = canvas(
            move |b, _, _| bar.set(b),
            move |b, _, w, _| {
                w.paint_quad(fill(b, rgb(0x393e45)));
                let x = |i: usize| b.origin.x + b.size.width * (i as f32 / (count - 1) as f32);
                if let Some(rows) = rows {
                    stroke(
                        rows.iter().enumerate().map(|(i, r)| {
                            point(x(i), b.bottom() - b.size.height * (r.inliers as f32 / 48.))
                        }),
                        false,
                        0x65c5ac,
                        w,
                    );
                }
                for i in keys {
                    w.paint_quad(fill(
                        Bounds::new(point(x(i) - px(2.), b.origin.y), size(px(4.), px(5.))),
                        rgb(0xffb75d),
                    ));
                }
                stroke(
                    [point(x(index), b.origin.y), point(x(index), b.bottom())],
                    false,
                    0xffffff,
                    w,
                );
            },
        )
        .size_full();
        let absolute = self.session.request.start_frame as usize + index;
        let status = if self.busy {
            "Analyzing…".into()
        } else if !self.error.is_empty() {
            self.error.clone()
        } else if let Some(points) = &self.picked {
            if points.len() == 4 {
                "Four corners set · Track to continue · Right-click to undo".into()
            } else {
                format!(
                    "Click corner {} of 4 in order · Right-click to undo",
                    points.len() + 1
                )
            }
        } else if let Some(rows) = &self.rows {
            let r = rows[index];
            if r.inliers == 0 {
                format!("Frame {absolute} · Interpolated through occlusion")
            } else {
                format!(
                    "Frame {absolute} · {} points · {:.2} px error",
                    r.inliers, r.rmse
                )
            }
        } else {
            format!("Frame {absolute} · Adjust the four corners")
        };
        div()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(|v, e, _, cx| v.key(e, cx)))
            .size_full()
            .p_3()
            .gap_2()
            .flex()
            .flex_col()
            .bg(rgb(0x20242a))
            .text_color(rgb(0xefede9))
            .child(
                div()
                    .flex()
                    .gap_2()
                    .child(
                        button("Transform", !self.selection.planar).on_click(cx.listener(
                            |v, _, _, cx| {
                                if !v.busy {
                                    v.selection.planar = false;
                                    v.rows = None;
                                    cx.notify();
                                }
                            },
                        )),
                    )
                    .child(
                        button("Corner pin", self.selection.planar).on_click(cx.listener(
                            |v, _, _, cx| {
                                if !v.busy {
                                    v.selection.planar = true;
                                    v.rows = None;
                                    cx.notify();
                                }
                            },
                        )),
                    )
                    .child(button("Exclude region", self.excluding).on_click(cx.listener(
                        |v, _, _, cx| {
                            if !v.busy {
                                v.excluding = !v.excluding;
                                v.picked = None;
                                cx.notify();
                            }
                        },
                    )))
                    .child(button("Clear exclusion", false).on_click(cx.listener(
                        |v, _, _, cx| {
                            if !v.busy {
                                v.selection.exclude = None;
                                v.excluding = false;
                                v.rows = None;
                                cx.notify();
                            }
                        },
                    )))
                    .child(button("Pick four corners", self.picked.is_some()).on_click(cx.listener(
                        |v, _, w, cx| {
                            if !v.busy {
                                v.picked = if v.picked.is_some() { None } else { Some(Vec::with_capacity(4)) };
                                v.excluding = false;
                                v.error.clear();
                                w.focus(&v.focus);
                                cx.notify();
                            }
                        },
                    ))),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .id("motion-name")
                            .px_2()
                            .py_1()
                            .flex()
                            .gap_1()
                            .cursor_text()
                            .bg(rgb(if self.editing_name.is_some() {
                                0x56422e
                            } else {
                                0x343a40
                            }))
                            .child("Name:")
                            .child(
                                div()
                                    .when(self.editing_name.is_some() && self.select_name, |d| {
                                        d.bg(rgb(0xf6ab55)).text_color(rgb(0x1c2025))
                                    })
                                    .when(self.editing_name.is_some() && !self.select_name, |d| {
                                        d.border_r_1().border_color(rgb(0xf0eee9))
                                    })
                                    .child(self.editing_name.as_ref().unwrap_or(&self.selection.name).clone()),
                            )
                            .on_click(cx.listener(|v, _, w, cx| {
                                if v.editing_name.is_none() {
                                    v.editing_name = Some(v.selection.name.clone());
                                    v.select_name = true;
                                }
                                w.focus(&v.focus);
                                cx.notify();
                            })),
                    )
                    .when(!self.selection.planar, |row| {
                        row.child(div().child("Stabilization")).children(
                            [
                                ("Unfiltered", 0.),
                                ("Light · 0.25 px", 0.25),
                                ("Moderate · 0.5 px", 0.5),
                            ]
                            .into_iter()
                            .map(|(label, value)| {
                                button(label, self.selection.stability == value).on_click(
                                    cx.listener(move |v, _, _, cx| {
                                        if !v.busy && v.selection.stability != value {
                                            v.selection.stability = value;
                                            v.rows = None;
                                            cx.notify();
                                        }
                                    }),
                                )
                            }),
                        )
                    }),
            )
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .overflow_hidden()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|v, e: &gpui::MouseDownEvent, w, cx| {
                            if v.busy {
                                return;
                            }
                            let p = v.locate(e.position);
                            if v.picked.is_some() {
                                let (o, scale) = fit(v.viewport.get(), v.session.size);
                                let [w_px, h_px] = v.session.size;
                                let area = Bounds::new(o, size(px(w_px as f32 * scale), px(h_px as f32 * scale)));
                                if !area.contains(&e.position) { return; }
                                let points = v.picked.as_mut().unwrap();
                                if points.len() < 4 {
                                    points.push(p);
                                    v.error.clear();
                                    if let Ok(q) = points.as_slice().try_into()
                                        && !tracker::valid_region(q, v.session.size) {
                                        points.pop();
                                        v.error = "Place the corners in order around a convex area of at least 64 square pixels.".into();
                                    }
                                    w.focus(&v.focus);
                                    cx.notify();
                                }
                            } else if v.excluding {
                                v.selection.exclude = Some([p, p]);
                                v.rows = None;
                                v.handle = Some(4);
                                cx.notify();
                            } else {
                                let (_, scale) = fit(v.viewport.get(), v.session.size);
                                v.handle = (0..4)
                                    .min_by(|&a, &b| {
                                        let distance = |i: usize| {
                                            (v.quad[i][0] - p[0]).hypot(v.quad[i][1] - p[1])
                                        };
                                        distance(a).total_cmp(&distance(b))
                                    })
                                    .filter(|&i| {
                                        (v.quad[i][0] - p[0]).hypot(v.quad[i][1] - p[1])
                                            * f64::from(scale)
                                            < 18.
                                    });
                            }
                        }),
                    )
                    .on_mouse_down(MouseButton::Right, cx.listener(|v, _, _, cx| {
                        if let Some(points) = &mut v.picked {
                            points.pop();
                            v.error.clear();
                            cx.notify();
                        }
                    }))
                    .on_mouse_move(cx.listener(|v, e: &gpui::MouseMoveEvent, _, cx| {
                        if !e.dragging() {
                            v.handle = None;
                            return;
                        }
                        let p = v.locate(e.position);
                        if let Some(i) = v.handle {
                            if i == 4 {
                                if let Some(rect) = &mut v.selection.exclude {
                                    rect[1] = p;
                                }
                            } else {
                                let mut q = v.quad;
                                q[i] = p;
                                if tracker::valid_region(q, v.session.size) {
                                    v.quad = q;
                                    v.selection.keys.insert(v.index, q);
                                    v.rows = None;
                                }
                            }
                            cx.notify();
                        }
                    }))
                    .on_mouse_up(
                        MouseButton::Left,
                        cx.listener(|v, _, _, _| {
                            v.handle = None;
                        }),
                    )
                    .child(image),
            )
            .child(
                div()
                    .flex()
                    .gap_3()
                    .items_center()
                    .child(loupes)
                    .child(status),
            )
            .child(
                div()
                    .h(px(25.))
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|v, e: &gpui::MouseDownEvent, _, cx| {
                            let b = v.timeline.get();
                            let t = f32::from(e.position.x - b.origin.x)
                                / f32::from(b.size.width).max(1.);
                            v.seek(
                                (t.clamp(0., 1.) * (v.session.request.centers_ms.len() - 1) as f32)
                                    .round() as usize,
                                cx,
                            );
                        }),
                    )
                    .child(timeline),
            )
            .child(
                div()
                    .flex()
                    .gap_2()
                    .child(
                        button("Previous", false).on_click(
                            cx.listener(|v, _, _, cx| v.seek(v.index.saturating_sub(1), cx)),
                        ),
                    )
                    .child(
                        button("Next", false).on_click(cx.listener(|v, _, _, cx| {
                            v.seek(
                                (v.index + 1).min(v.session.request.centers_ms.len() - 1),
                                cx,
                            )
                        })),
                    )
                    .child(button("Set reference frame", false).on_click(cx.listener(
                        |v, _, _, cx| {
                            if !v.busy && v.picked.is_none() {
                                v.selection.keys.insert(v.index, v.quad);
                                v.rows = None;
                                cx.notify();
                            }
                        },
                    )))
                    .child(div().flex_1())
                    .child(button("Cancel", false).on_click(|_, w, _| w.remove_window()))
                    .child(
                        button("Track", self.rows.is_none())
                            .on_click(cx.listener(|v, _, _, cx| v.compute(cx))),
                    )
                    .child(button("Apply", self.rows.is_some()).on_click(cx.listener(
                        |v, _, w, _| {
                            if !v.busy && v.picked.is_none()
                                && let Some(rows) = &v.rows
                            {
                                if let Some(name) = v.editing_name.take() {
                                    v.selection.name = name;
                                }
                                *v.result.borrow_mut() = v.session.record(rows, &v.selection);
                                w.remove_window();
                            }
                        },
                    ))),
            )
    }
}
pub(super) fn edit(session: Arc<Session>, frame: Arc<RenderImage>) -> Result<Value, String> {
    let result: Output = Rc::new(RefCell::new(Ok(Value::Null)));
    let output = result.clone();
    let [w, h] = session.size.map(f64::from);
    let quad = [
        [0.24 * w, 0.24 * h],
        [0.76 * w, 0.24 * h],
        [0.76 * w, 0.76 * h],
        [0.24 * w, 0.76 * h],
    ];
    let index = session.request.reference;
    Application::new().run(move |cx: &mut App| {
        cx.on_window_closed(|cx| {
            if cx.windows().is_empty() {
                cx.quit();
            }
        })
        .detach();
        let options = WindowOptions {
            window_bounds: Some(WindowBounds::Windowed(Bounds::centered(
                None,
                size(px(960.), px(680.)),
                cx,
            ))),
            ..Default::default()
        };
        let selection = Selection {
            keys: BTreeMap::from([(index, quad)]),
            planar: session.request.planar,
            stability: session.request.stability.unwrap_or(0.25),
            name: session.request.name.clone(),
            exclude: None,
        };
        let result = output.clone();
        let opened = cx.open_window(options, move |w, cx| {
            w.set_window_title("Hephaestus · Motion");
            cx.new(|ctx| View {
                session,
                frame,
                quad,
                index,
                selection,
                rows: None,
                viewport: Default::default(),
                timeline: Default::default(),
                handle: None,
                picked: None,
                excluding: false,
                busy: false,
                cancelled: Default::default(),
                error: String::new(),
                focus: ctx.focus_handle(),
                editing_name: None,
                select_name: false,
                result,
            })
        });
        match opened {
            Ok(_) => cx.activate(true),
            Err(e) => {
                *output.borrow_mut() = Err(e.to_string());
                cx.quit();
            }
        }
    });
    result.replace(Ok(Value::Null))
}
