use super::Export;
use crate::{audible, ui::Player};
use gpui::{
    App, Application, Bounds, Context, PathPromptOptions, Window, WindowBounds, WindowOptions, div,
    prelude::*, px, rgb, size,
};
use std::{cell::RefCell, path::Path, rc::Rc};

#[derive(Clone, Copy, PartialEq)]
enum Field {
    Source,
    Output,
    Video,
}

struct Form {
    request: Export,
    result: Rc<RefCell<Result<Option<Export>, String>>>,
    error: Option<String>,
    player: Player,
    offset: i64,
}

fn button(label: &'static str, selected: bool) -> gpui::Stateful<gpui::Div> {
    div()
        .id(label)
        .cursor_pointer()
        .rounded_md()
        .px_3()
        .py_1()
        .bg(rgb(if selected { 0x705033 } else { 0x343a41 }))
        .hover(|d| d.bg(rgb(0x51575f)))
        .child(label)
}

impl Form {
    fn browse(&mut self, field: Field, cx: &mut Context<Self>) {
        let paths = cx.prompt_for_paths(PathPromptOptions {
            files: field != Field::Output,
            directories: field == Field::Output,
            multiple: false,
            prompt: Some("Select".into()),
        });
        cx.spawn(async move |view, cx| {
            let paths = paths.await;
            let _ = view.update(cx, |v, cx| {
                match paths {
                    Ok(Ok(Some(paths))) => {
                        if let Some(p) = paths.into_iter().next() {
                            let r = &mut v.request;
                            match field {
                                Field::Source => {
                                    if r.output.as_os_str().is_empty()
                                        || r.source.parent() == Some(r.output.as_path())
                                    {
                                        r.output = p.parent().unwrap_or(Path::new("")).to_owned();
                                    }
                                    r.source = p;
                                    v.offset = 0;
                                }
                                Field::Output => r.output = p,
                                Field::Video => r.video = Some(p),
                            }
                            v.error = None;
                        }
                    }
                    Ok(Err(e)) => v.error = Some(e.to_string()),
                    _ => {}
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn line(
        &self,
        field: Field,
        path: Option<&Path>,
        label: &'static str,
        cx: &mut Context<Self>,
    ) -> gpui::Div {
        let text = path
            .filter(|p| !p.as_os_str().is_empty())
            .map_or_else(|| "Choose a location".into(), |p| p.display().to_string());
        div()
            .flex()
            .gap_2()
            .items_center()
            .child(div().flex_1().truncate().child(text))
            .child(
                button(label, false).on_click(cx.listener(move |v, _, _, cx| v.browse(field, cx))),
            )
    }

    fn preview(&mut self, vocals: bool) -> Result<(), String> {
        let mut file = self.request.source.clone();
        if vocals {
            let stem = file
                .file_stem()
                .and_then(|s| s.to_str())
                .ok_or("Choose an input file.")?;
            file = ["wav", "opus", "flac"]
                .into_iter()
                .map(|ext| self.request.output.join(format!("{stem} - Vocals.{ext}")))
                .find(|p| p.is_file())
                .ok_or("Separate the vocals before listening to them.")?;
        }
        let samples = audible(
            &self.request.ffmpeg,
            &file,
            self.offset,
            self.offset + 10000,
            if vocals { 0 } else { self.request.stream },
        )?;
        self.player.start(samples)
    }

    fn confirm(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.request.source.is_file() {
            self.error = Some("Choose an existing audio or video file.".into());
        } else if self.request.output.as_os_str().is_empty() {
            self.error = Some("Choose the output folder.".into());
        } else {
            *self.result.borrow_mut() = Ok(Some(self.request.clone()));
            window.remove_window();
            return;
        }
        cx.notify();
    }
}

impl Render for Form {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let r = &self.request;
        let mut page = div()
            .size_full()
            .p_6()
            .flex()
            .flex_col()
            .gap_2()
            .bg(rgb(0x1c2025))
            .text_color(rgb(0xf0eee9))
            .child(div().text_xl().child(title(&r.operation)))
            .child("Input file")
            .child(self.line(Field::Source, Some(&r.source), "Choose input", cx))
            .child("Output folder")
            .child(self.line(Field::Output, Some(&r.output), "Choose output", cx));
        if matches!(
            r.operation.as_str(),
            "signals" | "retimes" | "spectral" | "envelope"
        ) {
            let mut row = div().flex().flex_wrap().gap_2();
            for (value, label) in [
                ("signals", "Timing set"),
                ("retimes", "Silence, speech and flux"),
                ("envelope", "RMS envelope"),
                ("spectral", "Spectrum"),
            ] {
                row = row.child(button(label, r.operation == value).on_click(cx.listener(
                    move |v, _, _, cx| {
                        v.request.operation = value.into();
                        cx.notify();
                    },
                )));
            }
            page = page.child("Signals to export").child(row);
        }
        if r.operation == "all" {
            let mut row = self.line(Field::Video, r.video.as_deref(), "Choose video", cx);
            if r.video.is_some() {
                row = row.child(button("Clear video", false).on_click(cx.listener(
                    |v, _, _, cx| {
                        v.request.video = None;
                        cx.notify();
                    },
                )));
            }
            page = page.child("Video for keyframes").child(row);
        }
        if matches!(r.operation.as_str(), "isolate" | "all") {
            let mut profile = div().flex().gap_2().items_center().child("Separation");
            for (value, label) in [("quality", "BS-RoFormer"), ("fast", "MDX-Net")] {
                profile = profile.child(
                    button(label, r.profile.as_deref().unwrap_or("quality") == value).on_click(
                        cx.listener(move |v, _, _, cx| {
                            v.request.profile = Some(value.into());
                            cx.notify();
                        }),
                    ),
                );
            }
            let mut format = div().flex().gap_2().items_center().child("Vocals");
            for (value, label) in [("opus", "Opus"), ("wav", "WAV")] {
                format = format.child(
                    button(label, r.format.as_deref().unwrap_or("opus") == value).on_click(
                        cx.listener(move |v, _, _, cx| {
                            v.request.format = Some(value.into());
                            cx.notify();
                        }),
                    ),
                );
            }
            let mut audition = div()
                .flex()
                .items_center()
                .gap_2()
                .child(format!("{} s", self.offset / 1000));
            for (name, delta) in [("−10 s", -10000), ("+10 s", 10000)] {
                audition = audition.child(button(name, false).on_click(cx.listener(
                    move |v, _, _, cx| {
                        v.offset = (v.offset + delta).max(0);
                        cx.notify();
                    },
                )));
            }
            for (name, vocals) in [("Play mix", false), ("Play vocals", true)] {
                audition = audition.child(button(name, false).on_click(cx.listener(
                    move |v, _, _, cx| {
                        v.error = v.preview(vocals).err();
                        cx.notify();
                    },
                )));
            }
            page = page.child(profile).child(format).child(audition);
        }
        page.child(
            div()
                .flex()
                .child(
                    button("Replace existing outputs", r.overwrite).on_click(cx.listener(
                        |v, _, _, cx| {
                            v.request.overwrite = !v.request.overwrite;
                            cx.notify();
                        },
                    )),
                ),
        )
        .children(self.error.clone())
        .child(div().flex_1())
        .child(
            div()
                .flex()
                .justify_end()
                .gap_2()
                .child(button("Cancel", false).on_click(|_, w, _| w.remove_window()))
                .child(button("Run", true).on_click(cx.listener(|v, _, w, cx| v.confirm(w, cx)))),
        )
    }
}

fn title(operation: &str) -> &'static str {
    match operation {
        "isolate" => "Separate vocals",
        "all" => "Vocals and timing signals",
        "keyframes" => "Keyframes",
        _ => "Timing signals",
    }
}

pub(super) fn select(request: Export) -> Result<Option<Export>, String> {
    let result = Rc::new(RefCell::new(Ok(None)));
    let saved = Rc::clone(&result);
    Application::new().run(move |cx: &mut App| {
        cx.on_window_closed(|cx| {
            if cx.windows().is_empty() {
                cx.quit();
            }
        })
        .detach();
        let bounds = Bounds::centered(
            None,
            size(
                px(650.),
                px(if request.operation == "all" {
                    530.
                } else {
                    460.
                }),
            ),
            cx,
        );
        let state = Rc::clone(&saved);
        if let Err(e) = cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                ..Default::default()
            },
            move |w, cx| {
                w.set_window_title(&format!("Hephaestus · {}", title(&request.operation)));
                cx.new(|_| Form {
                    request,
                    result: state,
                    error: None,
                    player: Player::default(),
                    offset: 0,
                })
            },
        ) {
            *saved.borrow_mut() = Err(e.to_string());
            cx.quit();
        } else {
            cx.activate(true);
        }
    });
    result.replace(Ok(None))
}
