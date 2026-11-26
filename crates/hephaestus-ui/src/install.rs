use gpui::{
    App, Application, Bounds, Context, PathPromptOptions, Window, WindowBounds, WindowOptions, div,
    prelude::*, px, rgb, size,
};
use std::{cell::RefCell, collections::BTreeSet, ffi::OsString, path::PathBuf, rc::Rc};

const MODULES: [(&str, &str); 7] = [
    ("drawing", "Drawing"),
    ("mask", "Mask"),
    ("motion", "Motion"),
    ("warp", "Warp"),
    ("timing", "Timing"),
    ("blur", "Blur"),
    ("muxing", "Muxing"),
];

struct Installer {
    home: PathBuf,
    profile: PathBuf,
    host: &'static str,
    modules: BTreeSet<String>,
    installed: BTreeSet<String>,
    missing_host: bool,
    estimate: String,
    revision: u64,
    status: String,
    busy: bool,
    completed: bool,
}

impl Installer {
    fn load_modules(&mut self) {
        self.installed = hephaestus_package::installed_modules(&self.home);
        self.modules = if self.installed.is_empty() {
            MODULES.iter().map(|&(id, _)| id.to_owned()).collect()
        } else {
            self.installed.clone()
        };
    }

    fn estimate(&mut self, cx: &mut Context<Self>) {
        self.revision += 1;
        let revision = self.revision;
        let (home, profile, modules, host) = (
            self.home.clone(),
            self.profile.clone(),
            self.modules.clone(),
            self.host,
        );
        self.estimate = "Calculating download size…".into();
        let calculation = cx.background_executor().spawn(async move {
            let missing_host = hephaestus_package::host::missing_existing(host, &profile);
            (
                hephaestus_package::download_size(&home, &profile, &modules, host),
                missing_host,
            )
        });
        cx.spawn(async move |view, cx| {
            let (result, missing_host) = calculation.await;
            let _ = view.update(cx, |view, cx| {
                if view.revision == revision {
                    view.missing_host = missing_host;
                    view.estimate = match result {
                        Ok(0) => "Download size: 0 MB".into(),
                        Ok(bytes) => {
                            format!("Estimated download: {:.1} MB", bytes as f64 / 1_000_000.)
                        }
                        Err(error) => format!("Download size unavailable: {error}"),
                    };
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn browse(&mut self, profile: bool, cx: &mut Context<Self>) {
        let dialog = cx.prompt_for_paths(PathPromptOptions {
            files: false,
            directories: true,
            multiple: false,
            prompt: Some("Choose folder".into()),
        });
        cx.spawn(async move |view, cx| {
            let result = dialog.await;
            let _ = view.update(cx, |view, cx| {
                match result {
                    Ok(Ok(Some(paths))) => {
                        if let Some(path) = paths.into_iter().next() {
                            let previous_home = view.home.clone();
                            if profile {
                                if hephaestus_package::default_home(&view.profile)
                                    .ok()
                                    .as_ref()
                                    == Some(&view.home)
                                {
                                    if let Ok(home) = hephaestus_package::default_home(&path) {
                                        view.home = home;
                                    }
                                }
                                view.profile = path;
                                view.host = "auto";
                            } else {
                                view.home = path;
                            }
                            if view.home != previous_home {
                                view.load_modules();
                            }
                            view.estimate(cx);
                        }
                    }
                    Ok(Err(error)) => view.status = error.to_string(),
                    Err(error) => view.status = error.to_string(),
                    _ => {}
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn start(&mut self, all: bool, cx: &mut Context<Self>) {
        if all {
            self.modules
                .extend(MODULES.iter().map(|&(id, _)| id.to_owned()));
        }
        let modules = self.modules.iter().cloned().collect::<Vec<_>>().join(",");
        let args = vec![
            OsString::from("--home"),
            self.home.clone().into_os_string(),
            "--aegisub".into(),
            self.profile.clone().into_os_string(),
            "--host".into(),
            self.host.into(),
            "--modules".into(),
            modules.into(),
        ];
        self.busy = true;
        self.status = "Verifying and installing selected resources…".into();
        let installation = cx
            .background_executor()
            .spawn(async move { hephaestus_package::run(&args) });
        cx.spawn(async move |view, cx| {
            let result = installation.await;
            let _ = view.update(cx, |view, cx| {
                view.completed = result.is_ok();
                view.status = result
                    .err()
                    .unwrap_or_else(|| "Installation complete.".into());
                view.busy = false;
                if !view.completed {
                    view.estimate(cx);
                }
                cx.notify();
            });
        })
        .detach();
        cx.notify();
    }

    fn launch(&mut self, cx: &mut Context<Self>) {
        let home = self.home.clone();
        let profile = self.profile.clone();
        let launch = cx
            .background_executor()
            .spawn(async move { hephaestus_package::host::launch(&home, &profile) });
        cx.spawn(async move |view, cx| {
            if let Err(error) = launch.await {
                let _ = view.update(cx, |view, cx| {
                    view.status = error.to_string();
                    cx.notify();
                });
            }
        })
        .detach();
    }
}

impl Render for Installer {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let mut view = div()
            .id("installation")
            .size_full()
            .overflow_y_scroll()
            .p_6()
            .flex()
            .flex_col()
            .gap_3()
            .bg(rgb(0x1c2025))
            .text_color(rgb(0xf0eee9))
            .child(super::heading("Install"));
        for (profile, label, button, path) in [
            (
                false,
                "Installation folder",
                "Choose installation folder",
                &self.home,
            ),
            (
                true,
                "Aegisub profile",
                "Choose Aegisub profile",
                &self.profile,
            ),
        ] {
            let row = div()
                .flex()
                .items_center()
                .gap_2()
                .child(div().flex_1().truncate().child(path.display().to_string()))
                .when(!self.busy && !self.completed, |d| {
                    d.child(
                        super::button(button, false)
                            .on_click(cx.listener(move |v, _, _, cx| v.browse(profile, cx))),
                    )
                });
            view = view.child(label).child(row);
        }
        let mut hosts = div().flex().flex_wrap().gap_2();
        for (mode, label) in [
            ("auto", "Detect automatically"),
            ("managed", "Download Aegisub"),
            ("existing", "Use existing copy"),
        ] {
            hosts = hosts.child(super::button(label, self.host == mode).when(
                !self.busy && !self.completed,
                |button| {
                    button.on_click(cx.listener(move |view, _, _, cx| {
                        view.host = mode;
                        if mode == "managed"
                            && let Some(appdata) = std::env::var_os("APPDATA")
                        {
                            view.profile = PathBuf::from(appdata).join("Aegisub");
                        }
                        view.estimate(cx);
                        cx.notify();
                    }))
                },
            ));
        }
        view = view
            .child(if self.missing_host {
                "This profile requires 64-bit Aegisub with LuaJIT and video frame access."
            } else {
                "Aegisub"
            })
            .child(hosts);
        let mut tools = div().flex().flex_wrap().gap_2();
        for (module, label) in MODULES {
            let active = self.modules.contains(module);
            let installed = self.installed.contains(module);
            tools = tools.child(
                super::button(label, active)
                    .when(installed, |b| b.cursor_default().opacity(0.65))
                    .when(!self.busy && !self.completed && !installed, |b| {
                        b.on_click(cx.listener(move |v, _, _, cx| {
                            if !v.modules.remove(module) {
                                v.modules.insert(module.into());
                            }
                            v.estimate(cx);
                            cx.notify();
                        }))
                    }),
            );
        }
        view.child(if self.installed.is_empty() {
            "Tools"
        } else {
            "Tools · Installed tools stay selected"
        })
        .child(tools)
        .when(!self.completed, |d| d.child(self.estimate.clone()))
        .child(self.status.clone())
        .child(div().flex_1())
        .child(
            div()
                .flex()
                .justify_end()
                .gap_2()
                .when(
                    !self.busy
                        && !self.missing_host
                        && (self.completed || self.home.join("native.json").is_file()),
                    |d| {
                        d.child(
                            super::button("Open Aegisub", false)
                                .on_click(cx.listener(|view, _, _, cx| view.launch(cx))),
                        )
                    },
                )
                .when(!self.busy, |d| {
                    d.child(
                        super::button(if self.completed { "Close" } else { "Cancel" }, false)
                            .on_click(|_, w, _| w.remove_window()),
                    )
                })
                .when(
                    !self.busy && !self.completed && !self.modules.is_empty(),
                    |d| {
                        d.child(
                            super::button(
                                if self.modules.len() == MODULES.len() {
                                    if self.installed.len() == MODULES.len() {
                                        "Update all"
                                    } else {
                                        "Install all"
                                    }
                                } else if self.modules == self.installed {
                                    "Update installed"
                                } else {
                                    "Install selected"
                                },
                                true,
                            )
                            .on_click(cx.listener(|v, _, _, cx| v.start(false, cx))),
                        )
                    },
                )
                .when(
                    !self.busy && !self.completed && self.modules.len() < MODULES.len(),
                    |d| {
                        d.child(
                            super::button("Install all", self.modules.is_empty())
                                .on_click(cx.listener(|v, _, _, cx| v.start(true, cx))),
                        )
                    },
                ),
        )
    }
}

pub fn open(home: PathBuf, profile: PathBuf) -> Result<(), String> {
    let result = Rc::new(RefCell::new(Ok(())));
    let copy = result.clone();
    Application::new()
        .with_assets(super::Artwork)
        .run(move |cx: &mut App| {
            cx.on_window_closed(|cx| {
                if cx.windows().is_empty() {
                    cx.quit()
                }
            })
            .detach();
            let options = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(Bounds::centered(
                    None,
                    size(px(660.), px(566.)),
                    cx,
                ))),
                ..Default::default()
            };
            if let Err(error) = cx.open_window(options, move |w, cx| {
                w.set_window_title("Hephaestus · Install");
                let installer = cx.new(|cx| {
                    let mut installer = Installer {
                        home,
                        profile,
                        host: "auto",
                        modules: BTreeSet::new(),
                        installed: BTreeSet::new(),
                        missing_host: false,
                        estimate: String::new(),
                        revision: 0,
                        status: String::new(),
                        busy: false,
                        completed: false,
                    };
                    installer.load_modules();
                    installer.estimate(cx);
                    installer
                });
                let weak = installer.downgrade();
                w.on_window_should_close(cx, move |_, cx| {
                    weak.upgrade()
                        .is_none_or(|installer| !installer.read(cx).busy)
                });
                installer
            }) {
                *copy.borrow_mut() = Err(error.to_string());
                cx.quit();
            } else {
                cx.activate(true);
            }
        });
    result.replace(Ok(()))
}
