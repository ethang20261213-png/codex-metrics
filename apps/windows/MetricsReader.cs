using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading.Tasks;
using Microsoft.Data.Sqlite;

namespace CodexMetrics.Windows
{
    /// <summary>
    /// 只读 SQLite 账本读取器：支持轻量托盘胶囊读取与完整看板读取，
    /// 复用后台守护进程维护的 metrics.sqlite3 与 daily_speed_usage 物化表。
    /// </summary>
    public sealed class MetricsReader
    {
        public const double ActiveWindowSeconds = 90.0;

        public static string ResolveCodexHome()
        {
            var envHome = Environment.GetEnvironmentVariable("CODEX_HOME");
            if (!string.IsNullOrWhiteSpace(envHome))
            {
                return Path.GetFullPath(envHome.Trim());
            }
            return Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".codex"
            );
        }

        public static string ResolveMetricsDir() => Path.Combine(ResolveCodexHome(), "token-metrics");
        public static string ResolveDatabasePath() => Path.Combine(ResolveMetricsDir(), "metrics.sqlite3");
        public static string ResolveCliScriptPath() => Path.Combine(ResolveMetricsDir(), "codex-metrics");

        private static readonly Dictionary<string, string> ReasonTexts = new(StringComparer.Ordinal)
        {
            ["rate_limit_reached"] = "额度已用尽",
            ["workspace_owner_credits_depleted"] = "工作区所有者余额不足",
            ["workspace_member_credits_depleted"] = "工作区成员余额不足",
            ["workspace_owner_usage_limit_reached"] = "工作区所有者已达使用上限",
            ["workspace_member_usage_limit_reached"] = "工作区成员已达使用上限",
        };

        private static SqliteConnection OpenReadOnly(string dbPath)
        {
            var builder = new SqliteConnectionStringBuilder
            {
                DataSource = dbPath,
                Mode = SqliteOpenMode.ReadOnly,
                Cache = SqliteCacheMode.Shared,
                Pooling = false,
            };
            var conn = new SqliteConnection(builder.ToString());
            conn.Open();
            using var pragma = conn.CreateCommand();
            pragma.CommandText = "PRAGMA busy_timeout=500; PRAGMA query_only=ON;";
            pragma.ExecuteNonQuery();
            return conn;
        }

        private static bool TableExists(SqliteConnection conn, string tableName)
        {
            using var cmd = conn.CreateCommand();
            cmd.CommandText = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=$n LIMIT 1";
            cmd.Parameters.AddWithValue("$n", tableName);
            return cmd.ExecuteScalar() is not null;
        }

        /// <summary>轻量胶囊模式：仅查询额度与最近活跃脉搏，适合弹窗关闭时零负担更新系统托盘。</summary>
        public CapsuleSummary LoadCapsule()
        {
            var dbPath = ResolveDatabasePath();
            var now = DateTimeOffset.Now;
            if (!File.Exists(dbPath))
            {
                return new CapsuleSummary { Now = now };
            }

            using var conn = OpenReadOnly(dbPath);
            var quota = ReadQuota(conn, now);
            var (active, recent10s, pulse, _) = ReadActivityState(conn, now);
            var todayKey = now.ToLocalTime().ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
            long todayTokens = 0;

            if (TableExists(conn, "daily_usage"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = "SELECT COALESCE(total_tokens, 0) FROM daily_usage WHERE day=$d";
                cmd.Parameters.AddWithValue("$d", todayKey);
                var val = cmd.ExecuteScalar();
                if (val is long l) todayTokens = l;
            }

            return new CapsuleSummary
            {
                Now = now,
                Quota = quota,
                Active = active,
                RecentInflow10s = recent10s,
                Activity = pulse,
                TodayTokens = todayTokens,
            };
        }

        /// <summary>完整看板模式：加载额度、加权输出速率、各周期 Token、近 7 天趋势与最近任务。</summary>
        public BarSnapshot LoadFull()
        {
            var dbPath = ResolveDatabasePath();
            var now = DateTimeOffset.Now;
            if (!File.Exists(dbPath))
            {
                return new BarSnapshot { Now = now };
            }

            using var conn = OpenReadOnly(dbPath);
            var quota = ReadQuota(conn, now);
            var (active, recent10s, pulse, lastReqAt) = ReadActivityState(conn, now);

            var localNow = now.ToLocalTime();
            var todayKey = localNow.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
            var sevenStartKey = localNow.AddDays(-6).ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);

            var (today, seven, all, dailyTrend) = ReadUsageSummaries(conn, todayKey, sevenStartKey, localNow);
            var recentTasks = ReadRecentTasks(conn, limit: 5);
            var (todaySpeed, latestStepTps) = ReadSpeeds(conn, todayKey);

            return new BarSnapshot
            {
                Now = now,
                Quota = quota,
                Today = today,
                SevenDays = seven,
                AllTime = all,
                CurrentTask = recentTasks.FirstOrDefault(),
                RecentTasks = recentTasks,
                DailyTrend = dailyTrend,
                Active = active,
                RecentInflow10s = recent10s,
                Activity = pulse,
                LastRequestAt = lastReqAt,
                TodaySpeed = todaySpeed,
                LatestStepTps = latestStepTps,
            };
        }

        private static QuotaSnapshot ReadQuota(SqliteConnection conn, DateTimeOffset now)
        {
            var quota = new QuotaSnapshot();
            if (TableExists(conn, "quota_sync_state"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = """
                    SELECT last_success_at, last_error, ordinary_usage_allowed
                    FROM quota_sync_state WHERE singleton=1
                """;
                using var reader = cmd.ExecuteReader();
                if (reader.Read())
                {
                    if (!reader.IsDBNull(0))
                    {
                        quota.LastSuccess = FromUnix(reader.GetDouble(0));
                    }
                    if (!reader.IsDBNull(1))
                    {
                        quota.LastError = reader.GetString(1);
                    }
                    if (!reader.IsDBNull(2))
                    {
                        quota.OrdinaryUsageAllowed = reader.GetInt64(2) != 0;
                    }
                }
            }

            if (!TableExists(conn, "rate_limits_buckets"))
            {
                return quota;
            }

            using (var cmd = conn.CreateCommand())
            {
                cmd.CommandText = """
                    SELECT limit_id, slot, window_minutes, limit_name, remaining_percent, used_percent,
                           resets_at, plan_type, rate_limit_reached_type, spend_control_reached,
                           individual_limit_reached, source, observed_at, confirmed_at
                    FROM rate_limits_buckets
                    ORDER BY CASE WHEN limit_id='codex' THEN 0 ELSE 1 END, limit_id,
                             CASE slot WHEN 'primary' THEN 0 WHEN 'secondary' THEN 1 ELSE 2 END
                """;
                using var reader = cmd.ExecuteReader();
                while (reader.Read())
                {
                    var limitId = reader.GetString(0);
                    var slot = reader.GetString(1);
                    var windowMinutes = reader.GetInt32(2);
                    var limitName = reader.IsDBNull(3) ? limitId : reader.GetString(3);
                    var plan = reader.IsDBNull(7) ? null : reader.GetString(7);
                    var reachedType = reader.IsDBNull(8) ? null : reader.GetString(8);
                    var spendReached = !reader.IsDBNull(9) && reader.GetInt64(9) != 0;
                    var indivReached = !reader.IsDBNull(10) && reader.GetInt64(10) != 0;
                    var source = reader.GetString(11);
                    var observed = FromUnix(reader.GetDouble(12));
                    DateTimeOffset? confirmed = reader.IsDBNull(13) ? null : FromUnix(reader.GetDouble(13));
                    DateTimeOffset? reset = reader.IsDBNull(6) ? null : FromUnix(reader.GetDouble(6));

                    if (limitId == "codex" && !string.IsNullOrWhiteSpace(plan))
                    {
                        quota.Plan = plan.ToUpperInvariant();
                    }

                    if (limitId == "codex")
                    {
                        if (!string.IsNullOrWhiteSpace(reachedType))
                        {
                            quota.Restrictions.Add(ReasonTexts.GetValueOrDefault(reachedType, "额度已受限"));
                            quota.LastRestriction = confirmed ?? observed;
                        }
                        if (spendReached || indivReached)
                        {
                            quota.Restrictions.Add("消费额度受限");
                            quota.LastRestriction = confirmed ?? observed;
                        }
                    }

                    if (slot == "meta" || reader.IsDBNull(4) || reader.IsDBNull(5))
                    {
                        continue;
                    }
                    if (reset is not null && reset.Value <= now)
                    {
                        continue;
                    }

                    quota.Windows.Add(new LimitWindow
                    {
                        LimitId = limitId,
                        Name = limitName,
                        Slot = slot,
                        IsLive = string.Equals(source, "live", StringComparison.OrdinalIgnoreCase),
                        Observed = observed,
                        Confirmed = confirmed,
                        Minutes = windowMinutes,
                        Remaining = reader.GetInt32(4),
                        Used = reader.GetDouble(5),
                        Reset = reset,
                    });
                }
            }

            return quota;
        }

        private static (bool Active, bool Recent10s, ActivityPulse? Pulse, DateTimeOffset? LastReqAt) ReadActivityState(
            SqliteConnection conn, DateTimeOffset now)
        {
            var nowUnix = now.ToUnixTimeMilliseconds() / 1000.0;
            bool active = false;
            bool recent10s = false;
            ActivityPulse? pulse = null;
            DateTimeOffset? lastReqAt = null;

            if (TableExists(conn, "requests"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = "SELECT MAX(ts) FROM requests";
                var val = cmd.ExecuteScalar();
                if (val is double ts && ts > 0)
                {
                    lastReqAt = FromUnix(ts);
                    if (nowUnix - ts <= 10.0 && nowUnix - ts >= -2.0)
                    {
                        recent10s = true;
                        active = true;
                    }
                    else if (nowUnix - ts <= ActiveWindowSeconds)
                    {
                        active = true;
                    }
                }
            }

            if (TableExists(conn, "thread_activity"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = """
                    SELECT phase, last_event_ts
                    FROM thread_activity
                    WHERE last_event_ts >= $cutoff AND last_event_ts <= $future
                    ORDER BY last_event_ts DESC LIMIT 1
                """;
                cmd.Parameters.AddWithValue("$cutoff", nowUnix - ActiveWindowSeconds);
                cmd.Parameters.AddWithValue("$future", nowUnix + 5.0);
                using var reader = cmd.ExecuteReader();
                if (reader.Read())
                {
                    pulse = new ActivityPulse
                    {
                        Phase = reader.IsDBNull(0) ? "active" : reader.GetString(0),
                        LastEventAt = FromUnix(reader.GetDouble(1)),
                    };
                    active = true;
                }
            }

            if (!active && TableExists(conn, "files"))
            {
                using var cmd = conn.CreateCommand();
                var cutoffNs = (long)((nowUnix - ActiveWindowSeconds) * 1_000_000_000.0);
                cmd.CommandText = "SELECT 1 FROM files WHERE modified >= $cut LIMIT 1";
                cmd.Parameters.AddWithValue("$cut", cutoffNs);
                if (cmd.ExecuteScalar() is not null)
                {
                    active = true;
                }
            }

            return (active, recent10s, pulse, lastReqAt);
        }

        private static (UsageTotals Today, UsageTotals Seven, UsageTotals All, List<DayTotal> Trend) ReadUsageSummaries(
            SqliteConnection conn, string todayKey, string sevenStartKey, DateTimeOffset localNow)
        {
            var today = new UsageTotals();
            var seven = new UsageTotals();
            var all = new UsageTotals();
            var byDay = new Dictionary<string, long>(StringComparer.Ordinal);

            if (TableExists(conn, "daily_usage"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = """
                    SELECT day, COALESCE(input_tokens,0), COALESCE(cached_input_tokens,0),
                           COALESCE(reasoning_tokens,0), COALESCE(output_tokens,0),
                           COALESCE(total_tokens,0), COALESCE(requests,0),
                           COALESCE(unpriced,0), COALESCE(cost_nanos,0)
                    FROM daily_usage
                """;
                using var reader = cmd.ExecuteReader();
                while (reader.Read())
                {
                    var day = reader.GetString(0);
                    var row = new UsageTotals
                    {
                        Input = reader.GetInt64(1),
                        Cached = reader.GetInt64(2),
                        Reasoning = reader.GetInt64(3),
                        Output = reader.GetInt64(4),
                        Total = reader.GetInt64(5),
                        Requests = reader.GetInt64(6),
                        Unpriced = reader.GetInt64(7),
                        Usd = reader.GetInt64(8) / 1_000_000_000.0,
                    };
                    Accumulate(all, row);
                    if (string.CompareOrdinal(day, sevenStartKey) >= 0 && string.CompareOrdinal(day, todayKey) <= 0)
                    {
                        Accumulate(seven, row);
                        byDay[day] = row.Total;
                    }
                    if (day == todayKey)
                    {
                        Accumulate(today, row);
                    }
                }
            }
            else if (TableExists(conn, "requests"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = """
                    SELECT day, SUM(input_tokens), SUM(cached_input_tokens),
                           SUM(reasoning_tokens), SUM(output_tokens),
                           SUM(total_tokens), COUNT(*),
                           COUNT(*) - COUNT(cost_nanos), COALESCE(SUM(cost_nanos), 0)
                    FROM requests GROUP BY day
                """;
                using var reader = cmd.ExecuteReader();
                while (reader.Read())
                {
                    var day = reader.GetString(0);
                    var row = new UsageTotals
                    {
                        Input = reader.GetInt64(1),
                        Cached = reader.GetInt64(2),
                        Reasoning = reader.GetInt64(3),
                        Output = reader.GetInt64(4),
                        Total = reader.GetInt64(5),
                        Requests = reader.GetInt64(6),
                        Unpriced = reader.GetInt64(7),
                        Usd = reader.GetInt64(8) / 1_000_000_000.0,
                    };
                    Accumulate(all, row);
                    if (string.CompareOrdinal(day, sevenStartKey) >= 0 && string.CompareOrdinal(day, todayKey) <= 0)
                    {
                        Accumulate(seven, row);
                        byDay[day] = row.Total;
                    }
                    if (day == todayKey)
                    {
                        Accumulate(today, row);
                    }
                }
            }

            var trend = new List<DayTotal>(7);
            for (int offset = 6; offset >= 0; offset--)
            {
                var d = localNow.AddDays(-offset);
                var key = d.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
                trend.Add(new DayTotal
                {
                    Day = d.ToString("M/d", CultureInfo.InvariantCulture),
                    TotalTokens = byDay.GetValueOrDefault(key, 0),
                });
            }

            return (today, seven, all, trend);
        }

        private static List<TaskUsage> ReadRecentTasks(SqliteConnection conn, int limit)
        {
            var list = new List<TaskUsage>();
            if (!TableExists(conn, "requests"))
            {
                return list;
            }

            var hasTitles = TableExists(conn, "thread_titles");
            using var cmd = conn.CreateCommand();
            cmd.CommandText = hasTitles
                ? """
                    SELECT r.session_id,
                           COALESCE(NULLIF(TRIM(tt.title), ''), substr(r.session_id, 1, 8)) AS label,
                           MAX(r.ts) AS last_ts,
                           SUM(r.input_tokens), SUM(r.cached_input_tokens),
                           SUM(r.reasoning_tokens), SUM(r.output_tokens),
                           SUM(r.total_tokens), COUNT(*),
                           COUNT(*) - COUNT(r.cost_nanos), COALESCE(SUM(r.cost_nanos), 0)
                    FROM requests r
                    LEFT JOIN thread_titles tt ON tt.thread_id = r.session_id
                    WHERE COALESCE(tt.is_internal, 0) = 0
                    GROUP BY r.session_id
                    ORDER BY last_ts DESC
                    LIMIT $lim
                  """
                : """
                    SELECT r.session_id, substr(r.session_id, 1, 8) AS label,
                           MAX(r.ts) AS last_ts,
                           SUM(r.input_tokens), SUM(r.cached_input_tokens),
                           SUM(r.reasoning_tokens), SUM(r.output_tokens),
                           SUM(r.total_tokens), COUNT(*),
                           COUNT(*) - COUNT(r.cost_nanos), COALESCE(SUM(r.cost_nanos), 0)
                    FROM requests r
                    GROUP BY r.session_id
                    ORDER BY last_ts DESC
                    LIMIT $lim
                  """;
            cmd.Parameters.AddWithValue("$lim", limit);
            using var reader = cmd.ExecuteReader();
            while (reader.Read())
            {
                list.Add(new TaskUsage
                {
                    Id = reader.GetString(0),
                    Title = reader.GetString(1),
                    LastAt = FromUnix(reader.GetDouble(2)),
                    Usage = new UsageTotals
                    {
                        Input = reader.GetInt64(3),
                        Cached = reader.GetInt64(4),
                        Reasoning = reader.GetInt64(5),
                        Output = reader.GetInt64(6),
                        Total = reader.GetInt64(7),
                        Requests = reader.GetInt64(8),
                        Unpriced = reader.GetInt64(9),
                        Usd = reader.GetInt64(10) / 1_000_000_000.0,
                    },
                });
            }
            return list;
        }

        private static (WeightedSpeed? TodaySpeed, double? LatestStepTps) ReadSpeeds(
            SqliteConnection conn, string todayKey)
        {
            WeightedSpeed? todaySpeed = null;
            double? latestStepTps = null;

            // 优先使用物化日速表（亚毫秒读），老库则平滑降级到 request_timings
            if (TableExists(conn, "daily_speed_usage"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = """
                    SELECT COALESCE(output_tokens,0), COALESCE(stream_ms,0), COALESCE(samples,0)
                    FROM daily_speed_usage WHERE day=$d
                """;
                cmd.Parameters.AddWithValue("$d", todayKey);
                using var reader = cmd.ExecuteReader();
                if (reader.Read())
                {
                    var outTok = reader.GetInt64(0);
                    var ms = reader.GetInt64(1);
                    var samples = reader.GetInt32(2);
                    if (ms > 0 && samples > 0)
                    {
                        var sec = ms / 1000.0;
                        todaySpeed = new WeightedSpeed
                        {
                            Tps = outTok / sec,
                            Samples = samples,
                            OutputTokens = outTok,
                            StreamSeconds = sec,
                            Source = "stream",
                        };
                    }
                }
            }

            if (TableExists(conn, "request_timings"))
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = """
                    SELECT output_tokens, stream_ms
                    FROM request_timings
                    WHERE stream_ms > 0 AND output_tokens >= 10
                    ORDER BY ts DESC LIMIT 1
                """;
                using var reader = cmd.ExecuteReader();
                if (reader.Read())
                {
                    var outTok = reader.GetInt64(0);
                    var ms = reader.GetInt64(1);
                    if (ms > 0)
                    {
                        latestStepTps = outTok * 1000.0 / ms;
                    }
                }
            }

            return (todaySpeed, latestStepTps);
        }

        private static void Accumulate(UsageTotals target, UsageTotals add)
        {
            target.Input += add.Input;
            target.Cached += add.Cached;
            target.Reasoning += add.Reasoning;
            target.Output += add.Output;
            target.Total += add.Total;
            target.Requests += add.Requests;
            target.Unpriced += add.Unpriced;
            target.Usd += add.Usd;
        }

        private static DateTimeOffset FromUnix(double unixSeconds)
        {
            var clamped = Math.Clamp(unixSeconds, 0, 253402300799.0);
            return DateTimeOffset.FromUnixTimeMilliseconds((long)Math.Round(clamped * 1000.0));
        }

        /// <summary>无黑框后台调用 Python codex-metrics CLI（如触发实时额度刷新或拉起守护进程）。</summary>
        public static async Task<bool> RunCliAsync(params string[] args)
        {
            var scriptPath = ResolveCliScriptPath();
            if (!File.Exists(scriptPath))
            {
                return false;
            }
            var pythonExe = FindPythonExecutable();
            if (pythonExe is null)
            {
                return false;
            }

            var psi = new ProcessStartInfo
            {
                FileName = pythonExe,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
            };
            psi.ArgumentList.Add(scriptPath);
            foreach (var a in args)
            {
                psi.ArgumentList.Add(a);
            }

            try
            {
                using var proc = Process.Start(psi);
                if (proc is null) return false;
                await proc.WaitForExitAsync().ConfigureAwait(false);
                return proc.ExitCode == 0;
            }
            catch
            {
                return false;
            }
        }

        /// <summary>若后台采集守护进程尚未启动，则静默无黑框拉起（daemon.lock 保证全局单实例）。</summary>
        public static void EnsureDaemonStarted()
        {
            var scriptPath = ResolveCliScriptPath();
            if (!File.Exists(scriptPath)) return;
            var pythonExe = FindPythonExecutable(preferWindowless: true);
            if (pythonExe is null) return;

            var psi = new ProcessStartInfo
            {
                FileName = pythonExe,
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            psi.ArgumentList.Add(scriptPath);
            psi.ArgumentList.Add("daemon");
            try
            {
                Process.Start(psi);
            }
            catch
            {
                // 启动失败不阻塞托盘 UI
            }
        }

        private static string? FindPythonExecutable(bool preferWindowless = false)
        {
            var envPy = Environment.GetEnvironmentVariable("CODEX_METRICS_PYTHON");
            if (!string.IsNullOrWhiteSpace(envPy) && File.Exists(envPy))
            {
                return envPy;
            }

            var names = preferWindowless
                ? new[] { "pythonw.exe", "python.exe", "pyw.exe", "py.exe" }
                : new[] { "python.exe", "py.exe" };
            var pathVar = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (var name in names)
            {
                foreach (var dir in pathVar.Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries))
                {
                    var candidate = Path.Combine(dir.Trim(), name);
                    if (File.Exists(candidate))
                    {
                        return candidate;
                    }
                }
            }
            return null;
        }
    }
}
