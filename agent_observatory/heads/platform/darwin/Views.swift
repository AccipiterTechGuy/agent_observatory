// Native Station and floating-head views. Gallery artwork is loaded verbatim.
// Copyright (C) 2026 AccipiterTechGuy. GPL-3.0-only. Changed 2026-11-10, 2026-11-11, 2026-11-24 (Station scene backgrounds).
import AVFoundation
import Cocoa
import CoreAudio
import SwiftUI
import UniformTypeIdentifiers
@preconcurrency import WebKit

struct Avatar: NSViewRepresentable {
    var base: String, lane: Lane, rms: Float
    final class Coordinator: NSObject, WKNavigationDelegate {
        var url = "", sentPhase = "", phase = "idle", meter: Float = -1
        func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            guard let url = navigationAction.request.url, localURL(url.absoluteString) != nil else {
                decisionHandler(.cancel); return
            }
            decisionHandler(.allow)
        }
        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            sentPhase = ""; post(webView)  // a fresh page starts idle: re-send (Linux parity)
        }
        func post(_ view: WKWebView) {
            guard sentPhase != phase else { return }
            sentPhase = phase
            let object: [String: Any] = ["type": "holo-phase", "phase": phase]
            if let data = try? JSONSerialization.data(withJSONObject: object), let json = String(data: data, encoding: .utf8) {
                view.evaluateJavaScript("window.postMessage(\(json),'*')", completionHandler: nil)
            }
        }
    }
    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeNSView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = context.coordinator
        // Transparent like the GTK head (the page's own body is transparent). KVC resolves
        // "drawsBackground" through WebKit's _setDrawsBackground:; guard on that selector so
        // a WebKit without it keeps an opaque view instead of raising NSUnknownKeyException.
        if view.responds(to: NSSelectorFromString("_setDrawsBackground:")) {
            view.setValue(false, forKey: "drawsBackground")
        }
        view.underPageBackgroundColor = .clear
        view.setAccessibilityLabel("Animated head \(lane.name)")
        QA.avatars.add(view)
        return view
    }
    func updateNSView(_ view: WKWebView, context: Context) {
        guard var url = URLComponents(string: base + "/head_animator/shell_lab/lumencore_avatar_v2.html") else { return }
        url.queryItems = [URLQueryItem(name: "head", value: lane.slug), URLQueryItem(name: "name", value: lane.name)]
        if let target = url.url, localURL(target.absoluteString) != nil, target.absoluteString != context.coordinator.url {
            context.coordinator.url = target.absoluteString; view.load(URLRequest(url: target))
        }
        context.coordinator.phase = lane.voiceState == "talking" ? "talking" : lane.phase
        context.coordinator.post(view)
        if abs(context.coordinator.meter - rms) > 0.005 {
            context.coordinator.meter = rms
            view.evaluateJavaScript("window.postMessage({type:'holo-mouth',rms:\(max(0, rms))},'*')", completionHandler: nil)
        }
    }
}

struct VoiceControls: View {
    @ObservedObject var model: MacModel
    var lane: String
    @State private var held = false
    var body: some View {
        HStack(spacing: 14) {
            Button { model.activeLane = lane; model.call("channel", ["lane": lane]) } label: {
                Image(systemName: model.lane(lane).channel ? "headphones.circle.fill" : "headphones.circle")
                    .font(.system(size: 28))
            }.help("Toggle hands-free voice channel").accessibilityLabel("Voice channel \(lane)")
            Image(systemName: model.recording == lane ? "mic.circle.fill" : "mic.circle")
                .font(.system(size: 34)).foregroundColor(model.recording == lane ? .red : model.palette.accent)
                .padding(5).contentShape(Circle())
                .gesture(DragGesture(minimumDistance: 0).onChanged { _ in
                    if !held { held = true; model.activeLane = lane; model.call("ptt_down", ["lane": lane]) }
                }.onEnded { _ in held = false; model.call("ptt_up", ["lane": lane]) })
                .accessibilityLabel("Hold to talk \(lane)")
                .accessibilityAddTraits(.isButton)
                .help("Hold to talk; release to send. Global shortcut: Control–Option–P.")
            Button { model.call("listen", ["lane": lane]) } label: {
                Image(systemName: "speaker.wave.2.circle").font(.system(size: 28))
            }.help("Listen to the latest reply").accessibilityLabel("Listen \(lane)")
            Button { model.call("cancel", ["lane": lane]) } label: {
                Image(systemName: "stop.circle").font(.system(size: 28))
            }.help("Stop speaking / cancel this head's capture").accessibilityLabel("Cancel voice \(lane)")
        }.buttonStyle(.plain).foregroundColor(model.palette.accent)
    }
}

struct ChipRail: View {
    @ObservedObject var model: MacModel
    var lane: String
    var body: some View {
        let staged = model.chips[lane, default: []]
        if !staged.isEmpty {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(staged) { chip in
                        HStack(spacing: 4) {
                            Image(systemName: chip.uploading ? "arrow.up.circle" : "photo")
                            Text(chip.name).lineLimit(1).font(.caption)
                            Button { model.removeChip(chip, lane: lane) } label: { Image(systemName: "xmark.circle.fill") }
                                .buttonStyle(.plain).accessibilityLabel("Remove \(chip.name)")
                        }.padding(.horizontal, 8).padding(.vertical, 4)
                            .background(model.palette.accent.opacity(0.12), in: Capsule())
                    }
                }
            }
        }
    }
}

struct LaneView: View {
    @ObservedObject var model: MacModel
    var id: String
    @State private var dropTarget = false
    var lane: Lane { model.lane(id) }
    var p: Palette { model.palette }
    var local: Bool { id == "local_llm" }
    var sendBlocked: Bool { !model.connected || !model.observatoryReady || (!local && lane.pane.isEmpty) }

    var body: some View {
        VStack(spacing: 8) {
            // The head floats on the Station scene (Linux parity); only the chat sits on a card.
            Text(local ? "LOCAL LLM" : "CODING AGENT")
                .font(.caption.monospaced().weight(.bold)).tracking(2).foregroundColor(p.accent2)
                .padding(.horizontal, 14).padding(.vertical, 5)
                .background(p.bar, in: Capsule()).overlay(Capsule().stroke(p.line, lineWidth: 1))
            Avatar(base: model.obsBase, lane: lane, rms: model.rms[id, default: 0])
                .frame(height: 200)
            VoiceControls(model: model, lane: id).padding(.horizontal, 12).padding(.vertical, 4)
                .background(Color.black.opacity(0.32), in: Capsule())
            Text(lane.name).font(.caption).foregroundColor(.white.opacity(0.85))
            VStack(spacing: 2) {
                Text("● " + (lane.voiceState == "idle" ? lane.phase : lane.voiceState).uppercased())
                    .font(.caption.monospaced().weight(.bold)).tracking(1.5).foregroundColor(p.accent2)
                Text(stateLine).font(.caption.monospaced()).foregroundColor(.white.opacity(0.7)).lineLimit(1)
            }.padding(.horizontal, 14).padding(.vertical, 6)
                .background(p.bar, in: RoundedRectangle(cornerRadius: 10))
                .overlay(RoundedRectangle(cornerRadius: 10).stroke(p.line, lineWidth: 1))
            pickBar
            chatCard
        }.onTapGesture { model.activeLane = id }
    }

    var stateLine: String {
        if local { return model.lab.localReady ? "ready" : "no model" }
        return lane.pane.isEmpty ? "no session selected" : "talking to session \(lane.pane)"
    }

    var localLine: String {
        model.lab.localReady ? model.lab.localDisplay
            : "no local model ready — " + (model.lab.localReason.isEmpty ? "see Settings" : model.lab.localReason)
    }

    /// TALKING TO (agent) / SESSION (local) · HEAD · earlier — the Linux pick bar.
    var pickBar: some View {
        HStack(spacing: 10) {
            Text(local ? "SESSION" : "TALKING TO").font(.caption.monospaced().weight(.bold)).tracking(1.5)
                .foregroundColor(.white.opacity(0.75))
            if local {
                Text(localLine).font(.caption).foregroundColor(.white.opacity(0.75)).textSelection(.enabled)
                    .lineLimit(2)
                Spacer(minLength: 0)
            } else {
                Picker("Talking to", selection: Binding(get: { lane.pane }, set: { model.select($0, lane: id) })) {
                    Text("Select a live session").tag("")
                    if !lane.pane.isEmpty && !model.panes.contains(where: { $0.id == lane.pane }) {
                        Text("Unavailable: \(lane.pane)").tag(lane.pane)
                    }
                    ForEach(model.panes) { Text($0.title).tag($0.id) }
                }.labelsHidden().accessibilityLabel("Talking to \(id)")
            }
            HStack(spacing: 5) {
                Text("HEAD").font(.caption2.monospaced()).foregroundColor(.white.opacity(0.6))
                Text(lane.name).font(.caption.weight(.bold))
            }.padding(.horizontal, 8).padding(.vertical, 3)
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(p.line, lineWidth: 1))
            Toggle("earlier", isOn: Binding(get: { lane.earlier }, set: { model.call("earlier", ["lane": id, "value": $0]) }))
                .toggleStyle(.checkbox)
                .help("Off: only the conversation of the session selected here (no cross-session leak). On: everything this lane recorded since launch.")
        }.padding(.horizontal, 12).padding(.vertical, 7)
            .background(p.bar, in: RoundedRectangle(cornerRadius: p.radius))
            .overlay(RoundedRectangle(cornerRadius: p.radius).stroke(p.line, lineWidth: 1))
    }

    var chatCard: some View {
        VStack(spacing: 10) {
            ScrollViewReader { scroll in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 10) {
                        if lane.messages.isEmpty {
                            Text(local ? "Talk to the local model — type below or hold 🎙 on the head."
                                       : "Choose a session or spawn an agent to start a conversation.")
                                .foregroundColor(.white.opacity(0.6)).frame(maxWidth: .infinity).padding(.vertical, 30)
                        }
                        ForEach(lane.messages) { message in messageCard(message).id(message.id) }
                    }.padding(6)
                }.onChange(of: lane.messages.last?.id) { value in
                    if let value { withAnimation { scroll.scrollTo(value, anchor: .bottom) } }
                }
            }.frame(minHeight: 100)
            if !lane.status.isEmpty {
                Text(lane.status).font(.caption).foregroundColor(lane.voiceState == "error" ? .red : .white.opacity(0.6))
                    .frame(maxWidth: .infinity, alignment: .leading).lineLimit(3)
            }
            if !local { ChipRail(model: model, lane: id) }
            composer
            HStack {
                if !local {
                    Button { chooseImage() } label: { Image(systemName: "paperclip") }
                        .help("Attach an image to the next message").accessibilityLabel("Attach image")
                        .disabled(lane.pane.isEmpty)
                }
                Text("⌘↩").font(.caption.monospaced()).foregroundColor(.white.opacity(0.5))
                Spacer()
                if model.acks[id] != nil {
                    // Shown only after an "unconfirmed" refusal (MAC-039, Linux parity).
                    Button("Send anyway") { model.sendAnyway(id) }
                        .help("The terminal's input box only shows a suggestion (or is empty): send this message anyway")
                        .disabled(sendBlocked)
                }
                Button("Send") { model.send(id) }.buttonStyle(.borderedProminent).tint(p.accent)
                    .keyboardShortcut(.return, modifiers: .command).disabled(sendBlocked)
                Button("Stop") { model.call("stop", ["lane": id]) }
                    .help("Escape (interrupt): sent by the server only while the pane is PROCESSING; never answers an approval prompt")
                Button("Abort") { model.call("abort", ["lane": id]) }.tint(.red)
                    .help("Ctrl-C (abort): the server re-checks PROCESSING first; nothing is sent to an idle pane")
            }
        }.padding(14)
            .background(p.card, in: RoundedRectangle(cornerRadius: p.radius))
            .overlay(RoundedRectangle(cornerRadius: p.radius).stroke(p.line, lineWidth: 1))
    }

    var composer: some View {
        TextEditor(text: Binding(get: { model.drafts[id, default: ""] }, set: { model.drafts[id] = $0 }))
            .font(.body).scrollContentBackground(.hidden).padding(8).frame(height: 65)
            .background(p.dock, in: RoundedRectangle(cornerRadius: 10))
            .overlay(alignment: .topLeading) {
                if model.drafts[id, default: ""].isEmpty {
                    Text(local ? "type a message to the local model…"
                               : "type a message to the agent… (drop a screenshot to attach it)")
                        .foregroundColor(.white.opacity(0.4)).padding(.horizontal, 13).padding(.vertical, 8)
                        .allowsHitTesting(false)
                }
            }
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(dropTarget ? p.accent : p.line, lineWidth: dropTarget ? 2 : 1))
            .onDrop(of: [UTType.fileURL], isTargeted: $dropTarget) { providers in
                guard !local else { return false }
                for provider in providers {
                    _ = provider.loadObject(ofClass: URL.self) { url, _ in
                        guard let url, url.isFileURL else { return }
                        Task { @MainActor in model.attach(url, lane: id, gesture: "drop") }
                    }
                }
                return true
            }
            .accessibilityLabel("Message \(id)")
    }

    /// One transcript entry with the Linux chat card's header: who · session [state] time Copy Listen.
    func messageCard(_ message: Message) -> some View {
        let you = message.kind == "you"
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Text(title(message)).font(.caption.monospaced().weight(.semibold))
                    .foregroundColor(you ? p.accent2 : p.accent)
                if !message.state.isEmpty && message.kind == "reply" {
                    Text("● " + message.state).font(.caption2.monospaced())
                        .foregroundColor(message.state == "complete" ? .green : .orange)
                        .padding(.horizontal, 6).padding(.vertical, 1)
                        .background((message.state == "complete" ? Color.green : Color.orange).opacity(0.12), in: Capsule())
                }
                Spacer()
                if message.at > 0 {
                    Text(clock(message.at)).font(.caption2.monospaced()).foregroundColor(.white.opacity(0.55))
                }
                Button { copyText(message.text) } label: { Label("Copy", systemImage: "doc.on.doc") }
                    .buttonStyle(.borderless).font(.caption)
                if message.kind == "reply" {
                    Button { model.call("listen_entry", ["lane": id, "key": message.id]) } label: {
                        Label("Listen", systemImage: "speaker.wave.2")
                    }.buttonStyle(.borderless).font(.caption)
                }
            }
            Text(markdown(message.text)).textSelection(.enabled).font(.body)
        }.padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(you ? p.accent.opacity(0.10) : Color.white.opacity(0.035), in: RoundedRectangle(cornerRadius: 10))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(you ? p.line : Color.white.opacity(0.06), lineWidth: 1))
    }

    func title(_ message: Message) -> String {
        switch message.kind {
        case "you": return "YOU"
        case "reply":
            let who = message.source.isEmpty ? lane.name : message.source
            return message.session.isEmpty ? who : "\(who) · \(message.session.prefix(12))"
        case "system": return "STATION"
        default: return message.kind.uppercased()
        }
    }

    func clock(_ at: Double) -> String {
        let f = DateFormatter(); f.dateFormat = "HH:mm:ss"
        return f.string(from: Date(timeIntervalSince1970: at))
    }

    func copyText(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }

    func chooseImage() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.png, .jpeg, .webP, .gif]
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        if panel.runModal() == .OK { for url in panel.urls { model.attach(url, lane: id, gesture: "picker") } }
    }
}

/// A pill-segment switch: the Linux header's Conversation | Settings and Heads groups.
struct Segments: View {
    var options: [(String, String)]
    var selection: String
    var accent: Color
    var pick: (String) -> Void
    var body: some View {
        HStack(spacing: 2) {
            ForEach(options.indices, id: \.self) { i in
                let (key, label) = options[i]
                Button { pick(key) } label: {
                    Text(label).padding(.horizontal, 9).padding(.vertical, 4)
                        .foregroundColor(selection == key ? .white : .white.opacity(0.72))
                        .background(selection == key ? accent.opacity(0.24) : Color.clear, in: RoundedRectangle(cornerRadius: 6))
                        .contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityAddTraits(selection == key ? .isSelected : [])
            }
        }
    }
}

extension View {
    /// A Linux header group: a faint box with the template's header line colour.
    func hcGroup(_ p: Palette) -> some View {
        padding(.horizontal, 8).padding(.vertical, 4)
            .background(Color.white.opacity(0.03), in: RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(p.headerLine, lineWidth: 1))
    }
}

/// Observatory / Voice / Mic / Speaker chips. ok: true green, false red, nil grey (unknown).
struct StatusChip: View {
    var text: String
    var ok: Bool?
    var colour: Color { ok == nil ? .gray : (ok! ? .green : .red) }
    var body: some View {
        HStack(spacing: 5) {
            Circle().fill(colour).frame(width: 7, height: 7)
            Text(text)
        }.font(.caption).foregroundColor(colour.opacity(0.95))
            .padding(.horizontal, 8).padding(.vertical, 3)
            .background(colour.opacity(0.10), in: Capsule())
            .overlay(Capsule().stroke(colour.opacity(0.5), lineWidth: 1))
    }
}

/// The default macOS output device exists (CoreAudio): the "Speaker" chip.
func speakerAvailable() -> Bool {
    var device = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    var address = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultOutputDevice,
                                             mScope: kAudioObjectPropertyScopeGlobal,
                                             mElement: kAudioObjectPropertyElementMain)
    let status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &device)
    return status == noErr && device != kAudioObjectUnknown
}

let spawnAgents = [("claude", "Claude"), ("codex", "Codex"), ("opencode", "opencode"), ("qwen", "Qwen"),
                   ("antigravity", "Antigravity"), ("hermes", "Hermes"), ("grok", "Grok"), ("kimi", "Kimi")]

/// The Linux Station header: brand · Conversation|Settings · Heads · Template/BG/Image ·
/// status chips · ＋ Spawn · Mute voice · Back to heads · Quit. Wraps onto more rows when narrow.
struct StationHeader: View {
    @ObservedObject var model: MacModel
    var p: Palette { model.palette }
    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 8) { brand; tabs; heads; look; Spacer(minLength: 6); chips; actions }
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) { brand; tabs; heads; look; Spacer(minLength: 0) }
                HStack(spacing: 8) { chips; Spacer(minLength: 6); actions }
            }
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) { brand; tabs; heads; Spacer(minLength: 0) }
                HStack(spacing: 8) { look; Spacer(minLength: 0) }
                HStack(spacing: 8) { chips; Spacer(minLength: 0) }
                HStack(spacing: 8) { Spacer(minLength: 0); actions }
            }
        }.padding(.horizontal, 12).padding(.vertical, 8)
            .background(p.header)
            .overlay(alignment: .bottom) { Rectangle().fill(p.headerLine).frame(height: 1) }
    }

    var brand: some View {
        HStack(spacing: 6) {
            Text("HologramChat").font(.title3.weight(.semibold))
            Text("Station").font(.caption).padding(.horizontal, 6).padding(.vertical, 2)
                .overlay(RoundedRectangle(cornerRadius: 4).stroke(p.headerLine, lineWidth: 1))
        }.fixedSize()
    }

    var tabs: some View {
        Segments(options: [("conversation", "Conversation"), ("settings", "Settings")],
                 selection: model.tab, accent: p.accent) { model.tab = $0 }.hcGroup(p).fixedSize()
    }

    var heads: some View {
        HStack(spacing: 6) {
            Text("Heads").font(.caption).foregroundColor(.white.opacity(0.6))
            Segments(options: [("cli", "Coding agent"), ("both", "Both"), ("local_llm", "Local LLM")],
                     selection: model.headMode, accent: p.accent) { model.setHeadMode($0) }
        }.hcGroup(p).fixedSize()
    }

    var look: some View {
        HStack(spacing: 6) {
            Text("Template").font(.caption).foregroundColor(.white.opacity(0.6))
            Picker("Template", selection: Binding(get: { model.paletteKey }, set: { model.chooseTheme($0) })) {
                ForEach(model.themeChoices) { Text($0.label).tag($0.id) }
            }.labelsHidden().fixedSize()
                .help("Chat template: re-colours both lanes' chats and this bar")
            Text("BG").font(.caption).foregroundColor(.white.opacity(0.6))
            Picker("Background", selection: Binding(get: { model.backdropKey }, set: { model.chooseBackdrop($0) })) {
                ForEach(model.backdropChoices) { Text($0.label).tag($0.id) }
            }.labelsHidden().fixedSize()
                .help("Scene background behind the heads and chats")
            Button { model.pickCustomBackdrop() } label: { Label("Image", systemImage: "photo") }
                .help("Choose a custom background image (saved in ~/.config/desktop_head/backgrounds/)")
        }.hcGroup(p).fixedSize()
    }

    var chips: some View {
        let tts = model.ttsAvailable
        let mic = AVCaptureDevice.authorizationStatus(for: .audio)
        return HStack(spacing: 5) {
            StatusChip(text: !model.connected ? "Controller offline" : model.observatoryReady ? "Observatory up" : "Observatory down",
                       ok: model.connected && model.observatoryReady)
            StatusChip(text: tts == nil ? "Voice …" : tts! ? "Voice up" : "Voice down", ok: tts)
            StatusChip(text: model.recording != nil ? "Mic hearing you"
                       : mic == .authorized ? "Mic ready" : mic == .notDetermined ? "Mic asks first" : "Mic blocked",
                       ok: mic == .authorized ? true : mic == .notDetermined ? nil : false)
            StatusChip(text: speakerAvailable() ? "Speaker ready" : "Speaker no output", ok: speakerAvailable())
        }.fixedSize()
    }

    var actions: some View {
        HStack(spacing: 6) {
            Menu {
                Section("Spawn — the new session opens in the coding-agent lane") {
                    ForEach(spawnAgents.indices, id: \.self) { i in
                        Button("+ " + spawnAgents[i].1) {
                            model.call("spawn", ["lane": "cli", "agent": spawnAgents[i].0])
                        }
                    }
                }
                Divider()
                Button(model.lab.ready ? "🧠 + Local " + shortModel : "🧠 + Local — start a model on the LAB page first") {
                    model.call("spawn_local")
                }.disabled(!model.lab.ready)
                Button("🧠 Thinking " + (!model.lab.ready ? "—" : model.lab.thinking ? "ON" : "off")) {
                    model.call("thinking", ["value": !model.lab.thinking])
                }.disabled(!model.lab.ready)
            } label: { Text("＋ Spawn") }.fixedSize()
                .help("Start a new agent session (Claude, Codex, …) or the local model")
            Button { model.call("mute", ["value": !model.muted]) } label: {
                Label(model.muted ? "Unmute voice" : "Mute voice", systemImage: model.muted ? "speaker.wave.2" : "speaker.slash")
            }.help("Silence every head's speech")
            Button { model.call("mode", ["mode": "heads"]) } label: { Label("Back to heads", systemImage: "arrow.uturn.backward") }
            Button("Quit") { model.quit() }
        }.fixedSize()
    }

    var shortModel: String {
        var m = model.lab.model
        if m.hasSuffix(".gguf") { m = String(m.dropLast(5)) }
        return m.count > 23 ? String(m.prefix(22)) + "…" : m
    }
}

struct StationView: View {
    @ObservedObject var model: MacModel
    var body: some View {
        VStack(spacing: 0) {
            StationHeader(model: model)
            VStack(spacing: 12) {
                if !model.error.isEmpty {
                    HStack {
                        Text(model.error).font(.callout).foregroundColor(.orange).textSelection(.enabled)
                        Spacer(); Button("Dismiss") { model.error = "" }
                    }.padding(10).background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 8))
                }
                if model.tab == "settings" {
                    ScrollView { SettingsView(model: model) }
                } else {
                    HStack(alignment: .top, spacing: 14) {
                        if model.headMode != "local_llm" { LaneView(model: model, id: "cli") }
                        if model.headMode != "cli" { LaneView(model: model, id: "local_llm") }
                    }
                }
                HStack {
                    Spacer()
                    Button("Dashboard") { model.openPage("/") }.buttonStyle(.link)
                    Button("Head gallery") { model.openPage("/gcg-gallery") }.buttonStyle(.link)
                    Button("Credits & licences") { model.openPage("/credits/voice") }.buttonStyle(.link)
                }.font(.caption)
            }.padding(16)
        }.background(Backdrop(model: model)).preferredColorScheme(.dark)
    }
}

/// The Station scene: base colour, the chosen background image (cover, centred) and its veil.
/// Mirrors themes.scene_css; a missing image leaves the veil over the base colour.
struct Backdrop: View {
    @ObservedObject var model: MacModel
    var body: some View {
        GeometryReader { geo in
            ZStack {
                Color(red: 12 / 255, green: 15 / 255, blue: 20 / 255)  // #0c0f14, as scene_css
                if let image = model.backdropImage {
                    Image(nsImage: image).resizable().aspectRatio(contentMode: .fill)
                        .frame(width: geo.size.width, height: geo.size.height).clipped()
                }
                veil
            }.frame(width: geo.size.width, height: geo.size.height)
        }.ignoresSafeArea().accessibilityHidden(true)
    }
    @ViewBuilder var veil: some View {
        let v = model.veil
        if v.stops.isEmpty {
            Color.clear
        } else if v.radial {
            // CSS "ellipse at X% Y%" reaches the farthest corner by default.
            let fx = max(v.center.x, 1 - v.center.x), fy = max(v.center.y, 1 - v.center.y)
            EllipticalGradient(stops: v.stops, center: v.center, startRadiusFraction: 0,
                               endRadiusFraction: (fx * fx + fy * fy).squareRoot())
        } else {
            LinearGradient(stops: v.stops, startPoint: .top, endPoint: .bottom)
        }
    }
}

extension MacModel {
    /// Linux "📥 Image": the bridge copies the file into ~/.config/desktop_head/backgrounds/.
    func pickCustomBackdrop() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.png, .jpeg, .webP]
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.message = "Choose a background image for the Station"
        if panel.runModal() == .OK, let url = panel.url { call("custom_background", ["path": url.path]) }
    }
}

/// The Settings tab: the Linux Station's Settings page, minus what macOS owns itself (device
/// choice lives in System Settings → Sound; the app follows the macOS default input/output).
struct SettingsView: View {
    @ObservedObject var model: MacModel
    var p: Palette { model.palette }
    var audio: [String: Any] { model.nativeAudioSettings }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            section("Appearance") {
                HStack {
                    Picker("Chat template", selection: Binding(get: { model.paletteKey }, set: { model.chooseTheme($0) })) {
                        ForEach(model.themeChoices) { Text($0.fullLabel).tag($0.id) }
                    }.fixedSize()
                    Picker("Background", selection: Binding(get: { model.backdropKey }, set: { model.chooseBackdrop($0) })) {
                        ForEach(model.backdropChoices) { Text($0.fullLabel).tag($0.id) }
                    }.fixedSize()
                    Button("Choose custom image…") { model.pickCustomBackdrop() }
                }
                note("Custom images are copied into ~/.config/desktop_head/backgrounds/.")
            }
            section("Voice") {
                HStack(spacing: 16) {
                    Picker("Speaking engine", selection: Binding(get: { model.ttsEngine }, set: { model.saveSpeech("tts_engine", $0) })) {
                        ForEach(model.speechChoices("tts_engine").compactMap { $0 as? String }, id: \.self) { Text(engineLabel($0)).tag($0) }
                    }.fixedSize()
                    Picker("Transcription", selection: Binding(get: { model.sttEngine }, set: { model.saveSpeech("stt_engine", $0) })) {
                        // Nemotron runs only on Linux with an NVIDIA GPU: not offered on a Mac
                        ForEach(model.speechChoices("stt_engine").compactMap { $0 as? String }.filter { $0 != "nemotron" || model.sttEngine == "nemotron" }, id: \.self) {
                            Text($0.isEmpty ? "Voice service default" : engineLabel($0)).tag($0)
                        }
                    }.fixedSize()
                    Picker("Pause before sending", selection: Binding(get: { silence }, set: { model.saveSpeech("silence_ms", $0) })) {
                        ForEach(model.speechChoices("silence_ms").compactMap { ($0 as? NSNumber)?.intValue }, id: \.self) {
                            Text(String(format: "%.1f s", Double($0) / 1000)).tag($0)
                        }
                    }.fixedSize()
                }
                note("Shared with the Observatory web Settings: one saved choice for every HologramChat.")
                if model.sttEngine.lowercased() == "nemotron" {
                    Text("Nemotron is selected, but this suite runs it only on Linux with an NVIDIA GPU; transcription on this Mac will fail until you pick another engine.")
                        .font(.caption).foregroundColor(.orange)
                }
                HStack(spacing: 16) {
                    Picker("Longest single message", selection: Binding(get: { audio["max_utterance_s"] as? Int ?? 300 },
                                                                       set: { model.call("audio_option", ["key": "max_utterance_s", "value": $0]) })) {
                        ForEach([(60, "1 min"), (120, "2 min"), (180, "3 min"), (300, "5 min"), (600, "10 min")], id: \.0) { Text($0.1).tag($0.0) }
                    }.fixedSize()
                        .help("How long one hands-free message may run. Past it, the words so far are sent and the channel keeps listening.")
                }
                Toggle("Speak replies to messages I type in the terminal", isOn: option("follow_terminal"))
                    .help("For the selected coding-agent session: a message you type straight into its terminal gets its reply spoken, like one sent from here.")
                HStack {
                    Button("Speak test") { model.call("test_voice", ["lane": "cli"]) }
                    Button("Sound settings…") {
                        if let url = URL(string: "x-apple.systempreferences:com.apple.Sound-Settings.extension") { NSWorkspace.shared.open(url) }
                    }
                    Toggle("Global push-to-talk ⌃⌥P", isOn: $model.globalPTT).toggleStyle(.checkbox)
                }
                note("Audio uses your macOS default input and output (choose them in System Settings → Sound). The microphone stays closed until you hold Talk or open a voice channel.")
                if !model.lastASR.isEmpty { note("Last transcription used: \(model.lastASR)") }
            }
            section("Services") {
                status(model.connected && model.observatoryReady, model.observatoryReady ? "Observatory reachable" : "Observatory unreachable — the heads say so instead of answering")
                status(model.ttsAvailable, model.ttsAvailable == true ? "Voice service up (speaking: \(engineLabel(model.ttsEngine)))"
                       : model.ttsAvailable == false ? "Voice service down — replies are shown, not spoken" : "Voice service: checking…")
                status(model.lab.localReady, model.lab.localReady ? "Second head answers from: \(model.lab.localDisplay)"
                       : "Second head has no model: \(model.lab.localReason.isEmpty ? "no local backend ready" : model.lab.localReason) — it stays silent and says so; no cloud model is ever substituted")
                status(model.lab.ready, model.lab.ready ? "Lab model loaded: \(model.lab.model)" : "Lab not started (start a model on the Lab page for ＋ Local)")
                HStack {
                    Button("Restart heads") { model.call("restart_heads") }
                        .help("Stop this HologramChat cleanly and start this checkout's code again in the same mode")
                    Button("Shared voice settings…") { model.openPage("/settings") }
                    Button("Lab…") { model.openPage("/lab") }
                }
            }
            note("Kokoro (Apache-2.0), NVIDIA Parakeet TDT v3 (CC-BY-4.0, via sherpa-onnx) and espeak-ng (GPL-3.0) keep their upstream licences; see Credits & licences. Nemotron (NVIDIA, OpenMDW-1.1) is not installed on Macs.")
        }.padding(16).frame(maxWidth: .infinity, alignment: .leading)
            .background(p.card, in: RoundedRectangle(cornerRadius: p.radius))
            .overlay(RoundedRectangle(cornerRadius: p.radius).stroke(p.line, lineWidth: 1))
    }

    var silence: Int { (model.voiceSettings["silence_ms"] as? NSNumber)?.intValue ?? 3000 }

    func option(_ key: String) -> Binding<Bool> {
        Binding(get: { audio[key] as? Bool ?? true }, set: { model.call("audio_option", ["key": key, "value": $0]) })
    }

    func section<Content: View>(_ title: String, @ViewBuilder _ content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.headline).foregroundColor(p.accent2)
            content()
        }
    }

    func note(_ text: String) -> some View {
        Text(text).font(.caption).foregroundColor(.white.opacity(0.6)).fixedSize(horizontal: false, vertical: true)
    }

    func status(_ ok: Bool?, _ text: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Circle().fill(ok == nil ? Color.gray : (ok! ? Color.green : Color.red)).frame(width: 7, height: 7)
            Text(text).font(.caption).textSelection(.enabled)
        }
    }
}

struct FloatingHeadView: View {
    @ObservedObject var model: MacModel
    var id: String
    var body: some View {
        VStack(spacing: 1) {
            HStack {
                Text(model.lane(id).name).font(.caption.weight(.semibold))
                Spacer()
                Button { model.call("mode", ["mode": "station"]) } label: { Image(systemName: "gearshape.fill") }
                    .accessibilityLabel("Open Station")
                Button { model.call("visible", ["lane": id, "value": false]) } label: { Image(systemName: "xmark") }
                    .accessibilityLabel("Hide head")
            }.padding(10).background(.ultraThinMaterial, in: Capsule())
            Avatar(base: model.obsBase, lane: model.lane(id), rms: model.rms[id, default: 0])
            VoiceControls(model: model, lane: id).padding(8).background(.ultraThinMaterial, in: Capsule())
            if !model.lane(id).status.isEmpty {
                Text(model.lane(id).status).font(.caption).lineLimit(2).padding(7)
                    .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 8))
            }
        }.padding(8).preferredColorScheme(.dark)
    }
}
