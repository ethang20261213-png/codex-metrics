import AppKit
import SwiftUI
import UniformTypeIdentifiers

@MainActor
final class BarModel: ObservableObject {
    @Published private(set) var snapshot: BarSnapshot?
    @Published private(set) var errorText: String?
    @Published private(set) var refreshing = false
    @Published private(set) var loginEnabled = false
    @Published private(set) var loginNeedsApproval = false
    /// 最近一次核验时间（手动刷新无新入账时也会更新，消除无反馈错觉）
    @Published private(set) var lastCheckedAt: Date?
    /// 仅在弹窗打开且任务活跃时跳动的本地时钟，弹窗关闭即停止（零后台耗电）
    @Published private(set) var liveClock = Date()

    var didRead: (() -> Void)?
    var closePopover: (() -> Void)?
    @Published var chartOpen = false
    let reader = SnapshotReader()
    @Published private(set) var detailText = ""
    @Published private(set) var expandedRoot: String?
    private var loop: Task<Void, Never>?
    private var clockLoop: Task<Void, Never>?
    private var notification: Int32 = -1
    private var observer: NSObjectProtocol?
    private var pending = false
    private var panelVisible = false
    private var needsForce = false
    private var walSource: DispatchSourceFileSystemObject?
    private var watchedInode: UInt64?

    private func stopWatchWAL() {
        walSource?.cancel()
        walSource = nil
        watchedInode = nil
    }

    private func watchWAL() {
        guard panelVisible else { stopWatchWAL(); return }
        let path = MetricsReader.dataURL.path + "-wal"
        var info = stat()
        guard lstat(path, &info) == 0 else {
            stopWatchWAL()
            return
        }
        if watchedInode == UInt64(info.st_ino) { return }
        walSource?.cancel()
        let fd = open(path, O_EVTONLY | O_NOFOLLOW)
        guard fd >= 0 else { watchedInode = nil; return }
        watchedInode = UInt64(info.st_ino)
        let source = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd, eventMask: [.extend, .write, .rename, .delete], queue: .main)
        source.setEventHandler { [weak self] in self?.scheduleRead() }
        source.setCancelHandler { close(fd) }
        walSource = source; source.resume()
    }

    private var debounce: Task<Void, Never>?
    func scheduleRead() {
        guard debounce == nil else { return }
        // 弹窗打开时保持 75ms 实时防抖；弹窗关闭时合并为 600ms，大幅降低后台读库频次
        let delayMs = panelVisible ? 75 : 600
        debounce = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(delayMs))
            guard !Task.isCancelled, let self else { return }
            debounce = nil; await read()
        }
    }

    /// 仅在面板可见且有活跃任务时驱动 1 秒 UI 相对时间显示，面板关闭立刻释放
    private func syncLiveClock() {
        let shouldRun = panelVisible && snapshot?.active == true
        if !shouldRun {
            clockLoop?.cancel()
            clockLoop = nil
            return
        }
        if clockLoop != nil { return }
        liveClock = Date()
        clockLoop = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1))
                guard !Task.isCancelled, let self else { return }
                self.liveClock = Date()
            }
        }
    }

    func setPanel(_ visible: Bool) {
        panelVisible = visible
        if !visible {
            stopWatchWAL()
            expandedRoot = nil
            detailText = ""
            syncLiveClock()
            arm()
            return
        }
        // 打开面板时立即启用 WAL 监听、取消后台慢防抖，强制读取完整看板并异步触发实时额度刷新
        debounce?.cancel(); debounce = nil
        watchWAL()
        needsForce = true
        liveClock = Date()
        syncLiveClock()
        Task { await read() }
        triggerLiveQuotaRefresh(minAge: 8)
    }

    private var quotaRefreshInFlight = false
    private var clockRefreshScheduled = false
    @Published private(set) var quotaFailedAt: Date?

    /// 子进程失败时，旧库内仍可能带有上次成功标记，须等下一次成功才恢复。
    private func refreshQuota(_ arguments: [String]) async -> Bool {
        let started = Date()
        let success = await Task.detached(priority: .utility) {
            let process = Process()
            process.executableURL = MetricsReader.dataURL.deletingLastPathComponent().appendingPathComponent("codex-metrics")
            process.arguments = arguments
            process.standardInput = FileHandle.nullDevice
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            do {
                try process.run()
                process.waitUntilExit()
                return process.terminationReason == .exit && process.terminationStatus == 0
            } catch { return false }
        }.value
        if !success { quotaFailedAt = Date() }
        else if let failedAt = quotaFailedAt, started > failedAt { quotaFailedAt = nil }
        needsForce = true
        await read()
        return success
    }

    private func triggerLiveQuotaRefresh(minAge: Double) {
        guard !quotaRefreshInFlight else { return }
        quotaRefreshInFlight = true
        Task {
            defer { quotaRefreshInFlight = false }
            _ = await refreshQuota(["quota", "--min-age", String(minAge)])
        }
    }

    func expand(_ root: String) {
        expandedRoot = expandedRoot == root ? nil : root
        detailText = ""
        Task { await refreshDetail() }
    }

    private func refreshDetail() async {
        guard let root = expandedRoot else { return }
        let text = (try? await reader.detail(root: root)) ?? "读取详情失败"
        if expandedRoot == root && text != detailText { detailText = text }
    }

    private func arm() {
        loop?.cancel()
        let floor = snapshot?.nextChange.timeIntervalSinceNow ?? 5
        let seconds = errorText != nil ? 5 : max(0.05, min(panelVisible ? 1 : 60, floor))
        loop = Task { [weak self] in
            try? await Task.sleep(for: .seconds(seconds))
            guard !Task.isCancelled else { return }
            await self?.read()
        }
    }

    private var reading = false
    private var exportInProgress = false

    func start() {
        if !UserDefaults.standard.bool(forKey: "configuredLogin") {
            do {
                try LoginControl.setEnabled(true)
                UserDefaults.standard.set(true, forKey: "configuredLogin")
            } catch { notice("登录项设置未完成", error.localizedDescription) }
        }
        updateLogin()
        guard notification == -1 else { return }
        notify_register_dispatch("local.codexmetrics.ledger-changed.v3", &notification, .main) { [weak self] _ in
            Task { @MainActor in self?.scheduleRead() }
        }
        observer = NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.needsForce = true; self?.scheduleRead() }
        }
        Task { await read() }
    }

    func stop() {
        loop?.cancel(); debounce?.cancel(); clockLoop?.cancel(); clockLoop = nil
        stopWatchWAL()
        if notification != -1 { notify_cancel(notification); notification = -1 }
        if let observer { NSWorkspace.shared.notificationCenter.removeObserver(observer) }
    }

    func read() async {
        guard !reading else { pending = true; return }
        reading = true
        defer {
            reading = false
            syncLiveClock()
            arm()
            if pending { pending = false; scheduleRead() }
        }
        do {
            if panelVisible { watchWAL() } else { stopWatchWAL() }
            let force = needsForce || errorText != nil
            needsForce = false
            // 首次启动或弹窗可见时读取完整快照；后台仅更新顶栏胶囊时走轻量路径
            let mode: SnapshotReadMode = (panelVisible || snapshot == nil) ? .full : .capsule
            if let value = try await reader.read(force: force, mode: mode) {
                let merged = (mode == .capsule) ? (snapshot?.mergingCapsule(value) ?? value) : value
                snapshot = merged
                if let failedAt = quotaFailedAt, let stamp = merged.quota.lastSuccess,
                   stamp > failedAt, stamp <= merged.now, !merged.quota.queryFailed {
                    quotaFailedAt = nil
                }
                // 时钟回拨时重新确认一次。连续出现未来时间时避免递归触发。
                if merged.quota.futureTime && !clockRefreshScheduled {
                    triggerLiveQuotaRefresh(minAge: 8)
                }
                clockRefreshScheduled = merged.quota.futureTime
                lastCheckedAt = merged.now
                if panelVisible { liveClock = merged.now }
                if errorText != nil { errorText = nil }
                if panelVisible { await refreshDetail() }
                didRead?()
            } else if force {
                lastCheckedAt = Date()
            }
        } catch {
            if errorText != error.localizedDescription { errorText = error.localizedDescription; didRead?() }
        }
    }

    /// 手动刷新：强制重扫本地日志并同时向官方 app-server 拉取最新实时额度
    func syncNow() {
        guard !refreshing else { return }
        refreshing = true
        Task {
            let start = ContinuousClock.now
            if !(await refreshQuota(["collect", "--with-quota"])) {
                notice("刷新未完成", "日志或实时额度尚未完全同步，后台将继续重试。")
            }
            try? await ContinuousClock().sleep(until: start.advanced(by: .milliseconds(450)))
            refreshing = false
        }
    }

    func updateLogin() {
        loginEnabled = LoginControl.enabled
        loginNeedsApproval = LoginControl.needsApproval
    }

    func toggleLogin() {
        do {
            try LoginControl.setEnabled(!(loginEnabled || loginNeedsApproval))
            UserDefaults.standard.set(true, forKey: "configuredLogin")
        } catch { notice("登录项设置未完成", error.localizedDescription) }
        updateLogin()
    }

    func openLoginSettings() { LoginControl.openSystemSettings() }
    func quit() { NSApp.terminate(nil) }

    func exportCSV() {
        guard !exportInProgress else { return }
        exportInProgress = true
        closePopover?()
        let panel = NSSavePanel()
        panel.title = "导出请求明细"
        panel.prompt = "导出"
        panel.nameFieldLabel = "文件名"
        panel.nameFieldStringValue = "Codex-请求明细.csv"
        panel.allowedContentTypes = [.commaSeparatedText]
        panel.canCreateDirectories = true
        panel.isExtensionHidden = false
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        NSApp.activate()
        panel.begin { [weak self] response in
            guard let self else { return }
            guard response == .OK, let url = panel.url else { self.exportInProgress = false; return }
            Task {
                defer { self.exportInProgress = false }
                do {
                    try await Task.detached(priority: .utility) { try MetricsReader.export(to: url) }.value
                    NSWorkspace.shared.activateFileViewerSelecting([url])
                } catch { self.notice("导出未完成", error.localizedDescription) }
            }
        }
    }

    private func notice(_ title: String, _ detail: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = detail
        alert.addButton(withTitle: "好")
        NSApp.activate()
        alert.runModal()
    }
}

@MainActor
final class StatusController: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    private let model = BarModel()
    private var item: NSStatusItem?
    private let popover = NSPopover()
    private var previousBadge: MenuCapsule?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        status.autosaveName = "CodexMetrics.MenuBar"
        item = status
        if let button = status.button {
            button.imagePosition = .imageOnly
            button.imageScaling = .scaleNone
            button.target = self
            button.action = #selector(togglePanel(_:))
            button.setAccessibilityIdentifier("CodexMetrics.MenuCapsule")
        }

        popover.delegate = self
        popover.behavior = .transient
        popover.animates = true
        model.didRead = { [weak self] in self?.updateItem() }
        model.closePopover = { [weak self] in self?.popover.performClose(nil) }
        updateItem()
        model.start()
    }

    private func updateItem() {
        if let button = item?.button {
            let badge = MenuCapsule(snapshot: model.snapshot, failed: model.errorText != nil, refreshFailed: model.quotaFailedAt != nil)
            if previousBadge != badge {
                let image = badge.image()
                button.image = image
                item?.length = image.size.width + 4
                button.toolTip = badge.accessibilityText
                button.setAccessibilityLabel(badge.accessibilityText)
                previousBadge = badge
            }
        }
        let size = NSSize(width: 352, height: BarContent.panelHeight(item?.button?.window?.screen?.visibleFrame.height ?? 720))
        if popover.contentSize != size { popover.contentSize = size }
    }

    @objc private func togglePanel(_ sender: Any?) {
        guard let anchor = item?.button else { return }
        if popover.isShown { popover.performClose(nil); return }
        popover.contentViewController = NSHostingController(
            rootView: BarContent(model: model, availableHeight: anchor.window?.screen?.visibleFrame.height ?? 720)
                .environment(\.locale, Locale(identifier: "zh_CN"))
        )
        model.setPanel(true)
        model.updateLogin()
        updateItem()
        popover.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .minY)
        popover.contentViewController?.view.window?.makeKey()
    }

    func popoverDidClose(_ notification: Notification) {
        item?.button?.highlight(false)
        model.setPanel(false)
        popover.contentViewController = nil
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !popover.isShown { item?.button?.performClick(nil) }
        return false
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
    func applicationWillTerminate(_ notification: Notification) {
        model.stop()
        if let item { NSStatusBar.system.removeStatusItem(item) }
    }
}

@main
enum CodexMetricsMain {
    @MainActor static func main() {
        if CommandLine.arguments.dropFirst() == ["--login-status"] {
            print(LoginControl.enabled ? "enabled" : (LoginControl.needsApproval ? "requiresApproval" : "notEnabled"))
            return
        }
        let application = NSApplication.shared
        let controller = StatusController()
        application.delegate = controller
        withExtendedLifetime(controller) { application.run() }
    }
}
