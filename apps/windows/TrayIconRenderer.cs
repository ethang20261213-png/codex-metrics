using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.Runtime.InteropServices;

namespace CodexMetrics.Windows
{
    /// <summary>动态生成高清晰度系统托盘百分比徽章图标，并安全释放 Win32 GDI 图标句柄。</summary>
    public static class TrayIconRenderer
    {
        [DllImport("user32.dll", SetLastError = true)]
        private static extern bool DestroyIcon(IntPtr hIcon);

        public static Icon RenderBadge(string text, bool active, bool warning)
        {
            const int size = 32;
            using var bmp = new Bitmap(size, size);
            using var g = Graphics.FromImage(bmp);
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
            g.Clear(Color.Transparent);

            Color bg = warning
                ? Color.FromArgb(255, 204, 64, 4)
                : active
                    ? Color.FromArgb(255, 10, 132, 255)
                    : Color.FromArgb(255, 45, 52, 64);

            using (var path = RoundedRect(new Rectangle(1, 3, size - 2, size - 6), 8))
            using (var fill = new SolidBrush(bg))
            using (var border = new Pen(Color.FromArgb(90, 255, 255, 255), 1f))
            {
                g.FillPath(fill, path);
                g.DrawPath(border, path);
            }

            float fontSize = text.Length >= 3 ? 11.5f : text.Length == 2 ? 13.5f : 14.5f;
            using var font = new Font("Segoe UI", fontSize, FontStyle.Bold, GraphicsUnit.Pixel);
            using var brush = new SolidBrush(Color.White);
            using var fmt = new StringFormat
            {
                Alignment = StringAlignment.Center,
                LineAlignment = StringAlignment.Center,
            };
            g.DrawString(text, font, brush, new RectangleF(0, 1, size, size), fmt);

            IntPtr hIcon = bmp.GetHicon();
            try
            {
                using var temp = Icon.FromHandle(hIcon);
                return (Icon)temp.Clone();
            }
            finally
            {
                DestroyIcon(hIcon);
            }
        }

        private static GraphicsPath RoundedRect(Rectangle bounds, int radius)
        {
            int d = radius * 2;
            var path = new GraphicsPath();
            path.AddArc(bounds.X, bounds.Y, d, d, 180, 90);
            path.AddArc(bounds.Right - d, bounds.Y, d, d, 270, 90);
            path.AddArc(bounds.Right - d, bounds.Bottom - d, d, d, 0, 90);
            path.AddArc(bounds.X, bounds.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }
}
