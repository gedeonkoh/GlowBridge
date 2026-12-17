import AppKit
import AVFoundation
import AVKit
import MediaPlayer
import UniformTypeIdentifiers

enum Artwork: String, CaseIterable {
    case blue = "Blue artwork"
    case orange = "Orange artwork"
    case none = "No artwork"

    var mediaItem: MPMediaItemArtwork? {
        guard self != .none else { return nil }
        let size = NSSize(width: 512, height: 512)
        let color = self == .blue ? NSColor.systemBlue : NSColor.systemOrange
        let image = NSImage(size: size, flipped: false) { rect in
            color.setFill()
            NSBezierPath(rect: rect).fill()
            return true
        }
        return MPMediaItemArtwork(boundsSize: size) { _ in image }
    }
}

enum Classification: String, CaseIterable {
    case music = "Audio + Music"
    case audio = "Audio only"
    case unspecified = "Omit media types"
}

func metadata(
    classification: Classification, artwork: Artwork, elapsed: Double,
    duration: Double, rate: Double, contentID: String
) -> [String: Any] {
    var info: [String: Any] = [
        MPMediaItemPropertyTitle: "GlowBridge Test Audio",
        MPMediaItemPropertyArtist: "GlowBridge",
        MPMediaItemPropertyAlbumTitle: "Sound Glow Experiment",
        MPNowPlayingInfoPropertyExternalContentIdentifier: contentID,
        MPNowPlayingInfoPropertyElapsedPlaybackTime: elapsed.isFinite ? elapsed : 0,
        MPNowPlayingInfoPropertyPlaybackRate: rate,
    ]
    if duration.isFinite && duration > 0 {
        info[MPMediaItemPropertyPlaybackDuration] = duration
    }
    if classification != .unspecified {
        info[MPNowPlayingInfoPropertyMediaType] = MPNowPlayingInfoMediaType.audio.rawValue
    }
    if classification == .music {
        info[MPMediaItemPropertyMediaType] = MPMediaType.music.rawValue
    }
    info[MPMediaItemPropertyArtwork] = artwork.mediaItem
    return info
}

@MainActor final class Probe: NSObject, NSApplicationDelegate {
    private let player = AVPlayer()
    private let route = AVRoutePickerView(frame: NSRect(x: 0, y: 0, width: 34, height: 30))
    private let classification = NSPopUpButton()
    private let artwork = NSPopUpButton()
    private let status = NSTextField(labelWithString: "Choose a local audio file to begin.")
    private let playButton = NSButton(
        title: "Play", target: nil, action: nil
    )
    private let center = MPNowPlayingInfoCenter.default()
    private var remoteTargets: [(MPRemoteCommand, Any)] = []
    private var observedRate: Float = 0
    private var contentID = UUID().uuidString
    private var window: NSWindow?
    private var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let choose = NSButton(title: "Open audio file…", target: self, action: #selector(openAudio))
        playButton.target = self
        playButton.action = #selector(togglePlayback)
        playButton.isEnabled = false
        classification.addItems(withTitles: Classification.allCases.map(\.rawValue))
        artwork.addItems(withTitles: Artwork.allCases.map(\.rawValue))
        for button in [classification, artwork] {
            button.target = self
            button.action = #selector(changeMetadata)
        }
        route.player = player
        route.widthAnchor.constraint(equalToConstant: 34).isActive = true
        route.heightAnchor.constraint(equalToConstant: 30).isActive = true
        let controls = NSStackView(views: [choose, playButton, route])
        controls.spacing = 10
        let metadataControls = NSStackView(views: [classification, artwork])
        metadataControls.spacing = 10
        let content = NSStackView(views: [controls, metadataControls, status])
        content.orientation = .vertical
        content.alignment = .leading
        content.edgeInsets = NSEdgeInsets(top: 20, left: 20, bottom: 20, right: 20)
        content.spacing = 12

        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 460, height: 150),
                              styleMask: [.titled, .closable, .miniaturizable],
                              backing: .buffered, defer: false)
        window.title = "GlowBridge Sound Glow Probe"
        window.contentView = content
        window.center()
        window.makeKeyAndOrderFront(nil)
        self.window = window
        NSApp.activate(ignoringOtherApps: true)

        let commandCenter = MPRemoteCommandCenter.shared()
        for (command, shouldPlay) in [(commandCenter.playCommand, true),
                                      (commandCenter.pauseCommand, false)] {
            let target = command.addTarget { [weak self] _ in
                Task { @MainActor in self?.setPlayback(shouldPlay) }
                return .success
            }
            remoteTargets.append((command, target))
        }
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refreshStatus() }
        }
    }

    @objc private func openAudio() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.audio]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        player.pause()
        center.nowPlayingInfo = nil
        contentID = UUID().uuidString
        player.replaceCurrentItem(with: AVPlayerItem(url: url))
        playButton.isEnabled = true
        refreshStatus()
    }

    @objc private func togglePlayback() {
        let running = player.rate > 0 || player.timeControlStatus == .waitingToPlayAtSpecifiedRate
        setPlayback(!running)
    }

    private func setPlayback(_ shouldPlay: Bool) {
        guard player.currentItem != nil else { return }
        if shouldPlay {
            player.play()
        } else {
            player.pause()
        }
        changeMetadata()
        refreshStatus()
    }

    @objc private func changeMetadata() {
        guard let item = player.currentItem else { return }
        center.nowPlayingInfo = metadata(
            classification: Classification.allCases[classification.indexOfSelectedItem],
            artwork: Artwork.allCases[artwork.indexOfSelectedItem],
            elapsed: player.currentTime().seconds, duration: item.duration.seconds,
            rate: Double(player.rate), contentID: contentID
        )
        center.playbackState = player.rate > 0 ? .playing : .paused
        NSLog("GlowBridge probe: type=%@ artwork=%@ external=%d",
              classification.titleOfSelectedItem ?? "", artwork.titleOfSelectedItem ?? "",
              player.isExternalPlaybackActive ? 1 : 0)
    }

    private func refreshStatus() {
        guard let item = player.currentItem else { return }
        if player.rate != observedRate {
            observedRate = player.rate
            changeMetadata()
        }
        let running = player.rate > 0 || player.timeControlStatus == .waitingToPlayAtSpecifiedRate
        playButton.title = running ? "Pause" : "Play"
        if item.status == .failed {
            status.stringValue = item.error?.localizedDescription ?? "The player could not open this audio."
        } else {
            let mode = player.isExternalPlaybackActive ? "AVPlayer reports external playback" : "Check macOS output and actual speaker"
            let elapsed = player.currentTime().seconds
            status.stringValue = String(format: "%.1f s · %@", elapsed.isFinite ? elapsed : 0, mode)
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
        for (command, target) in remoteTargets { command.removeTarget(target) }
        if player.currentItem != nil {
            player.pause()
            center.nowPlayingInfo = nil
            center.playbackState = .stopped
        }
    }
}

if CommandLine.arguments.contains("--self-test") {
    for classification in Classification.allCases {
        for art in Artwork.allCases {
            let info = metadata(classification: classification, artwork: art,
                                elapsed: 12, duration: 90, rate: 1, contentID: "fixture")
            precondition((info[MPNowPlayingInfoPropertyMediaType] != nil) == (classification != .unspecified))
            precondition((info[MPMediaItemPropertyMediaType] != nil) == (classification == .music))
            precondition((info[MPMediaItemPropertyArtwork] != nil) == (art != .none))
            precondition(info[MPNowPlayingInfoPropertyExternalContentIdentifier] as? String == "fixture")
        }
    }
    print("9 metadata and artwork combinations passed")
} else {
    MainActor.assumeIsolated {
        let app = NSApplication.shared
        let delegate = Probe()
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
}
