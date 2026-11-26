use super::button;
use gpui::{
    App, Application, Bounds, Context, FocusHandle, KeyDownEvent, PathPromptOptions, Window,
    WindowBounds, WindowOptions, div, prelude::*, px, rgb, size,
};
use hephaestus_muxing::{Chapters, Composer};
use std::{cell::RefCell, path::Path, rc::Rc};

type Outcome = Rc<RefCell<Result<Option<Composer>, String>>>;

#[derive(Clone, Copy, PartialEq)]
enum Field {
    Name,
    Language,
}

#[derive(Clone, Copy)]
enum Browse {
    Tracks,
    Chapters,
    Fonts,
    Attachments,
}

#[derive(Clone)]
struct DragTrack {
    index: usize,
    label: String,
}

impl Render for DragTrack {
    fn render(&mut self, _: &mut Window, _: &mut Context<Self>) -> impl IntoElement {
        div()
            .rounded_md()
            .px_3()
            .py_1()
            .bg(rgb(0x47423b))
            .text_color(rgb(0xffffff))
            .child(self.label.clone())
    }
}

struct Editor {
    project: Composer,
    active: usize,
    editing: Option<Field>,
    replace_text: bool,
    focus: FocusHandle,
    error: Option<String>,
    outcome: Outcome,
}

impl Editor {
    fn move_track(&mut self, from: usize, to: usize) {
        if from != to && from < self.project.rows.len() && to < self.project.rows.len() {
            let row = self.project.rows.remove(from);
            self.project.rows.insert(to, row);
            self.active = to;
            self.editing = None;
        }
    }

    fn type_text(&mut self, event: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let Some(field) = self.editing else { return };
        let ks = &event.keystroke;
        let row = &mut self.project.rows[self.active];
        let text = match field {
            Field::Name => &mut row.name,
            Field::Language => &mut row.language,
        };
        match ks.key.as_str() {
            "escape" | "enter" => self.editing = None,
            "a" if ks.modifiers.control || ks.modifiers.platform => self.replace_text = true,
            "backspace" | "delete" => {
                if self.replace_text {
                    text.clear();
                } else {
                    text.pop();
                }
                self.replace_text = false;
            }
            _ => {
                let value = if (ks.modifiers.control || ks.modifiers.platform) && ks.key == "v" {
                    cx.read_from_clipboard().and_then(|v| v.text())
                } else if !ks.modifiers.control && !ks.modifiers.platform {
                    ks.key_char.clone()
                } else {
                    None
                };
                if let Some(value) = value {
                    if self.replace_text {
                        text.clear();
                    }
                    self.replace_text = false;
                    text.extend(value.chars().filter(|c| !c.is_control()));
                }
            }
        }
        cx.notify();
    }

    fn input(
        &self,
        label: &'static str,
        field: Field,
        value: String,
        cx: &Context<Self>,
    ) -> impl IntoElement {
        let focused = self.editing == Some(field);
        div()
            .flex_1()
            .flex()
            .flex_col()
            .gap_1()
            .child(div().text_xs().text_color(rgb(0xb8b8b8)).child(label))
            .child(
                div()
                    .id(label)
                    .rounded_md()
                    .px_3()
                    .py_1()
                    .min_h(px(30.))
                    .bg(rgb(if focused { 0x504635 } else { 0x30343b }))
                    .flex()
                    .child(
                        div()
                            .when(focused && self.replace_text && !value.is_empty(), |text| {
                                text.bg(rgb(0xf2bb6a)).text_color(rgb(0x1c2025))
                            })
                            .child(if focused && (!self.replace_text || value.is_empty()) {
                                format!("{value}▏")
                            } else {
                                value
                            }),
                    )
                    .on_click(cx.listener(move |view, _, window, cx| {
                        view.editing = Some(field);
                        view.replace_text = true;
                        view.focus.focus(window);
                        cx.notify();
                    })),
            )
    }

    fn browse(&mut self, kind: Browse, cx: &mut Context<Self>) {
        let paths = cx.prompt_for_paths(PathPromptOptions {
            files: !matches!(kind, Browse::Fonts),
            directories: matches!(kind, Browse::Fonts),
            multiple: !matches!(kind, Browse::Chapters),
            prompt: Some(
                match kind {
                    Browse::Tracks => "Add media tracks",
                    Browse::Chapters => "Choose XML or OGM chapters",
                    Browse::Fonts => "Add font folders",
                    Browse::Attachments => "Add attachments",
                }
                .into(),
            ),
        });
        cx.spawn(async move |view, cx| {
            let result = paths.await;
            let _ = view.update(cx, |view, cx| {
                match result {
                    Ok(Ok(Some(paths))) => {
                        view.error = None;
                        for path in paths {
                            match kind {
                                Browse::Tracks => {
                                    if let Err(e) = view.project.add_source(&path) {
                                        view.error = Some(e);
                                        break;
                                    }
                                }
                                Browse::Chapters => {
                                    view.project.chapters = Some(Chapters::File(path))
                                }
                                Browse::Fonts => {
                                    if !view.project.font_dirs.contains(&path) {
                                        view.project.font_dirs.push(path);
                                    }
                                }
                                Browse::Attachments => {
                                    if !view.project.attachments.contains(&path) {
                                        view.project.attachments.push(path);
                                    }
                                }
                            }
                        }
                    }
                    Ok(Ok(None)) => {}
                    Ok(Err(e)) => view.error = Some(e.to_string()),
                    Err(e) => view.error = Some(e.to_string()),
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn output(&mut self, cx: &mut Context<Self>) {
        let p = &self.project.output;
        let paths = cx.prompt_for_new_path(
            p.parent().unwrap_or(Path::new(".")),
            p.file_name().and_then(|n| n.to_str()),
        );
        cx.spawn(async move |view, cx| {
            let result = paths.await;
            let _ = view.update(cx, |view, cx| {
                match result {
                    Ok(Ok(Some(path))) => {
                        view.project.output = path;
                        view.error = None;
                    }
                    Ok(Ok(None)) => {}
                    Ok(Err(e)) => view.error = Some(e.to_string()),
                    Err(e) => view.error = Some(e.to_string()),
                }
                cx.notify();
            });
        })
        .detach();
    }
}

impl Render for Editor {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let mut tracks = div()
            .id("track-list")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .flex()
            .flex_col()
            .gap_1();
        for (i, row) in self.project.rows.iter().enumerate() {
            let drag = DragTrack {
                index: i,
                label: row.source_label.clone(),
            };
            tracks = tracks.child(
                div()
                    .id(("track", i))
                    .flex()
                    .items_center()
                    .gap_3()
                    .px_3()
                    .py_1()
                    .rounded_md()
                    .bg(rgb(if self.active == i { 0x47433b } else { 0x262a30 }))
                    .cursor_pointer()
                    .child(
                        div()
                            .id(("include", i))
                            .w(px(26.))
                            .child(if row.selected { "☑" } else { "☐" })
                            .on_click(cx.listener(move |v, _, _, cx| {
                                v.project.rows[i].selected = !v.project.rows[i].selected;
                                v.active = i;
                                v.editing = None;
                                cx.notify();
                                cx.stop_propagation();
                            })),
                    )
                    .child(div().w(px(76.)).text_sm().child(row.kind.clone()))
                    .child(
                        div()
                            .flex_1()
                            .truncate()
                            .child(format!("{} · {}", row.source_label, row.id)),
                    )
                    .child(
                        div()
                            .w(px(95.))
                            .truncate()
                            .text_sm()
                            .child(row.codec.clone()),
                    )
                    .child(div().w(px(72.)).truncate().child(row.language.clone()))
                    .on_click(cx.listener(move |v, _, _, cx| {
                        v.active = i;
                        v.editing = None;
                        cx.notify();
                    }))
                    .on_drag(drag, |d, _, _, cx| cx.new(|_| d.clone()))
                    .on_drop(cx.listener(move |v, d: &DragTrack, _, cx| {
                        v.move_track(d.index, i);
                        cx.notify();
                    })),
            );
        }
        let mut view =
            div()
                .size_full()
                .p_5()
                .flex()
                .flex_col()
                .gap_3()
                .bg(rgb(0x1c2025))
                .text_color(rgb(0xf0eee9))
                .track_focus(&self.focus)
                .on_key_down(cx.listener(Self::type_text))
                .child(
                    div()
                        .flex()
                        .justify_between()
                        .items_center()
                        .child(div().text_xl().child("Muxing"))
                        .child(
                            div()
                                .flex()
                                .gap_2()
                                .child(button("Add tracks", false).on_click(
                                    cx.listener(|v, _, _, cx| v.browse(Browse::Tracks, cx)),
                                ))
                                .child(button("↑", false).on_click(cx.listener(|v, _, _, cx| {
                                    v.move_track(v.active, v.active.saturating_sub(1));
                                    cx.notify();
                                })))
                                .child(button("↓", false).on_click(cx.listener(|v, _, _, cx| {
                                    v.move_track(v.active, v.active + 1);
                                    cx.notify();
                                }))),
                        ),
                )
                .child(tracks);
        if let Some(r) = self.project.rows.get(self.active) {
            let mut flags = div().flex().gap_2();
            for (k, (label, enabled)) in [
                ("Default", r.default),
                ("Forced", r.forced),
                ("Hearing impaired", r.hearing_impaired),
            ]
            .into_iter()
            .enumerate()
            {
                flags = flags.child(button(label, enabled).on_click(cx.listener(
                    move |v, _, _, cx| {
                        let row = &mut v.project.rows[v.active];
                        let flag = match k {
                            0 => &mut row.default,
                            1 => &mut row.forced,
                            _ => &mut row.hearing_impaired,
                        };
                        *flag = !*flag;
                        v.editing = None;
                        cx.notify();
                    },
                )));
            }
            view = view
                .child(
                    div()
                        .flex()
                        .gap_2()
                        .child(self.input("Track name", Field::Name, r.name.clone(), cx))
                        .child(self.input(
                            "Language (BCP-47)",
                            Field::Language,
                            r.language.clone(),
                            cx,
                        )),
                )
                .child(flags);
        }
        let chapter = match &self.project.chapters {
            None => "None".into(),
            Some(Chapters::File(p)) | Some(Chapters::Source(p)) => p
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .into_owned(),
        };
        let mut chapter_row = div().flex().items_center().gap_2().child(
            div()
                .flex_1()
                .truncate()
                .child(format!("Chapters · {chapter}")),
        );
        for (i, p) in self.project.chapter_sources.iter().enumerate() {
            let value = p.clone();
            chapter_row = chapter_row.child(
                div()
                    .id(("embedded", i))
                    .cursor_pointer()
                    .rounded_md()
                    .px_2()
                    .py_1()
                    .bg(rgb(0x33373e))
                    .child(format!(
                        "From {}",
                        p.file_name().unwrap_or_default().to_string_lossy()
                    ))
                    .on_click(cx.listener(move |v, _, _, cx| {
                        v.project.chapters = Some(Chapters::Source(value.clone()));
                        cx.notify();
                    })),
            );
        }
        view.child(
            chapter_row
                .child(
                    button("XML / OGM", false)
                        .on_click(cx.listener(|v, _, _, cx| v.browse(Browse::Chapters, cx))),
                )
                .child(button("None", false).on_click(cx.listener(|v, _, _, cx| {
                    v.project.chapters = None;
                    cx.notify();
                }))),
        )
        .child(
            div()
                .flex()
                .items_center()
                .gap_2()
                .child(
                    div()
                        .flex_1()
                        .truncate()
                        .child(if self.project.font_dirs.is_empty() {
                            "Fonts · Embedded and installed".into()
                        } else {
                            format!(
                                "Font folders · {}",
                                self.project
                                    .font_dirs
                                    .iter()
                                    .map(|p| p.display().to_string())
                                    .collect::<Vec<_>>()
                                    .join(", ")
                            )
                        }),
                )
                .child(
                    button("Add font folder", false)
                        .on_click(cx.listener(|v, _, _, cx| v.browse(Browse::Fonts, cx))),
                )
                .when(!self.project.font_dirs.is_empty(), |d| {
                    d.child(button("Remove last folder", false).on_click(cx.listener(
                        |v, _, _, cx| {
                            v.project.font_dirs.pop();
                            cx.notify();
                        },
                    )))
                }),
        )
        .child(
            div()
                .flex()
                .items_center()
                .gap_2()
                .child(
                    div()
                        .flex_1()
                        .truncate()
                        .child(if self.project.attachments.is_empty() {
                            "Attachments · Embedded".to_owned()
                        } else {
                            self.project
                                .attachments
                                .iter()
                                .filter_map(|p| p.file_name())
                                .map(|n| n.to_string_lossy())
                                .collect::<Vec<_>>()
                                .join(", ")
                        }),
                )
                .child(
                    button("Add attachments", false)
                        .on_click(cx.listener(|v, _, _, cx| v.browse(Browse::Attachments, cx))),
                )
                .when(!self.project.attachments.is_empty(), |row| {
                    row.child(
                        button("Remove last", false).on_click(cx.listener(|v, _, _, cx| {
                            v.project.attachments.pop();
                            cx.notify();
                        })),
                    )
                }),
        )
        .child(
            div()
                .flex()
                .items_center()
                .gap_2()
                .child(
                    div()
                        .flex_1()
                        .truncate()
                        .child(self.project.output.display().to_string()),
                )
                .child(
                    button("Output file", false).on_click(cx.listener(|v, _, _, cx| v.output(cx))),
                ),
        )
        .children(self.error.clone())
        .child(
            div()
                .flex()
                .justify_end()
                .gap_2()
                .child(button("Cancel", false).on_click(|_, w, _| w.remove_window()))
                .child(button("Mux", true).on_click(cx.listener(|v, _, w, cx| {
                    if !v.project.rows.iter().any(|r| r.selected) {
                        v.error = Some("Select at least one track.".into());
                    } else if v.project.output.exists() {
                        v.error = Some("Choose a new output file.".into());
                    } else {
                        *v.outcome.borrow_mut() = Ok(Some(v.project.clone()));
                        w.remove_window();
                    }
                    cx.notify();
                }))),
        )
    }
}

pub fn edit(project: Composer) -> Result<Option<Composer>, String> {
    let outcome: Outcome = Rc::new(RefCell::new(Ok(None)));
    let result = Rc::clone(&outcome);
    Application::new().run(move |cx: &mut App| {
        cx.on_window_closed(|cx| {
            if cx.windows().is_empty() {
                cx.quit()
            }
        })
        .detach();
        let options = WindowOptions {
            window_bounds: Some(WindowBounds::Windowed(Bounds::centered(
                None,
                size(px(840.), px(580.)),
                cx,
            ))),
            ..Default::default()
        };
        let output = Rc::clone(&outcome);
        if let Err(e) = cx.open_window(options, move |w, cx| {
            w.set_window_title("Hephaestus · Muxing");
            cx.new(|cx| Editor {
                project,
                active: 0,
                editing: None,
                replace_text: false,
                focus: cx.focus_handle(),
                error: None,
                outcome: output,
            })
        }) {
            *outcome.borrow_mut() = Err(e.to_string());
            cx.quit();
        } else {
            cx.activate(true);
        }
    });
    result.replace(Ok(None))
}
