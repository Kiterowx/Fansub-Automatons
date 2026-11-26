mod controls;
use super::{Request, ResultLines, Source, preview};
use gpui::{
    App, Application, Bounds, Context, RenderImage, Window, WindowBounds, WindowOptions, div, img,
    prelude::*, px, rgb, size,
};
use serde_json::Value;
use std::{
    cell::RefCell,
    rc::Rc,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
};

struct Editor {
    request: Request,
    source: Arc<Source>,
    input: Arc<RenderImage>,
    result: Option<ResultLines>,
    preview: Option<Arc<RenderImage>>,
    status: String,
    revision: Arc<AtomicU64>,
    tracing: bool,
    converting: bool,
    focus: gpui::FocusHandle,
    field: Option<(usize, String)>,
    menu: Option<usize>,
    outcome: Rc<RefCell<Result<Value, String>>>,
}

impl Editor {
    fn refresh(&mut self, cx: &mut Context<Self>) {
        let id = self.revision.fetch_add(1, Ordering::Relaxed) + 1;
        self.status = "Tracing…".into();
        self.preview = None;
        self.result = None;
        cx.notify();
        if self.tracing {
            return;
        }
        self.tracing = true;
        let revision = self.revision.clone();
        let source = self.source.clone();
        let request = self.request.clone();
        let task = cx.background_executor().spawn(async move {
            if revision.load(Ordering::Relaxed) != id {
                return Err("Preview superseded.".to_owned());
            }
            source.trace(&request).and_then(|out| {
                if revision.load(Ordering::Relaxed) != id {
                    return Err("Preview superseded.".to_owned());
                }
                let rendered = preview::rendered(&request, &out);
                let status = format!(
                    "{} lines  ·  {} nodes  ·  {} bytes",
                    out.lines.len(),
                    out.nodes,
                    out.bytes
                );
                Ok((out, rendered, status))
            })
        });
        cx.spawn(async move |entity, cx| {
            let done = task.await;
            let _ = entity.update(cx, |view, cx| {
                view.tracing = false;
                if view.revision.load(Ordering::Relaxed) != id {
                    view.refresh(cx);
                    return;
                }
                match done {
                    Ok((out, rendered, status)) => {
                        view.status = status;
                        view.result = Some(out);
                        match rendered {
                            Ok(image) => view.preview = Some(image),
                            Err(e) => view.status.push_str(&format!("  ·  ASS preview: {e}")),
                        }
                    }
                    Err(e) => view.status = e,
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn apply(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(mut first) = self.result.take() else {
            return;
        };
        self.converting = true;
        self.menu = None;
        self.field = None;
        let request = self.request.clone();
        let revision = self.revision.clone();
        let id = revision.load(Ordering::Relaxed);
        self.status = "Converting…".into();
        let task = cx.background_executor().spawn(async move {
            let result = request.converted(&mut first, || revision.load(Ordering::Relaxed) == id);
            (result, first)
        });
        cx.spawn_in(window, async move |entity, cx| {
            let (result, first) = task.await;
            let _ = entity.update_in(cx, |v, w, cx| {
                if v.revision.load(Ordering::Relaxed) != id {
                    return;
                }
                match result {
                    Ok(response) => {
                        *v.outcome.borrow_mut() = Ok(response);
                        w.remove_window();
                    }
                    Err(e) => {
                        v.converting = false;
                        v.result = Some(first);
                        v.status = e;
                        cx.notify();
                    }
                }
            });
        })
        .detach();
        cx.notify();
    }
}

impl Drop for Editor {
    fn drop(&mut self) {
        self.revision.fetch_add(1, Ordering::Relaxed);
    }
}

fn button(label: &'static str) -> gpui::Stateful<gpui::Div> {
    div()
        .id(label)
        .px_3()
        .py_1()
        .rounded_md()
        .bg(rgb(0x343b42))
        .hover(|e| e.bg(rgb(0x4a535b)))
        .cursor_pointer()
        .child(label)
}

fn panel(label: &'static str, image: Option<Arc<RenderImage>>) -> gpui::Div {
    div()
        .flex_1()
        .min_h_0()
        .min_w_0()
        .overflow_hidden()
        .flex()
        .flex_col()
        .gap_1()
        .child(label)
        .child(
            div()
                .flex_1()
                .min_h_0()
                .relative()
                .overflow_hidden()
                .bg(rgb(0x000000))
                .children(image.map(|v| {
                    img(v)
                        .absolute()
                        .inset_0()
                        .size_full()
                        .object_fit(gpui::ObjectFit::Contain)
                })),
        )
}

impl Render for Editor {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let request = &self.request;
        let trace = if request.pixel {
            "Pixel boundaries"
        } else {
            "Vector contours"
        };
        div()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(|v, e, _, cx| v.key(e, cx)))
            .size_full()
            .p_5()
            .flex()
            .flex_col()
            .gap_3()
            .bg(rgb(0x1c2025))
            .text_color(rgb(0xf0eee9))
            .child(
                div().text_xl().child(
                    request
                        .source
                        .file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .into_owned(),
                ),
            )
            .child(
                div()
                    .flex()
                    .flex_1()
                    .min_h_0()
                    .gap_3()
                    .child(panel("Original", Some(self.input.clone())))
                    .child(panel("ASS", self.preview.clone())),
            )
            .when(!self.converting, |page| page.child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_2()
                    .child(button(trace).on_click(cx.listener(|v, _, _, cx| {
                        v.request.pixel = !v.request.pixel;
                        v.menu = None;
                        v.field = None;
                        v.refresh(cx);
                    })))
                    .when(self.source.opaque_raster && !request.pixel, |d| {
                        let group = |label| div().flex().items_center().gap_2().child(label);
                        let precision = group("Color bits")
                            .child(button("−").on_click(cx.listener(|v, _, _, cx| {
                                v.request.color_precision = (v.request.color_precision - 1).max(1);
                                v.refresh(cx);
                            })))
                            .child(request.color_precision.to_string())
                            .child(button("+").on_click(cx.listener(|v, _, _, cx| {
                                v.request.color_precision = (v.request.color_precision + 1).min(8);
                                v.refresh(cx);
                            })));
                        let speckle = group("Speckle")
                            .child(button("Less").on_click(cx.listener(|v, _, _, cx| {
                                v.request.filter_speckle =
                                    v.request.filter_speckle.saturating_sub(1);
                                v.refresh(cx);
                            })))
                            .child(request.filter_speckle.to_string())
                            .child(button("More").on_click(cx.listener(|v, _, _, cx| {
                                v.request.filter_speckle = (v.request.filter_speckle + 1).min(128);
                                v.refresh(cx);
                            })));
                        let corner = group("Corner")
                            .child(button("−5°").on_click(cx.listener(|v, _, _, cx| {
                                v.request.corner = (v.request.corner - 5).max(0);
                                v.refresh(cx);
                            })))
                            .child(request.corner.to_string())
                            .child(button("+5°").on_click(cx.listener(|v, _, _, cx| {
                                v.request.corner = (v.request.corner + 5).min(180);
                                v.refresh(cx);
                            })));
                        let simplify = group("Simplify")
                            .child(button("Finer").on_click(cx.listener(|v, _, _, cx| {
                                v.request.simplify = (v.request.simplify - 0.5).max(1.);
                                v.refresh(cx);
                            })))
                            .child(request.simplify.to_string())
                            .child(button("Coarser").on_click(cx.listener(|v, _, _, cx| {
                                v.request.simplify = (v.request.simplify + 0.5).min(30.);
                                v.refresh(cx);
                            })));
                        d.child(precision).child(speckle).child(corner).child(simplify)
                    }),
            ))
            .when(request.advanced && !self.converting, |d| d.child(self.controls(cx)))
            .when(!request.sequence.is_empty(), |d| {
                d.child(format!(
                    "Frame 1 of {} · sequence preview",
                    request.sequence.len() + 1
                ))
            })
            .child(self.status.clone())
            .child(
                div()
                    .flex()
                    .gap_2()
                    .justify_end()
                    .when(!self.converting, |row| row.child(
                        button(if request.advanced {
                            "Basic options"
                        } else {
                            "Advanced options"
                        })
                        .on_click(cx.listener(|v, _, _, cx| {
                            v.request.advanced = !v.request.advanced;
                            v.field = None;
                            v.menu = None;
                            v.refresh(cx);
                        })),
                    ))
                    .child(button("Cancel").on_click(|_, w, _| w.remove_window()))
                    .child(if self.result.is_some() && self.field.is_none() {
                        button("Apply").on_click(cx.listener(|v, _, w, cx| v.apply(w, cx)))
                    } else {
                        button("Apply").cursor_default().opacity(0.45)
                    }),
            )
    }
}

pub(super) fn edit(request: Request) -> Result<Value, String> {
    let source = Arc::new(Source::open(&request)?);
    let input = preview::original(&source);
    let value = Rc::new(RefCell::new(Ok(Value::Null)));
    let copy = value.clone();
    Application::new().run(move |cx: &mut App| {
        cx.on_window_closed(|cx| {
            if cx.windows().is_empty() {
                cx.quit();
            }
        })
        .detach();
        let bounds = Bounds::centered(None, size(px(950.), px(570.)), cx);
        let outcome = copy.clone();
        if let Err(error) = cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                ..Default::default()
            },
            move |w, cx| {
                w.set_window_title("Hephaestus · Drawing");
                cx.new(|cx| {
                    let mut view = Editor {
                        request,
                        source,
                        input,
                        result: None,
                        preview: None,
                        status: String::new(),
                        revision: Arc::new(AtomicU64::new(0)),
                        tracing: false,
                        converting: false,
                        focus: cx.focus_handle(),
                        field: None,
                        menu: None,
                        outcome,
                    };
                    view.refresh(cx);
                    view
                })
            },
        ) {
            *copy.borrow_mut() = Err(error.to_string());
            cx.quit();
        } else {
            cx.activate(true);
        }
    });
    value.replace(Ok(Value::Null))
}
