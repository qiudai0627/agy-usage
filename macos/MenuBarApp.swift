import Cocoa
import Darwin
import Foundation

// Native macOS Menu Bar + Notch-Proof Floating Glass Pill for Antigravity CLI (agy-usage).
// Zero external dependencies; includes single-instance lock, multi-monitor hot-unplug clamping,
// wake/offline auto-recovery, dynamic pill width, and Candidate A/B integration.

struct QuotaBucket: Decodable {
    let id: String
    let label: String
    let pool_key: String?
    let window_kind: String
    let used_pct: Double?
    let remaining_pct: Double?
    let reset_time_cst: String?
    let reset_in_text: String?
    let status: String?
    let reset_passed: Bool?
}

struct QuotaInfo: Decodable {
    let has_live_quota: Bool
    let buckets: [QuotaBucket]
}

struct WinSummary: Decodable {
    let calls: Int
    let billable_tokens: Int
    let cache_hit_pct: Double
    let cache_saved_usd: Double
}

struct LiveSession: Decodable {
    let plan_tier: String?
    let active_model: String?
}

struct NotificationsInfo: Decodable {
    let enabled: Bool?
}

struct WeekOverWeekInfo: Decodable {
    let comparable: Bool?
    let badge_text: String?
}

struct StatsResponse: Decodable {
    let generated_at_cst: String
    let live_session: LiveSession
    let quota: QuotaInfo
    let notifications: NotificationsInfo?
    let week_over_week: WeekOverWeekInfo?
    let windows: [String: WinSummary]
}

final class MenuInfoRowView: NSView {
    init(attributedText: NSAttributedString, vPad: CGFloat = 5, leftInset: CGFloat = 18) {
        let textBounds = attributedText.boundingRect(
            with: NSSize(width: 600, height: 80),
            options: [.usesLineFragmentOrigin, .usesFontLeading]
        )
        let rowW = max(248, ceil(textBounds.width) + leftInset + 16)
        let labelH = ceil(textBounds.height) + 2
        let rowH = max(21, labelH + vPad)
        super.init(frame: NSRect(x: 0, y: 0, width: rowW, height: rowH))

        let label = NSTextField(labelWithAttributedString: attributedText)
        label.lineBreakMode = .byClipping
        label.frame = NSRect(
            x: leftInset,
            y: floor((rowH - labelH) / 2.0),
            width: rowW - leftInset - 10,
            height: labelH
        )
        label.autoresizingMask = [.width]
        addSubview(label)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }
}

final class PillContentView: NSView {
    var onClick: (() -> Void)?
    var onPositionChanged: ((NSPoint) -> Void)?
    private var dragStartMouse: NSPoint = .zero
    private var dragStartOrigin: NSPoint = .zero
    private var dragged = false

    override func mouseDown(with event: NSEvent) {
        dragged = false
        dragStartMouse = NSEvent.mouseLocation
        dragStartOrigin = window?.frame.origin ?? .zero
    }

    override func mouseDragged(with event: NSEvent) {
        guard let win = window else { return }
        let cur = NSEvent.mouseLocation
        let dx = cur.x - dragStartMouse.x
        let dy = cur.y - dragStartMouse.y
        if hypot(dx, dy) > 3 { dragged = true }
        let next = NSPoint(x: dragStartOrigin.x + dx, y: dragStartOrigin.y + dy)
        win.setFrameOrigin(next)
    }

    override func mouseUp(with event: NSEvent) {
        if dragged {
            if let origin = window?.frame.origin {
                onPositionChanged?(origin)
            }
        } else {
            onClick?()
        }
    }

    override func rightMouseUp(with event: NSEvent) {
        onClick?()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var pillPanel: NSPanel!
    private var pillView: PillContentView!
    private var pillBlurView: NSVisualEffectView!
    private var pillLabel: NSTextField!
    private var sharedMenu: NSMenu = NSMenu()
    private var timer: Timer?
    private var lockFD: Int32 = -1
    private var offlineCount: Int = 0
    private var lastAutoRecovery: Date = .distantPast
    private var fetchSeq: Int = 0
    private var isFetching: Bool = false
    private var isOffline: Bool = false
    private var isCheckingUpdates: Bool = false

    private let port: Int = Int(ProcessInfo.processInfo.environment["AGY_USAGE_PORT"] ?? "18420") ?? 18420
    private var lastStats: StatsResponse?

    private let activateNote = NSNotification.Name("local.agy.usage.menubar.activate")
    private let showPillKey = "AGYUsageShowFloatingPill"
    private let pillXKey = "AGYUsagePillOriginX"
    private let pillYKey = "AGYUsagePillOriginY"
    private let appearanceKey = "AGYUsageAppearance"
    private let langPrefKey = "AGYUsageLangPref"
    private let pillHeight: CGFloat = 28

    private var langPref: String {
        get {
            let v = UserDefaults.standard.string(forKey: langPrefKey) ?? "auto"
            if v == "zh-CN" || v == "zh-TW" || v == "en" || v == "auto" { return v }
            return "auto"
        }
        set {
            UserDefaults.standard.set(newValue, forKey: langPrefKey)
        }
    }

    private func resolvedLang() -> String {
        if langPref != "auto" { return langPref }
        let first = (Locale.preferredLanguages.first ?? "en").lowercased()
        if first.contains("hant") || first.contains("zh-tw") || first.contains("zh-hk") || first.contains("zh-mo") {
            return "zh-TW"
        }
        if first.hasPrefix("zh") { return "zh-CN" }
        return "en"
    }

    private func tr(_ cn: String, _ tw: String, _ en: String) -> String {
        switch resolvedLang() {
        case "zh-CN": return cn
        case "zh-TW": return tw
        default: return en
        }
    }

    private struct ThemePalette {
        let gemTag: NSColor
        let cldTag: NSColor
        let sep: NSColor
        let ok: NSColor
        let warn: NSColor
        let crit: NSColor
        let expired: NSColor
        let border: NSColor
        let tint: NSColor
    }

    private static func hexColor(_ hex: UInt32, alpha: CGFloat = 1.0) -> NSColor {
        let r = CGFloat((hex >> 16) & 0xFF) / 255.0
        let g = CGFloat((hex >> 8) & 0xFF) / 255.0
        let b = CGFloat(hex & 0xFF) / 255.0
        return NSColor(srgbRed: r, green: g, blue: b, alpha: alpha)
    }

    private var appearancePref: String {
        get {
            let v = UserDefaults.standard.string(forKey: appearanceKey) ?? "system"
            if v == "light" || v == "tongtou" || v == "dark" || v == "system" { return v }
            return "system"
        }
        set {
            UserDefaults.standard.set(newValue, forKey: appearanceKey)
            applyAppearance()
        }
    }

    private func resolvedTheme(for appearance: NSAppearance? = nil) -> String {
        if appearancePref == "light" || appearancePref == "tongtou" || appearancePref == "dark" {
            return appearancePref
        }
        let eff = appearance ?? pillView?.effectiveAppearance ?? NSApp.effectiveAppearance
        let isDark = eff.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        return isDark ? "dark" : "light"
    }

    private func palette(for theme: String) -> ThemePalette {
        switch theme {
        case "light":
            return ThemePalette(
                gemTag: Self.hexColor(0x0EA5E9),
                cldTag: Self.hexColor(0x8B5CF6),
                sep: Self.hexColor(0x94A3B8, alpha: 0.78),
                ok: Self.hexColor(0x10B981),
                warn: Self.hexColor(0xF59E0B),
                crit: Self.hexColor(0xF43F5E),
                expired: Self.hexColor(0x94A3B8),
                border: Self.hexColor(0xF472B6, alpha: 0.50),
                tint: NSColor.clear
            )
        case "tongtou":
            return ThemePalette(
                gemTag: Self.hexColor(0x38A3A5),
                cldTag: Self.hexColor(0xC08A4B),
                sep: Self.hexColor(0x94A3B8, alpha: 0.75),
                ok: Self.hexColor(0x10B981),
                warn: Self.hexColor(0xF59E0B),
                crit: Self.hexColor(0xF43F5E),
                expired: Self.hexColor(0x94A3B8),
                border: Self.hexColor(0x7BA7A7, alpha: 0.54),
                tint: NSColor.clear
            )
        default:
            return ThemePalette(
                gemTag: Self.hexColor(0x38BDF8),
                cldTag: Self.hexColor(0xC084FC),
                sep: Self.hexColor(0x94A3B8, alpha: 0.72),
                ok: Self.hexColor(0x34D399),
                warn: Self.hexColor(0xFBBF24),
                crit: Self.hexColor(0xF87171),
                expired: Self.hexColor(0x94A3B8),
                border: Self.hexColor(0x38BDF8, alpha: 0.44),
                tint: NSColor.clear
            )
        }
    }

    private func valueColor(usedPct: Double, expired: Bool, pal: ThemePalette) -> NSColor {
        if expired { return pal.expired }
        if usedPct >= 80.0 { return pal.crit }
        if usedPct >= 55.0 { return pal.warn }
        return pal.ok
    }

    private var showFloatingPill: Bool {
        get {
            if UserDefaults.standard.object(forKey: showPillKey) == nil { return true }
            return UserDefaults.standard.bool(forKey: showPillKey)
        }
        set {
            UserDefaults.standard.set(newValue, forKey: showPillKey)
            updatePillVisibility()
        }
    }

    private var launchAgentURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/local.agy.usage.menubar.plist")
    }

    private var cliPath: String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return "\(home)/.local/bin/agy-usage"
    }

    private func acquireSingleInstanceLock() -> Bool {
        let myPID = ProcessInfo.processInfo.processIdentifier
        let bundleID = Bundle.main.bundleIdentifier ?? "local.agy.usage.menubar"
        let peers = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
        if peers.contains(where: { $0.processIdentifier != myPID && !$0.isTerminated }) {
            return false
        }

        let cacheDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".cache/agy-usage")
        try? FileManager.default.createDirectory(at: cacheDir, withIntermediateDirectories: true)
        let lockPath = cacheDir.appendingPathComponent(".menubar.lock").path
        let fd = open(lockPath, O_CREAT | O_RDWR, S_IRUSR | S_IWUSR)
        if fd >= 0 {
            if flock(fd, LOCK_EX | LOCK_NB) != 0 {
                close(fd)
                return false
            }
            lockFD = fd
        }
        return true
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if !acquireSingleInstanceLock() {
            DistributedNotificationCenter.default().postNotificationName(
                activateNote,
                object: nil,
                userInfo: nil,
                deliverImmediately: true
            )
            NSApplication.shared.terminate(nil)
            return
        }

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        setupFloatingPill()
        applyAppearance()
        updateIndicators(compactBar: "AGY", pillText: tr("AGY 连接中…", "AGY 連線中…", "AGY Connecting…"), level: "ok")
        rebuildMenu()
        updatePillVisibility()
        fetchStats(autoStartDaemon: true)

        NotificationCenter.default.addObserver(
            self,
            selector: #selector(handleScreenChange),
            name: NSApplication.didChangeScreenParametersNotification,
            object: nil
        )
        NSWorkspace.shared.notificationCenter.addObserver(
            self,
            selector: #selector(handleWake),
            name: NSWorkspace.didWakeNotification,
            object: nil
        )
        DistributedNotificationCenter.default().addObserver(
            self,
            selector: #selector(handleExternalActivate),
            name: activateNote,
            object: nil
        )

        let t = Timer(timeInterval: 6.0, repeats: true) { [weak self] _ in
            self?.fetchStats(autoStartDaemon: false)
        }
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    @objc private func handleScreenChange() {
        ensurePillOnVisibleScreen(save: true)
    }

    @objc private func handleWake() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            guard let self = self else { return }
            self.ensurePillOnVisibleScreen(save: false)
            self.updatePillVisibility()
            self.fetchStats(autoStartDaemon: true)
        }
    }

    @objc private func handleExternalActivate() {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.showFloatingPill = true
            self.ensurePillOnVisibleScreen(save: true)
            self.fetchStats(autoStartDaemon: true)
        }
    }

    private func defaultTopRightOrigin(width: CGFloat) -> NSPoint {
        let vf = NSScreen.main?.visibleFrame ?? NSScreen.screens.first?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        return NSPoint(x: vf.maxX - width - 14, y: vf.maxY - pillHeight - 8)
    }

    private func clampedOrigin(for candidate: NSRect) -> NSPoint {
        let screens = NSScreen.screens
        if !screens.isEmpty {
            let center = NSPoint(x: candidate.midX, y: candidate.midY)
            if let host = screens.first(where: { $0.visibleFrame.contains(center) }) ??
                screens.first(where: {
                    let inter = $0.visibleFrame.intersection(candidate)
                    return !inter.isNull && inter.width >= candidate.width * 0.6 && inter.height >= candidate.height * 0.8
                }) {
                let vf = host.visibleFrame
                let cx = min(max(candidate.origin.x, vf.minX + 6), vf.maxX - candidate.width - 6)
                let cy = min(max(candidate.origin.y, vf.minY + 6), vf.maxY - candidate.height - 6)
                return NSPoint(x: cx, y: cy)
            }
        }
        return defaultTopRightOrigin(width: candidate.width)
    }

    private func ensurePillOnVisibleScreen(save: Bool) {
        guard pillPanel != nil else { return }
        let cur = pillPanel.frame
        let safeOrigin = clampedOrigin(for: cur)
        if abs(safeOrigin.x - cur.origin.x) > 0.5 || abs(safeOrigin.y - cur.origin.y) > 0.5 {
            pillPanel.setFrameOrigin(safeOrigin)
        }
        if save {
            UserDefaults.standard.set(Double(safeOrigin.x), forKey: pillXKey)
            UserDefaults.standard.set(Double(safeOrigin.y), forKey: pillYKey)
        }
    }

    private func setupFloatingPill() {
        let w: CGFloat = 168
        let h: CGFloat = pillHeight
        var origin = defaultTopRightOrigin(width: w)
        if UserDefaults.standard.object(forKey: pillXKey) != nil {
            let savedX = CGFloat(UserDefaults.standard.double(forKey: pillXKey))
            let savedY = CGFloat(UserDefaults.standard.double(forKey: pillYKey))
            origin = clampedOrigin(for: NSRect(x: savedX, y: savedY, width: w, height: h))
        }

        pillPanel = NSPanel(
            contentRect: NSRect(x: origin.x, y: origin.y, width: w, height: h),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        pillPanel.level = .statusBar
        pillPanel.isOpaque = false
        pillPanel.backgroundColor = .clear
        pillPanel.hasShadow = true
        pillPanel.hidesOnDeactivate = false
        pillPanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]

        pillView = PillContentView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        pillView.wantsLayer = true
        pillView.layer?.cornerRadius = h / 2
        pillView.layer?.masksToBounds = true
        pillView.layer?.borderWidth = 1.0

        pillBlurView = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        pillBlurView.material = .hudWindow
        pillBlurView.blendingMode = .behindWindow
        pillBlurView.state = .active
        pillBlurView.alphaValue = 0.50
        pillBlurView.autoresizingMask = [.width, .height]
        pillView.addSubview(pillBlurView)

        pillLabel = NSTextField(labelWithString: "● AGY")
        pillLabel.alignment = .center
        pillLabel.frame = NSRect(x: 10, y: 5, width: w - 20, height: 18)
        pillLabel.textColor = .labelColor
        pillView.addSubview(pillLabel)

        pillView.onClick = { [weak self] in
            guard let self = self else { return }
            if self.lastStats == nil {
                self.fetchStats(autoStartDaemon: true)
            }
            self.sharedMenu.popUp(positioning: nil, at: NSPoint(x: 0, y: -4), in: self.pillView)
        }
        pillView.onPositionChanged = { [weak self] _ in
            self?.ensurePillOnVisibleScreen(save: true)
        }

        pillPanel.contentView = pillView
    }

    private func resizePill(toFit attrText: NSAttributedString) {
        guard pillPanel != nil else { return }
        let idealW = min(268, max(136, ceil(attrText.size().width) + 26))
        let oldFrame = pillPanel.frame
        if abs(idealW - oldFrame.width) >= 2 {
            // Keep right edge anchored so expanding text doesn't drift off-screen
            let anchoredX = oldFrame.maxX - idealW
            let cand = NSRect(x: anchoredX, y: oldFrame.origin.y, width: idealW, height: pillHeight)
            let safePt = clampedOrigin(for: cand)
            pillPanel.setFrame(NSRect(x: safePt.x, y: safePt.y, width: idealW, height: pillHeight), display: true)
            pillView.frame = NSRect(x: 0, y: 0, width: idealW, height: pillHeight)
            pillBlurView.frame = NSRect(x: 0, y: 0, width: idealW, height: pillHeight)
            pillLabel.frame = NSRect(x: 10, y: 5, width: idealW - 20, height: 18)
        }
    }

    private func updatePillVisibility() {
        if showFloatingPill {
            ensurePillOnVisibleScreen(save: false)
            pillPanel.orderFrontRegardless()
        } else {
            pillPanel.orderOut(nil)
        }
    }

    private func fmtTokens(_ n: Int) -> String {
        let d = Double(n)
        if d >= 1_000_000_000 { return String(format: "%.2fB", d / 1_000_000_000) }
        if d >= 1_000_000 { return String(format: "%.2fM", d / 1_000_000) }
        if d >= 1_000 { return String(format: "%.1fk", d / 1_000) }
        return "\(n)"
    }

    private func asciiBar(_ usedPct: Double, width: Int = 8) -> String {
        let clamped = max(0.0, min(100.0, usedPct))
        let filled = Int((clamped / 100.0 * Double(width)).rounded())
        return String(repeating: "█", count: filled) + String(repeating: "░", count: max(0, width - filled))
    }

    private func dotColor(for level: String, pal: ThemePalette) -> NSColor {
        switch level {
        case "critical": return pal.crit
        case "warning": return pal.warn
        default: return pal.ok
        }
    }

    private func updateIndicators(compactBar: String, pillText: String, level: String) {
        let pal = palette(for: resolvedTheme())
        let dot = dotColor(for: level, pal: pal)

        if let button = statusItem.button {
            let barPal = palette(for: resolvedTheme(for: button.effectiveAppearance))
            let attr = NSMutableAttributedString()
            attr.append(NSAttributedString(string: "●", attributes: [
                .foregroundColor: dotColor(for: level, pal: barPal),
                .font: NSFont.systemFont(ofSize: 9.5, weight: .bold)
            ]))
            attr.append(NSAttributedString(string: compactBar, attributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium)
            ]))
            button.attributedTitle = attr
        }

        let pillAttr = NSMutableAttributedString()
        pillAttr.append(NSAttributedString(string: "● ", attributes: [
            .foregroundColor: dot,
            .font: NSFont.systemFont(ofSize: 10.5, weight: .bold)
        ]))
        pillAttr.append(NSAttributedString(string: pillText, attributes: [
            .foregroundColor: NSColor.labelColor,
            .font: NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .semibold)
        ]))
        pillLabel.attributedStringValue = pillAttr
        resizePill(toFit: pillAttr)
    }

    private func updateQuotaIndicators(gem: QuotaBucket?, cld: QuotaBucket?, fallback: QuotaBucket?, level: String) {
        let pillPal = palette(for: resolvedTheme())
        let pillFont = NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .bold)
        let pillTagFont = NSFont.systemFont(ofSize: 11.5, weight: .heavy)
        let barFont = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium)
        let barTagFont = NSFont.systemFont(ofSize: 11, weight: .semibold)

        let pillAttr = NSMutableAttributedString()
        pillAttr.append(NSAttributedString(string: "● ", attributes: [
            .foregroundColor: dotColor(for: level, pal: pillPal),
            .font: NSFont.systemFont(ofSize: 10.5, weight: .bold)
        ]))

        let barPal = palette(for: resolvedTheme(for: statusItem.button?.effectiveAppearance))
        let barAttr = NSMutableAttributedString()
        barAttr.append(NSAttributedString(string: "●", attributes: [
            .foregroundColor: dotColor(for: level, pal: barPal),
            .font: NSFont.systemFont(ofSize: 9.5, weight: .bold)
        ]))

        var hasAny = false
        let expShort = tr("待刷", "待更", "Ref")
        let appendPair = { (tag: String, bucket: QuotaBucket, isGem: Bool, includeBarPct: Bool) in
            let exp = bucket.reset_passed == true
            if hasAny {
                pillAttr.append(NSAttributedString(string: " │ ", attributes: [.foregroundColor: pillPal.sep, .font: pillFont]))
                barAttr.append(NSAttributedString(string: "│", attributes: [.foregroundColor: barPal.sep, .font: barFont]))
            }
            let pTagCol = isGem ? pillPal.gemTag : pillPal.cldTag
            let bTagCol = isGem ? barPal.gemTag : barPal.cldTag
            let u = bucket.used_pct
            let pValCol = u != nil ? self.valueColor(usedPct: u!, expired: exp, pal: pillPal) : pillPal.expired
            let bValCol = u != nil ? self.valueColor(usedPct: u!, expired: exp, pal: barPal) : barPal.expired

            let pillValStr: String
            let barValStr: String
            if exp {
                pillValStr = expShort
                barValStr = expShort
            } else if let uv = u {
                pillValStr = String(format: "%.0f%%", uv)
                let barValFmt = includeBarPct ? "%.0f%%" : "%.0f"
                barValStr = String(format: barValFmt, uv)
            } else {
                pillValStr = "—"
                barValStr = "—"
            }

            pillAttr.append(NSAttributedString(string: "\(tag) ", attributes: [.foregroundColor: pTagCol, .font: pillTagFont]))
            pillAttr.append(NSAttributedString(string: pillValStr, attributes: [.foregroundColor: pValCol, .font: pillFont]))

            barAttr.append(NSAttributedString(string: tag, attributes: [.foregroundColor: bTagCol, .font: barTagFont]))
            barAttr.append(NSAttributedString(string: barValStr, attributes: [.foregroundColor: bValCol, .font: barFont]))
            hasAny = true
        }

        let hasBoth = (gem != nil) && (cld != nil)
        if let g = gem {
            appendPair("G", g, true, !hasBoth)
        }
        if let c = cld {
            appendPair("C", c, false, true)
        }
        if !hasAny, let first = fallback {
            let exp = first.reset_passed == true
            let isGem = (first.pool_key ?? "").hasPrefix("gemini")
            let isCld = first.pool_key == "claude_gpt"
            let winTag = first.window_kind == "five_hour" ? "5h" : (first.window_kind == "weekly" ? tr("周", "週", "7d") : "")
            let prefix = isGem ? "G\(winTag)" : (isCld ? "C\(winTag)" : "AGY")
            let u = first.used_pct
            let valStr = exp ? expShort : (u != nil ? String(format: "%.0f%%", u!) : "—")
            let pValCol = u != nil ? valueColor(usedPct: u!, expired: exp, pal: pillPal) : pillPal.expired
            let bValCol = u != nil ? valueColor(usedPct: u!, expired: exp, pal: barPal) : barPal.expired
            pillAttr.append(NSAttributedString(string: "\(prefix) ", attributes: [.foregroundColor: isGem ? pillPal.gemTag : pillPal.cldTag, .font: pillTagFont]))
            pillAttr.append(NSAttributedString(string: valStr, attributes: [.foregroundColor: pValCol, .font: pillFont]))
            barAttr.append(NSAttributedString(string: "\(prefix)\(valStr)", attributes: [.foregroundColor: bValCol, .font: barFont]))
        }

        if let button = statusItem.button {
            button.attributedTitle = barAttr
        }
        pillLabel.attributedStringValue = pillAttr
        resizePill(toFit: pillAttr)
    }

    private func fetchStats(autoStartDaemon: Bool) {
        if isFetching && !autoStartDaemon { return }
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/stats?window=7d") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 2.5

        isFetching = true
        fetchSeq += 1
        let reqSeq = fetchSeq

        URLSession.shared.dataTask(with: req) { [weak self] data, resp, _ in
            guard let self = self else { return }
            let statusCode = (resp as? HTTPURLResponse)?.statusCode
            let decoded: StatsResponse? = {
                guard let data = data, statusCode == 200 else { return nil }
                return try? JSONDecoder().decode(StatsResponse.self, from: data)
            }()
            DispatchQueue.main.async {
                if reqSeq != self.fetchSeq { return }
                self.isFetching = false
                if let decoded = decoded {
                    self.offlineCount = 0
                    self.isOffline = false
                    self.lastStats = decoded
                    self.applyStats(decoded)
                    self.rebuildMenu()
                } else if statusCode == 503 {
                    // Server busy during concurrent writes: retain current consistent UI and retry on next tick.
                    return
                } else if autoStartDaemon {
                    self.lastAutoRecovery = Date()
                    self.startDaemonSilently()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
                        self.fetchStats(autoStartDaemon: false)
                    }
                } else {
                    self.offlineCount += 1
                    self.isOffline = true
                    self.lastStats = nil
                    if self.offlineCount >= 3 && Date().timeIntervalSince(self.lastAutoRecovery) >= 60.0 {
                        self.lastAutoRecovery = Date()
                        self.startDaemonSilently()
                    }
                    self.updateIndicators(compactBar: "AGY", pillText: self.tr("AGY 离线 (点此恢复)", "AGY 離線 (點此恢復)", "AGY Offline (Click)"), level: "warning")
                    self.rebuildMenu()
                }
            }
        }.resume()
    }

    private func applyStats(_ st: StatsResponse) {
        if st.quota.has_live_quota {
            let gemW = st.quota.buckets.first { ($0.pool_key ?? "").hasPrefix("gemini") && $0.window_kind == "weekly" }
            let cldW = st.quota.buckets.first { $0.pool_key == "claude_gpt" && $0.window_kind == "weekly" }

            var worst = "ok"
            for b in st.quota.buckets {
                if b.status == "critical" { worst = "critical"; break }
                if b.status == "warning" { worst = "warning" }
            }
            updateQuotaIndicators(gem: gemW, cld: cldW, fallback: st.quota.buckets.first, level: worst)
        } else {
            let todayTok = st.windows["today"]?.billable_tokens ?? 0
            let tokStr = fmtTokens(todayTok)
            updateIndicators(compactBar: tokStr, pillText: "AGY \(tokStr)", level: "ok")
        }
    }

    private func makeDisabledItem(_ title: String, monospaced: Bool = false, color: NSColor? = nil, bold: Bool = false, fontSize: CGFloat = 11.5) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        let weight: NSFont.Weight = bold ? .semibold : .regular
        let font: NSFont = monospaced
            ? NSFont.monospacedSystemFont(ofSize: fontSize - 0.5, weight: weight)
            : NSFont.systemFont(ofSize: fontSize, weight: weight)
        let resolvedColor: NSColor
        if let c = color {
            resolvedColor = c.withAlphaComponent(bold ? 0.72 : 0.58)
        } else {
            resolvedColor = NSColor.labelColor.withAlphaComponent(bold ? 0.68 : 0.55)
        }
        let attr = NSAttributedString(string: title, attributes: [
            .font: font,
            .foregroundColor: resolvedColor
        ])
        item.view = MenuInfoRowView(attributedText: attr, vPad: bold ? 5 : 4)
        return item
    }

    private func makeBucketMenuItem(_ b: QuotaBucket, pal: ThemePalette) -> NSMenuItem {
        let usedOpt = b.used_pct
        let exp = b.reset_passed == true
        let tag = b.window_kind == "five_hour"
            ? tr("当前5h", "當前5h", "5h Win")
            : tr("每周7d", "每週7d", "7d Wk ")
        let rstTime = b.reset_time_cst ?? "-"
        let rst = exp
            ? tr("待刷新", "待更新", "Refresh")
            : (rstTime == "-" ? "" : "\(tr("重置", "重置", "Resets")) \(rstTime)")
        let usedWord = tr("已用", "已用", "Used")
        let monoReg = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
        let monoSemi = NSFont.monospacedSystemFont(ofSize: 11, weight: .semibold)
        let valCol = usedOpt != nil ? valueColor(usedPct: usedOpt!, expired: exp, pal: pal) : pal.expired

        let attr = NSMutableAttributedString()
        attr.append(NSAttributedString(string: "  \(tag)  ", attributes: [.font: monoReg, .foregroundColor: NSColor.labelColor.withAlphaComponent(0.55)]))
        if let used = usedOpt {
            attr.append(NSAttributedString(string: asciiBar(used), attributes: [.font: monoReg, .foregroundColor: valCol.withAlphaComponent(0.68)]))
            attr.append(NSAttributedString(string: String(format: "  %@ %5.1f%%", usedWord, used), attributes: [.font: monoSemi, .foregroundColor: valCol.withAlphaComponent(0.75)]))
        } else {
            attr.append(NSAttributedString(string: "░░░░░░░░", attributes: [.font: monoReg, .foregroundColor: pal.expired.withAlphaComponent(0.55)]))
            attr.append(NSAttributedString(string: "  \(usedWord)     —", attributes: [.font: monoSemi, .foregroundColor: pal.expired.withAlphaComponent(0.75)]))
        }
        if !rst.isEmpty {
            attr.append(NSAttributedString(string: "  (\(rst))", attributes: [.font: monoReg, .foregroundColor: NSColor.labelColor.withAlphaComponent(0.45)]))
        }

        let item = NSMenuItem(title: attr.string, action: nil, keyEquivalent: "")
        item.view = MenuInfoRowView(attributedText: attr, vPad: 4)
        return item
    }

    private func rebuildMenu() {
        let menu = NSMenu()

        if let st = lastStats {
            let tier = (st.live_session.plan_tier ?? "").isEmpty || st.live_session.plan_tier == "-"
                ? ""
                : " · \(st.live_session.plan_tier!)"
            menu.addItem(makeDisabledItem(
                "\(tr("Antigravity 实时监控", "Antigravity 即時監控", "Antigravity Live Monitor"))\(tier)",
                color: NSColor.labelColor,
                bold: true,
                fontSize: 12.0
            ))
            menu.addItem(makeDisabledItem("\(tr("主模型", "主模型", "Model")): \(st.live_session.active_model ?? "-")"))
            menu.addItem(NSMenuItem.separator())

            if st.quota.has_live_quota {
                let pal = palette(for: resolvedTheme())
                let gemBuckets = st.quota.buckets.filter { ($0.pool_key ?? "").hasPrefix("gemini") }
                let cldBuckets = st.quota.buckets.filter { $0.pool_key == "claude_gpt" }

                if !gemBuckets.isEmpty {
                    menu.addItem(makeDisabledItem(tr("▸ Google Gemini 模型池", "▸ Google Gemini 模型池", "▸ Google Gemini Pool"), color: pal.gemTag, bold: true))
                    for b in gemBuckets {
                        menu.addItem(makeBucketMenuItem(b, pal: pal))
                    }
                }

                if !cldBuckets.isEmpty {
                    if !gemBuckets.isEmpty { menu.addItem(NSMenuItem.separator()) }
                    menu.addItem(makeDisabledItem(tr("▸ Claude / GPT 第三方池", "▸ Claude / GPT 第三方池", "▸ Claude / GPT Pool (3P)"), color: pal.cldTag, bold: true))
                    for b in cldBuckets {
                        menu.addItem(makeBucketMenuItem(b, pal: pal))
                    }
                }
            } else {
                menu.addItem(makeDisabledItem(tr("等待新开的 Antigravity 会话推送实时额度", "等待新開的 Antigravity 對話推送即時額度", "Waiting for new Antigravity chat to push quota")))
            }

            menu.addItem(NSMenuItem.separator())
            if let wt = st.windows["today"], let w7 = st.windows["7d"] {
                menu.addItem(makeDisabledItem(tr("今日有效: \(fmtTokens(wt.billable_tokens)) (\(wt.calls)次)",
                                                 "今日有效: \(fmtTokens(wt.billable_tokens)) (\(wt.calls)次)",
                                                 "Today: \(fmtTokens(wt.billable_tokens)) (\(wt.calls) calls)")))
                menu.addItem(makeDisabledItem(String(format: tr("近7日有效: %@ · 省 $%.0f", "近7日有效: %@ · 省 $%.0f", "Last 7d: %@ · Saved $%.0f"),
                                                     fmtTokens(w7.billable_tokens), w7.cache_saved_usd)))
            }
            menu.addItem(makeDisabledItem("\(tr("同步于", "同步於", "Synced")) \(st.generated_at_cst)"))
        } else {
            menu.addItem(makeDisabledItem("\(tr("本地监控服务离线", "本機監控服務離線", "Local service offline")) (127.0.0.1:\(port))"))
            let startItem = NSMenuItem(title: tr("立即启动本地监控服务", "立即啟動本機監控服務", "Start Local Monitor Service"), action: #selector(manualRefresh), keyEquivalent: "s")
            startItem.target = self
            menu.addItem(startItem)
        }

        menu.addItem(NSMenuItem.separator())

        let openItem = NSMenuItem(title: tr("打开完整 Web 监控台 (11国语言)", "開啟完整 Web 監控台 (11國語言)", "Open Web Dashboard (11 Languages)"), action: #selector(openDashboard), keyEquivalent: "o")
        openItem.target = self
        menu.addItem(openItem)

        let refItem = NSMenuItem(title: tr("立即刷新", "立即重新整理", "Refresh Now"), action: #selector(manualRefresh), keyEquivalent: "r")
        refItem.target = self
        menu.addItem(refItem)

        let appearMenu = NSMenu()
        let appearChoices = [
            (tr("浅色", "淺色", "Light"), "light"),
            (tr("通透", "通透", "Airy"), "tongtou"),
            (tr("深色", "深色", "Dark"), "dark"),
            (tr("跟随系统", "跟隨系統", "System"), "system")
        ]
        for pair in appearChoices {
            let it = NSMenuItem(title: pair.0, action: #selector(setAppearancePref(_:)), keyEquivalent: "")
            it.target = self
            it.representedObject = pair.1
            it.state = appearancePref == pair.1 ? .on : .off
            appearMenu.addItem(it)
        }
        let appearRoot = NSMenuItem(title: tr("外观", "外觀", "Appearance"), action: nil, keyEquivalent: "")
        appearRoot.submenu = appearMenu
        menu.addItem(appearRoot)

        let langMenu = NSMenu()
        for pair in [(tr("跟随系统", "跟隨系統", "Auto (System)"), "auto"), ("简体中文", "zh-CN"), ("繁體中文", "zh-TW"), ("English", "en")] {
            let it = NSMenuItem(title: pair.0, action: #selector(setLangPref(_:)), keyEquivalent: "")
            it.target = self
            it.representedObject = pair.1
            it.state = langPref == pair.1 ? .on : .off
            langMenu.addItem(it)
        }
        let langRoot = NSMenuItem(title: tr("语言 / Language", "語言 / Language", "Language / 语言"), action: nil, keyEquivalent: "")
        langRoot.submenu = langMenu
        menu.addItem(langRoot)

        let pillToggle = NSMenuItem(title: tr("显示桌面悬浮胶囊（防刘海遮挡）", "顯示桌面懸浮膠囊（防瀏海遮擋）", "Show Floating Desktop Pill"), action: #selector(togglePill), keyEquivalent: "")
        pillToggle.target = self
        pillToggle.state = showFloatingPill ? .on : .off
        menu.addItem(pillToggle)

        let resetPosItem = NSMenuItem(title: tr("重置悬浮胶囊位置", "重置懸浮膠囊位置", "Reset Pill Position"), action: #selector(resetPillPosition), keyEquivalent: "")
        resetPosItem.target = self
        menu.addItem(resetPosItem)

        let notifyOn = lastStats?.notifications?.enabled ?? false
        let notifyItem = NSMenuItem(title: tr("额度告警与回血通知 (80%/95%)", "額度告警與回血通知 (80%/95%)", "Quota Alerts & Reset Notify (80%/95%)"), action: #selector(toggleNotifications), keyEquivalent: "")
        notifyItem.target = self
        notifyItem.state = notifyOn ? .on : .off
        menu.addItem(notifyItem)

        let autoItem = NSMenuItem(title: tr("登录时自动启动", "登入時自動啟動", "Launch at Login"), action: #selector(toggleLaunchAtLogin), keyEquivalent: "")
        autoItem.target = self
        autoItem.state = FileManager.default.fileExists(atPath: launchAgentURL.path) ? .on : .off
        menu.addItem(autoItem)

        menu.addItem(NSMenuItem.separator())

        let appVer = (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "1.5.7"
        menu.addItem(makeDisabledItem("AGY Usage v\(appVer)"))

        let updTitle = isCheckingUpdates
            ? tr("正在检查更新…", "正在檢查更新…", "Checking for Updates…")
            : tr("检查更新…", "檢查更新…", "Check for Updates…")
        let updateItem = NSMenuItem(title: updTitle, action: isCheckingUpdates ? nil : #selector(checkForUpdates), keyEquivalent: "")
        updateItem.target = isCheckingUpdates ? nil : self
        updateItem.isEnabled = !isCheckingUpdates
        menu.addItem(updateItem)

        let quitItem = NSMenuItem(title: tr("退出小工具", "結束小工具", "Quit"), action: #selector(quitApp), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        sharedMenu = menu
        statusItem.menu = menu
    }

    private func startDaemonSilently() {
        guard FileManager.default.isExecutableFile(atPath: cliPath) else { return }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: cliPath)
        proc.arguments = ["daemon", "start", "--port", "\(port)", "--no-open"]
        try? proc.run()
    }

    @objc private func openDashboard() {
        startDaemonSilently()
        if let url = URL(string: "http://127.0.0.1:\(port)") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func manualRefresh() {
        fetchStats(autoStartDaemon: true)
    }

    private func applyAppearance() {
        switch appearancePref {
        case "dark":
            NSApp.appearance = NSAppearance(named: .darkAqua)
            if pillBlurView != nil {
                pillBlurView.appearance = NSAppearance(named: .vibrantDark)
            }
        case "light", "tongtou":
            NSApp.appearance = NSAppearance(named: .aqua)
            if pillBlurView != nil {
                pillBlurView.appearance = NSAppearance(named: .vibrantLight)
            }
        default:
            NSApp.appearance = nil
            if pillBlurView != nil {
                pillBlurView.appearance = nil
            }
        }
        refreshPillChrome()
    }

    private func refreshPillChrome() {
        guard pillView != nil else { return }
        let theme = resolvedTheme()
        let pal = palette(for: theme)
        pillBlurView?.material = .hudWindow
        pillBlurView?.alphaValue = 0.50
        pillView.layer?.borderColor = pal.border.cgColor
        pillView.layer?.backgroundColor = NSColor.clear.cgColor
    }

    @objc private func setAppearancePref(_ sender: NSMenuItem) {
        guard let val = sender.representedObject as? String else { return }
        appearancePref = val
        rebuildMenu()
        if let st = lastStats {
            applyStats(st)
        }
    }

    @objc private func setLangPref(_ sender: NSMenuItem) {
        guard let val = sender.representedObject as? String else { return }
        langPref = val
        rebuildMenu()
        if let st = lastStats {
            applyStats(st)
        } else {
            updateIndicators(compactBar: "AGY", pillText: tr("AGY 离线 (点此恢复)", "AGY 離線 (點此恢復)", "AGY Offline (Click)"), level: "warning")
        }
    }

    @objc private func togglePill() {
        showFloatingPill.toggle()
        rebuildMenu()
    }

    @objc private func resetPillPosition() {
        UserDefaults.standard.removeObject(forKey: pillXKey)
        UserDefaults.standard.removeObject(forKey: pillYKey)
        showFloatingPill = true
        let pt = defaultTopRightOrigin(width: pillPanel.frame.width)
        pillPanel.setFrameOrigin(pt)
        pillPanel.orderFrontRegardless()
        rebuildMenu()
    }

    @objc private func toggleNotifications() {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/preferences") else { return }
        let cur = lastStats?.notifications?.enabled ?? false
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["notifications_enabled": !cur])
        URLSession.shared.dataTask(with: req) { [weak self] _, _, _ in
            DispatchQueue.main.async {
                self?.fetchStats(autoStartDaemon: false)
            }
        }.resume()
    }

    @objc private func toggleLaunchAtLogin() {
        let fm = FileManager.default
        if fm.fileExists(atPath: launchAgentURL.path) {
            try? fm.removeItem(at: launchAgentURL)
        } else {
            guard let execPath = Bundle.main.executablePath else { return }
            let plist: [String: Any] = [
                "Label": "local.agy.usage.menubar",
                "ProgramArguments": [execPath],
                "RunAtLoad": true,
                "KeepAlive": false
            ]
            try? fm.createDirectory(at: launchAgentURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
                try? data.write(to: launchAgentURL)
            }
        }
        rebuildMenu()
    }

    private final class NoRedirectDelegate: NSObject, URLSessionTaskDelegate {
        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            willPerformHTTPRedirection response: HTTPURLResponse,
            newRequest request: URLRequest,
            completionHandler: @escaping (URLRequest?) -> Void
        ) {
            completionHandler(nil)
        }
    }

    private struct SemverKey: Comparable {
        let nums: [Int]
        let isFinal: Int
        let prerelease: String

        static func < (lhs: SemverKey, rhs: SemverKey) -> Bool {
            let count = max(lhs.nums.count, rhs.nums.count, 3)
            for i in 0..<count {
                let lv = i < lhs.nums.count ? lhs.nums[i] : 0
                let rv = i < rhs.nums.count ? rhs.nums[i] : 0
                if lv != rv { return lv < rv }
            }
            if lhs.isFinal != rhs.isFinal { return lhs.isFinal < rhs.isFinal }
            return lhs.prerelease < rhs.prerelease
        }
    }

    private static func parseSemver(_ raw: String) -> (display: String, key: SemverKey)? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let strippedV = (trimmed.hasPrefix("v") || trimmed.hasPrefix("V")) ? String(trimmed.dropFirst()) : trimmed
        let noBuild = strippedV.split(separator: "+", maxSplits: 1, omittingEmptySubsequences: false).first.map(String.init) ?? ""
        guard !noBuild.isEmpty else { return nil }
        let dashParts = noBuild.split(separator: "-", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
        let coreStr = dashParts[0]
        let preStr = dashParts.count > 1 ? dashParts[1] : ""
        if dashParts.count > 1 && preStr.isEmpty { return nil }
        let segs = coreStr.split(separator: ".", omittingEmptySubsequences: false).map(String.init)
        guard !segs.isEmpty else { return nil }
        var nums: [Int] = []
        for seg in segs {
            guard !seg.isEmpty, seg.allSatisfy({ $0.isASCII && $0.isNumber }), let n = Int(seg) else {
                return nil
            }
            nums.append(n)
        }
        while nums.count < 3 { nums.append(0) }
        return (noBuild, SemverKey(nums: nums, isFinal: preStr.isEmpty ? 1 : 0, prerelease: preStr))
    }

    private static func isNewerVersion(candidate: String, than current: String) -> Bool {
        guard let cand = parseSemver(candidate), let cur = parseSemver(current) else { return false }
        return cand.key > cur.key
    }

    private static func extractReleaseTag(from rawURL: String) -> (tag: String, url: String)? {
        let trimmed = rawURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let pathPart: String
        if trimmed.contains("://") || trimmed.hasPrefix("//") {
            guard let comps = URLComponents(string: trimmed),
                  let scheme = comps.scheme?.lowercased(),
                  let host = comps.host?.lowercased() else { return nil }
            let isLoopback = (host == "127.0.0.1" || host == "localhost" || host == "::1")
            let isGitHub = (host == "github.com" || host == "www.github.com")
            guard (scheme == "https" && isGitHub) || ((scheme == "http" || scheme == "https") && isLoopback) else {
                return nil
            }
            pathPart = comps.percentEncodedPath
        } else if trimmed.hasPrefix("/") {
            pathPart = trimmed.split(whereSeparator: { $0 == "?" || $0 == "#" }).first.map(String.init) ?? ""
        } else {
            return nil
        }

        let expectedPrefix = "/qiudai0627/agy-usage/releases/tag/"
        guard pathPart.lowercased().hasPrefix(expectedPrefix) else { return nil }
        let tail = String(pathPart.dropFirst(expectedPrefix.count))
        let rawSeg = tail.split(separator: "/", maxSplits: 1, omittingEmptySubsequences: true).first.map(String.init) ?? ""
        let decodedSeg = (rawSeg.removingPercentEncoding ?? rawSeg).trimmingCharacters(in: .whitespacesAndNewlines)
        guard let sem = parseSemver(decodedSeg) else { return nil }
        let allowed = CharacterSet.urlPathAllowed.subtracting(CharacterSet(charactersIn: "/?#"))
        let encodedTag = decodedSeg.addingPercentEncoding(withAllowedCharacters: allowed) ?? "v\(sem.display)"
        let canonicalURL = "https://github.com/qiudai0627/agy-usage/releases/tag/\(encodedTag)"
        return (sem.display, canonicalURL)
    }

    private func finishUpdateCheck() {
        isCheckingUpdates = false
        rebuildMenu()
    }

    private func launchOneClickUpgrade(latest: String) {
        let logDir = NSHomeDirectory() + "/.cache/agy-usage"
        let logFile = logDir + "/upgrade.log"
        let failTitle = tr("AGY Usage 升级失败", "AGY Usage 升級失敗", "AGY Usage Upgrade Failed")
        let failMsg = tr(
            "自动升级未完成，请查看日志：\(logFile)，或打开发布页手动下载安装。",
            "自動升級未完成，請檢視日誌：\(logFile)，或開啟發佈頁手動下載安裝。",
            "Automatic upgrade did not complete. Check \(logFile) or download from the release page."
        )
        let startNote = tr(
            "正在后台升级至 v\(latest)，完成后将自动重启…",
            "正在背景升級至 v\(latest)，完成後將自動重啟…",
            "Upgrading to v\(latest) in the background; app will relaunch automatically..."
        )
        let script = """
        mkdir -p "\(logDir)"
        (
          export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
          echo "=== AGY Usage one-click upgrade to v\(latest) ($(date)) ==="
          if command -v brew >/dev/null 2>&1 && brew list --formula agy-usage >/dev/null 2>&1; then
            brew upgrade agy-usage && agy-usage sync
          else
            curl -fsSL https://raw.githubusercontent.com/qiudai0627/agy-usage/main/install.sh | bash
          fi
          rc=$?
          if [ "$rc" -ne 0 ]; then
            /usr/bin/osascript -e 'display alert "\(failTitle)" message "\(failMsg)" as warning' >/dev/null 2>&1 || true
          fi
        ) >"\(logFile)" 2>&1 </dev/null &
        """
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.arguments = ["-c", "nohup /bin/bash -c " + shellSingleQuote(script) + " >/dev/null 2>&1 </dev/null &"]
        try? proc.run()

        let note = Process()
        note.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        note.arguments = ["-e", "display notification \"\(startNote)\" with title \"AGY Usage\""]
        try? note.run()
    }

    private func shellSingleQuote(_ s: String) -> String {
        return "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }

    private func presentUpdateResult(current: String, latest: String, releaseURLStr: String) {
        defer { finishUpdateCheck() }
        let alert = NSAlert()
        alert.alertStyle = .informational
        if Self.isNewerVersion(candidate: latest, than: current) {
            alert.messageText = tr("发现新版本 v\(latest)", "發現新版本 v\(latest)", "New Version Available: v\(latest)")
            alert.informativeText = tr(
                "当前版本：v\(current)\n最新版本：v\(latest)\n\n点击下方「立即升级」将在后台自动下载并升级，完成后自动重启本应用（无需打开终端）。\n\n也可点击「打开发布页」手动下载压缩包，解压后双击 Start-Mac.command 升级。",
                "目前版本：v\(current)\n最新版本：v\(latest)\n\n點擊下方「立即升級」將在背景自動下載並升級，完成後自動重啟本應用（無需開啟終端機）。\n\n也可點擊「開啟發佈頁」手動下載壓縮包，解壓後雙擊 Start-Mac.command 升級。",
                "Current: v\(current)\nLatest: v\(latest)\n\nClick \"Upgrade Now\" to download, install, and relaunch automatically without opening Terminal.\n\nOr click \"Open Release Page\" to download the zip and double-click Start-Mac.command."
            )
            alert.addButton(withTitle: tr("立即升级", "立即升級", "Upgrade Now"))
            alert.addButton(withTitle: tr("打开发布页", "開啟發佈頁", "Open Release Page"))
            alert.addButton(withTitle: tr("稍后", "稍後", "Later"))
            NSApp.activate(ignoringOtherApps: true)
            let choice = alert.runModal()
            if choice == .alertFirstButtonReturn {
                launchOneClickUpgrade(latest: latest)
            } else if choice == .alertSecondButtonReturn, let rurl = URL(string: releaseURLStr) {
                NSWorkspace.shared.open(rurl)
            }
        } else {
            alert.messageText = tr("已是最新版本", "已是最新版本", "You're Up to Date")
            alert.informativeText = tr(
                "当前已运行最新版本 AGY Usage v\(current)。",
                "目前已執行最新版本 AGY Usage v\(current)。",
                "AGY Usage v\(current) is the latest version."
            )
            alert.addButton(withTitle: tr("好", "好", "OK"))
            NSApp.activate(ignoringOtherApps: true)
            alert.runModal()
        }
    }

    private func presentUpdateFailure(detail: String) {
        defer { finishUpdateCheck() }
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = tr("检查更新失败", "檢查更新失敗", "Update Check Failed")
        alert.informativeText = detail
        alert.addButton(withTitle: tr("打开发布页", "開啟發佈頁", "Open Release Page"))
        alert.addButton(withTitle: tr("好", "好", "OK"))
        NSApp.activate(ignoringOtherApps: true)
        if alert.runModal() == .alertFirstButtonReturn,
           let rurl = URL(string: "https://github.com/qiudai0627/agy-usage/releases/latest") {
            NSWorkspace.shared.open(rurl)
        }
    }

    @objc private func checkForUpdates() {
        guard !isCheckingUpdates else { return }
        let current = (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "1.5.7"
        guard let latestPageURL = URL(string: "https://github.com/qiudai0627/agy-usage/releases/latest"),
              let apiURL = URL(string: "https://api.github.com/repos/qiudai0627/agy-usage/releases/latest") else { return }

        isCheckingUpdates = true
        rebuildMenu()

        var redirectReq = URLRequest(url: latestPageURL, timeoutInterval: 8.0)
        redirectReq.setValue("agy-usage/\(current)", forHTTPHeaderField: "User-Agent")

        let session = URLSession(configuration: .ephemeral, delegate: NoRedirectDelegate(), delegateQueue: nil)
        session.dataTask(with: redirectReq) { [weak self] _, resp, redirectErr in
            session.finishTasksAndInvalidate()
            guard let self = self else { return }
            if let http = resp as? HTTPURLResponse {
                if let loc = http.value(forHTTPHeaderField: "Location"),
                   let info = Self.extractReleaseTag(from: loc) {
                    DispatchQueue.main.async {
                        self.presentUpdateResult(current: current, latest: info.tag, releaseURLStr: info.url)
                    }
                    return
                }
                if let finalStr = http.url?.absoluteString,
                   let info = Self.extractReleaseTag(from: finalStr) {
                    DispatchQueue.main.async {
                        self.presentUpdateResult(current: current, latest: info.tag, releaseURLStr: info.url)
                    }
                    return
                }
            }

            var apiReq = URLRequest(url: apiURL, timeoutInterval: 8.0)
            apiReq.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
            apiReq.setValue("agy-usage/\(current)", forHTTPHeaderField: "User-Agent")
            let apiSession = URLSession(configuration: .ephemeral, delegate: NoRedirectDelegate(), delegateQueue: nil)
            apiSession.dataTask(with: apiReq) { [weak self] data, apiResp, apiErr in
                apiSession.finishTasksAndInvalidate()
                DispatchQueue.main.async {
                    guard let self = self else { return }
                    if let apiErr = apiErr {
                        self.presentUpdateFailure(detail: (redirectErr ?? apiErr).localizedDescription)
                        return
                    }
                    let statusCode = (apiResp as? HTTPURLResponse)?.statusCode ?? 0
                    if statusCode == 403 || statusCode == 429 {
                        self.presentUpdateFailure(detail: self.tr(
                            "当前网络出口触发了 GitHub 匿名接口限流（HTTP \(statusCode)），可直接打开发布页查看最新版本。",
                            "目前網路出口觸發了 GitHub 匿名介面限流（HTTP \(statusCode)），可直接開啟發佈頁查看最新版本。",
                            "GitHub API rate limit reached on this network (HTTP \(statusCode)). You can open the release page directly."
                        ))
                        return
                    }
                    guard statusCode == 200,
                          let data = data,
                          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                          let rawTag = obj["tag_name"] as? String,
                          let sem = Self.parseSemver(rawTag) else {
                        self.presentUpdateFailure(detail: self.tr(
                            "无法获取版本信息（HTTP \(statusCode)），可直接打开发布页查看最新版本。",
                            "無法取得版本資訊（HTTP \(statusCode)），可直接開啟發佈頁查看最新版本。",
                            "Could not retrieve release info (HTTP \(statusCode)). You can open the release page directly."
                        ))
                        return
                    }
                    let trimmedTag = rawTag.trimmingCharacters(in: .whitespacesAndNewlines)
                    let allowed = CharacterSet.urlPathAllowed.subtracting(CharacterSet(charactersIn: "/?#"))
                    let encTag = trimmedTag.addingPercentEncoding(withAllowedCharacters: allowed) ?? "v\(sem.display)"
                    let canonicalURL = "https://github.com/qiudai0627/agy-usage/releases/tag/\(encTag)"
                    self.presentUpdateResult(current: current, latest: sem.display, releaseURLStr: canonicalURL)
                }
            }.resume()
        }.resume()
    }

    @objc private func quitApp() {
        if lockFD >= 0 {
            flock(lockFD, LOCK_UN)
            close(lockFD)
            lockFD = -1
        }
        NSApplication.shared.terminate(nil)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
