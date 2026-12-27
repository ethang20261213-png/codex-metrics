using System;
using System.Linq;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using Forms = System.Windows.Forms;

namespace CodexMetrics.Windows
{
    /// <summary>Windows 托盘圆角悬浮看板：打开时全量读库，失焦自动收起并停用时钟。</summary>
    public partial class MainWindow : Window
    {
        private readonly MetricsReader _reader;
        private readonly Func<Task> _forceRefreshCallback;
        private readonly DispatcherTimer _clockTimer;
        private BarSnapshot? _snapshot;
        private DateTimeOffset? _lastCheckedAt;
        private bool _isRefreshing;

        public MainWindow(MetricsReader reader, Func<Task> forceRefreshCallback)
        {
            InitializeComponent();
            _reader = reader;
            _forceRefreshCallback = forceRefreshCallback;
            _clockTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
            _clockTimer.Tick += (_, _) => UpdateHeaderStatus();
        }

        /// <summary>将悬浮窗贴合系统工作区右下角展示并加载最新数据。</summary>
        public void ShowNearTray()
        {
            ReloadFromDisk();
            Show();
            UpdateLayout();
            var workArea = Forms.Screen.PrimaryScreen?.WorkingArea ?? new System.Drawing.Rectangle(0, 0, 1280, 720);
            var source = PresentationSource.FromVisual(this);
            double dpiX = source?.CompositionTarget?.TransformFromDevice.M11 ?? 1.0;
            double dpiY = source?.CompositionTarget?.TransformFromDevice.M22 ?? 1.0;
            double right = workArea.Right * dpiX;
            double bottom = workArea.Bottom * dpiY;
            Left = Math.Max(8, right - ActualWidth - 4);
            Top = Math.Max(8, bottom - ActualHeight - 4);
            Activate();
        }

        public void ReloadFromDisk()
        {
            try
            {
                _snapshot = _reader.LoadFull();
                _lastCheckedAt = DateTimeOffset.Now;
                RenderSnapshot(_snapshot);
                if (_snapshot.Active && IsVisible)
                {
                    if (!_clockTimer.IsEnabled) _clockTimer.Start();
                }
                else
                {
                    _clockTimer.Stop();
                }
            }
            catch (Exception)
            {
                StatusDot.Fill = BrushFromHex("#EA580C");
                StatusText.Text = "读取本地账本失败 · 请确认后台已启动";
                _clockTimer.Stop();
            }
        }

        private void RenderSnapshot(BarSnapshot snap)
        {
            // 1. 套餐徽章与头部状态
            if (!string.IsNullOrWhiteSpace(snap.Quota.Plan))
            {
                PlanText.Text = snap.Quota.Plan;
                PlanBadge.Visibility = Visibility.Visible;
            }
            else
            {
                PlanBadge.Visibility = Visibility.Collapsed;
            }
            UpdateHeaderStatus();

            // 2. 加权输出速率
            if (snap.TodaySpeed is not null)
            {
                SpeedValueText.Text = MetricsFormat.Speed(snap.TodaySpeed.Tps);
                SpeedMetaLeft.Text = $"今日有效样本 {snap.TodaySpeed.Samples} 步 · 输出 {MetricsFormat.Tokens(snap.TodaySpeed.OutputTokens)}";
            }
            else
            {
                SpeedValueText.Text = "—";
                SpeedMetaLeft.Text = "今日暂无有效流式样本";
            }
            SpeedMetaRight.Text = snap.LatestStepTps is double step
                ? $"最近一步 {MetricsFormat.Speed(step)}/s"
                : "";

            // 3. 额度告警与窗口进度条
            if (!string.IsNullOrWhiteSpace(snap.Quota.RestrictionText))
            {
                QuotaAlertText.Text = $"使用受限 · {snap.Quota.RestrictionText}";
                QuotaAlertText.Visibility = Visibility.Visible;
            }
            else if (snap.Quota.QueryFailed)
            {
                QuotaAlertText.Text = $"{snap.Quota.LastError} · 等待重新同步";
                QuotaAlertText.Visibility = Visibility.Visible;
            }
            else
            {
                QuotaAlertText.Visibility = Visibility.Collapsed;
            }

            QuotaWindowsPanel.Children.Clear();
            if (snap.Quota.Windows.Count == 0)
            {
                QuotaWindowsPanel.Children.Add(new TextBlock
                {
                    Text = "暂无可用额度数据，点击右上角刷新或运行 Codex 后自动同步",
                    FontSize = 11.5,
                    Foreground = BrushFromHex("#6B7280"),
                    TextWrapping = TextWrapping.Wrap,
                });
            }
            else
            {
                foreach (var w in snap.Quota.Windows)
                {
                    QuotaWindowsPanel.Children.Add(BuildQuotaWindowCard(snap, w));
                }
            }

            // 4. 四联统计指标
            MetricCurrent.Text = MetricsFormat.Tokens(snap.CurrentTask?.Usage.Total ?? 0);
            MetricToday.Text = MetricsFormat.Tokens(snap.Today.Total);
            MetricSeven.Text = MetricsFormat.Tokens(snap.SevenDays.Total);
            MetricAll.Text = MetricsFormat.Tokens(snap.AllTime.Total);

            // 5. 近 7 天每日趋势条
            TrendPanel.Children.Clear();
            long maxDay = Math.Max(1, snap.DailyTrend.Select(d => d.TotalTokens).DefaultIfEmpty(0).Max());
            foreach (var d in snap.DailyTrend)
            {
                var row = new Grid { Margin = new Thickness(0, 2, 0, 2) };
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(36) });
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(56) });

                var dayLbl = new TextBlock { Text = d.Day, FontSize = 10.5, Foreground = BrushFromHex("#6B7280"), VerticalAlignment = VerticalAlignment.Center };
                Grid.SetColumn(dayLbl, 0);

                var track = new Border { Height = 6, CornerRadius = new CornerRadius(3), Background = BrushFromHex("#EEF2F7"), Margin = new Thickness(4, 0, 8, 0), VerticalAlignment = VerticalAlignment.Center };
                var ratio = Math.Clamp((double)d.TotalTokens / maxDay, 0.0, 1.0);
                track.Child = new Border
                {
                    Height = 6,
                    CornerRadius = new CornerRadius(3),
                    Background = BrushFromHex("#0A84FF"),
                    HorizontalAlignment = HorizontalAlignment.Left,
                    Width = Math.Max(d.TotalTokens > 0 ? 4 : 0, 200 * ratio),
                };
                Grid.SetColumn(track, 1);

                var valLbl = new TextBlock
                {
                    Text = MetricsFormat.Tokens(d.TotalTokens),
                    FontSize = 10.5,
                    Foreground = BrushFromHex("#374151"),
                    HorizontalAlignment = HorizontalAlignment.Right,
                    VerticalAlignment = VerticalAlignment.Center,
                };
                Grid.SetColumn(valLbl, 2);

                row.Children.Add(dayLbl);
                row.Children.Add(track);
                row.Children.Add(valLbl);
                TrendPanel.Children.Add(row);
            }

            // 6. 最近任务列表
            TasksPanel.Children.Clear();
            if (snap.RecentTasks.Count == 0)
            {
                TasksPanel.Children.Add(new TextBlock
                {
                    Text = "暂无任务记录",
                    FontSize = 11.5,
                    Foreground = BrushFromHex("#6B7280"),
                });
            }
            else
            {
                long maxTask = Math.Max(1, snap.RecentTasks.Max(t => t.Usage.Total));
                foreach (var task in snap.RecentTasks)
                {
                    var sp = new StackPanel { Margin = new Thickness(0, 3, 0, 5) };
                    var top = new Grid();
                    top.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
                    top.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });

                    var title = new TextBlock
                    {
                        Text = task.Title,
                        FontSize = 12,
                        FontWeight = FontWeights.Medium,
                        Foreground = BrushFromHex("#111827"),
                        TextTrimming = TextTrimming.CharacterEllipsis,
                        Margin = new Thickness(0, 0, 8, 0),
                    };
                    var total = new TextBlock
                    {
                        Text = MetricsFormat.Tokens(task.Usage.Total),
                        FontSize = 12,
                        FontWeight = FontWeights.SemiBold,
                        Foreground = BrushFromHex("#0261C9"),
                    };
                    Grid.SetColumn(title, 0);
                    Grid.SetColumn(total, 1);
                    top.Children.Add(title);
                    top.Children.Add(total);

                    var timeLbl = new TextBlock
                    {
                        Text = task.LastAt.ToLocalTime().ToString("MM-dd HH:mm"),
                        FontSize = 10,
                        Foreground = BrushFromHex("#9CA3AF"),
                        Margin = new Thickness(0, 1, 0, 3),
                    };

                    var barTrack = new Border { Height = 3, CornerRadius = new CornerRadius(1.5), Background = BrushFromHex("#EEF2F7") };
                    barTrack.Child = new Border
                    {
                        Height = 3,
                        CornerRadius = new CornerRadius(1.5),
                        Background = BrushFromHex("#0A84FF"),
                        HorizontalAlignment = HorizontalAlignment.Left,
                        Width = Math.Max(6, 310.0 * Math.Clamp((double)task.Usage.Total / maxTask, 0.0, 1.0)),
                    };

                    sp.Children.Add(top);
                    sp.Children.Add(timeLbl);
                    sp.Children.Add(barTrack);
                    TasksPanel.Children.Add(sp);
                }
            }

            // 7. 底栏
            FooterLeft.Text = $"今日缓存命中 {snap.Today.CacheHitText}";
            FooterRight.Text = snap.Quota.QueryFailed
                ? "额度查询失败"
                : (_lastCheckedAt is DateTimeOffset chk ? $"已核验 {chk.ToLocalTime():HH:mm:ss}" : "已核验 —");
        }

        private UIElement BuildQuotaWindowCard(BarSnapshot snap, LimitWindow w)
        {
            var box = new StackPanel { Margin = new Thickness(0, 2, 0, 8) };

            var header = new Grid();
            var title = new TextBlock
            {
                Text = snap.Quota.TitleFor(w),
                FontSize = 12.5,
                FontWeight = FontWeights.SemiBold,
                Foreground = BrushFromHex("#1F2937"),
                VerticalAlignment = VerticalAlignment.Center,
            };
            var warn = w.Used >= 80.0;
            var pct = new TextBlock
            {
                Text = $"{w.Remaining}%",
                FontSize = 17,
                FontWeight = FontWeights.Bold,
                Foreground = warn ? BrushFromHex("#CC4004") : BrushFromHex("#0261C9"),
                HorizontalAlignment = HorizontalAlignment.Right,
            };
            header.Children.Add(title);
            header.Children.Add(pct);
            box.Children.Add(header);

            // 进度条（表示剩余额度占比）
            var track = new Border
            {
                Height = 7,
                CornerRadius = new CornerRadius(3.5),
                Background = BrushFromHex("#E6ECF5"),
                Margin = new Thickness(0, 5, 0, 5),
            };
            var remRatio = Math.Clamp(w.Remaining / 100.0, 0.0, 1.0);
            track.Child = new Border
            {
                Height = 7,
                CornerRadius = new CornerRadius(3.5),
                Background = warn ? BrushFromHex("#CC4004") : BrushFromHex("#0A84FF"),
                HorizontalAlignment = HorizontalAlignment.Left,
                Width = Math.Max(remRatio > 0 ? 6 : 0, 316.0 * remRatio),
            };
            box.Children.Add(track);

            box.Children.Add(new TextBlock
            {
                Text = MetricsFormat.ElapsedRatioHint(w, snap.Now),
                FontSize = 10.5,
                Foreground = BrushFromHex("#6B7280"),
            });

            var footer = new Grid { Margin = new Thickness(0, 2, 0, 0) };
            var liveStamp = snap.Quota.LiveStamp(w, snap.Now, available: true);
            var syncLeft = new TextBlock
            {
                Text = liveStamp is DateTimeOffset st
                    ? $"● 实时 {st.ToLocalTime():HH:mm:ss}"
                    : $"● 快照 {w.Observed.ToLocalTime():HH:mm} · 未实时同步",
                FontSize = 10.5,
                Foreground = liveStamp is not null ? BrushFromHex("#12AA47") : BrushFromHex("#EA580C"),
            };
            var resetRight = new TextBlock
            {
                Text = MetricsFormat.ResetText(w.Reset, snap.Now),
                FontSize = 10.5,
                Foreground = BrushFromHex("#6B7280"),
                HorizontalAlignment = HorizontalAlignment.Right,
            };
            footer.Children.Add(syncLeft);
            footer.Children.Add(resetRight);
            box.Children.Add(footer);

            return box;
        }

        private void UpdateHeaderStatus()
        {
            if (_snapshot is null)
            {
                StatusDot.Fill = BrushFromHex("#9CA3AF");
                StatusText.Text = "正在读取本地用量";
                return;
            }
            var now = DateTimeOffset.Now;
            if (_snapshot.Active)
            {
                StatusDot.Fill = BrushFromHex("#12AA47");
                if (_snapshot.RecentInflow10s)
                {
                    StatusText.Text = "任务进行中 · 刚刚入账";
                }
                else if (_snapshot.Activity is not null)
                {
                    StatusText.Text = $"{_snapshot.Activity.PhaseLabel} · 上次活动 {MetricsFormat.Ago(_snapshot.Activity.LastEventAt, now)}";
                }
                else if (_snapshot.LastRequestAt is DateTimeOffset lr)
                {
                    StatusText.Text = $"任务进行中 · 上次入账 {MetricsFormat.Ago(lr, now)}";
                }
                else
                {
                    StatusText.Text = "任务进行中";
                }
            }
            else
            {
                StatusDot.Fill = BrushFromHex("#9CA3AF");
                StatusText.Text = "当前空闲";
            }
        }

        private async void RefreshButton_Click(object sender, RoutedEventArgs e)
        {
            if (_isRefreshing) return;
            _isRefreshing = true;
            RefreshButton.IsEnabled = false;
            RefreshButton.Content = "…";
            try
            {
                await _forceRefreshCallback();
            }
            finally
            {
                _isRefreshing = false;
                RefreshButton.IsEnabled = true;
                RefreshButton.Content = "↻";
            }
        }

        private void Window_Deactivated(object? sender, EventArgs e)
        {
            _clockTimer.Stop();
            Hide();
        }

        private static SolidColorBrush BrushFromHex(string hex)
        {
            var brush = (SolidColorBrush)new BrushConverter().ConvertFromString(hex)!;
            brush.Freeze();
            return brush;
        }
    }
}
