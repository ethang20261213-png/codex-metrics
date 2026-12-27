import SwiftUI

private enum Glass {
    static let blue = Color(red: 10/255, green: 132/255, blue: 1)
    static let green = Color(red: 0.07, green: 0.67, blue: 0.28)
    static func ink(_ scheme: ColorScheme) -> Color {
        scheme == .dark
            ? Color(red: 0.40, green: 0.70, blue: 1)
            : Color(red: 0.015, green: 0.38, blue: 0.79)
    }
    static func separator(_ scheme: ColorScheme) -> Color {
        scheme == .dark ? .white.opacity(0.12) : .black.opacity(0.08)
    }
}

private enum BarFormat {
    static let locale = Locale(identifier: "en_US_POSIX")
    static let clock = formatter("HH:mm:ss")
    static let shortClock = formatter("HH:mm")
    static let resetDate = formatter("M月d日 HH:mm")

    private static func formatter(_ format: String) -> DateFormatter {
        let f = DateFormatter()
        f.locale = locale
        f.timeZone = TimeZone.autoupdatingCurrent
        f.dateFormat = format
        return f
    }

    static func tokens(_ value: Int64) -> String {
        let magnitude = Double(value)
        let units: [(Double, String)] = [(1e9, "B"), (1e6, "M"), (1e3, "K")]
        for (base, unit) in units where magnitude >= base {
            return String(format: "%.2f", locale: locale, magnitude / base) + unit
        }
        return String(value)
    }

    /// 输出速率格式化：<100 保留 1 位小数，>=100 四舍五入取整
    static func speed(_ n: Double) -> String {
        if n >= 99.95 {
            return String(format: "%.0f", locale: locale, n.rounded())
        }
        return String(format: "%.1f", locale: locale, n)
    }

    static func integer(_ n: Int64) -> String {
        n.formatted(.number.locale(locale))
    }

    static func cacheHit(_ usage: UsageTotals) -> String {
        guard usage.input > 0 else { return "—" }
        return String(format: "%.1f%%", locale: locale, 100 * Double(usage.cached) / Double(usage.input))
    }

    /// 格式化距今相对秒数（如“刚刚”“4 秒前”“1 分 12 秒前”）
    static func ago(_ date: Date, now: Date) -> String {
        let sec = max(0, Int(now.timeIntervalSince(date)))
        if sec < 2 { return "刚刚" }
        if sec < 60 { return "\(sec) 秒前" }
        let m = sec / 60, s = sec % 60
        return s == 0 ? "\(m) 分钟前" : "\(m) 分 \(s) 秒前"
    }

    static func tooltip(_ usage: UsageTotals, speed: WeightedSpeed?) -> String {
        let uncached = max(0, usage.input - usage.cached)
        let hit = cacheHit(usage)
        let cost = usage.requests > 0 && usage.unpriced == usage.requests ? "暂无可估价请求" : String(format: "$%.4f", locale: locale, usage.usd)
        let missing = usage.unpriced > 0 ? "（\(integer(usage.unpriced)) 条 / \(integer(usage.unpricedTokens)) token 未估价）" : ""
        let speedLine: String
        if let speed {
            let unit = speed.source == "message" ? "条消息" : "步流式"
            speedLine = "加权输出速率  \(Self.speed(speed.tps)) tok/s（\(speed.samples) \(unit)）"
        } else {
            speedLine = "加权输出速率  暂无流式样本"
        }
        return [
            "非缓存输入  \(integer(uncached))",
            "缓存命中率  \(hit)",
            "推理  \(integer(usage.reasoning))",
            "输出  \(integer(usage.output))",
            speedLine,
            "标准 API 等效费用  \(cost)\(missing)",
            usage.tierCount > 0 ? String(format: "请求档位等效 $%.4f（%lld/%lld 条；含已知 Fast）", usage.tierUSD, usage.tierCount, usage.requests) : "请求档位等效未报价（Standard 与 Fast 分列）"
        ].joined(separator: "\n")
    }

    static func reset(_ deadline: Date?, now: Date) -> String {
        guard let deadline else { return "重置时间未提供" }
        let remaining = max(0, deadline.timeIntervalSince(now))
        let relative: String
        if remaining >= 86_400 { relative = "\(Int(remaining / 86_400)) 天后" }
        else if remaining >= 3600 { relative = "\(Int(remaining / 3600)) 小时后" }
        else if remaining >= 60 { relative = "\(Int(remaining / 60)) 分钟后" }
        else if remaining > 0 { relative = "1 分钟内" }
        else { relative = "等待更新" }
        return "重置 \(relative) (\(resetDate.string(from: deadline)))"
    }
}

private struct FrostedGroup: ViewModifier {
    @Environment(\.colorScheme) private var scheme
    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: 15, style: .continuous)
        content
            .background {
                shape.fill(LinearGradient(
                    colors: [.white.opacity(scheme == .dark ? 0.10 : 0.33),
                             .white.opacity(scheme == .dark ? 0.055 : 0.19)],
                    startPoint: .topLeading, endPoint: .bottomTrailing))
            }
            .overlay { shape.strokeBorder(.white.opacity(scheme == .dark ? 0.105 : 0.35), lineWidth: 0.55) }
    }
}

private struct RateReading: View {
    let rate: Double?
    let pending: Bool
    let active: Bool
    let numberSize: CGFloat
    let unitSize: CGFloat
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        HStack(alignment: .lastTextBaseline, spacing: 4) {
            if pending {
                Text("计算中…")
                    .font(.system(size: numberSize - 3, weight: .semibold, design: .rounded))
                    .foregroundStyle(Glass.ink(scheme))
            } else {
                Text(rate.map(BarFormat.speed) ?? "—")
                    .font(.system(size: numberSize, weight: .bold, design: .rounded))
                    .monospacedDigit()
                    .foregroundStyle(active ? Glass.ink(scheme) : .primary.opacity(0.68))
                Text("tok/s")
                    .font(.system(size: unitSize, weight: .medium))
                    .foregroundStyle(.secondary)
            }
        }
        .fixedSize()
        .accessibilityElement(children: .combine)
    }
}

private struct BarHeader: View {
    @ObservedObject var model: BarModel
    @Environment(\.colorScheme) private var scheme
    @State private var rotation = 0.0

    /// 三态实时状态文案：刚入账 / 细粒度推理或调工具脉搏 / 空闲
    private var status: (Color, String) {
        if model.errorText != nil { return (.orange, "数据更新受阻 · 点刷新重试") }
        guard let snapshot = model.snapshot else { return (.secondary, "正在读取本地用量") }
        let now = max(model.liveClock, snapshot.now)
        if snapshot.active {
            if snapshot.recentInflow10s {
                return (Glass.green, "任务进行中 · 刚刚入账")
            }
            if let pulse = snapshot.activity, now.timeIntervalSince(pulse.lastEventAt) <= MetricsReader.activeWindow {
                return (Glass.green, "\(pulse.phaseLabel) · 上次活动 \(BarFormat.ago(pulse.lastEventAt, now: now))")
            }
            if let lastReq = snapshot.lastRequestAt {
                return (Glass.green, "任务进行中 · 等待入账（上次 \(BarFormat.ago(lastReq, now: now))）")
            }
            return (Glass.green, "任务进行中 · 等待本步入账")
        }
        return (.secondary, "当前空闲")
    }

    var body: some View {
        HStack(spacing: 9) {
            ZStack {
                Circle().fill(Glass.blue.opacity(scheme == .dark ? 0.20 : 0.12))
                Circle().strokeBorder(.white.opacity(0.25), lineWidth: 0.6)
                Image(systemName: "speedometer").font(.system(size: 17, weight: .semibold)).foregroundStyle(Glass.ink(scheme))
            }
            .frame(width: 31, height: 31)
            .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text("Codex 用量").font(.system(size: 16, weight: .bold))
                    if let plan = model.snapshot?.quota.plan, !plan.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Text(plan.uppercased()).font(.system(size: 9, weight: .bold, design: .rounded))
                            .foregroundStyle(.secondary).lineLimit(1)
                            .padding(.horizontal, 6).padding(.vertical, 2)
                            .background(.secondary.opacity(0.12), in: Capsule())
                    }
                }
                HStack(spacing: 5) {
                    Circle().fill(status.0).frame(width: 6, height: 6)
                    Text(status.1).font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(.secondary).lineLimit(1)
                        .monospacedDigit()
                }
                .help(model.errorText ?? status.1)
            }
            Spacer(minLength: 2)
            Button {
                withAnimation(.easeInOut(duration: 0.48)) { rotation += 360 }
                model.syncNow()
            } label: {
                Image(systemName: "arrow.clockwise")
                    .font(.system(size: 12, weight: .semibold))
                    .rotationEffect(.degrees(rotation))
                    .frame(width: 27, height: 27)
                    .background(.primary.opacity(0.055), in: Circle())
            }
            .buttonStyle(.plain)
            .disabled(model.refreshing)
            .help(model.refreshing ? "正在同步日志与实时额度" : "立即同步日志并实时核验额度")
            .accessibilityLabel("立即刷新")
        }
        .padding(.horizontal, 4)
    }
}

private struct ProgressTrack: View {
    let fraction: Double
    let height: CGFloat
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                Capsule().fill(.primary.opacity(scheme == .dark ? 0.16 : 0.10))
                Capsule().fill(Glass.blue)
                    .frame(width: geometry.size.width * CGFloat(fraction))
            }
        }
        .frame(height: height)
        .accessibilityHidden(true)
    }
}

/// 速率卡片：主位置展示本任务主线程加权输出速率（完结定格不归零），副行右侧恒定展示最近一步速率
private struct SpeedRow: View {
    let snapshot: BarSnapshot?
    let liveClock: Date
    let dataAvailable: Bool

    private var isPending: Bool {
        dataAvailable && snapshot?.active == true && snapshot?.taskSpeed == nil
    }

    private var subtitleText: String {
        guard let snapshot else { return "有效输出 — · 首字 —" }
        let now = max(liveClock, snapshot.now)
        if snapshot.active && snapshot.activeTurnRequests > 0 {
            if let lastReq = snapshot.lastRequestAt {
                return "本轮已入账 \(snapshot.activeTurnRequests) 次 · 上次 \(BarFormat.ago(lastReq, now: now))"
            }
            return "本轮已入账 \(snapshot.activeTurnRequests) 次请求"
        }
        return snapshot.turn
    }

    private var latestStepText: String {
        guard dataAvailable, let snapshot else { return "最近一步 —" }
        if let latest = snapshot.latestStepSpeed {
            return "最近一步 \(BarFormat.speed(latest))/s"
        }
        return snapshot.active ? "等待首步" : "最近一步 —"
    }

    private var detailTooltip: String {
        guard let snapshot else { return "等待读取输出速率" }
        var lines: [String] = []
        if let task = snapshot.taskSpeed {
            let desc = task.source == "message"
                ? "基于 \(task.samples) 条有效消息回退估算"
                : "基于 \(task.samples) 步有效流式估算"
            lines.append("本任务加权输出  \(BarFormat.speed(task.tps)) tok/s（\(desc)）")
        } else if snapshot.active {
            lines.append("本任务加权输出  计算中（等待首步有效流式样本）")
        } else {
            lines.append("本任务加权输出  暂无有效流式样本")
        }
        if let turn = snapshot.turnSpeed {
            lines.append("本轮加权输出    \(BarFormat.speed(turn.tps)) tok/s（基于 \(turn.samples) 步）")
        }
        if let latest = snapshot.latestStepSpeed {
            lines.append("最近一步输出    \(BarFormat.speed(latest)) tok/s")
        }
        if let today = snapshot.todaySpeed {
            lines.append("今日加权均速    \(BarFormat.speed(today.tps)) tok/s（基于 \(today.samples) 步）")
        }
        lines.append(snapshot.turn)
        if let pulse = snapshot.activity {
            let now = max(liveClock, snapshot.now)
            lines.append("当前脉搏        \(pulse.phaseLabel)（\(BarFormat.ago(pulse.lastEventAt, now: now))）")
        }
        if let lastReq = snapshot.lastRequestAt {
            lines.append("最近一次入账    \(BarFormat.clock.string(from: lastReq))")
        }
        return lines.joined(separator: "\n")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Text("输出速率").font(.system(size: 12.5, weight: .semibold))
                Spacer()
                if !isPending {
                    Text("加权").font(.caption).foregroundStyle(.secondary)
                }
                RateReading(
                    rate: dataAvailable ? snapshot?.taskSpeed?.tps : nil,
                    pending: isPending,
                    active: snapshot?.active == true,
                    numberSize: 18,
                    unitSize: 10
                )
            }
            HStack {
                Text(subtitleText).lineLimit(1).truncationMode(.tail)
                Spacer(minLength: 4)
                Text(latestStepText).lineLimit(1)
            }.font(.system(size: 10)).monospacedDigit().foregroundStyle(.secondary)
        }
        .padding(.horizontal, 13).padding(.vertical, 9)
        .help(detailTooltip)
        .accessibilityElement(children: .combine)
    }
}

private struct QuotaRow: View {
    let title: String
    let window: LimitWindow
    let now: Date
    let liveStamp: Date?
    @Environment(\.colorScheme) private var scheme

    /// 计算 7 天窗口节奏及末期预测（已过时间 ≥ 3% 时才展示预测，避免刚重置时极端放大）
    private func weekPaceText(_ window: LimitWindow) -> String? {
        guard window.minutes == 10_080, let reset = window.reset, reset > now else { return nil }
        let elapsed = min(100, max(0, 100 * (1 - reset.timeIntervalSince(now) / 604_800)))
        let pace = window.used > elapsed ? "快于线性节奏" : "不超线性节奏"
        if elapsed >= 3.0 && window.used > 0 {
            let projected = window.used / (elapsed / 100.0)
            let forecast = projected >= 100 ? "预计提前耗尽" : String(format: "预计末期 ~%.0f%%", projected)
            return String(format: "已用 %.1f%% · 已过 %.1f%% · %@ · %@", window.used, elapsed, pace, forecast)
        }
        return String(format: "已用 %.1f%% · 时间已过 %.1f%% · %@", window.used, elapsed, pace)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .center) {
                Text(title + "额度").font(.system(size: 12.5, weight: .semibold))
                    .lineLimit(1).minimumScaleFactor(0.82).help(title)
                Spacer()
                Text("\(window.remaining)%")
                    .font(.system(size: 17.5, weight: .bold, design: .rounded)).monospacedDigit()
                    .foregroundStyle(Glass.ink(scheme)).fixedSize()
            }
            ProgressTrack(fraction: Double(window.remaining) / 100, height: 8)
            if let pace = weekPaceText(window) {
                Text(pace).font(.caption2).foregroundStyle(.secondary)
                    .lineLimit(1).minimumScaleFactor(0.86)
            }
            HStack(spacing: 5) {
                Circle().fill(liveStamp == nil ? Color.orange : Glass.green).frame(width: 5, height: 5)
                if let liveStamp {
                    Text("实时 \(BarFormat.clock.string(from: liveStamp)) · 1% 步进")
                        .help("官方实时查询 · 同步于 \(BarFormat.clock.string(from: liveStamp))")
                } else {
                    Text("快照 \(BarFormat.shortClock.string(from: window.observed)) · 未实时同步")
                        .help(window.live ? "暂未获得有效的最新确认" : "用量来自本地日志")
                }
                Spacer(minLength: 0)
                Text(BarFormat.reset(window.reset, now: now)).monospacedDigit()
            }
            .lineLimit(1).minimumScaleFactor(0.80)
            .font(.system(size: 10)).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 13)
        .frame(height: 84)
        .accessibilityElement(children: .combine)
    }
}

private struct QuotaGroup: View {
    let snapshot: BarSnapshot?
    let liveClock: Date
    let dataAvailable: Bool
    let refreshFailed: Bool
    @Environment(\.colorScheme) private var scheme

    private func status(_ text: String, warning: Bool) -> some View {
        Text(text).font(.system(size: 11, weight: .medium))
            .foregroundStyle(warning ? Color.orange : Color.secondary)
            .frame(maxWidth: .infinity, alignment: .leading)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.horizontal, 13).padding(.vertical, 6)
    }

    var body: some View {
        let now = max(liveClock, snapshot?.now ?? Date.now)
        let quota = snapshot?.quota ?? QuotaSnapshot()
        let available = dataAvailable && !refreshFailed
        VStack(spacing: 0) {
            SpeedRow(snapshot: snapshot, liveClock: liveClock, dataAvailable: dataAvailable)
            if let reason = quota.restriction {
                let current = available && quota.restrictionIsCurrent(at: now)
                status((current ? "使用受限 · " : "上次记录受限 · ") + reason, warning: true)
            }
            if !quota.oldExtraRestrictions.isEmpty {
                status("附加额度历史记录 · " + quota.oldExtraRestrictions.joined(separator: " · "), warning: false)
            }
            if !dataAvailable {
                status("读取失败 · 暂无可用实时额度数据", warning: true)
            } else if refreshFailed || quota.queryFailed {
                status("额度查询失败 · 等待重新同步", warning: true)
            } else if quota.windows.isEmpty {
                status("暂无可用额度数据", warning: false)
            } else if quota.ordinaryUsageAllowed == nil {
                status("普通用量许可未知", warning: false)
            }
            ForEach(quota.windows) { window in
                Rectangle().fill(Glass.separator(scheme)).frame(height: 1).padding(.horizontal, 13)
                QuotaRow(title: quota.title(for: window), window: window, now: now,
                         liveStamp: quota.liveStamp(for: window, at: now, available: available))
            }
        }
        .modifier(FrostedGroup())
    }
}

private struct CountColumn: View {
    let label: String
    let usage: UsageTotals?
    let speed: WeightedSpeed?
    var body: some View {
        VStack(spacing: 3) {
            Text(usage.map { BarFormat.tokens($0.total) } ?? "—")
                .font(.system(size: 16.5, weight: .bold, design: .rounded)).monospacedDigit()
                .lineLimit(1).minimumScaleFactor(0.78)
            Text(label).font(.system(size: 10.5, weight: .medium)).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .contentShape(Rectangle())
        .help(usage.map { BarFormat.tooltip($0, speed: speed) } ?? "尚无可显示的用量")
        .accessibilityElement(children: .combine)
    }
}

private struct CountStrip: View {
    let data: BarSnapshot?
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        HStack(spacing: 0) {
            CountColumn(label: data?.active == true ? "本次任务" : "上次任务", usage: data?.current?.usage, speed: data?.current?.speed)
            Rectangle().fill(Glass.separator(scheme)).frame(width: 0.5, height: 27)
            CountColumn(label: "今日", usage: data?.today, speed: data?.todaySpeed)
            Rectangle().fill(Glass.separator(scheme)).frame(width: 0.5, height: 27)
            CountColumn(label: "近 7 天", usage: data?.seven, speed: data?.sevenSpeed)
            Rectangle().fill(Glass.separator(scheme)).frame(width: 0.5, height: 27)
            CountColumn(label: "累计", usage: data?.all, speed: data?.allSpeed)
        }
        .frame(height: 60)
        .modifier(FrostedGroup())
    }
}

private struct TaskRow: View {
    let task: TaskUsage
    let maximum: Int64
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 9) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(task.title).font(.system(size: 12, weight: .semibold)).lineLimit(1)
                        .truncationMode(.tail)
                    Text(BarFormat.shortClock.string(from: task.last))
                        .font(.system(size: 10)).monospacedDigit().foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
                Text(BarFormat.tokens(task.usage.total))
                    .font(.system(size: 13, weight: .bold, design: .rounded)).monospacedDigit().foregroundStyle(Glass.ink(scheme))
                    .fixedSize()
            }
            GeometryReader { geometry in
                let fraction = maximum > 0 ? min(1, max(0, Double(task.usage.total) / Double(maximum))) : 0
                ZStack(alignment: .leading) {
                    Capsule().fill(.primary.opacity(0.07))
                    Capsule().fill(Glass.blue.opacity(0.75)).frame(width: geometry.size.width * fraction)
                }
            }
            .frame(height: 2.5)
        }
        .frame(height: 46)
        .help(task.title)
        .accessibilityElement(children: .combine)
    }
}

private struct RecentGroup: View {
    @ObservedObject var model: BarModel
    let tasks: [TaskUsage]
    static func height(_ count: Int) -> CGFloat {
        12 + 20 + 4 + (count == 0 ? 36 : CGFloat(min(count, 3)) * 46) + 10
    }
    var body: some View {
        let items = Array(tasks.prefix(5))
        let maximum = items.map(\.usage.total).max() ?? 0
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 7) {
                Image(systemName: "text.rectangle").font(.system(size: 12, weight: .semibold)).accessibilityHidden(true)
                Text("最近任务").font(.system(size: 12.5, weight: .semibold))
                Spacer()
                Text("根任务累计 token").font(.system(size: 9.5)).foregroundStyle(.secondary)
            }.frame(height: 20)
            if items.isEmpty {
                Text("暂无可显示的任务").font(.system(size: 11)).foregroundStyle(.secondary)
                    .frame(height: 36)
            } else {
                ForEach(items) { item in
                    Button { model.expand(item.id) } label: {
                        TaskRow(task: item, maximum: maximum).contentShape(Rectangle())
                    }.buttonStyle(.plain).accessibilityLabel("展开任务 " + item.title)
                    if model.expandedRoot == item.id {
                        let usage = item.usage
                        let reasoning = usage.output > 0 ? String(format: "%.1f%%", 100 * Double(usage.reasoning) / Double(usage.output)) : "—"
                        Text(model.detailText + "\n缓存命中 " + BarFormat.cacheHit(usage) + " · 推理占输出 " + reasoning + "\n" + BarFormat.tooltip(usage, speed: item.speed))
                            .font(.caption).frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
                    }
                }
            }
        }
        .padding(.horizontal, 13).padding(.top, 12).padding(.bottom, 10)
        .modifier(FrostedGroup())
    }
}

/// 固定底部状态栏：永不被小屏滚动裁切，清晰展示核验时间与最近入账时间
private struct BarFooter: View {
    @ObservedObject var model: BarModel

    private var footerClockText: String {
        if model.errorText != nil { return "读取失败" }
        if model.quotaFailedAt != nil || model.snapshot?.quota.queryFailed == true { return "额度查询失败" }
        if let checked = model.lastCheckedAt {
            return "已核验 " + BarFormat.clock.string(from: checked)
        }
        if let now = model.snapshot?.now {
            return "更新于 " + BarFormat.clock.string(from: now)
        }
        return "等待读取"
    }

    private var footerTooltip: String {
        var parts: [String] = []
        if let checked = model.lastCheckedAt {
            parts.append("最近核验 \(BarFormat.clock.string(from: checked))")
        }
        if let lastReq = model.snapshot?.lastRequestAt {
            parts.append("最近入账 \(BarFormat.clock.string(from: lastReq))")
        }
        if let synced = model.snapshot?.quota.lastSuccess {
            parts.append("上次官方确认 \(BarFormat.clock.string(from: synced))")
        }
        return parts.isEmpty ? "实时额度监测中" : parts.joined(separator: " · ")
    }

    var body: some View {
        HStack(spacing: 5) {
            let hit = model.snapshot.map { BarFormat.cacheHit($0.today) } ?? "—"
            Text("缓存 \(hit)").font(.system(size: 10.5)).monospacedDigit()
                .help("今日输入缓存命中率")
            Menu {
                Toggle("登录时自动启动", isOn: Binding(get: { model.loginEnabled }, set: { _ in model.toggleLogin() }))
                if model.loginNeedsApproval { Button("在系统设置中允许登录项") { model.openLoginSettings() } }
                Divider()
                Button("导出 CSV…") { model.exportCSV() }
                Divider()
                Button("退出应用") { model.quit() }
            } label: {
                Image(systemName: "ellipsis").font(.system(size: 11, weight: .bold)).frame(width: 21, height: 19)
            }
            .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
            .help("更多选项").accessibilityLabel("更多选项")
            Spacer(minLength: 0)
            Text(footerClockText)
                .font(.system(size: 10.5))
                .monospacedDigit()
                .help(footerTooltip)
        }
        .foregroundStyle(.secondary).padding(.horizontal, 3)
    }
}

struct BarContent: View {
    @ObservedObject var model: BarModel
    @Environment(\.colorScheme) private var scheme
    static let width: CGFloat = 352

    private static func dayLabel(_ date: Date) -> String { dayFormatter.string(from: date) }
    private static let dayFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone.autoupdatingCurrent
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()
    var availableHeight: CGFloat = NSScreen.main?.visibleFrame.height ?? 720
    static func panelHeight(_ available: CGFloat) -> CGFloat { min(545, max(120, available - 64)) }

    var body: some View {
        VStack(spacing: 0) {
            ScrollView(.vertical) {
                VStack(spacing: 10) {
                    BarHeader(model: model).frame(height: 42)
                    QuotaGroup(snapshot: model.snapshot, liveClock: model.liveClock,
                               dataAvailable: model.errorText == nil, refreshFailed: model.quotaFailedAt != nil)
                    CountStrip(data: model.snapshot)
                    DisclosureGroup("近 7 天每日 token", isExpanded: $model.chartOpen) {
                        if let snap = model.snapshot {
                            let maximum = Double(max(1, snap.days.values.max() ?? 0))
                            HStack(alignment: .bottom) {
                                ForEach(-6...0, id: \.self) { offset in
                                    let date = Calendar.current.date(byAdding: .day, value: offset, to: snap.now)!
                                    let day = Self.dayLabel(date)
                                    let covered = snap.days[day] != nil
                                    let value = snap.days[day] ?? 0
                                    VStack {
                                        RoundedRectangle(cornerRadius: 2).fill(covered ? Glass.blue : .secondary.opacity(0.15))
                                            .frame(height: max(1, 34 * Double(value) / maximum))
                                        Text(String(day.suffix(5))).font(.system(size: 9))
                                    }.frame(maxWidth: .infinity).help(covered ? "\(day) · \(value.formatted()) token" : "\(day) · 无入账记录，覆盖未知")
                                }
                            }
                        }
                    }.font(.caption).padding(.horizontal, 10)
                    RecentGroup(model: model, tasks: model.snapshot?.recent ?? [])
                }
                .padding(.horizontal, 13).padding(.top, 15).padding(.bottom, 8)
            }
            Rectangle().fill(Glass.separator(scheme)).frame(height: 0.6).padding(.horizontal, 13)
            BarFooter(model: model)
                .frame(height: 26)
                .padding(.horizontal, 13).padding(.vertical, 4)
        }
        .frame(width: Self.width, height: Self.panelHeight(availableHeight))
        .background {
            RoundedRectangle(cornerRadius: 21, style: .continuous)
                .fill(LinearGradient(colors: [
                    Glass.blue.opacity(scheme == .dark ? 0.075 : 0.06),
                    .white.opacity(scheme == .dark ? 0.015 : 0.05),
                    .clear
                ], startPoint: .topLeading, endPoint: .bottomTrailing))
        }
        .overlay {
            RoundedRectangle(cornerRadius: 21, style: .continuous)
                .strokeBorder(.white.opacity(scheme == .dark ? 0.15 : 0.45), lineWidth: 0.65)
                .allowsHitTesting(false)
        }
        .tint(Glass.blue)
    }
}
