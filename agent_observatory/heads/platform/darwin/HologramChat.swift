// Native AppKit lifecycle, windows, URL activation and Carbon hotkey.
// Copyright (C) 2026 AccipiterTechGuy. GPL-3.0-only. Changed 2026-11-10, 2026-11-11.
import Cocoa
import SwiftUI
import Carbon
import WebKit

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let model = MacModel()
    var station: NSWindow!
    var floaters: [String: NSWindow] = [:]
    var hotkey: EventHotKeyRef?
    var eventHandler: EventHandlerRef?
    var hotkeyLane: String?   // the lane a held global PTT belongs to, until release
    var initialURL: URL?
    var cleanedUp = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        buildMenu()
        station = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1080, height: 830),
                           styleMask: [.titled, .closable, .miniaturizable, .resizable],
                           backing: .buffered, defer: false)
        station.title = "HologramChat"
        station.minSize = NSSize(width: 620, height: 700)
        station.contentView = NSHostingView(rootView: StationView(model: model))
        station.delegate = self
        station.setFrameAutosaveName("HologramChat.Station")
        if !station.setFrameUsingName("HologramChat.Station") { station.center() }
        model.onMode = { [weak self] mode in self?.switchMode(mode) }
        model.onState = { [weak self] in self?.refreshWindows() }
        model.onQuit = { NSApp.terminate(nil) }
        model.onGlobalPTT = { [weak self] on in on ? self?.registerHotkey() : self?.unregisterHotkey() }
        model.onReady = { [weak self] in
            guard let self else { return }
            if let url = self.initialURL { self.model.call("activate", ["url": url.absoluteString]); self.initialURL = nil }
            else { self.model.call("mode", ["mode": self.model.mode]) }
        }
        model.begin()
        station.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        installHotkeyHandler()
        if model.globalPTT { registerHotkey() }
        if CommandLine.arguments.contains("--qa-snapshot") {
            Task { @MainActor in await QA.run(self, quit: CommandLine.arguments.contains("--qa-quit")) }
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        for url in urls {
            guard activation(url) != nil else { continue }
            if model.connected { model.call("activate", ["url": url.absoluteString]) }
            else { initialURL = url; model.begin() }  // reconnect if the controller had stopped
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if model.connected { model.call("mode", ["mode": "station"]) }
        else { model.begin(); station?.makeKeyAndOrderFront(nil) }
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func switchMode(_ mode: String) {
        guard ["station", "heads"].contains(mode) else { return }
        model.mode = mode
        if mode == "station" {
            for window in floaters.values { window.orderOut(nil) }
            station.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        } else {
            station.orderOut(nil); refreshWindows()
        }
        model.call("presented", ["mode": mode])
    }

    func refreshWindows() {
        guard model.mode == "heads" else { return }
        for (index, lane) in model.lanes.enumerated() {
            if lane.visible {
                if floaters[lane.id] == nil {
                    let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1000, height: 800)
                    let frame = NSRect(x: screen.maxX - 350 - CGFloat(index) * 340,
                                       y: screen.minY + 50, width: 320, height: 420)
                    let window = NSPanel(contentRect: frame, styleMask: [.borderless, .resizable, .nonactivatingPanel],
                                         backing: .buffered, defer: false)
                    window.title = "HologramChat — \(lane.name)"
                    window.level = .floating; window.isOpaque = false; window.backgroundColor = .clear
                    window.hasShadow = false; window.isMovableByWindowBackground = true
                    window.hidesOnDeactivate = false
                    window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
                    window.contentView = NSHostingView(rootView: FloatingHeadView(model: model, id: lane.id))
                    window.setFrameAutosaveName("HologramChat.Head.\(lane.id)")
                    floaters[lane.id] = window
                }
                floaters[lane.id]?.orderFrontRegardless()
            } else { floaters[lane.id]?.orderOut(nil) }
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if sender === station { model.call("mode", ["mode": "heads"]); return false }
        return true
    }

    func buildMenu() {
        let main = NSMenu(), app = NSMenu()
        let item = NSMenuItem(); item.submenu = app; main.addItem(item)
        app.addItem(withTitle: "About HologramChat", action: #selector(about), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "Open Station", action: #selector(openStation), keyEquivalent: "1")
        app.addItem(withTitle: "Floating heads", action: #selector(openHeads), keyEquivalent: "2")
        app.addItem(withTitle: "Credits & licences", action: #selector(credits), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "Quit HologramChat", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = NSMenu(title: "Edit"), editItem = NSMenuItem(title: "Edit", action: nil, keyEquivalent: "")
        editItem.submenu = edit; main.addItem(editItem)
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        NSApp.mainMenu = main
    }

    @objc func about() {
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.1.0"
        let credits = NSAttributedString(string: "Native Mac client, built locally and ad-hoc signed (not notarized). "
            + "GPL-3.0-only. Voice models and libraries keep their own licences: Kokoro (Apache-2.0), "
            + "NVIDIA Parakeet TDT v3 (CC-BY-4.0) via sherpa-onnx (Apache-2.0), espeak-ng (GPL-3.0). "
            + "Full notices: Credits & licences.")
        NSApp.orderFrontStandardAboutPanel(options: [.applicationName: "HologramChat",
                                                     .applicationVersion: "\(version) — Native Mac",
                                                     .credits: credits])
    }
    @objc func openStation() { if model.connected { model.call("mode", ["mode": "station"]) } else { model.begin(); station.makeKeyAndOrderFront(nil) } }
    @objc func openHeads() { model.call("mode", ["mode": "heads"]) }
    @objc func credits() { model.openPage("/credits/voice") }

    func installHotkeyHandler() {
        var types = [EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
                     EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased))]
        let handler: EventHandlerUPP = { _, event, pointer in
            guard let event, let pointer else { return OSStatus(eventNotHandledErr) }
            let app = Unmanaged<AppDelegate>.fromOpaque(pointer).takeUnretainedValue()
            let pressed = GetEventKind(event) == UInt32(kEventHotKeyPressed)
            Task { @MainActor in app.hotkey(pressed: pressed) }
            return noErr
        }
        InstallEventHandler(GetApplicationEventTarget(), handler, 2, &types,
                            Unmanaged.passUnretained(self).toOpaque(), &eventHandler)
    }

    func registerHotkey() {
        guard hotkey == nil else { return }
        let id = EventHotKeyID(signature: OSType(0x484F4C4F), id: 1)
        let result = RegisterEventHotKey(UInt32(kVK_ANSI_P), UInt32(controlKey | optionKey), id,
                                         GetApplicationEventTarget(), 0, &hotkey)
        if result != noErr {
            hotkey = nil
            model.error = "Global push-to-talk shortcut ⌃⌥P is already in use. The Talk buttons still work."
        }
    }

    func unregisterHotkey() {
        if let hotkey { UnregisterEventHotKey(hotkey) }
        hotkey = nil
        if let lane = hotkeyLane { hotkeyLane = nil; model.call("ptt_up", ["lane": lane]) }
    }

    /// One hold = one utterance: repeats while held are ignored, and the release always
    /// goes to the lane the press started on, even if the active lane changed meanwhile.
    func hotkey(pressed: Bool) {
        if pressed {
            guard hotkeyLane == nil, model.globalPTT, model.connected else { return }
            let lane = model.activeLane
            hotkeyLane = lane
            model.call("ptt_down", ["lane": lane, "origin": "key"])
        } else if let lane = hotkeyLane {
            hotkeyLane = nil
            model.call("ptt_up", ["lane": lane])
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        guard !cleanedUp else { return }
        cleanedUp = true
        if let hotkey { UnregisterEventHotKey(hotkey) }
        if let eventHandler { RemoveEventHandler(eventHandler) }
        model.quit()
    }
}

/// Opt-in QA (launch with --qa-snapshot [--qa-quit]): images of this app's OWN windows
/// (no Screen Recording permission needed for that) plus a probe of each avatar page,
/// written only to <state>/qa/. Never touches the microphone, keyboard or other apps.
@MainActor enum QA {
    static let avatars = NSHashTable<WKWebView>.weakObjects()

    static func run(_ app: AppDelegate, quit: Bool) async {
        let state = (app.model.origin["state"] as? String) ?? NSTemporaryDirectory()
        let dir = URL(fileURLWithPath: state).appendingPathComponent("qa")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true,
                                                 attributes: [.posixPermissions: 0o700])
        var report: [String: Any] = ["started": Date().timeIntervalSince1970]
        for _ in 0..<60 where !app.model.connected { try? await Task.sleep(nanoseconds: 500_000_000) }
        report["connected"] = app.model.connected
        report["hotkey_registered"] = app.hotkey != nil
        try? await Task.sleep(nanoseconds: 8_000_000_000)
        report["station"] = await capture(app.station, name: "station", in: dir)
        report["station_avatars"] = await probeAvatars()
        app.model.call("mode", ["mode": "heads"])
        try? await Task.sleep(nanoseconds: 8_000_000_000)
        var heads: [[String: Any]] = []
        for (lane, window) in app.floaters where window.isVisible {
            var item = await capture(window, name: "head-\(lane)", in: dir); item["lane"] = lane
            heads.append(item)
        }
        report["heads"] = heads
        report["head_avatars"] = await probeAvatars()
        report["station_visible_in_heads_mode"] = app.station.isVisible
        app.model.call("mode", ["mode": "station"])
        try? await Task.sleep(nanoseconds: 3_000_000_000)
        report["station_visible_after_return"] = app.station.isVisible
        report["lanes"] = app.model.lanes.map { ["id": $0.id, "slug": $0.slug, "visible": $0.visible, "phase": $0.phase] }
        report["speech"] = ["tts": app.model.ttsEngine, "stt": app.model.sttEngine,
                            "tts_available": app.model.ttsAvailable as Any]
        if CommandLine.arguments.contains("--qa-voice") {
            // Plays the short test phrase on the current macOS output; no microphone.
            app.model.call("test_voice", ["lane": "cli"])
            var states: [String] = []
            for _ in 0..<120 {
                let state = app.model.lane("cli").voiceState
                if states.last != state { states.append(state) }
                if states.contains("talking") && state == "idle" { break }
                try? await Task.sleep(nanoseconds: 250_000_000)
            }
            report["voice_states"] = states
            report["voice_played"] = states.contains("talking") && states.last == "idle"
        }
        report["error_banner"] = app.model.error
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: dir.appendingPathComponent("report.json"))
        }
        if quit { NSApp.terminate(nil) }
    }

    static func capture(_ window: NSWindow?, name: String, in dir: URL) async -> [String: Any] {
        guard let window, window.windowNumber > 0 else { return ["ok": false, "error": "no window"] }
        guard let image = CGWindowListCreateImage(.null, .optionIncludingWindow, CGWindowID(window.windowNumber),
                                                  [.boundsIgnoreFraming]) else { return ["ok": false, "error": "capture failed"] }
        let rep = NSBitmapImageRep(cgImage: image)
        let url = dir.appendingPathComponent(name + ".png")
        try? rep.representation(using: .png, properties: [:])?.write(to: url)
        return ["ok": true, "path": url.path, "size": [image.width, image.height], "visible": window.isVisible]
    }

    static func probeAvatars() async -> [Any] {
        let script = """
        JSON.stringify({ready: document.readyState, href: location.href, canvases: document.querySelectorAll('canvas').length,
          webgl: (function(){var c=document.querySelector('canvas'); if(!c) return null;
            try { return !!(c.getContext('webgl2') || c.getContext('webgl')); } catch(e) { return 'error ' + e; }})(),
          size: [innerWidth, innerHeight]})
        """
        var out: [Any] = []
        for view in avatars.allObjects where view.window != nil {
            let value: Any? = await withCheckedContinuation { done in
                view.evaluateJavaScript(script) { result, error in done.resume(returning: result ?? "error: \(String(describing: error))") }
            }
            out.append(value ?? NSNull())
        }
        return out
    }
}

@main struct HologramChat {
    @MainActor static func main() {
        signal(SIGPIPE, SIG_IGN)  // a closed bridge pipe is an error to report, not a crash
        if CommandLine.arguments.contains("--self-test") {
            precondition(activation(URL(string: "hologramchat://station?nonce=mac12345")!)?.0 == "station")
            precondition(activation(URL(string: "hologramchat://heads")!)?.0 == "heads")
            precondition(activation(URL(string: "hologramchat:heads")!)?.0 == "heads")
            for bad in ["https://example.com", "hologramchat://station/bad", "hologramchat://station?cmd=quit",
                        "hologramchat://station?nonce=x&nonce=y", "hologramchat://user@station",
                        "hologramchat://station:99", "hologramchat://station#frag", "hologramchat://quit",
                        "hologramchat://station?nonce=short"] {
                precondition(activation(URL(string: bad)!) == nil, bad)
            }
            precondition(localURL("https://example.com") == nil)
            precondition(localURL("http://user@127.0.0.1:8131") == nil)
            precondition(localURL("http://127.0.0.1.example.com") == nil)
            precondition(localURL("http://127.0.0.1:8131") != nil)
            precondition(String(markdown("**hi** %@ `x`").characters) == "hi %@ x")
            print("Native Mac activation/loopback self-tests passed")
            return
        }
        let app = NSApplication.shared
        let delegate = AppDelegate(); app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
}
