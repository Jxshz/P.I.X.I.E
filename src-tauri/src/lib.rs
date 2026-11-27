use std::sync::atomic::{AtomicBool, Ordering};

use tauri::{AppHandle, Manager};

#[cfg(not(any(target_os = "android", target_os = "ios")))]
use tauri::{
    image::Image,
    menu::{Menu, MenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    WindowEvent,
};
#[cfg(not(any(target_os = "android", target_os = "ios")))]
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

#[derive(Default)]
pub struct HudState {
    pub pinned: AtomicBool,
}

#[tauri::command]
fn set_hud_pinned(pinned: bool, state: tauri::State<'_, HudState>) -> bool {
    state.pinned.store(pinned, Ordering::SeqCst);
    pinned
}

#[tauri::command]
fn is_hud_pinned(state: tauri::State<'_, HudState>) -> bool {
    state.pinned.load(Ordering::SeqCst)
}

#[tauri::command]
fn hide_hud(window: tauri::WebviewWindow) {
    let _ = window.hide();
}

#[cfg(not(any(target_os = "android", target_os = "ios")))]
fn show_and_focus_hud(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.center();
        let _ = window.show();
        let _ = window.set_focus();
        let _ = window.eval(
            "setTimeout(() => { const el = document.getElementById('user-input'); if (el) el.focus(); }, 30);",
        );
    }
}

#[cfg(not(any(target_os = "android", target_os = "ios")))]
fn toggle_hud(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        match window.is_visible() {
            Ok(true) => {
                let _ = window.hide();
            }
            _ => {
                show_and_focus_hud(app);
            }
        }
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let builder = tauri::Builder::default()
        .manage(HudState::default())
        .invoke_handler(tauri::generate_handler![
            set_hud_pinned,
            is_hud_pinned,
            hide_hud
        ]);

    #[cfg(not(any(target_os = "android", target_os = "ios")))]
    let builder = {
        let hud_shortcut = Shortcut::new(Some(Modifiers::ALT), Code::Space);
        builder
            .plugin(
                tauri_plugin_global_shortcut::Builder::new()
                    .with_handler(move |app, shortcut, event| {
                        if shortcut == &hud_shortcut && event.state() == ShortcutState::Pressed {
                            toggle_hud(app);
                        }
                    })
                    .build(),
            )
            .setup(move |app| {
                #[cfg(target_os = "macos")]
                app.set_activation_policy(tauri::ActivationPolicy::Accessory);

                if let Err(err) = app.global_shortcut().register(hud_shortcut) {
                    eprintln!("Warning: Failed to register Option+Space global shortcut: {err}");
                }

                let toggle_item = MenuItem::with_id(
                    app,
                    "toggle",
                    "Toggle P.I.X.I.E. (⌥Space)",
                    true,
                    None::<&str>,
                )?;
                let kill_switch_item = MenuItem::with_id(
                    app,
                    "kill_switch",
                    "Emergency Kill Switch",
                    true,
                    None::<&str>,
                )?;
                let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;

                let tray_menu =
                    Menu::with_items(app, &[&toggle_item, &kill_switch_item, &quit_item])?;

                let tray_icon = Image::from_bytes(include_bytes!("../icons/tray-icon.png"))?;

                TrayIconBuilder::with_id("pixie-tray")
                    .icon(tray_icon)
                    .icon_as_template(true)
                    .tooltip("P.I.X.I.E.")
                    .menu(&tray_menu)
                    .show_menu_on_left_click(false)
                    .on_menu_event(|app, event| match event.id.as_ref() {
                        "toggle" => toggle_hud(app),
                        "kill_switch" => {
                            show_and_focus_hud(app);
                            if let Some(window) = app.get_webview_window("main") {
                                let _ = window.eval(
                                    "window.pixieActivateKillSwitch && window.pixieActivateKillSwitch();",
                                );
                            }
                        }
                        "quit" => app.exit(0),
                        _ => {}
                    })
                    .on_tray_icon_event(|tray, event| {
                        if let TrayIconEvent::Click {
                            button: MouseButton::Left,
                            button_state: MouseButtonState::Up,
                            ..
                        } = event
                        {
                            toggle_hud(tray.app_handle());
                        }
                    })
                    .build(app)?;

                Ok(())
            })
            .on_window_event(|window, event| {
                if let WindowEvent::Focused(false) = event {
                    let state = window.state::<HudState>();
                    if !state.pinned.load(Ordering::SeqCst) {
                        let _ = window.hide();
                    }
                }
            })
    };

    #[cfg(any(target_os = "android", target_os = "ios"))]
    let builder = builder.setup(|app| {
        if let Some(window) = app.get_webview_window("main") {
            let _ = window.show();
        }
        Ok(())
    });

    builder
        .run(tauri::generate_context!())
        .expect("error while running P.I.X.I.E. HUD");
}
