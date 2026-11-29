// Native Mac presentation model. Shared conversation/guard logic stays in Python.
// Copyright (C) 2026 AccipiterTechGuy. GPL-3.0-only. Changed 2026-11-10, 2026-11-11, 2026-11-24 (Station scene backgrounds).
import Cocoa
import SwiftUI

/// A chat Template's colours (heads/themes.py _PALETTES), sent by the bridge as 0–1 RGBA.
/// The defaults are the Bridge template, so a missing "look" still matches Linux.
struct Palette {
    var accent = Color(.sRGB, red: 56 / 255, green: 189 / 255, blue: 248 / 255, opacity: 1)
    var accent2 = Color(.sRGB, red: 125 / 255, green: 211 / 255, blue: 252 / 255, opacity: 1)
    var card = Color(.sRGB, red: 11 / 255, green: 16 / 255, blue: 26 / 255, opacity: 0.80)
    var line = Color(.sRGB, red: 56 / 255, green: 189 / 255, blue: 248 / 255, opacity: 0.36)
    var bar = Color(.sRGB, red: 11 / 255, green: 16 / 255, blue: 26 / 255, opacity: 0.84)
    var dock = Color(.sRGB, red: 8 / 255, green: 12 / 255, blue: 19 / 255, opacity: 0.86)
    var header = Color(.sRGB, red: 10 / 255, green: 14 / 255, blue: 22 / 255, opacity: 0.90)
    var headerLine = Color(.sRGB, red: 56 / 255, green: 189 / 255, blue: 248 / 255, opacity: 0.26)
    var radius: CGFloat = 14
    init() {}
    init(_ d: [String: Any]) {
        func colour(_ key: String) -> Color? {
            guard let v = d[key] as? [Double], v.count == 4 else { return nil }
            return Color(.sRGB, red: v[0], green: v[1], blue: v[2], opacity: v[3])
        }
        accent = colour("acc") ?? accent; accent2 = colour("acc2") ?? accent2
        card = colour("card") ?? card; line = colour("line") ?? line; bar = colour("bar") ?? bar
        dock = colour("dock") ?? dock; header = colour("header") ?? header
        headerLine = colour("header_line") ?? headerLine
        if let r = d["radius"] as? Double { radius = CGFloat(r) }
    }
}

/// The LLM Lab behind "＋ Spawn ▾ → Local" and "Thinking", and the local head's model.
struct LabState: Equatable {
    var ready = false, model = "", thinking = false
    var localReady = false, localDisplay = "", localReason = ""
}

/// One BG choice (heads/themes.py BACKGROUNDS), sent by the bridge.
struct BackdropChoice: Identifiable, Equatable {
    var id: String
    var label: String
    var fullLabel: String
}

/// A background's veil: the gradient laid over the scene image (the whole background when
/// the image is missing). The bridge turns themes.py's CSS into plain stops.
struct Veil {
    var radial = false
    var center = UnitPoint(x: 0.5, y: 0.5)
    var stops: [Gradient.Stop] = []
    init() {}
    init(_ d: [String: Any]) {
        radial = d["kind"] as? String == "radial"
        if let c = d["center"] as? [Double], c.count == 2 { center = UnitPoint(x: c[0], y: c[1]) }
        stops = (d["stops"] as? [[Double]] ?? []).compactMap { s in
            guard s.count == 5 else { return nil }
            return Gradient.Stop(color: Color(.sRGB, red: s[0], green: s[1], blue: s[2], opacity: s[3]),
                                 location: s[4])
        }
    }
}

struct Message: Identifiable, Equatable {
    var id: String
    var kind: String
    var text: String
    // the Linux chat card's header line: "claude · 7f9c3c67d0ff [complete] 14:23:31"
    var state = "", source = "", session = ""
    var at = 0.0
    init(_ d: [String: Any]) {
        id = d["key"] as? String ?? UUID().uuidString
        kind = d["kind"] as? String ?? "system"
        text = (d["meta"] as? [String: Any])?["raw"] as? String ?? d["text"] as? String ?? ""
        state = d["state"] as? String ?? ""; source = d["source"] as? String ?? ""
        session = d["session_id"] as? String ?? ""; at = d["at"] as? Double ?? 0
    }
}

struct Lane: Identifiable, Equatable {
    var id = "cli", name = "Agent", slug = "lumencore", pane = "", title = "", status = ""
    var phase = "idle", voiceState = "idle", visible = true, channel = false, epoch = 0
    var earlier = false
    var messages: [Message] = []
    init(id: String = "cli") { self.id = id; visible = id == "cli"; name = id == "cli" ? "Agent" : "Local model" }
    init(_ d: [String: Any]) {
        self.init(id: d["id"] as? String ?? "cli")
        name = d["name"] as? String ?? name
        let assigned = d["slug"] as? String ?? ""
        slug = assigned.isEmpty ? "lumencore" : assigned
        pane = d["pane"] as? String ?? ""; title = d["title"] as? String ?? ""
        status = d["status"] as? String ?? ""; phase = d["phase"] as? String ?? "idle"
        voiceState = d["voice_state"] as? String ?? "idle"
        visible = d["visible"] as? Bool ?? visible; channel = d["channel"] as? Bool ?? false
        epoch = d["epoch"] as? Int ?? 0; earlier = d["earlier"] as? Bool ?? false
        messages = (d["messages"] as? [[String: Any]] ?? []).map(Message.init)
    }
}

struct Pane: Identifiable, Hashable {
    var id: String, title: String
    init?(_ d: [String: Any]) {
        guard let pid = d["pane_id"] as? String, !pid.isEmpty, d["dead"] as? Bool != true else { return nil }
        id = pid; title = d["title"] as? String ?? d["command"] as? String ?? pid
        if title.isEmpty { title = pid }
    }
}

/// An image staged for the next typed turn of one pane (Linux Station chip parity).
struct Chip: Identifiable, Equatable {
    var id = UUID().uuidString
    var name: String
    var pane: String
    var remote = ""
    var error = ""
    var uploading: Bool { remote.isEmpty && error.isEmpty }
}

func localURL(_ raw: String) -> URL? {
    guard let u = URL(string: raw), ["http", "https"].contains(u.scheme ?? ""),
          ["127.0.0.1", "localhost", "::1"].contains(u.host ?? ""),
          u.user == nil, u.password == nil else { return nil }
    return u
}

func activation(_ url: URL) -> (String, String)? {
    guard url.absoluteString.utf8.count <= 256, url.scheme?.lowercased() == "hologramchat",
          url.user == nil, url.password == nil, url.port == nil, url.fragment == nil,
          let parts = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return nil }
    // URLComponents also parses the opaque form hologramchat:heads (URL.path is "" there),
    // matching heads.ipc.parse_activation_url, which re-validates every request anyway.
    let target = (parts.host ?? parts.path.trimmingCharacters(in: CharacterSet(charactersIn: "/"))).lowercased()
    guard ["station", "heads"].contains(target), parts.host == nil || ["", "/"].contains(parts.path) else { return nil }
    let items = parts.queryItems ?? []
    if items.isEmpty { return (target, "") }
    guard items.count == 1, items[0].name == "nonce", let nonce = items[0].value,
          nonce.range(of: "^[A-Za-z0-9_-]{6,64}$", options: .regularExpression) != nil else { return nil }
    return (target, nonce)
}

/// Inline Markdown (bold, code, links) as rendered text; never a localization key.
func markdown(_ text: String) -> AttributedString {
    let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
    return (try? AttributedString(markdown: text, options: options)) ?? AttributedString(text)
}

let engineNames = ["kokoro": "Kokoro", "chatterbox": "Chatterbox", "parakeet": "Parakeet",
                   "nemotron": "Nemotron", "whisper": "Whisper"]
func engineLabel(_ id: String) -> String { engineNames[id.lowercased()] ?? (id.isEmpty ? "" : id) }

@MainActor final class MacModel: ObservableObject {
    @Published var lanes = [Lane(), Lane(id: "local_llm")]
    @Published var panes: [Pane] = []
    @Published var drafts: [String: String] = [:]
    /// Per lane: the terminal input-box text the server saw when it refused a send as
    /// "unconfirmed" (it cannot tell typed text from a grey suggestion). While set, the lane
    /// offers Send anyway, which resends with exactly this text (MAC-039, Linux parity).
    @Published var acks: [String: String] = [:]
    @Published var chips: [String: [Chip]] = [:]
    @Published var error = ""
    @Published var connected = false
    @Published var observatoryReady = false
    @Published var muted = false
    @Published var mode = "station"
    @Published var activeLane = "cli"
    @Published var appearance = "bridge"
    @Published var backdropKey = "bridge"
    @Published var backdropImage: NSImage? = nil
    @Published var backdropChoices: [BackdropChoice] = []
    @Published var hasCustomBackdrop = false
    @Published var veil = Veil()
    var backdropStamp = ""
    @Published var palette = Palette()
    @Published var themeChoices: [BackdropChoice] = []
    @Published var lab = LabState()
    @Published var tab = "conversation"     // header: Conversation | Settings
    var paletteKey = ""
    @Published var rms: [String: Float] = [:]
    @Published var recording: String? = nil
    @Published var ttsEngine = "kokoro"
    @Published var sttEngine = ""
    @Published var ttsAvailable: Bool? = nil
    @Published var lastASR = ""
    @Published var globalPTT = UserDefaults.standard.object(forKey: "globalPTT") as? Bool ?? true {
        didSet { UserDefaults.standard.set(globalPTT, forKey: "globalPTT"); onGlobalPTT?(globalPTT) }
    }
    var obsBase = "http://127.0.0.1:8131", sideBase = "http://127.0.0.1:8178"
    var voiceSettings: [String: Any] = [:]
    var nativeAudioSettings: [String: Any] = [:]
    var origin: [String: Any] = [:]
    var onMode: ((String) -> Void)?
    var onReady: (() -> Void)?
    var onQuit: (() -> Void)?
    var onState: (() -> Void)?
    var onGlobalPTT: ((Bool) -> Void)?
    var process: Process?
    var input: FileHandle?
    var timer: Timer?
    var serial = 0
    var quitting = false
    var pending: [Int: ([String: Any]) -> Void] = [:]
    let io = DispatchQueue(label: "hologramchat.bridge.reader")
    var audio: NativeAudioEngine!
    var lastEpochs: [String: Int] = [:]

    init() { audio = NativeAudioEngine(model: self) }

    func lane(_ id: String) -> Lane { lanes.first { $0.id == id } ?? Lane(id: id) }

    func begin() {
        guard process?.isRunning != true, !quitting else { return }
        do {
            guard let file = Bundle.main.url(forResource: "origin", withExtension: "json"),
                  let config = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any],
                  let python = config["python"] as? String, let obs = config["obs"] as? String else {
                throw NSError(domain: "HologramChat", code: 1, userInfo: [NSLocalizedDescriptionKey: "Install metadata is missing. Run agent_observatory/bin/heads install again."])
            }
            guard FileManager.default.isExecutableFile(atPath: python) else {
                throw NSError(domain: "HologramChat", code: 2, userInfo: [NSLocalizedDescriptionKey: "The suite's Python (\(python)) is missing. Re-run ./install.sh in the suite checkout."])
            }
            origin = config
            let state = config["state"] as? String ?? NSTemporaryDirectory()
            try FileManager.default.createDirectory(atPath: state, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
            let log = URL(fileURLWithPath: state).appendingPathComponent("heads.log")
            if !FileManager.default.fileExists(atPath: log.path) {
                FileManager.default.createFile(atPath: log.path, contents: nil, attributes: [.posixPermissions: 0o600])
            }
            let logger = try FileHandle(forWritingTo: log); try logger.seekToEnd()
            let p = Process(), incoming = Pipe(), outgoing = Pipe()
            p.executableURL = URL(fileURLWithPath: python)
            p.arguments = ["-P", "-m", "heads.platform.darwin.bridge"]
            p.currentDirectoryURL = URL(fileURLWithPath: obs)
            var env = ProcessInfo.processInfo.environment
            env["PYTHONPATH"] = obs; env["PYTHONUNBUFFERED"] = "1"
            env["HOLO_NATIVE_PID"] = String(ProcessInfo.processInfo.processIdentifier)
            p.environment = env; p.standardInput = incoming; p.standardOutput = outgoing; p.standardError = logger
            var buffer = Data()
            outgoing.fileHandleForReading.readabilityHandler = { [weak self] handle in
                let chunk = handle.availableData
                guard !chunk.isEmpty else { handle.readabilityHandler = nil; return }
                self?.io.async { [weak self] in
                    buffer.append(chunk)
                    while let newline = buffer.firstIndex(of: 10) {
                        let line = buffer[..<newline]; buffer.removeSubrange(...newline)
                        if let value = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any] {
                            Task { @MainActor in self?.receive(value) }
                        }
                    }
                }
            }
            p.terminationHandler = { [weak self] proc in
                let code = proc.terminationStatus
                Task { @MainActor in self?.bridgeExited(code) }
            }
            try p.run(); process = p; input = incoming.fileHandleForWriting
            timer?.invalidate()
            timer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) { [weak self] _ in
                Task { @MainActor in self?.call("snapshot") { self?.apply($0) } }
            }
        } catch { self.error = error.localizedDescription }
    }

    func bridgeExited(_ code: Int32) {
        connected = false; process = nil; input = nil
        timer?.invalidate(); timer = nil
        pending.removeAll()
        audio.shutdown()
        if !quitting && error.isEmpty {
            let log = (origin["state"] as? String).map { $0 + "/heads.log" } ?? "heads.log"
            error = "The HologramChat controller stopped (exit \(code)). Details: \(log). Use Open Station to reconnect."
        }
    }

    func call(_ action: String, _ fields: [String: Any] = [:], done: (([String: Any]) -> Void)? = nil) {
        guard process?.isRunning == true, let input else {
            if !["snapshot", "audio_state", "quit", "presented"].contains(action) && !quitting {
                error = "Not connected to the HologramChat controller. Use Open Station to reconnect."
            }
            return
        }
        serial += 1
        var data = fields; data["action"] = action; data["id"] = serial
        if let done { pending[serial] = done }
        do {
            var bytes = try JSONSerialization.data(withJSONObject: data); bytes.append(10)
            try input.write(contentsOf: bytes)
        } catch { pending.removeValue(forKey: serial); self.error = "Desktop connection failed: \(error.localizedDescription)" }
    }

    func receive(_ data: [String: Any]) {
        if let id = data["id"] as? Int {
            let callback = pending.removeValue(forKey: id)
            if let problem = data["error"] as? String { error = problem }
            else if let result = data["result"] as? [String: Any] {
                if result["ok"] as? Bool == false, let problem = result["error"] as? String { error = problem }
                callback?(result)
            }
            return
        }
        switch data["event"] as? String ?? "" {
        case "ready": connected = true; error = ""; apply(data["data"] as? [String: Any] ?? [:]); onReady?()
        case "state": apply(data["data"] as? [String: Any] ?? [:])
        case "mode": onMode?(data["mode"] as? String ?? "station")
        case "audio": audio.handle(data)
        case "attachment": attachmentResult(data)
        case "composer":
            guard let lane = data["lane"] as? String else { break }
            if let text = data["text"] as? String, data["sent"] as? Bool == true {
                if drafts[lane] == text { drafts[lane] = "" }
                chips[lane] = []
                acks[lane] = nil
            } else {
                // JSON null (nothing to confirm) is NSNull, not a String: no Send anyway.
                acks[lane] = data["ack"] as? String
            }
        case "fatal": error = data["error"] as? String ?? "Desktop controller could not start."
        case "quit": onQuit?()
        default: break
        }
    }

    func apply(_ data: [String: Any]) {
        guard let raw = data["lanes"] as? [[String: Any]] else { return }
        let fresh = raw.map(Lane.init)
        for item in fresh {
            if let old = lastEpochs[item.id], old != item.epoch { audio.cancel(lane: item.id) }
            lastEpochs[item.id] = item.epoch
            if let staged = chips[item.id], !staged.isEmpty, staged.contains(where: { $0.pane != item.pane }) {
                chips[item.id] = staged.filter { $0.pane == item.pane }
            }
        }
        lanes = fresh
        panes = (data["terminals"] as? [[String: Any]] ?? []).compactMap(Pane.init)
        muted = data["muted"] as? Bool ?? false
        observatoryReady = (data["services"] as? [String: Any])?["observatory"] as? Bool ?? false
        voiceSettings = data["voice_settings"] as? [String: Any] ?? [:]
        if let speech = data["speech"] as? [String: Any] {
            ttsEngine = speech["tts_engine"] as? String ?? "kokoro"
            sttEngine = speech["stt_engine"] as? String ?? ""
            ttsAvailable = (speech["tts_status"] as? [String: Any])?["available"] as? Bool
        }
        nativeAudioSettings = data["audio"] as? [String: Any] ?? [:]
        appearance = (data["appearance"] as? [String: Any])?["theme"] as? String ?? "bridge"
        if let scene = data["backdrop"] as? [String: Any] { applyBackdrop(scene) }
        if let look = data["look"] as? [String: Any] { applyLook(look) }
        let labData = data["lab"] as? [String: Any] ?? [:], local = data["local"] as? [String: Any] ?? [:]
        let labNow = LabState(ready: labData["ready"] as? Bool ?? false, model: labData["model"] as? String ?? "",
                              thinking: labData["thinking"] as? Bool ?? false,
                              localReady: local["ready"] as? Bool ?? false,
                              localDisplay: local["display"] as? String ?? "",
                              localReason: local["reason"] as? String ?? "")
        if labNow != lab { lab = labNow }
        if let url = data["obs"] as? String, localURL(url) != nil { obsBase = url }
        if let url = data["sidecar"] as? String, localURL(url) != nil { sideBase = url }
        onState?()
    }

    /// The Station scene. State arrives several times a second, so the image is read from disk
    /// only when its path or modification time changes (a new custom image keeps its name).
    func applyBackdrop(_ scene: [String: Any]) {
        let key = scene["key"] as? String ?? "bridge"
        if key != backdropKey { backdropKey = key }
        let custom = scene["has_custom"] as? Bool ?? false
        if custom != hasCustomBackdrop { hasCustomBackdrop = custom }
        let choices = (scene["choices"] as? [[String: Any]] ?? []).compactMap { c -> BackdropChoice? in
            guard let id = c["key"] as? String else { return nil }
            return BackdropChoice(id: id, label: c["label"] as? String ?? id, fullLabel: c["full_label"] as? String ?? id)
        }
        if choices != backdropChoices { backdropChoices = choices }
        let path = scene["image"] as? String ?? ""
        let attributes = path.isEmpty ? nil : try? FileManager.default.attributesOfItem(atPath: path)
        let modified = (attributes?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        let stamp = "\(key)|\(path)|\(modified)"
        if stamp != backdropStamp {
            backdropStamp = stamp
            backdropImage = path.isEmpty ? nil : NSImage(contentsOfFile: path)
            veil = Veil(scene["veil"] as? [String: Any] ?? [:])
        }
    }

    /// The chat Template: re-colours both lanes and the header (Linux parity).
    func applyLook(_ look: [String: Any]) {
        let choices = (look["choices"] as? [[String: Any]] ?? []).compactMap { c -> BackdropChoice? in
            guard let id = c["key"] as? String else { return nil }
            return BackdropChoice(id: id, label: c["label"] as? String ?? id, fullLabel: c["full_label"] as? String ?? id)
        }
        if choices != themeChoices { themeChoices = choices }
        let key = look["key"] as? String ?? "bridge"
        if key != paletteKey {
            paletteKey = key
            palette = Palette(look["palette"] as? [String: Any] ?? [:])
        }
    }

    func chooseTheme(_ key: String) {
        guard key != paletteKey else { return }
        call("theme", ["value": key])
    }

    /// The header's Heads switch, from the saved lane visibility exactly as Linux reads it:
    /// both visible → Both; only the local head → Local LLM; otherwise → Coding agent.
    var headMode: String {
        let cli = lane("cli").visible, llm = lane("local_llm").visible
        return cli && llm ? "both" : (llm ? "local_llm" : "cli")
    }

    func setHeadMode(_ key: String) {
        let want = key == "both" ? ["cli": true, "local_llm": true]
            : key == "local_llm" ? ["cli": false, "local_llm": true] : ["cli": true, "local_llm": false]
        // show before hide, so there is never a moment with no head at all (Linux parity)
        for id in ["cli", "local_llm"] where want[id] == true && !lane(id).visible {
            call("visible", ["lane": id, "value": true])
        }
        for id in ["cli", "local_llm"] where want[id] == false && lane(id).visible {
            call("visible", ["lane": id, "value": false])
        }
    }

    /// The shared speech settings' choices (GET /api/heads/assignments → voice_settings.choices).
    func speechChoices(_ key: String) -> [Any] {
        (voiceSettings["choices"] as? [String: Any])?[key] as? [Any] ?? []
    }

    func saveSpeech(_ key: String, _ value: Any) {
        call("speech_settings", ["settings": [key: value]])
    }

    func chooseBackdrop(_ key: String) {
        guard key != backdropKey else { return }
        if key == "custom" && !hasCustomBackdrop { pickCustomBackdrop(); return }
        call("background", ["value": key])
    }

    func send(_ lane: String) { send(lane, ack: nil) }

    /// The operator's deliberate answer to an "unconfirmed" refusal: resend with the input-box
    /// text they were shown. The server re-reads the box and refuses again if it changed.
    func sendAnyway(_ lane: String) {
        guard let ack = acks[lane] else { return }
        send(lane, ack: ack)
    }

    private func send(_ lane: String, ack: String?) {
        let text = drafts[lane, default: ""].trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        let staged = chips[lane, default: []]
        guard !staged.contains(where: { $0.uploading }) else { error = "Wait for the image upload to finish."; return }
        activeLane = lane; error = ""
        acks[lane] = nil        // one confirmation answers one refusal
        // The draft stays until the shared guarded send reports success (composer event).
        var fields: [String: Any] = ["lane": lane, "text": text,
                                     "attachments": staged.filter { !$0.remote.isEmpty }.map { $0.remote }]
        if let ack { fields["composer_ack"] = ack }
        call("send", fields)
    }

    func attach(_ url: URL, lane: String, gesture: String) {
        let pane = self.lane(lane).pane
        guard lane == "cli", !pane.isEmpty else { error = "Choose a live agent session before attaching an image."; return }
        guard url.isFileURL else { return }
        let chip = Chip(name: url.lastPathComponent, pane: pane)
        chips[lane, default: []].append(chip)
        call("attach", ["lane": lane, "path": url.path, "gesture": gesture, "local_id": chip.id])
    }

    func attachmentResult(_ data: [String: Any]) {
        guard let lane = data["lane"] as? String, let local = data["local_id"] as? String,
              let index = chips[lane]?.firstIndex(where: { $0.id == local }) else { return }
        if data["ok"] as? Bool == true, let att = data["attachment"] as? [String: Any],
           let remote = att["id"] as? String, !remote.isEmpty {
            chips[lane]?[index].remote = remote
        } else {
            let problem = data["error"] as? String ?? "upload failed"
            chips[lane]?.remove(at: index)
            error = "Image not attached: \(problem)"
        }
    }

    func removeChip(_ chip: Chip, lane: String) {
        chips[lane]?.removeAll { $0.id == chip.id }
        if !chip.remote.isEmpty { call("discard_attachment", ["lane": lane, "id": chip.remote, "pane": chip.pane]) }
    }

    func select(_ pane: String, lane: String) {
        audio.cancel(lane: lane); activeLane = lane
        acks[lane] = nil        // a confirmation belongs to the session that refused
        call("select", ["lane": lane, "pane": pane])
    }

    func openPage(_ path: String) {
        guard let base = localURL(obsBase), let url = URL(string: path, relativeTo: base),
              localURL(url.absoluteString) != nil else { return }
        NSWorkspace.shared.open(url)
    }

    func quit() {
        quitting = true
        timer?.invalidate(); timer = nil
        audio.shutdown(); call("quit")
        try? input?.close(); input = nil
    }
}
