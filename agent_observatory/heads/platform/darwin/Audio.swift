// Native capture/playback; no browser microphone, PulseAudio or GStreamer.
// Copyright (C) 2026 AccipiterTechGuy. GPL-3.0-only. Changed 2026-11-10, 2026-11-11.
import Cocoa
import AVFoundation
import AudioToolbox

@MainActor final class Playback: NSObject, AVAudioPlayerDelegate {
    var player: AVAudioPlayer
    var finished: (() -> Void)?
    init(data: Data) throws { player = try AVAudioPlayer(data: data); super.init(); player.delegate = self }
    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in self.finished?() }
    }
}

@MainActor final class NativeAudioEngine {
    unowned let model: MacModel
    var engine: AVAudioEngine?
    var file: AVAudioFile?
    var clip: URL?
    var tag: [String: Any] = [:]
    var owner: String?
    var channel = false, resumeAfter = false, heardSpeech = false
    var started = Date(), lastSpeech = Date()
    var silenceMS = 3000.0, maxSeconds = 300.0
    var vadOn: Float = 0.02
    var captureRequest = UUID()
    var pendingLane: String?
    var tick: Timer?
    var players: [String: Playback] = [:]
    var speechTokens: [String: String] = [:]
    var downloads: [String: (String, URLSessionDataTask)] = [:]
    var uploads: [String: (UUID, URLSessionDataTask)] = [:]
    init(model: MacModel) { self.model = model }

    func handle(_ event: [String: Any]) {
        let lane = event["lane"] as? String ?? "cli"
        switch event["action"] as? String ?? "" {
        case "capture": beginCapture(event)
        case "finish_capture":
            if owner == lane { finishCapture() }
            else if pendingLane == lane { captureRequest = UUID(); pendingLane = nil; report(lane, "idle") }
        case "cancel_capture": if owner == lane || pendingLane == lane { discardCapture() }
        case "speak": speak(event)
        case "cancel_speech": cancelSpeech(lane)
        default: break
        }
    }

    func report(_ lane: String, _ state: String, token: String = "", error: String = "") {
        model.call("audio_state", ["lane": lane, "state": state, "token": token, "error": error])
        if !error.isEmpty { model.error = error }
    }

    func beginCapture(_ event: [String: Any]) {
        let lane = event["lane"] as? String ?? "cli"
        guard !model.muted, model.lane(lane).visible else { report(lane, "idle"); return }
        discardCapture()
        for lid in Array(players.keys) { cancelSpeech(lid); report(lid, "idle") }
        let request = UUID(); captureRequest = request
        pendingLane = lane
        // Permission is requested only after an explicit PTT/channel gesture.
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: startCapture(event, request: request)
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                Task { @MainActor in
                    guard let self, self.captureRequest == request else { return }
                    if granted { self.startCapture(event, request: request) }
                    else { self.pendingLane = nil; self.report(lane, "error", error: "Microphone access was denied. Allow HologramChat in System Settings → Privacy & Security → Microphone.") }
                }
            }
        default:
            pendingLane = nil
            report(lane, "error", error: "Microphone access is disabled. Enable it for HologramChat in System Settings → Privacy & Security → Microphone.")
        }
    }

    func startCapture(_ event: [String: Any], request: UUID) {
        guard captureRequest == request else { return }
        let lane = event["lane"] as? String ?? "cli"
        let isChannel = event["channel"] as? Bool ?? false
        do {
            let audio = AVAudioEngine()
            let input = audio.inputNode
            let source = input.outputFormat(forBus: 0)
            guard source.sampleRate > 0, source.channelCount > 0,
                  let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false),
                  let converter = AVAudioConverter(from: source, to: format) else {
                throw NSError(domain: "Audio", code: 1, userInfo: [NSLocalizedDescriptionKey: "No usable audio input. Connect a microphone or choose an input in macOS Sound settings."])
            }
            let state = model.origin["state"] as? String ?? NSTemporaryDirectory()
            let directory = URL(fileURLWithPath: state).appendingPathComponent("mac-capture")
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
            let url = directory.appendingPathComponent(UUID().uuidString + ".wav")
            let settings: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM,
                AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1,
                AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false,
                AVLinearPCMIsBigEndianKey: false]
            let output = try AVAudioFile(forWriting: url, settings: settings,
                                         commonFormat: .pcmFormatFloat32, interleaved: false)
            self.engine = audio; self.file = output; self.clip = url
            self.owner = lane; self.tag = event["tag"] as? [String: Any] ?? [:]
            self.pendingLane = nil
            self.channel = isChannel
            self.resumeAfter = event["resume_channel"] as? Bool ?? false
            self.silenceMS = (event["silence_ms"] as? NSNumber)?.doubleValue ?? 3000
            // Settings → Longest single message offers up to 10 min (audio.MAX_UTTERANCE_RANGE_S)
            self.maxSeconds = min(600, max(5, (event["max_seconds"] as? NSNumber)?.doubleValue ?? 300))
            self.vadOn = Float((event["vad_on_rms"] as? NSNumber)?.doubleValue ?? 0.02)
            self.started = Date(); self.lastSpeech = Date(); self.heardSpeech = false
            input.installTap(onBus: 0, bufferSize: 2048, format: source) { [weak self] buffer, _ in
                let capacity = AVAudioFrameCount(Double(buffer.frameLength) * 16000 / source.sampleRate + 64)
                guard let converted = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return }
                var supplied = false
                var failure: NSError?
                _ = converter.convert(to: converted, error: &failure) { _, status in
                    if supplied { status.pointee = .noDataNow; return nil }
                    supplied = true; status.pointee = .haveData; return buffer
                }
                guard failure == nil, converted.frameLength > 0 else { return }
                do { try output.write(from: converted) }
                catch {
                    let message = error.localizedDescription
                    Task { @MainActor in
                        guard let self, self.captureRequest == request else { return }
                        self.discardCapture(); self.report(lane, "error", error: "Could not save microphone audio: \(message)")
                    }
                    return
                }
                var energy: Float = 0
                if let samples = converted.floatChannelData?[0] {
                    for i in 0..<Int(converted.frameLength) { energy += samples[i] * samples[i] }
                }
                let rms = sqrt(energy / Float(converted.frameLength))
                Task { @MainActor in self?.meter(lane: lane, rms: rms, request: request) }
            }
            try audio.start()
            model.recording = lane
            report(lane, isChannel ? "listening" : "recording")
            tick = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] _ in
                Task { @MainActor in self?.checkSilence() }
            }
        } catch { discardCapture(); report(lane, "error", error: error.localizedDescription) }
    }

    func meter(lane: String, rms: Float, request: UUID) {
        guard captureRequest == request, owner == lane else { return }
        model.rms[lane] = rms
        if rms > vadOn {
            lastSpeech = Date()
            if !heardSpeech { heardSpeech = true; if channel { report(lane, "recording") } }
        }
    }

    func checkSilence() {
        guard owner != nil else { return }
        if Date().timeIntervalSince(started) >= maxSeconds ||
            (channel && heardSpeech && Date().timeIntervalSince(lastSpeech) * 1000 >= silenceMS) {
            finishCapture()
        }
    }

    func closeEngine() {
        tick?.invalidate(); tick = nil
        if let engine { engine.inputNode.removeTap(onBus: 0); engine.stop() }
        engine = nil; file = nil
        model.recording = nil
    }

    func discardCapture() {
        captureRequest = UUID()
        pendingLane = nil
        let lane = owner, url = clip
        closeEngine(); owner = nil; clip = nil
        if let url { try? FileManager.default.removeItem(at: url) }
        if let lane { model.rms[lane] = 0 }
    }

    func finishCapture() {
        guard let lane = owner, let url = clip else { return }
        let savedTag = tag, resume = channel || resumeAfter
        let captureEpoch: Int = savedTag["epoch"] as? Int ?? -1
        closeEngine(); owner = nil; clip = nil; model.rms[lane] = 0
        guard let endpoint = localURL(model.sideBase + "/transcribe") else {
            try? FileManager.default.removeItem(at: url)
            report(lane, "error", error: "The voice service address is not a local loopback URL.")
            return
        }
        report(lane, "transcribing")
        do {
            let wav = try Data(contentsOf: url)
            let boundary = "HologramChat-" + UUID().uuidString
            var body = Data()
            body.append(Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"capture.wav\"\r\nContent-Type: audio/wav\r\n\r\n".utf8))
            body.append(wav)
            body.append(Data("\r\n--\(boundary)\r\nContent-Disposition: form-data; name=\"engine\"\r\n\r\n\(model.sttEngine)\r\n--\(boundary)--\r\n".utf8))
            var req = URLRequest(url: endpoint); req.httpMethod = "POST"; req.httpBody = body
            req.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
            req.timeoutInterval = 120
            let marker = UUID()
            let task = URLSession.shared.dataTask(with: req) { [weak self] data, response, failure in
                let status = (response as? HTTPURLResponse)?.statusCode ?? 0
                let problem = failure?.localizedDescription
                Task { @MainActor in
                    try? FileManager.default.removeItem(at: url)
                    guard let self else { return }
                    if self.uploads[lane]?.0 == marker { self.uploads.removeValue(forKey: lane) }
                    guard self.model.lane(lane).epoch == captureEpoch else { self.report(lane, "idle"); return }
                    var result: [String: Any] = [:]
                    if let data, let decoded = try? JSONSerialization.jsonObject(with: data) {
                        result = decoded as? [String: Any] ?? [:]
                    }
                    guard problem == nil, status == 200, result["ok"] as? Bool == true else {
                        self.report(lane, "error", error: result["error"] as? String ?? problem ?? "Transcription failed (HTTP \(status))")
                        return
                    }
                    let engine = result["engine"] as? String ?? "", modelName = result["model"] as? String ?? ""
                    self.model.lastASR = [engineLabel(engine), modelName].filter { !$0.isEmpty }.joined(separator: " · ")
                    self.model.call("transcript", ["lane": lane, "text": result["text"] as? String ?? "", "meta": result, "tag": savedTag])
                    if resume { self.resumeChannel(lane) }
                }
            }
            uploads[lane] = (marker, task); task.resume()
        } catch {
            try? FileManager.default.removeItem(at: url)
            report(lane, "error", error: error.localizedDescription)
        }
    }

    func resumeChannel(_ lane: String) {
        guard model.lane(lane).channel, !model.muted, model.lane(lane).visible,
              players.isEmpty, downloads.isEmpty, owner == nil else { return }
        // The shared controller issues a fresh clip tag after any state change.
        model.call("resume_channel", ["lane": lane])
    }

    func speak(_ event: [String: Any]) {
        let lane = event["lane"] as? String ?? "cli", token = event["token"] as? String ?? ""
        guard !model.muted, model.lane(lane).visible,
              let endpoint = localURL(model.sideBase + "/speak"),
              let identity = event["identity"] as? [String: Any] else {
            report(lane, "idle", token: token)  // release the held reply; nothing will play
            return
        }
        cancelSpeech(lane); speechTokens[lane] = token
        if owner != nil { discardCapture() }
        let body: [String: Any] = ["text": event["text"] as? String ?? "", "lane": lane,
                                   "engine": identity["engine"] as? String ?? "kokoro",
                                   "voice": identity["voice"] as? String ?? ""]
        var req = URLRequest(url: endpoint); req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body); req.timeoutInterval = 120
        let epoch = event["epoch"] as? Int ?? model.lane(lane).epoch
        let task = URLSession.shared.dataTask(with: req) { [weak self] data, response, failure in
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            let problem = failure?.localizedDescription
            Task { @MainActor in
                guard let self else { return }
                if self.downloads[lane]?.0 == token { self.downloads.removeValue(forKey: lane) }
                guard self.speechTokens[lane] == token, self.model.lane(lane).epoch == epoch,
                      !self.model.muted, self.model.lane(lane).visible else { return }
                do {
                    guard problem == nil, let data, status == 200 else {
                        // keep the voice service's own reason (e.g. a pinned voice that is not installed)
                        let said = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                        let reason = said?["error"] as? String ?? said?["detail"] as? String
                        throw NSError(domain: "Voice", code: 2, userInfo: [NSLocalizedDescriptionKey: problem
                            ?? "Local voice synthesis failed (HTTP \(status))" + (reason.map { ": " + $0 } ?? "")])
                    }
                    let playback = try Playback(data: data)
                    playback.player.isMeteringEnabled = true
                    playback.finished = { [weak self] in
                        guard let self, self.speechTokens[lane] == token else { return }
                        self.players.removeValue(forKey: lane); self.model.rms[lane] = 0
                        self.speechTokens.removeValue(forKey: lane)
                        self.report(lane, "idle", token: token)
                        self.resumeChannel(lane)
                    }
                    self.players[lane] = playback
                    guard playback.player.play() else { throw NSError(domain: "Voice", code: 3, userInfo: [NSLocalizedDescriptionKey: "macOS could not start audio playback"]) }
                    self.report(lane, "talking", token: token)
                    self.meterPlayback(lane, token: token)
                } catch {
                    self.players.removeValue(forKey: lane); self.speechTokens.removeValue(forKey: lane)
                    self.report(lane, "error", token: token, error: error.localizedDescription)
                }
            }
        }
        downloads[lane] = (token, task); task.resume()
    }

    func meterPlayback(_ lane: String, token: String) {
        guard speechTokens[lane] == token, let player = players[lane]?.player, player.isPlaying else { return }
        player.updateMeters()
        model.rms[lane] = pow(10, player.averagePower(forChannel: 0) / 20)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { [weak self] in
            Task { @MainActor in self?.meterPlayback(lane, token: token) }
        }
    }

    func cancelSpeech(_ lane: String) {
        speechTokens.removeValue(forKey: lane)
        downloads.removeValue(forKey: lane)?.1.cancel()
        players.removeValue(forKey: lane)?.player.stop()
        model.rms[lane] = 0
    }

    func cancel(lane: String) {
        cancelSpeech(lane)
        uploads.removeValue(forKey: lane)?.1.cancel()
        if owner == lane || pendingLane == lane { discardCapture(); report(lane, "idle") }
    }

    func shutdown() {
        discardCapture()
        for lane in ["cli", "local_llm"] {
            speechTokens.removeValue(forKey: lane)
            downloads.removeValue(forKey: lane)?.1.cancel()
            uploads.removeValue(forKey: lane)?.1.cancel()
            players.removeValue(forKey: lane)?.player.stop()
        }
    }
}
