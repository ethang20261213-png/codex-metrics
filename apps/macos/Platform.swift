import AppKit
import ServiceManagement

@MainActor
enum LoginControl {
    static var enabled: Bool { SMAppService.mainApp.status == .enabled }
    static var needsApproval: Bool { SMAppService.mainApp.status == .requiresApproval }

    static func setEnabled(_ on: Bool) throws {
        let service = SMAppService.mainApp
        if on && (service.status == .notRegistered || service.status == .notFound) {
            try service.register()
        } else if !on && (service.status == .enabled || service.status == .requiresApproval) {
            try service.unregister()
        }
    }
    static func openSystemSettings() { SMAppService.openSystemSettingsLoginItems() }
}

/// 菜单栏状态胶囊：仅在稳定状态或数值变化时才重绘，避免无意义唤醒
struct MenuCapsule: Equatable {
    let label: String
    let active: Bool
    let warning: Bool
    let phaseTag: String
    let accessibilityText: String

    init(snapshot: BarSnapshot?, failed: Bool, refreshFailed: Bool = false) {
        let quota = snapshot?.quota ?? QuotaSnapshot()
        let now = snapshot?.now ?? Date()
        let available = !failed && !refreshFailed
        let main = quota.windows.filter(\.isMain)
        func fresh(_ window: LimitWindow) -> Bool {
            quota.liveStamp(for: window, at: now, available: available) != nil
        }
        let liveMain = main.filter(fresh)
        let candidates = liveMain.isEmpty ? main : liveMain
        let allowance = candidates.filter { $0.used >= 80 }.max { $0.used < $1.used } ?? candidates.first
        let extra = quota.windows.filter { !$0.isMain && fresh($0) && $0.used >= 80 }.max { $0.used < $1.used }
        // 告警附带桶名，不用附加桶的百分比替换主值。
        let extraLabel = extra.map { " ! " + String($0.name.prefix(6)) + ($0.name.count > 6 ? "…" : "") } ?? ""
        active = !failed && snapshot?.active == true
        var metric: String
        if let reason = quota.restriction {
            let current = available && quota.restrictionIsCurrent(at: now)
            // 菜单栏胶囊保持简洁，不显示“旧·”前缀，同步状态仅在悬停与弹窗内提示
            label = "受限"
            metric = (current ? "" : "上次记录，") + "使用受限，" + reason
            warning = true
        } else if let allowance {
            let current = fresh(allowance)
            let mainWarning = !failed && allowance.used >= 80
            warning = mainWarning || extra != nil
            label = (mainWarning ? "! " : "") + "\(allowance.remaining)%" + extraLabel
            metric = "\(quota.title(for: allowance))额度剩余 \(allowance.remaining)%" + (current ? "" : "（未实时同步）")
        } else {
            warning = extra != nil
            label = (failed || refreshFailed || quota.queryFailed ? "查询失败" : "额度未知") + extraLabel
            metric = "暂无可用主额度数据，今日 Token " + Self.shortCount(snapshot?.today.total ?? 0)
        }
        if let extra { metric += "，附加额度告警，\(quota.title(for: extra)) 剩余 \(extra.remaining)%" }
        if refreshFailed || quota.queryFailed { metric += "，额度查询失败" }
        if quota.ordinaryUsageAllowed == nil { metric += "，普通用量许可未知" }
        let phase: String
        if failed {
            phase = "数据暂不可用"
        } else if active {
            if snapshot?.recentInflow10s == true {
                phase = "刚刚入账"
            } else if let pulse = snapshot?.activity {
                phase = pulse.phaseLabel
            } else {
                phase = "任务进行中"
            }
        } else {
            phase = "当前空闲"
        }
        phaseTag = phase
        accessibilityText = "Codex 用量，\(phase)，\(metric)"
    }

    private static func shortCount(_ value: Int64) -> String {
        for (factor, suffix): (Int64, String) in [(1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")] where value >= factor {
            let scaled = Double(value) / Double(factor)
            return String(format: scaled >= 100 ? "%.0f%@" : "%.1f%@", scaled, suffix)
        }
        return String(value)
    }

    @MainActor
    func image() -> NSImage {
        let text = label as NSString
        let font = NSFont.monospacedDigitSystemFont(ofSize: 12.5, weight: .bold)
        let size = NSSize(width: ceil(text.size(withAttributes: [.font: font]).width) + 31, height: 20)
        let image = NSImage(size: size, flipped: false) { bounds in
            if active || warning {
                let fill = warning ? NSColor(srgbRed: 0.80, green: 0.25, blue: 0.015, alpha: 1)
                                   : NSColor(srgbRed: 10/255, green: 132/255, blue: 1, alpha: 1)
                fill.setFill()
                NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 7, yRadius: 7).fill()
            }
            let ink = (active || warning) ? NSColor.white : NSColor.black
            ink.setStroke()
            ink.setFill()
            let center = NSPoint(x: 12.5, y: 10)
            let ring = NSBezierPath(ovalIn: NSRect(x: 6.4, y: 3.9, width: 12.2, height: 12.2))
            ring.lineWidth = 1.5
            ring.stroke()
            let marks = NSBezierPath()
            marks.lineWidth = 1.1
            marks.lineCapStyle = .round
            for angle in [40.0, 90, 140] {
                let radians = angle * .pi / 180
                marks.move(to: .init(x: center.x + 4.4 * cos(radians), y: center.y + 4.4 * sin(radians)))
                marks.line(to: .init(x: center.x + 3.6 * cos(radians), y: center.y + 3.6 * sin(radians)))
            }
            marks.stroke()
            let needle = NSBezierPath()
            needle.lineWidth = 1.6
            needle.lineCapStyle = .round
            needle.move(to: center)
            needle.line(to: NSPoint(x: 15.4, y: 12.8))
            needle.stroke()
            NSBezierPath(ovalIn: NSRect(x: 11.35, y: 8.85, width: 2.3, height: 2.3)).fill()
            let attr: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: ink]
            let height = text.size(withAttributes: attr).height
            text.draw(at: NSPoint(x: 22, y: round((20 - height) / 2)), withAttributes: attr)
            return true
        }
        image.isTemplate = !(active || warning)
        image.accessibilityDescription = accessibilityText
        return image
    }
}
