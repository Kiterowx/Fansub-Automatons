use std::{borrow::Cow, cell::RefCell, path::PathBuf, rc::Rc};

pub mod install;
pub mod muxing;
pub mod mask;

use gpui::{
    App, Application, Bounds, Context, PathPromptOptions, Window, WindowBounds, WindowOptions, div,
    prelude::*, px, rgb, size,
};

#[derive(Clone, Copy, PartialEq)]
pub enum Device {
    Auto,
    Cpu,
    Cuda,
    DirectMl,
}

impl Device {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Cpu => "cpu",
            Self::Cuda => "cuda",
            Self::DirectMl => "directml",
        }
    }

    pub fn parse(name: &str) -> Option<Self> {
        [Self::Auto, Self::Cpu, Self::Cuda, Self::DirectMl]
            .into_iter()
            .find(|d| d.as_str() == name)
    }
}

#[derive(Clone)]
pub struct Settings {
    pub home: PathBuf,
    pub separator: Option<PathBuf>,
    pub separator_models: Option<PathBuf>,
    pub device: Device,
    pub available: Vec<Device>,
    pub adapter: Option<String>,
}

type Outcome = Rc<RefCell<Result<Option<Settings>, String>>>;

struct Configure {
    settings: Settings,
    outcome: Outcome,
    error: Option<String>,
}

#[derive(Clone, Copy)]
enum Folder { Separator, Models }

const WORDMARK: &str = "hephaestus.svg";

struct Artwork;

impl gpui::AssetSource for Artwork {
    fn load(&self, name: &str) -> gpui::Result<Option<Cow<'static, [u8]>>> {
        let bytes = include_bytes!("../../../assets/hephaestus.svg");
        Ok((name == WORDMARK).then(|| Cow::Borrowed(bytes.as_slice())))
    }

    fn list(&self, path: &str) -> gpui::Result<Vec<gpui::SharedString>> {
        if path.is_empty() {
            Ok(vec![WORDMARK.into()])
        } else {
            Ok(vec![])
        }
    }
}

fn heading(label: &'static str) -> gpui::Div {
    let logo = gpui::ImageSource::Resource(gpui::Resource::Embedded(WORDMARK.into()));
    div()
        .flex()
        .items_center()
        .justify_between()
        .child(gpui::img(logo).w(px(224.)).h(px(56.)))
        .child(div().text_xl().child(label))
}

fn button(label: &'static str, selected: bool) -> gpui::Stateful<gpui::Div> {
    div()
        .id(label)
        .cursor_pointer()
        .rounded_md()
        .px_3()
        .py_1()
        .bg(rgb(if selected { 0x6a4727 } else { 0x33373e }))
        .hover(|el| el.bg(rgb(if selected { 0x795332 } else { 0x424750 })))
        .child(label)
}

impl Configure {
    fn browse(&mut self, folder: Folder, cx: &mut Context<Self>) {
        let paths = cx.prompt_for_paths(PathPromptOptions {
            files: false,
            directories: true,
            multiple: false,
            prompt: Some("Choose folder".into()),
        });
        cx.spawn(async move |view, cx| {
            let result = paths.await;
            let _ = view.update(cx, |view, cx| {
                match result {
                    Ok(Ok(Some(paths))) => {
                        if let Some(path) = paths.into_iter().next() {
                            match folder {
                                Folder::Separator => view.settings.separator = Some(path),
                                Folder::Models => view.settings.separator_models = Some(path),
                            }
                            view.error = None;
                        }
                    }
                    Ok(Ok(None)) => {}
                    Ok(Err(error)) => view.error = Some(error.to_string()),
                    Err(error) => view.error = Some(error.to_string()),
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn folder(&self, folder:Folder, label:&'static str, path: Option<&PathBuf>, cx:&mut Context<Self>) -> gpui::Div {
        let mut row=div().flex().items_center().gap_2().child(div().flex_1().truncate()
            .child(path.map_or_else(||"Automatic".to_string(),|p|p.display().to_string())))
            .child(button(label,false).on_click(cx.listener(move|v,_,_,cx|v.browse(folder,cx))));
        if path.is_some() {
            let id=if matches!(folder,Folder::Models){"Reset models"}else{"Reset runtime"};
            row=row.child(button(id,false).on_click(cx.listener(move|v,_,_,cx|{
                match folder {Folder::Models=>v.settings.separator_models=None,Folder::Separator=>v.settings.separator=None}
                cx.notify();
            })));
        }
        row
    }
}

impl Render for Configure {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let mut devices = div().flex().gap_2();
        for (device, label) in [
            (Device::Auto, "Auto"),
            (Device::Cpu, "CPU"),
            (Device::Cuda, "CUDA"),
            (Device::DirectMl, "DirectML · Mask"),
        ] {
            if !self.settings.available.contains(&device) {continue;}
            devices = devices.child(button(label, self.settings.device == device).on_click(
                cx.listener(move |view, _, _, cx| {
                    view.settings.device = device;
                    cx.notify();
                }),
            ));
        }
        div()
            .size_full()
            .p_6()
            .flex()
            .flex_col()
            .gap_3()
            .bg(rgb(0x1c2025))
            .text_color(rgb(0xf0eee9))
            .child(heading("Configure"))
            .child("Installation folder")
            .child(div().truncate().child(self.settings.home.display().to_string()))
            .child("Vocal separator")
            .child(self.folder(Folder::Separator,"Choose runtime",self.settings.separator.as_ref(),cx))
            .child(self.folder(Folder::Models,"Choose models",self.settings.separator_models.as_ref(),cx))
            .child("Compute device")
            .child(devices)
            .children(self.settings.adapter.clone())
            .children(self.error.clone())
            .child(div().flex_1())
            .child(
                div()
                    .flex()
                    .justify_end()
                    .gap_2()
                    .child(button("Cancel", false).on_click(|_, window, _| window.remove_window()))
                    .child(
                        button("Save", true).on_click(cx.listener(|view, _, window, _| {
                            *view.outcome.borrow_mut() = Ok(Some(view.settings.clone()));
                            window.remove_window();
                        })),
                    ),
            )
    }
}

pub fn configure(settings: Settings) -> Result<Option<Settings>, String> {
    let result: Outcome = Rc::new(RefCell::new(Ok(None)));
    let outcome = Rc::clone(&result);
    Application::new().with_assets(Artwork).run(move |cx: &mut App| {
        cx.on_window_closed(|cx| {
            if cx.windows().is_empty() {
                cx.quit();
            }
        })
        .detach();
        let bounds = Bounds::centered(None, size(px(620.), px(542.)), cx);
        let options = WindowOptions {
            window_bounds: Some(WindowBounds::Windowed(bounds)),
            ..Default::default()
        };
        let output = Rc::clone(&outcome);
        if let Err(error) = cx.open_window(options, move |window, cx| {
            window.set_window_title("Hephaestus · Configure");
            cx.new(|_| Configure {
                settings,
                outcome: output,
                error: None,
            })
        }) {
            *outcome.borrow_mut() = Err(error.to_string());
            cx.quit();
        } else {
            cx.activate(true);
        }
    });
    result.replace(Ok(None))
}
