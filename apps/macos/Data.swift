import Foundation
import Darwin
import SQLite3

struct UsageTotals: Sendable {
    var input: Int64 = 0
    var cached: Int64 = 0
    var reasoning: Int64 = 0
    var output: Int64 = 0
    var total: Int64 = 0
    var requests: Int64 = 0
    var unpricedTokens: Int64 = 0
    var unpriced: Int64 = 0
    var tierUSD: Double = 0
    var tierCount: Int64 = 0
    var usd: Double = 0

    fileprivate mutating func add(_ value: Self) {
        input += value.input
        cached += value.cached
        reasoning += value.reasoning
        output += value.output
        total += value.total
        requests += value.requests
        unpricedTokens += value.unpricedTokens
        unpriced += value.unpriced
        tierUSD += value.tierUSD
        tierCount += value.tierCount
        usd += value.usd
    }
}

struct LimitWindow: Identifiable, Sendable {
    /// 实时额度新鲜度阈值（秒），覆盖后台 180 秒空闲巡检周期加 60 秒余量
    static let freshThreshold: Double = 240
    let limitId: String
    let name: String
    let slot: String
    let live: Bool
    let observed: Date
    let confirmed: Date?
    let minutes: Int
    let remaining: Int
    let used: Double
    let reset: Date?

    var id: String { "\(limitId):\(slot)" }
    var isMain: Bool { limitId == "codex" }

    /// 统一格式化窗口时长（兼容常规分钟数与未指定时长槽位 -1/-2）
    var spanTitle: String {
        switch minutes {
        case 300: return "5 小时"
        case 10_080: return "7 天"
        case -1: return "主窗口"
        case -2: return "副窗口"
        case let m where m > 0 && m % 1440 == 0: return "\(m / 1440) 天"
        case let m where m > 0 && m % 60 == 0: return "\(m / 60) 小时"
        default: return "\(minutes) 分钟"
        }
    }
}

/// 窗口以额度桶和槽位标识。用量观测、官方确认、查询结果分别维护。
struct QuotaSnapshot: Sendable {
    var plan: String?
    var windows: [LimitWindow] = []
    var lastSuccess: Date?
    var queryFailed = false
    var ordinaryUsageAllowed: Bool?
    var restrictions: [String] = []
    var lastRestriction: Date?
    var oldExtraRestrictions: [String] = []
    var futureTime = false
    var nextChange = Date.distantFuture

    var restriction: String? {
        var reasons = restrictions
        if ordinaryUsageAllowed == false { reasons.insert("普通用量已停用", at: 0) }
        return reasons.isEmpty ? nil : reasons.joined(separator: " · ")
    }

    func restrictionIsCurrent(at now: Date) -> Bool {
        guard recentlySynced(at: now) else { return false }
        if ordinaryUsageAllowed == false { return true }
        guard let lastRestriction else { return false }
        return (0...LimitWindow.freshThreshold).contains(now.timeIntervalSince(lastRestriction))
    }

    func title(for window: LimitWindow) -> String {
        let sameDuration = windows.contains {
            $0.limitId == window.limitId && $0.slot != window.slot && $0.minutes == window.minutes
        }
        let slot = sameDuration ? (window.slot == "primary" ? "主窗口 · " : "副窗口 · ") : ""
        return (window.isMain ? "" : window.name + " · ") + slot + window.spanTitle
    }

    func recentlySynced(at now: Date) -> Bool {
        guard !queryFailed, let lastSuccess else { return false }
        return (0...LimitWindow.freshThreshold).contains(now.timeIntervalSince(lastSuccess))
    }

    /// 读取或请求失败、时钟回拨、离线覆盖时均取消实时标记。
    func liveStamp(for window: LimitWindow, at now: Date, available: Bool) -> Date? {
        guard available, recentlySynced(at: now), window.live, window.observed <= now,
              let confirmed = window.confirmed,
              (0...LimitWindow.freshThreshold).contains(now.timeIntervalSince(confirmed)),
              window.reset.map({ $0 > now }) ?? true else { return nil }
        return confirmed
    }

    /// 未来时间先按离线快照展示，墙钟追上时重读，避免缓存到下一次轮询。
    mutating func schedule(_ date: Date, at now: Date, confirmation: Bool) {
        if date > now {
            futureTime = true
            nextChange = min(nextChange, date)
        } else if confirmation {
            let staleAt = date.addingTimeInterval(LimitWindow.freshThreshold + 0.001)
            if staleAt > now { nextChange = min(nextChange, staleAt) }
        }
    }
}

/// 有效样本加权输出速率（SUM(output) / SUM(stream_sec)）
struct WeightedSpeed: Sendable, Equatable {
    let tps: Double
    let samples: Int
    let outputTokens: Int64
    let streamSeconds: Double
    /// 样本来源：stream（单步流式估算）/ message（message_rates 回退）
    let source: String
}

struct TaskUsage: Identifiable, Sendable {
    let id: String
    let title: String
    let last: Date
    let usage: UsageTotals
    /// 该根任务主线程加权输出速率（无有效样本时为 nil）
    let speed: WeightedSpeed?
}

/// 线程细粒度实时活动脉搏（仅包含脱敏后的阶段枚举与时间戳）
struct ActivityPulse: Sendable, Equatable {
    let threadId: String
    let sessionId: String
    let phase: String
    let lastEventAt: Date
    let stepCount: Int
    let turnStartedAt: Date?
    let lastDurationMs: Int?

    /// 将内部阶段枚举转换为简短中文文案
    var phaseLabel: String {
        switch phase {
        case "reasoning": return "深度推理中"
        case "tool": return "调用工具中"
        case "command": return "执行命令中"
        case "file_edit": return "编辑文件中"
        case "message": return "输出回复中"
        case "thinking": return "思考准备中"
        case "usage_recorded": return "刚刚入账"
        default: return "任务进行中"
        }
    }
}

struct BarSnapshot: Sendable {
    let now: Date
    let quota: QuotaSnapshot
    let today: UsageTotals
    let seven: UsageTotals
    let all: UsageTotals
    let current: TaskUsage?
    let recent: [TaskUsage]
    /// 近 10 秒是否有新请求入账（仅用于顶栏“刚刚入账”瞬时脉搏提示）
    let recentInflow10s: Bool
    /// 当前根任务主线程加权输出速率（完结后定格保留）
    let taskSpeed: WeightedSpeed?
    /// 当前活跃主轮次加权输出速率
    let turnSpeed: WeightedSpeed?
    /// 当前根任务主线程最近一步输出速率（副行恒定展示）
    let latestStepSpeed: Double?
    /// 今日 / 近 7 天 / 累计主线程加权输出速率
    let todaySpeed: WeightedSpeed?
    let sevenSpeed: WeightedSpeed?
    let allSpeed: WeightedSpeed?
    /// 当前主任务最近一次请求入账时间与进行中轮次的请求计数
    let lastRequestAt: Date?
    let activeTurnRequests: Int
    let activity: ActivityPulse?
    let days: [String: Int64]
    let firstDay: String?
    let turn: String
    let nextChange: Date
    let active: Bool

    /// 使用轻量胶囊快照增量刷新顶栏状态，保留既有完整弹窗字段避免再次打开时首帧闪烁
    func mergingCapsule(_ capsule: BarSnapshot) -> BarSnapshot {
        let updatedToday = (capsule.today.total > 0 || capsule.today.requests > 0) ? capsule.today : today
        return BarSnapshot(
            now: capsule.now,
            quota: capsule.quota,
            today: updatedToday,
            seven: seven,
            all: all,
            current: current,
            recent: recent,
            recentInflow10s: capsule.recentInflow10s,
            taskSpeed: taskSpeed,
            turnSpeed: turnSpeed,
            latestStepSpeed: latestStepSpeed,
            todaySpeed: todaySpeed,
            sevenSpeed: sevenSpeed,
            allSpeed: allSpeed,
            lastRequestAt: lastRequestAt,
            activeTurnRequests: activeTurnRequests,
            activity: capsule.activity,
            days: days,
            firstDay: firstDay,
            turn: turn,
            nextChange: capsule.nextChange,
            active: capsule.active
        )
    }
}

/// 读取粒度：弹窗关闭时仅读取顶栏胶囊所需的极简数据，打开时读取完整看板
enum SnapshotReadMode: Sendable, Equatable {
    case full
    case capsule
}

private struct ReadFailure: LocalizedError {
    let detail: String
    var errorDescription: String? { detail }
}

private enum Value {
    case time(Double)
    case text(String)
}

/// 只读 SQLite 连接封装；回调返回 false 时提前终止行扫描
private final class Database {
    let handle: OpaquePointer

    init(url: URL) throws {
        var connection: OpaquePointer?
        let flags = SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX | SQLITE_OPEN_NOFOLLOW
        let result = sqlite3_open_v2(url.path, &connection, flags, nil)
        guard result == SQLITE_OK, let connection else {
            if let connection { sqlite3_close_v2(connection) }
            throw ReadFailure(detail: "无法打开本地统计数据库（SQLite \(result)）。")
        }
        handle = connection
    }

    deinit { sqlite3_close_v2(handle) }

    func configure() throws {
        guard sqlite3_db_readonly(handle, "main") == 1 else {
            throw ReadFailure(detail: "统计数据库连接需要只读权限。")
        }
        sqlite3_busy_timeout(handle, 850)
        try command("PRAGMA query_only = ON")
        var wal = false
        try rows("PRAGMA main.journal_mode") { row in
            wal = string(row, 0)?.lowercased() == "wal"
            return false
        }
        guard wal else { throw ReadFailure(detail: "统计数据库正在等待后台采集器启用 WAL。") }
    }

    func command(_ sql: String) throws {
        let code = sqlite3_exec(handle, sql, nil, nil, nil)
        guard code == SQLITE_OK else { throw failure(code) }
    }

    private func failure(_ code: Int32) -> ReadFailure {
        if code == SQLITE_BUSY || code == SQLITE_LOCKED {
            return ReadFailure(detail: "数据库正忙，将在下一次刷新重试。")
        }
        return ReadFailure(detail: "统计数据库读取失败（SQLite \(code)）。")
    }

    func rows(_ sql: String, _ parameters: [Value] = [],
              read: (OpaquePointer) throws -> Bool) throws {
        var statement: OpaquePointer?
        let prepared = sqlite3_prepare_v2(handle, sql, -1, &statement, nil)
        guard prepared == SQLITE_OK, let statement else { throw failure(prepared) }
        defer { sqlite3_finalize(statement) }
        for (index, parameter) in parameters.enumerated() {
            let slot = Int32(index + 1)
            let code: Int32
            switch parameter {
            case .time(let value):
                code = sqlite3_bind_double(statement, slot, value)
            case .text(let value):
                // SQLITE_TRANSIENT 确保 SQLite 复制字符串字节
                code = value.withCString {
                    sqlite3_bind_text(statement, slot, $0, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self))
                }
            }
            guard code == SQLITE_OK else { throw failure(code) }
        }
        while true {
            let code = sqlite3_step(statement)
            if code == SQLITE_DONE { return }
            guard code == SQLITE_ROW else { throw failure(code) }
            if try !read(statement) { return }
        }
    }
}

private func string(_ row: OpaquePointer, _ column: Int32) -> String? {
    guard let bytes = sqlite3_column_text(row, column) else { return nil }
    let count = Int(sqlite3_column_bytes(row, column))
    return String(decoding: UnsafeBufferPointer(start: bytes, count: count), as: UTF8.self)
}

private func number(_ row: OpaquePointer, _ column: Int32) -> Double? {
    sqlite3_column_type(row, column) == SQLITE_NULL ? nil : sqlite3_column_double(row, column)
}

private func integer(_ row: OpaquePointer, _ column: Int32) -> Int? {
    sqlite3_column_type(row, column) == SQLITE_NULL ? nil : Int(sqlite3_column_int64(row, column))
}

private func totals(_ row: OpaquePointer, from index: Int32) -> UsageTotals {
    UsageTotals(
        input: sqlite3_column_int64(row, index),
        cached: sqlite3_column_int64(row, index + 1),
        reasoning: sqlite3_column_int64(row, index + 2),
        output: sqlite3_column_int64(row, index + 3),
        total: sqlite3_column_int64(row, index + 4),
        requests: sqlite3_column_int64(row, index + 5),
        unpriced: sqlite3_column_int64(row, index + 6),
        usd: sqlite3_column_double(row, index + 7) / 1_000_000_000
    )
}

enum MetricsReader {
    /// 统一活跃超时窗口（180 秒，覆盖长推理间隔且与下次刷新 deadline 保持一致）
    static let activeWindow: Double = 180

    static var dataURL: URL {
        if let custom = ProcessInfo.processInfo.environment["CODEX_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !custom.isEmpty {
            return URL(fileURLWithPath: (custom as NSString).expandingTildeInPath, isDirectory: true)
                .appendingPathComponent("token-metrics/metrics.sqlite3")
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".codex/token-metrics/metrics.sqlite3")
    }

    private static let sums = """
        SUM(r.input_tokens), SUM(r.cached_input_tokens), SUM(r.reasoning_tokens),
        SUM(r.output_tokens), SUM(r.total_tokens), COUNT(*), COUNT(*) - COUNT(r.cost_nanos),
        SUM(r.cost_nanos)
        """

    private static func dayBounds(_ now: Date) -> (today: String, first: String) {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone.autoupdatingCurrent
        func label(_ date: Date) -> String {
            let d = cal.dateComponents([.year, .month, .day], from: date)
            return String(format: "%04d-%02d-%02d", d.year!, d.month!, d.day!)
        }
        return (label(now), label(cal.date(byAdding: .day, value: -6, to: now)!))
    }

    private static func hasTable(_ db: Database, name: String) throws -> Bool {
        var exists = false
        try db.rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", [.text(name)]) { _ in
            exists = true
            return false
        }
        return exists
    }

    private static func restriction(_ row: OpaquePointer) -> String? {
        var reasons: [String] = []
        switch string(row, 11) {
        case "workspace_owner_credits_depleted": reasons.append("工作区所有者余额耗尽")
        case "workspace_member_credits_depleted": reasons.append("成员余额耗尽")
        case "workspace_owner_usage_limit_reached": reasons.append("工作区所有者用量已达上限")
        case "workspace_member_usage_limit_reached": reasons.append("成员席位用量已达上限")
        case nil: break
        default: reasons.append("额度已达上限")
        }
        if integer(row, 12) == 1 { reasons.append("消费控制已触发") }
        if integer(row, 13) == 1 { reasons.append("个人用量已达上限") }
        return reasons.isEmpty ? nil : reasons.joined(separator: " · ")
    }

    /// 与账本共用只读事务，只从权威分桶表读取每个槽位一次。
    private static func readLimits(_ db: Database, at now: Date) throws -> QuotaSnapshot {
        var result = QuotaSnapshot()
        try db.rows("""
            SELECT last_success_at, ordinary_usage_allowed, last_error IS NOT NULL
            FROM quota_sync_state WHERE singleton = 1
            """) { row in
            if let ts = number(row, 0) {
                let stamp = Date(timeIntervalSince1970: ts)
                result.lastSuccess = stamp
                result.schedule(stamp, at: now, confirmation: true)
            }
            result.ordinaryUsageAllowed = integer(row, 1).map { $0 != 0 }
            result.queryFailed = integer(row, 2) == 1
            return false
        }

        try db.rows("""
            SELECT limit_id, slot, limit_name, window_minutes, remaining_percent, used_percent,
                   resets_at, source, observed_at, confirmed_at, plan_type,
                   rate_limit_reached_type, spend_control_reached, individual_limit_reached
            FROM rate_limits_buckets
            ORDER BY limit_id <> 'codex', limit_id, slot
            """) { row in
            guard let id = string(row, 0), let slot = string(row, 1) else { return true }
            let name = string(row, 2) ?? id
            if id == "codex", let plan = string(row, 10) { result.plan = plan }
            let live = string(row, 7) == "live"
            let confirmed = number(row, 9).map { Date(timeIntervalSince1970: $0) }
            if live, let confirmed { result.schedule(confirmed, at: now, confirmation: true) }
            if let reason = restriction(row) {
                let text = id == "codex" ? reason : "\(name) · \(reason)"
                let recent = live && confirmed.map {
                    (0...LimitWindow.freshThreshold).contains(now.timeIntervalSince($0))
                } == true
                // 过期或离线的附加桶只提供历史提示，不能代替主额度发出受限告警。
                if id != "codex" && !recent {
                    if !result.oldExtraRestrictions.contains(text) { result.oldExtraRestrictions.append(text) }
                } else {
                    if recent, let confirmed {
                        result.lastRestriction = max(result.lastRestriction ?? .distantPast, confirmed)
                    }
                    if !result.restrictions.contains(text) { result.restrictions.append(text) }
                }
            }
            guard slot != "meta", let minutes = integer(row, 3), minutes != 0,
                  let remaining = integer(row, 4), (0...100).contains(remaining),
                  let ts = number(row, 8) else { return true }
            let reset = number(row, 6).map { Date(timeIntervalSince1970: $0) }
            if let reset {
                guard reset > now else { return true }
                result.nextChange = min(result.nextChange, reset)
            }
            let observed = Date(timeIntervalSince1970: ts)
            result.schedule(observed, at: now, confirmation: false)
            result.windows.append(LimitWindow(
                limitId: id, name: name, slot: slot, live: live, observed: observed, confirmed: confirmed,
                minutes: minutes, remaining: remaining, used: number(row, 5) ?? Double(100 - remaining), reset: reset
            ))
            return true
        }
        return result
    }

    private struct Candidate {
        let root: String
        let signal: Double
    }

    /// 计算当前活跃根任务，融合打开轮次、文件心跳与细粒度 thread_activity 脉搏
    private static func activeRoots(_ db: Database, cutoff: Double, hasActivity: Bool) throws -> [Candidate] {
        let floor = cutoff - activeWindow
        var roots: [Candidate] = []
        let activityCTE = hasActivity ? """
            , pulse AS MATERIALIZED (
                SELECT session_id AS owner, MAX(last_event_ts) AS ts
                FROM thread_activity
                WHERE last_event_ts >= ? AND last_event_ts <= ?
                  AND phase NOT IN ('completed', 'aborted')
                GROUP BY session_id
            )
            """ : ""
        let activityUnion = hasActivity ? "UNION ALL SELECT owner, ts AS signal FROM pulse" : ""
        let sql = """
            WITH heartbeat AS MATERIALIZED (
                SELECT json_extract(state,'$.thread') AS thread_id,
                       json_extract(state,'$.turn') AS turn_id,
                       MAX(modified / 1000000000.0) AS modified
                FROM files WHERE modified >= ? * 1000000000 AND modified <= ? * 1000000000
                     AND source LIKE '%:0'
                GROUP BY 1, 2
            ), open_turn AS (
                SELECT CASE WHEN COALESCE(n.is_internal, 0)=0 THEN t.thread_id ELSE t.session_id END AS owner,
                       MAX(t.started, COALESCE(h.modified, 0), COALESCE((
                           SELECT MAX(r.ts) FROM requests r
                           WHERE r.thread_id=t.thread_id AND r.turn_id=t.turn_id AND r.ts<=?
                       ),0)) AS signal
                FROM turns t LEFT JOIN heartbeat h USING(thread_id,turn_id)
                LEFT JOIN thread_titles n ON n.thread_id=t.thread_id
                WHERE t.started<=? AND ((t.status='active' AND t.ended IS NULL) OR t.ended>?)
                    AND NOT EXISTS (SELECT 1 FROM turns newer
                        WHERE newer.thread_id=t.thread_id AND newer.started>t.started AND newer.started<=?)
            )\(activityCTE), combined AS (
                SELECT owner, signal FROM open_turn WHERE signal >= ?
                \(activityUnion)
            )
            SELECT owner, MAX(signal) FROM combined
            GROUP BY owner ORDER BY MAX(signal) DESC, owner
            """
        var params: [Value] = [
            // 1-2: heartbeat 窗口；3-6: open_turn 的请求与轮次边界
            .time(floor), .time(cutoff), .time(cutoff),
            .time(cutoff), .time(cutoff), .time(cutoff)
        ]
        if hasActivity {
            // 7-8: pulse CTE 的 last_event_ts 区间（出现在 combined 之前）
            params.append(.time(floor))
            params.append(.time(cutoff))
        }
        // 末位: combined 中 open_turn 的 signal >= floor 过滤
        params.append(.time(floor))
        try db.rows(sql, params) { row in
            if let root = string(row, 0) {
                roots.append(Candidate(root: root, signal: sqlite3_column_double(row, 1)))
            }
            return true
        }
        return roots
    }

    private struct TaskLabel {
        let id: String
        let title: String
        var last: Double
    }

    private static func recentLabels(_ db: Database, cutoff: Double) throws -> [TaskLabel] {
        var labels: [TaskLabel] = []
        var seen = Set<String>()
        try db.rows("""
            SELECT r.session_id, COALESCE(NULLIF(TRIM(n.title),''),'未命名任务'), r.ts
            FROM requests r LEFT JOIN thread_titles n ON n.thread_id=r.session_id
            WHERE r.ts<=?
            ORDER BY r.ts DESC, r.rowid DESC
            """, [.time(cutoff)]) { row in
            if let id = string(row, 0), let title = string(row, 1), seen.insert(id).inserted {
                labels.append(TaskLabel(id: id, title: title, last: sqlite3_column_double(row, 2)))
            }
            return labels.count < 5
        }
        return labels
    }

    private static func currentLabel(_ db: Database, candidates: [Candidate]) throws -> TaskLabel? {
        var checked = Set<String>()
        for candidate in candidates where checked.insert(candidate.root).inserted {
            var label: TaskLabel?
            try db.rows("""
                SELECT title FROM thread_titles WHERE thread_id=? AND is_internal=0
                    AND LENGTH(TRIM(title))>0
                """, [.text(candidate.root)]) { row in
                if let title = string(row, 0) {
                    label = TaskLabel(id: candidate.root, title: title, last: candidate.signal)
                }
                return false
            }
            return label ?? TaskLabel(id: candidate.root, title: "未命名任务", last: candidate.signal)
        }
        return nil
    }

    private static func makeWeightedSpeed(output: Int64, durationMs: Double, samples: Int, source: String) -> WeightedSpeed? {
        guard samples > 0, output > 0, durationMs >= 100 else { return nil }
        let seconds = durationMs / 1000.0
        let tps = Double(output) / seconds
        guard tps.isFinite && tps > 0 else { return nil }
        return WeightedSpeed(tps: tps, samples: samples, outputTokens: output, streamSeconds: seconds, source: source)
    }

    /// 一次性按自然日汇总今日 / 近 7 天 / 累计主线程加权输出速率（优先读取物化表 daily_speed_usage）
    private static func readGlobalSpeeds(_ db: Database, bounds: (today: String, first: String), cutoff: Double,
                                         hasTimings: Bool, hasDailySpeed: Bool, future: Bool) throws -> (today: WeightedSpeed?, seven: WeightedSpeed?, all: WeightedSpeed?) {
        guard hasTimings else { return (nil, nil, nil) }
        var tOut: Int64 = 0, tMs = 0.0, tCnt = 0
        var sOut: Int64 = 0, sMs = 0.0, sCnt = 0
        var aOut: Int64 = 0, aMs = 0.0, aCnt = 0
        let useMaterialized = hasDailySpeed && !future
        let sql = useMaterialized
            ? "SELECT day, output_tokens, stream_ms, samples FROM daily_speed_usage"
            : """
              SELECT rt.day, SUM(rt.output_tokens), SUM(rt.stream_ms), COUNT(*)
              FROM request_timings rt
              LEFT JOIN thread_titles n ON n.thread_id = rt.thread_id
              WHERE COALESCE(n.is_internal, 0) = 0 AND rt.ts <= ?
              GROUP BY rt.day
              """
        try db.rows(sql, useMaterialized ? [] : [.time(cutoff)]) { row in
            guard let day = string(row, 0) else { return true }
            let out = sqlite3_column_int64(row, 1)
            let ms = sqlite3_column_double(row, 2)
            let cnt = Int(sqlite3_column_int64(row, 3))
            aOut += out; aMs += ms; aCnt += cnt
            if day == bounds.today { tOut += out; tMs += ms; tCnt += cnt }
            if day >= bounds.first && day <= bounds.today { sOut += out; sMs += ms; sCnt += cnt }
            return true
        }
        return (
            makeWeightedSpeed(output: tOut, durationMs: tMs, samples: tCnt, source: "stream"),
            makeWeightedSpeed(output: sOut, durationMs: sMs, samples: sCnt, source: "stream"),
            makeWeightedSpeed(output: aOut, durationMs: aMs, samples: aCnt, source: "stream")
        )
    }

    /// 读取指定根任务主线程加权输出速率（无流式样本时优雅回退至有效 message_rates）
    private static func readTaskSpeed(_ db: Database, root: String, cutoff: Double, hasTimings: Bool) throws -> WeightedSpeed? {
        if hasTimings {
            var speed: WeightedSpeed?
            try db.rows("""
                SELECT SUM(rt.output_tokens), SUM(rt.stream_ms), COUNT(*)
                FROM request_timings rt
                LEFT JOIN thread_titles n ON n.thread_id = rt.thread_id
                WHERE rt.session_id = ? AND COALESCE(n.is_internal, 0) = 0 AND rt.ts <= ?
                """, [.text(root), .time(cutoff)]) { row in
                let cnt = Int(sqlite3_column_int64(row, 2))
                speed = makeWeightedSpeed(
                    output: sqlite3_column_int64(row, 0),
                    durationMs: sqlite3_column_double(row, 1),
                    samples: cnt,
                    source: "stream"
                )
                return false
            }
            if let speed { return speed }
        }
        var fallback: WeightedSpeed?
        try db.rows("""
            SELECT SUM(m.content_tokens), SUM(m.duration_ms), COUNT(*)
            FROM message_rates m
            WHERE m.thread_id = ? AND m.duration_ms >= 100 AND m.content_tokens >= 10 AND m.ended_ms <= ?
            """, [.text(root), .time(cutoff * 1000)]) { row in
            let cnt = Int(sqlite3_column_int64(row, 2))
            fallback = makeWeightedSpeed(
                output: sqlite3_column_int64(row, 0),
                durationMs: sqlite3_column_double(row, 1),
                samples: cnt,
                source: "message"
            )
            return false
        }
        return fallback
    }

    /// 读取当前根任务主线程最近一步输出速率（优先 request_timings，回退 message_rates）
    private static func readLatestStepSpeed(_ db: Database, root: String?, cutoff: Double, hasTimings: Bool) throws -> Double? {
        guard let root else { return nil }
        if hasTimings {
            var tps: Double?
            try db.rows("""
                SELECT rt.output_tokens, rt.stream_ms
                FROM request_timings rt
                LEFT JOIN thread_titles n ON n.thread_id = rt.thread_id
                WHERE rt.session_id = ? AND COALESCE(n.is_internal, 0) = 0 AND rt.ts <= ?
                ORDER BY rt.ts DESC LIMIT 1
                """, [.text(root), .time(cutoff)]) { row in
                let out = Double(sqlite3_column_int64(row, 0))
                let ms = sqlite3_column_double(row, 1)
                if ms >= 100 && out >= 10 { tps = out * 1000.0 / ms }
                return false
            }
            if let tps { return tps }
        }
        var fallback: Double?
        try db.rows("""
            SELECT m.content_tokens, m.duration_ms
            FROM message_rates m
            WHERE m.thread_id = ? AND m.duration_ms >= 100 AND m.content_tokens >= 10 AND m.ended_ms <= ?
            ORDER BY m.ended_ms DESC LIMIT 1
            """, [.text(root), .time(cutoff * 1000)]) { row in
            let out = Double(sqlite3_column_int64(row, 0))
            let ms = sqlite3_column_double(row, 1)
            if ms >= 100 && out >= 10 { fallback = out * 1000.0 / ms }
            return false
        }
        return fallback
    }

    /// 读取当前活跃主轮次加权输出速率
    private static func readTurnSpeed(_ db: Database, root: String?, turnId: String?, cutoff: Double, hasTimings: Bool) throws -> WeightedSpeed? {
        guard hasTimings, let root, let turnId else { return nil }
        var speed: WeightedSpeed?
        try db.rows("""
            SELECT SUM(output_tokens), SUM(stream_ms), COUNT(*)
            FROM request_timings
            WHERE thread_id = ? AND turn_id = ? AND ts <= ?
            """, [.text(root), .text(turnId), .time(cutoff)]) { row in
            let cnt = Int(sqlite3_column_int64(row, 2))
            speed = makeWeightedSpeed(
                output: sqlite3_column_int64(row, 0),
                durationMs: sqlite3_column_double(row, 1),
                samples: cnt,
                source: "stream"
            )
            return false
        }
        return speed
    }

    private static func taskUsage(_ db: Database, label: TaskLabel, cutoff: Double, hasTimings: Bool) throws -> TaskUsage {
        var result = UsageTotals()
        try db.rows("""
            SELECT \(sums), SUM(CASE WHEN r.cost_nanos IS NULL THEN r.total_tokens ELSE 0 END)
            FROM requests r WHERE r.session_id=? AND r.ts<=?
            """, [.text(label.id), .time(cutoff)]) { row in
            result = totals(row, from: 0)
            result.unpricedTokens = sqlite3_column_int64(row, 8)
            return false
        }
        try db.rows("""
            SELECT SUM(e.tier_nanos),COUNT(e.tier_nanos) FROM requests r JOIN request_estimates e
            ON e.request_key=r.request_key AND e.version='2026-12-06' WHERE r.session_id=? AND r.ts<=?
            """, [.text(label.id), .time(cutoff)]) { row in
                result.tierUSD = sqlite3_column_double(row, 0) / 1e9
                result.tierCount = sqlite3_column_int64(row, 1)
                return false
            }
        let speed = try readTaskSpeed(db, root: label.id, cutoff: cutoff, hasTimings: hasTimings)
        return TaskUsage(id: label.id, title: label.title, last: Date(timeIntervalSince1970: label.last),
                         usage: result, speed: speed)
    }

    /// 读取当前根任务最新的细粒度脉搏（兼容老库无表情况）
    private static func readActivity(_ db: Database, root: String?, cutoff: Double, hasActivity: Bool) throws -> ActivityPulse? {
        guard hasActivity, let root else { return nil }
        var pulse: ActivityPulse?
        try db.rows("""
            SELECT thread_id, session_id, phase, last_event_ts, step_count, turn_started_ts, last_duration_ms
            FROM thread_activity
            WHERE session_id = ? AND last_event_ts <= ?
            ORDER BY last_event_ts DESC LIMIT 1
            """, [.text(root), .time(cutoff)]) { row in
            guard let tid = string(row, 0),
                  let sid = string(row, 1),
                  let phase = string(row, 2) else { return false }
            let ts = sqlite3_column_double(row, 3)
            let steps = Int(sqlite3_column_int64(row, 4))
            let started = number(row, 5).map { Date(timeIntervalSince1970: $0) }
            let dur = integer(row, 6)
            pulse = ActivityPulse(
                threadId: tid,
                sessionId: sid,
                phase: phase,
                lastEventAt: Date(timeIntervalSince1970: ts),
                stepCount: steps,
                turnStartedAt: started,
                lastDurationMs: dur
            )
            return false
        }
        return pulse
    }

    /// 统计当前根任务最近一次请求入账时间、活跃主轮次 ID 与已发请求数
    private static func readRootRuntime(_ db: Database, root: String?, cutoff: Double) throws -> (lastRequest: Date?, activeTurnId: String?, activeTurnReqs: Int) {
        guard let root else { return (nil, nil, 0) }
        var lastReq: Date?
        try db.rows("SELECT MAX(ts) FROM requests WHERE session_id=? AND ts<=?", [.text(root), .time(cutoff)]) { row in
            if let ts = number(row, 0) { lastReq = Date(timeIntervalSince1970: ts) }
            return false
        }
        var activeTurnId: String?
        try db.rows("""
            SELECT turn_id FROM turns
            WHERE thread_id=? AND status='active' AND ended IS NULL AND started<=?
            ORDER BY started DESC LIMIT 1
            """, [.text(root), .time(cutoff)]) { row in
            activeTurnId = string(row, 0)
            return false
        }
        var reqCount = 0
        if let turnId = activeTurnId {
            try db.rows("SELECT COUNT(*) FROM requests WHERE thread_id=? AND turn_id=? AND ts<=?", [.text(root), .text(turnId), .time(cutoff)]) { row in
                reqCount = Int(sqlite3_column_int64(row, 0))
                return false
            }
        }
        return (lastReq, activeTurnId, reqCount)
    }

    fileprivate static func load(at now: Date, db: Database) throws -> BarSnapshot {
        try db.command("BEGIN DEFERRED")
        defer { try? db.command("ROLLBACK") }
        let cutoff = now.timeIntervalSince1970
        let bounds = dayBounds(now)
        let hasActivity = try hasTable(db, name: "thread_activity")
        let hasTimings = try hasTable(db, name: "request_timings")
        let hasDailySpeed = try hasTable(db, name: "daily_speed_usage")
        var today = UsageTotals(), seven = UsageTotals(), all = UsageTotals()
        var days: [String: Int64] = [:]
        var firstDay: String?
        var next = Calendar(identifier: .gregorian)
        next.timeZone = TimeZone.autoupdatingCurrent
        var deadline = next.startOfDay(for: next.date(byAdding: .day, value: 1, to: now)!).timeIntervalSince1970
        var future = false
        try db.rows("SELECT MIN(ts) FROM requests WHERE ts>?", [.time(cutoff)]) { row in
            if let ts = number(row, 0) { future = true; deadline = min(deadline, ts) }
            return false
        }
        let sql = future ? "SELECT day, \(sums), 0, 0, SUM(CASE WHEN cost_nanos IS NULL THEN total_tokens ELSE 0 END) FROM requests r WHERE ts<=? GROUP BY day" : """
            SELECT d.day,input_tokens,cached_input_tokens,reasoning_tokens,output_tokens,total_tokens,
                   requests,unpriced,cost_nanos,COALESCE(e.amount,0),COALESCE(e.n,0),COALESCE(u.tokens,0)
            FROM daily_usage d LEFT JOIN estimate_daily e USING(day) LEFT JOIN unpriced_daily u USING(day)
            """
        try db.rows(sql, future ? [.time(cutoff)] : []) { row in
            var usage = totals(row, from: 1)
            usage.tierUSD = sqlite3_column_double(row, 9) / 1e9
            usage.tierCount = sqlite3_column_int64(row, 10)
            usage.unpricedTokens = sqlite3_column_int64(row, 11)
            all.add(usage)
            if let day = string(row, 0) {
                firstDay = min(firstDay ?? day, day)
                if day == bounds.today { today = usage }
                if day >= bounds.first && day <= bounds.today { seven.add(usage); days[day] = usage.total }
            }
            return true
        }

        // 轻量扫描近 15 秒窗口，仅用于入账活性检测与顶栏“刚刚入账”10 秒瞬时脉搏
        var burst = false
        var recentInflow10s = false
        var inflowRoots: [Candidate] = []
        try db.rows("""
            SELECT CASE WHEN COALESCE(n.is_internal, 0)=0 THEN r.thread_id ELSE r.session_id END AS owner,
                   MAX(CASE WHEN r.total_tokens>0 OR r.input_tokens>0 OR r.output_tokens>0 THEN r.ts END),
                   MIN(CASE WHEN r.ts>? THEN r.ts END)
            FROM requests r LEFT JOIN thread_titles n ON n.thread_id=r.thread_id
            WHERE r.ts>? AND r.ts<=? GROUP BY owner
            """, [.time(cutoff - 10), .time(cutoff - 15), .time(cutoff)]) { row in
            if let ts10 = number(row, 2) {
                recentInflow10s = true
                deadline = min(deadline, ts10 + 10.05)
            }
            let signal = sqlite3_column_double(row, 1)
            if signal > cutoff - 15, let root = string(row, 0) {
                burst = true
                deadline = min(deadline, signal + 15.05)
                inflowRoots.append(Candidate(root: root, signal: signal))
            }
            return true
        }

        let open = try activeRoots(db, cutoff: cutoff, hasActivity: hasActivity)
        // 严格对齐 activeWindow（180 秒），修正原 600 秒脱节 Bug
        for candidate in open { deadline = min(deadline, candidate.signal + activeWindow + 0.001) }
        let candidates = open + inflowRoots.sorted { $0.signal > $1.signal }
        let active = try currentLabel(db, candidates: candidates)
        var labels = try recentLabels(db, cutoff: cutoff)
        if let active {
            if let index = labels.firstIndex(where: { $0.id == active.id }) {
                labels[index].last = max(labels[index].last, active.last)
            } else {
                labels.append(active)
            }
        }
        labels.sort { $0.last == $1.last ? $0.id < $1.id : $0.last > $1.last }
        let tasks = try labels.map { try taskUsage(db, label: $0, cutoff: cutoff, hasTimings: hasTimings) }
        let current = active.flatMap { label in tasks.first { $0.id == label.id } } ?? tasks.first
        let runtime = try readRootRuntime(db, root: current?.id, cutoff: cutoff)
        let pulse = try readActivity(db, root: current?.id, cutoff: cutoff, hasActivity: hasActivity)
        let turn = try turnSummary(db, root: current?.id, cutoff: cutoff, activeTurnRequests: runtime.activeTurnReqs)
        let globalSpeeds = try readGlobalSpeeds(
            db, bounds: bounds, cutoff: cutoff,
            hasTimings: hasTimings, hasDailySpeed: hasDailySpeed, future: future
        )
        let latestStepSpeed = try readLatestStepSpeed(db, root: current?.id, cutoff: cutoff, hasTimings: hasTimings)
        let turnSpeed = try readTurnSpeed(db, root: current?.id, turnId: runtime.activeTurnId, cutoff: cutoff, hasTimings: hasTimings)
        let quota = try readLimits(db, at: now)
        deadline = min(deadline, quota.nextChange.timeIntervalSince1970)
        return BarSnapshot(
            now: now,
            quota: quota,
            today: today,
            seven: seven,
            all: all,
            current: current,
            recent: Array(tasks.prefix(5)),
            recentInflow10s: recentInflow10s,
            taskSpeed: current?.speed,
            turnSpeed: turnSpeed,
            latestStepSpeed: latestStepSpeed,
            todaySpeed: globalSpeeds.today,
            sevenSpeed: globalSpeeds.seven,
            allSpeed: globalSpeeds.all,
            lastRequestAt: runtime.lastRequest,
            activeTurnRequests: runtime.activeTurnReqs,
            activity: pulse,
            days: days,
            firstDay: firstDay,
            turn: turn,
            nextChange: Date(timeIntervalSince1970: deadline),
            active: burst || !open.isEmpty
        )
    }

    /// 弹窗关闭时的轻量胶囊读路径：仅查顶栏所需的活跃状态、当前脉搏与额度窗口，大幅降低后台读库开销
    fileprivate static func loadCapsule(at now: Date, db: Database) throws -> BarSnapshot {
        try db.command("BEGIN DEFERRED")
        defer { try? db.command("ROLLBACK") }
        let cutoff = now.timeIntervalSince1970
        let hasActivity = try hasTable(db, name: "thread_activity")
        var next = Calendar(identifier: .gregorian)
        next.timeZone = TimeZone.autoupdatingCurrent
        var deadline = next.startOfDay(for: next.date(byAdding: .day, value: 1, to: now)!).timeIntervalSince1970
        var future = false
        try db.rows("SELECT MIN(ts) FROM requests WHERE ts>?", [.time(cutoff)]) { row in
            if let ts = number(row, 0) { future = true; deadline = min(deadline, ts) }
            return false
        }

        var burst = false
        var recentInflow10s = false
        var inflowRoots: [Candidate] = []
        try db.rows("""
            SELECT CASE WHEN COALESCE(n.is_internal, 0)=0 THEN r.thread_id ELSE r.session_id END AS owner,
                   MAX(CASE WHEN r.total_tokens>0 OR r.input_tokens>0 OR r.output_tokens>0 THEN r.ts END),
                   MIN(CASE WHEN r.ts>? THEN r.ts END)
            FROM requests r LEFT JOIN thread_titles n ON n.thread_id=r.thread_id
            WHERE r.ts>? AND r.ts<=? GROUP BY owner
            """, [.time(cutoff - 10), .time(cutoff - 15), .time(cutoff)]) { row in
            if let ts10 = number(row, 2) {
                recentInflow10s = true
                deadline = min(deadline, ts10 + 10.05)
            }
            let signal = sqlite3_column_double(row, 1)
            if signal > cutoff - 15, let root = string(row, 0) {
                burst = true
                deadline = min(deadline, signal + 15.05)
                inflowRoots.append(Candidate(root: root, signal: signal))
            }
            return true
        }

        let open = try activeRoots(db, cutoff: cutoff, hasActivity: hasActivity)
        for candidate in open { deadline = min(deadline, candidate.signal + activeWindow + 0.001) }
        let primaryRoot = open.first?.root ?? inflowRoots.max { $0.signal < $1.signal }?.root
        let pulse = try readActivity(db, root: primaryRoot, cutoff: cutoff, hasActivity: hasActivity)
        let quota = try readLimits(db, at: now)
        deadline = min(deadline, quota.nextChange.timeIntervalSince1970)

        var today = UsageTotals()
        // 仅当主额度窗口缺失时查询今日总 token，供顶栏兜底无障碍文案使用
        if !quota.windows.contains(where: \.isMain) {
            let todayKey = dayBounds(now).today
            let sql = future
                ? "SELECT COALESCE(SUM(total_tokens), 0), COUNT(*) FROM requests WHERE day=? AND ts<=?"
                : "SELECT total_tokens, requests FROM daily_usage WHERE day=?"
            let params: [Value] = future ? [.text(todayKey), .time(cutoff)] : [.text(todayKey)]
            try db.rows(sql, params) { row in
                today.total = sqlite3_column_int64(row, 0)
                today.requests = sqlite3_column_int64(row, 1)
                return false
            }
        }

        return BarSnapshot(
            now: now,
            quota: quota,
            today: today,
            seven: UsageTotals(),
            all: UsageTotals(),
            current: nil,
            recent: [],
            recentInflow10s: recentInflow10s,
            taskSpeed: nil,
            turnSpeed: nil,
            latestStepSpeed: nil,
            todaySpeed: nil,
            sevenSpeed: nil,
            allSpeed: nil,
            lastRequestAt: nil,
            activeTurnRequests: 0,
            activity: pulse,
            days: [:],
            firstDay: nil,
            turn: "有效输出 — · 首字 —",
            nextChange: Date(timeIntervalSince1970: deadline),
            active: burst || !open.isEmpty
        )
    }

    /// 优先取主线程（is_internal = 0）最近完成轮，避免后台子代理数据伪装成主任务完成轮
    private static func turnSummary(_ db: Database, root: String?, cutoff: Double, activeTurnRequests: Int = 0) throws -> String {
        guard let root else { return "有效输出 — · 首字 —" }
        var primaryText: String?
        try db.rows("""
            SELECT t.duration_seconds, t.first_token_ms,
              (SELECT SUM(r.output_tokens) FROM requests r WHERE r.thread_id=t.thread_id AND r.turn_id=t.turn_id AND r.ts<=?)
            FROM turns t LEFT JOIN thread_titles n ON n.thread_id=t.thread_id
            WHERE t.session_id=? AND COALESCE(n.is_internal, 0)=0 AND t.status='completed' AND t.ended<=?
              AND t.duration_seconds>0 ORDER BY t.ended DESC LIMIT 1
            """, [.time(cutoff), .text(root), .time(cutoff)]) { row in
                let rate = number(row, 2).map { String(format: "%.1f", $0 / sqlite3_column_double(row, 0)) } ?? "—"
                let first = number(row, 1).map { String(format: "%.2f s", $0 / 1000) } ?? "—"
                primaryText = "最近完成轮 \(rate) tok/s · 首字 \(first)"
                return false
            }
        if let primaryText { return primaryText }
        if activeTurnRequests > 0 {
            return "主轮进行中 · 已入账 \(activeTurnRequests) 次请求"
        }
        var fallbackText = "尚无已完成轮次 · 有效输出 — · 首字 —"
        try db.rows("""
            SELECT t.duration_seconds, t.first_token_ms,
              (SELECT SUM(r.output_tokens) FROM requests r WHERE r.thread_id=t.thread_id AND r.turn_id=t.turn_id AND r.ts<=?)
            FROM turns t WHERE t.session_id=? AND t.status='completed' AND t.ended<=?
              AND t.duration_seconds>0 ORDER BY t.ended DESC LIMIT 1
            """, [.time(cutoff), .text(root), .time(cutoff)]) { row in
                let rate = number(row, 2).map { String(format: "%.1f", $0 / sqlite3_column_double(row, 0)) } ?? "—"
                let first = number(row, 1).map { String(format: "%.2f s", $0 / 1000) } ?? "—"
                fallbackText = "子代理最近轮 \(rate) tok/s · 首字 \(first)"
                return false
            }
        return fallbackText
    }

    fileprivate static func details(_ db: Database, root: String) throws -> String {
        var models: [String] = []
        var main: Int64 = 0, child: Int64 = 0, review: Int64 = 0
        var estimate = 0.0, covered = 0
        let nowTs = Date.now.timeIntervalSince1970
        try db.rows("""
            SELECT CASE WHEN r.thread_id=r.session_id THEN 0 WHEN r.model='codex-auto-review' THEN 2 ELSE 1 END AS role,
                   COALESCE(r.model,e.inferred_model || '（推断）','未知'),SUM(r.total_tokens),
                   SUM(e.tier_nanos),COUNT(e.tier_nanos)
            FROM requests r LEFT JOIN request_estimates e ON e.request_key=r.request_key AND e.version='2026-12-06'
            WHERE r.session_id=? AND r.ts<=? GROUP BY 1,2 ORDER BY 3 DESC
            """, [.text(root), .time(nowTs)]) { row in
                let n = sqlite3_column_int64(row, 2)
                switch sqlite3_column_int(row, 0) { case 0: main += n; case 2: review += n; default: child += n }
                models.append("\(string(row, 1) ?? "未知") \(n.formatted())")
                estimate += sqlite3_column_double(row, 3) / 1e9
                covered += Int(sqlite3_column_int(row, 4))
                return true
            }
        var evidence: [String] = []
        try db.rows("""
            SELECT m.content_tokens,m.duration_ms FROM message_rates m
            JOIN (SELECT DISTINCT thread_id FROM requests WHERE session_id=?) owner USING(thread_id)
            ORDER BY m.ended_ms DESC LIMIT 1
            """, [.text(root)]) { row in
                let duration = sqlite3_column_double(row, 1) / 1000
                evidence.append(String(format: "最近消息项 %.1f 内容 tok/s · %.2f s", sqlite3_column_double(row, 0) / duration, duration))
                return false
            }
        try db.rows("""
            SELECT COALESCE(e.root_turn_id,CASE WHEN r.thread_id=r.session_id THEN r.turn_id END) AS root_turn,
                SUM(r.total_tokens),MAX(r.ts)
            FROM requests r LEFT JOIN request_estimates e ON e.request_key=r.request_key AND e.version='2026-12-06'
            WHERE r.session_id=? AND r.ts<=? GROUP BY root_turn ORDER BY MAX(r.ts) DESC LIMIT 3
            """, [.text(root), .time(nowTs)]) { row in
                let time = Date(timeIntervalSince1970: sqlite3_column_double(row, 2))
                let label = string(row, 0) == nil ? "未归属根轮次" : "根轮次 " + time.formatted(date: .abbreviated, time: .shortened)
                evidence.append(label + " · " + sqlite3_column_int64(row, 1).formatted() + " token")
                return true
            }
        let total = Double(max(1, main + child + review))
        func share(_ n: Int64) -> String { String(format: "%.1f%%", 100 * Double(n) / total) }
        let runtime = try readRootRuntime(db, root: root, cutoff: nowTs)
        let turn = try turnSummary(db, root: root, cutoff: nowTs, activeTurnRequests: runtime.activeTurnReqs)
        return (["主线程 \(share(main)) · 子代理/内部 \(share(child)) · 自动审查 \(share(review))", turn]
            + models + evidence + [covered > 0 ? String(format: "档位等效 $%.4f（%d 条有报价）", estimate, covered) : "档位等效暂无可估价请求"]).joined(separator: "\n")
    }

    static func export(to destination: URL) throws {
        guard destination.isFileURL, destination.pathExtension.lowercased() == "csv" else {
            throw ReadFailure(detail: "请选择扩展名为 .csv 的本地文件。")
        }
        var existing = stat()
        if lstat(destination.path, &existing) == 0 {
            guard (existing.st_mode & S_IFMT) == S_IFREG else {
                throw ReadFailure(detail: "请选择普通 CSV 文件。")
            }
            for suffix in ["", "-wal", "-shm"] {
                var protected = stat()
                if stat(dataURL.path + suffix, &protected) == 0,
                   protected.st_dev == existing.st_dev, protected.st_ino == existing.st_ino {
                    throw ReadFailure(detail: "目标文件属于统计数据库，请选择其他位置。")
                }
            }
        } else if errno != ENOENT {
            throw ReadFailure(detail: "无法检查所选文件。")
        }
        let data = try exportRows()
        try data.write(to: destination, options: .atomic)
    }

    private static func exportRows() throws -> Data {
        let db = try Database(url: dataURL)
        try db.configure()
        let formatter = ISO8601DateFormatter()
        formatter.timeZone = TimeZone.autoupdatingCurrent
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        var output = Data("""
            request_key,thread_id,session_id,turn_id,time_local,day,model,input_tokens,cached_input_tokens,cache_write_input_tokens,reasoning_tokens,output_tokens,total_tokens,estimated_usd,long_context,source_format\r\n
            """.utf8)
        try db.rows("""
            SELECT request_key, thread_id, session_id, turn_id, ts, day, model, input_tokens,
                   cached_input_tokens, cache_write_input_tokens, reasoning_tokens, output_tokens,
                   total_tokens, cost_nanos, long_context, source_format
            FROM requests ORDER BY ts DESC, rowid DESC
            """) { row in
            var values = (0..<16).map { string(row, Int32($0)) ?? "" }
            values[4] = formatter.string(from: Date(timeIntervalSince1970: sqlite3_column_double(row, 4)))
            if sqlite3_column_type(row, 13) != SQLITE_NULL {
                let nanos = sqlite3_column_int64(row, 13)
                values[13] = String(format: "%lld.%09lld", nanos / 1_000_000_000, nanos % 1_000_000_000)
            }
            let line = values.map { field in
                "\"" + field.replacingOccurrences(of: "\"", with: "\"\"") + "\""
            }.joined(separator: ",") + "\r\n"
            output.append(contentsOf: line.utf8)
            return true
        }
        return output
    }
}

actor SnapshotReader {
    private var db: Database?
    private var identity: UInt64?
    private var version: Int64?
    private var lastMode: SnapshotReadMode?
    private var validUntil = Date.distantPast
    private var lastTime = Date.distantPast
    let url: URL
    init(url: URL = MetricsReader.dataURL) { self.url = url }

    func read(at now: Date = Date(), force: Bool = false, mode: SnapshotReadMode = .full) throws -> BarSnapshot? {
        var info = stat()
        guard lstat(url.path, &info) == 0 else { db = nil; lastMode = nil; throw ReadFailure(detail: "统计库暂不可用") }
        if identity != UInt64(info.st_ino) || db == nil {
            let connection = try Database(url: url)
            try connection.configure()
            db = connection; identity = UInt64(info.st_ino); version = nil; lastMode = nil
        }
        guard let db else { throw ReadFailure(detail: "统计库暂不可用") }
        var observed: Int64 = -1
        try db.rows("PRAGMA data_version") { row in observed = sqlite3_column_int64(row, 0); return false }
        let clockReversed = now < lastTime
        lastTime = now
        let upgradingToFull = (mode == .full && lastMode != .full)
        guard force || observed != version || now >= validUntil || clockReversed || upgradingToFull else { return nil }
        let value = mode == .capsule
            ? try MetricsReader.loadCapsule(at: now, db: db)
            : try MetricsReader.load(at: now, db: db)
        version = observed; validUntil = value.nextChange; lastMode = mode
        return value
    }

    func detail(root: String) throws -> String {
        guard let db else { return "" }
        return try MetricsReader.details(db, root: root)
    }
}
