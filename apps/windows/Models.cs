using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;

namespace CodexMetrics.Windows
{
    /// <summary>用量汇总统计结构（与 SQLite 账本字段对齐）。</summary>
    public sealed class UsageTotals
    {
        public long Input { get; set; }
        public long Cached { get; set; }
        public long Reasoning { get; set; }
        public long Output { get; set; }
        public long Total { get; set; }
        public long Requests { get; set; }
        public long Unpriced { get; set; }
        public double Usd { get; set; }

        public string CacheHitText =>
            Input > 0
                ? string.Format(CultureInfo.InvariantCulture, "{0:0.0}%", 100.0 * Cached / Input)
                : "—";
    }

    /// <summary>单个额度窗口（主/副窗口或附加额度桶）。</summary>
    public sealed class LimitWindow
    {
        public const double FreshThresholdSeconds = 240.0;

        public string LimitId { get; init; } = "codex";
        public string Name { get; init; } = "";
        public string Slot { get; init; } = "primary";
        public bool IsLive { get; init; }
        public DateTimeOffset Observed { get; init; }
        public DateTimeOffset? Confirmed { get; init; }
        public int Minutes { get; init; }
        public int Remaining { get; init; }
        public double Used { get; init; }
        public DateTimeOffset? Reset { get; init; }

        public bool IsMain => string.Equals(LimitId, "codex", StringComparison.OrdinalIgnoreCase);

        public string SpanTitle => Minutes switch
        {
            300 => "5 小时",
            10080 => "7 天",
            -1 => "主窗口",
            -2 => "副窗口",
            > 0 when Minutes % 1440 == 0 => $"{Minutes / 1440} 天",
            > 0 when Minutes % 60 == 0 => $"{Minutes / 60} 小时",
            _ => $"{Minutes} 分钟",
        };
    }

    /// <summary>额度同步快照与受限原因聚合。</summary>
    public sealed class QuotaSnapshot
    {
        public string? Plan { get; set; }
        public List<LimitWindow> Windows { get; } = new();
        public DateTimeOffset? LastSuccess { get; set; }
        public string? LastError { get; set; }
        public bool QueryFailed => !string.IsNullOrWhiteSpace(LastError);
        public bool? OrdinaryUsageAllowed { get; set; }
        public List<string> Restrictions { get; } = new();
        public DateTimeOffset? LastRestriction { get; set; }

        public string? RestrictionText
        {
            get
            {
                var list = new List<string>(Restrictions);
                if (OrdinaryUsageAllowed == false)
                {
                    list.Insert(0, "普通用量已停用");
                }
                return list.Count == 0 ? null : string.Join(" · ", list);
            }
        }

        public bool RecentlySynced(DateTimeOffset now)
        {
            if (QueryFailed || LastSuccess is null)
            {
                return false;
            }
            var delta = (now - LastSuccess.Value).TotalSeconds;
            return delta >= 0 && delta <= LimitWindow.FreshThresholdSeconds;
        }

        public DateTimeOffset? LiveStamp(LimitWindow window, DateTimeOffset now, bool available)
        {
            if (!available || !RecentlySynced(now) || !window.IsLive || window.Observed > now || window.Confirmed is null)
            {
                return null;
            }
            var age = (now - window.Confirmed.Value).TotalSeconds;
            if (age < 0 || age > LimitWindow.FreshThresholdSeconds)
            {
                return null;
            }
            if (window.Reset is not null && window.Reset.Value <= now)
            {
                return null;
            }
            return window.Confirmed;
        }

        public string TitleFor(LimitWindow window)
        {
            var sameDuration = Windows.Any(w =>
                w.LimitId == window.LimitId && w.Slot != window.Slot && w.Minutes == window.Minutes);
            var slotPrefix = sameDuration ? (window.Slot == "primary" ? "主窗口 · " : "副窗口 · ") : "";
            var bucketPrefix = window.IsMain ? "" : $"{window.Name} · ";
            return $"{bucketPrefix}{slotPrefix}{window.SpanTitle}额度";
        }
    }

    /// <summary>有效样本加权输出速率。</summary>
    public sealed class WeightedSpeed
    {
        public double Tps { get; init; }
        public int Samples { get; init; }
        public long OutputTokens { get; init; }
        public double StreamSeconds { get; init; }
        public string Source { get; init; } = "stream";
    }

    /// <summary>最近任务汇总项。</summary>
    public sealed class TaskUsage
    {
        public string Id { get; init; } = "";
        public string Title { get; init; } = "未命名任务";
        public DateTimeOffset LastAt { get; init; }
        public UsageTotals Usage { get; init; } = new();
    }

    /// <summary>最近 7 天每日汇总项。</summary>
    public sealed class DayTotal
    {
        public string Day { get; init; } = "";
        public long TotalTokens { get; init; }
    }

    /// <summary>线程细粒度实时活动阶段。</summary>
    public sealed class ActivityPulse
    {
        public string Phase { get; init; } = "active";
        public DateTimeOffset LastEventAt { get; init; }

        public string PhaseLabel => Phase switch
        {
            "reasoning" => "深度推理中",
            "tool" => "调用工具中",
            "command" => "执行命令中",
            "file_edit" => "编辑文件中",
            "message" => "输出回复中",
            "thinking" => "思考准备中",
            "usage_recorded" => "刚刚入账",
            _ => "任务进行中",
        };
    }

    /// <summary>轻量托盘胶囊摘要（弹窗关闭时零全表扫快速更新图标）。</summary>
    public sealed class CapsuleSummary
    {
        public DateTimeOffset Now { get; init; } = DateTimeOffset.Now;
        public QuotaSnapshot Quota { get; init; } = new();
        public bool Active { get; init; }
        public bool RecentInflow10s { get; init; }
        public ActivityPulse? Activity { get; init; }
        public long TodayTokens { get; init; }

        public (string BadgeText, bool IsWarning, bool IsActive, string Tooltip) BuildDisplay(bool dbFailed)
        {
            var available = !dbFailed;
            var main = Quota.Windows.Where(w => w.IsMain).ToList();
            var liveMain = main.Where(w => Quota.LiveStamp(w, Now, available) is not null).ToList();
            var candidates = liveMain.Count > 0 ? liveMain : main;
            var primary = candidates.Where(w => w.Used >= 80).OrderByDescending(w => w.Used).FirstOrDefault()
                          ?? candidates.FirstOrDefault();

            string phase;
            if (dbFailed)
            {
                phase = "数据暂不可用";
            }
            else if (Active)
            {
                phase = RecentInflow10s ? "刚刚入账" : (Activity?.PhaseLabel ?? "任务进行中");
            }
            else
            {
                phase = "当前空闲";
            }

            if (Quota.RestrictionText is not null)
            {
                return ("限", true, !dbFailed && Active, $"Codex 用量 · {phase}\n受限：{Quota.RestrictionText}");
            }

            if (primary is not null)
            {
                var isLive = Quota.LiveStamp(primary, Now, available) is not null;
                var warn = !dbFailed && primary.Used >= 80;
                var syncTag = isLive ? "实时" : "快照";
                return (
                    $"{primary.Remaining}",
                    warn,
                    !dbFailed && Active,
                    $"Codex 用量 · {phase}\n{Quota.TitleFor(primary)}剩余 {primary.Remaining}% ({syncTag})"
                );
            }

            var errLabel = (dbFailed || Quota.QueryFailed) ? "!" : "--";
            var tip = $"Codex 用量 · {phase}\n今日 Token：{MetricsFormat.Tokens(TodayTokens)}";
            return (errLabel, dbFailed || Quota.QueryFailed, !dbFailed && Active, tip);
        }
    }

    /// <summary>弹窗完整看板快照。</summary>
    public sealed class BarSnapshot
    {
        public DateTimeOffset Now { get; init; } = DateTimeOffset.Now;
        public QuotaSnapshot Quota { get; init; } = new();
        public UsageTotals Today { get; init; } = new();
        public UsageTotals SevenDays { get; init; } = new();
        public UsageTotals AllTime { get; init; } = new();
        public TaskUsage? CurrentTask { get; init; }
        public List<TaskUsage> RecentTasks { get; init; } = new();
        public List<DayTotal> DailyTrend { get; init; } = new();
        public bool Active { get; init; }
        public bool RecentInflow10s { get; init; }
        public ActivityPulse? Activity { get; init; }
        public DateTimeOffset? LastRequestAt { get; init; }
        public WeightedSpeed? TodaySpeed { get; init; }
        public double? LatestStepTps { get; init; }
    }

    /// <summary>跨平台一致的数值、速率与相对时间格式化器。</summary>
    public static class MetricsFormat
    {
        public static string Tokens(long value)
        {
            double mag = value;
            if (mag >= 1e9) return string.Format(CultureInfo.InvariantCulture, "{0:0.00}B", mag / 1e9);
            if (mag >= 1e6) return string.Format(CultureInfo.InvariantCulture, "{0:0.00}M", mag / 1e6);
            if (mag >= 1e3) return string.Format(CultureInfo.InvariantCulture, "{0:0.00}K", mag / 1e3);
            return value.ToString(CultureInfo.InvariantCulture);
        }

        public static string Speed(double tps)
        {
            return tps >= 99.95
                ? string.Format(CultureInfo.InvariantCulture, "{0:0}", Math.Round(tps))
                : string.Format(CultureInfo.InvariantCulture, "{0:0.0}", tps);
        }

        public static string Ago(DateTimeOffset date, DateTimeOffset now)
        {
            var sec = Math.Max(0, (int)(now - date).TotalSeconds);
            if (sec < 2) return "刚刚";
            if (sec < 60) return $"{sec} 秒前";
            var m = sec / 60;
            var s = sec % 60;
            return s == 0 ? $"{m} 分钟前" : $"{m} 分 {s} 秒前";
        }

        public static string ResetText(DateTimeOffset? deadline, DateTimeOffset now)
        {
            if (deadline is null) return "重置时间未提供";
            var rem = Math.Max(0, (deadline.Value - now).TotalSeconds);
            string rel;
            if (rem >= 86400) rel = $"{(int)(rem / 86400)} 天后";
            else if (rem >= 3600) rel = $"{(int)(rem / 3600)} 小时后";
            else if (rem >= 60) rel = $"{(int)(rem / 60)} 分钟后";
            else if (rem > 0) rel = "1 分钟内";
            else rel = "等待更新";
            return $"重置 {rel} ({deadline.Value.ToLocalTime():M月d日 HH:mm})";
        }

        public static string ElapsedRatioHint(LimitWindow window, DateTimeOffset now)
        {
            if (window.Reset is null || window.Minutes <= 0)
            {
                return $"已用 {window.Used:0.0}%";
            }
            var totalSec = window.Minutes * 60.0;
            var remSec = Math.Max(0, (window.Reset.Value - now).TotalSeconds);
            var elapsedPct = Math.Clamp((1.0 - remSec / totalSec) * 100.0, 0.0, 100.0);
            var pace = window.Used > elapsedPct + 1.0 ? "快于线性节奏" : "慢于或接近线性节奏";
            return string.Format(CultureInfo.InvariantCulture, "已用 {0:0.0}% · 时间已过 {1:0.1}% · {2}", window.Used, elapsedPct, pace);
        }
    }
}
