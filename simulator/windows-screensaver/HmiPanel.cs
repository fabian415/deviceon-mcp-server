// hmi_panel.exe - a fake production-line HMI screen for scenario 7 of the DeviceOn MCP PoC (Windows).
//
// Scenario 7: the screen saver (optionally with "on resume, display logon screen") blanks the HMI
// after a short idle time, so operators walking past the machine see a black or locked screen
// instead of the line status. CPU, memory and the process list all look normal; only a screenshot
// (or this program's log) shows the problem. install.ps1 sets the screen saver up; this program is
// just the thing that gets hidden.
//
// Like many real HMIs, it does NOT call SetThreadExecutionState(ES_DISPLAY_REQUIRED), so Windows
// is free to start the screen saver over it.
//
// What it records (log file always; Application event log when the "DeviceOnSim" source exists):
//   3201 Warning      the screen saver started over the HMI (with the idle time that triggered it)
//   3202 Warning      the workstation was locked
//   3203 Information  the HMI is visible again (with how long it was hidden)
// plus a heartbeat line every 30 s in the log file.
//
// Must run in the logged-on user's desktop session (not Session 0 / as a service).
//
// Build: build.bat   (csc.exe bundled with .NET Framework 4.x; C# 5 syntax only)
// Run:   hmi_panel.exe [--title "LINE 3 - PRESS #2"] [--fullscreen] [--log <path>]
// Stop:  close the window, or: taskkill /im hmi_panel.exe /f
// Log:   %TEMP%\deviceon-sim\hmi_panel.log (install.ps1 passes <InstallDir>\hmi_panel.log)

using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class HmiPanel
{
    [STAThread]
    private static int Main(string[] args)
    {
        string log = Path.Combine(Path.Combine(Path.GetTempPath(), "deviceon-sim"), "hmi_panel.log");
        string title = "LINE 3 - PRESS #2";
        bool fullscreen = false;
        try
        {
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i].ToLowerInvariant();
                if (a == "-h" || a == "--help" || a == "/?") { ShowUsage(null); return 0; }
                if (a == "--fullscreen") { fullscreen = true; continue; }
                if (i + 1 >= args.Length) throw new ArgumentException("missing value for " + args[i]);
                string v = args[++i];
                if (a == "--log") log = v;
                else if (a == "--title") title = v;
                else throw new ArgumentException("unknown option " + args[i - 1]);
            }
        }
        catch (Exception ex)
        {
            ShowUsage("error: " + ex.Message);
            return 2;
        }

        bool created;
        using (Mutex mutex = new Mutex(true, @"Local\DeviceOnSim.HmiPanel", out created))
        {
            if (!created) return 0;   // already running in this session
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new HmiForm(title, fullscreen, new Logger(log)));
        }
        return 0;
    }

    private static void ShowUsage(string error)
    {
        string text =
            (error != null ? error + "\r\n\r\n" : "") +
            "hmi_panel.exe [--title <text>] [--fullscreen] [--log <path>]\r\n\r\n" +
            "--title       line name shown at the top\r\n" +
            "--fullscreen  borderless, covers the taskbar\r\n" +
            "--log         log file (default %TEMP%\\deviceon-sim\\hmi_panel.log)";
        MessageBox.Show(text, "hmi_panel", MessageBoxButtons.OK, error != null ? MessageBoxIcon.Error : MessageBoxIcon.Information);
    }
}

internal sealed class Logger
{
    private const string EventSource = "DeviceOnSim";
    private readonly string _path;
    private bool _eventsOk = true;

    public Logger(string path)
    {
        _path = path;
        try { Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(path))); }
        catch (Exception) { /* logging is best effort */ }
    }

    public void Write(string message)
    {
        string line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture) +
                      " pid=" + Process.GetCurrentProcess().Id + " " + message + Environment.NewLine;
        try { File.AppendAllText(_path, line); }
        catch (Exception) { /* logging is best effort */ }
    }

    public void Event(int id, EventLogEntryType type, string message)
    {
        Write("event " + id + " " + message);
        if (!_eventsOk) return;
        try
        {
            EventLog.WriteEntry(EventSource, message, type, id);
        }
        catch (Exception ex)
        {
            // Creating the source needs administrator rights; install.ps1 does it when elevated.
            _eventsOk = false;
            Write("event log unavailable (" + ex.GetType().Name + "): run install.ps1 as administrator once " +
                  "to register the '" + EventSource + "' source; until then events go to this file only");
        }
    }
}

internal sealed class HmiForm : Form
{
    private const uint SPI_GETSCREENSAVERRUNNING = 0x0072;

    [DllImport("user32.dll", EntryPoint = "SystemParametersInfo", SetLastError = true)]
    private static extern bool SystemParametersInfoGet(uint action, uint uiParam, ref int pvParam, uint flags);

    [StructLayout(LayoutKind.Sequential)]
    private struct LastInputInfo
    {
        public uint cbSize;
        public uint dwTime;
    }

    [DllImport("user32.dll")]
    private static extern bool GetLastInputInfo(ref LastInputInfo info);

    private static readonly Color Background = Color.FromArgb(18, 24, 32);
    private static readonly Color Tile = Color.FromArgb(32, 42, 56);
    private static readonly Color Good = Color.FromArgb(22, 128, 72);

    private readonly Logger _log;
    private readonly Label _clock = new Label();
    private readonly Label _cycles = new Label();
    private readonly Label _temp = new Label();
    private readonly Label _pressure = new Label();
    private readonly Label _status = new Label();
    private readonly System.Windows.Forms.Timer _timer = new System.Windows.Forms.Timer();
    private readonly Random _rnd = new Random();

    private int _cycleCount = 12840;
    private double _tempC = 182.0;
    private double _barG = 4.20;
    private int _ticks;

    // Set from SystemEvents (may arrive on another thread); evaluated on the UI timer.
    private volatile bool _sessionLocked;
    private bool _wasSaver;
    private bool _wasLocked;
    private DateTime _hiddenSince;

    public HmiForm(string title, bool fullscreen, Logger log)
    {
        _log = log;
        int pid = Process.GetCurrentProcess().Id;

        Text = "HMI - " + title + " (hmi_panel PID " + pid + ")";
        BackColor = Background;
        ForeColor = Color.White;
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(1024, 640);
        if (fullscreen) FormBorderStyle = FormBorderStyle.None;
        WindowState = FormWindowState.Maximized;

        Label header = new Label();
        header.Text = title;
        header.Font = new Font("Segoe UI", 30f, FontStyle.Bold);
        header.TextAlign = ContentAlignment.MiddleLeft;
        header.Padding = new Padding(24, 0, 0, 0);
        header.Dock = DockStyle.Top;
        header.Height = 80;

        _clock.Font = new Font("Consolas", 22f, FontStyle.Regular);
        _clock.TextAlign = ContentAlignment.MiddleLeft;
        _clock.Padding = new Padding(28, 0, 0, 0);
        _clock.Dock = DockStyle.Top;
        _clock.Height = 50;

        Label footer = new Label();
        footer.Text = "hmi_panel PID " + pid + "  -  DeviceOn MCP PoC scenario 7 (screen saver hides the HMI)";
        footer.Font = new Font("Segoe UI", 10f);
        footer.ForeColor = Color.Gray;
        footer.TextAlign = ContentAlignment.MiddleLeft;
        footer.Padding = new Padding(24, 0, 0, 0);
        footer.Dock = DockStyle.Bottom;
        footer.Height = 32;

        TableLayoutPanel grid = new TableLayoutPanel();
        grid.Dock = DockStyle.Fill;
        grid.Padding = new Padding(16);
        grid.ColumnCount = 2;
        grid.RowCount = 2;
        grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50f));
        grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50f));
        grid.RowStyles.Add(new RowStyle(SizeType.Percent, 50f));
        grid.RowStyles.Add(new RowStyle(SizeType.Percent, 50f));
        grid.Controls.Add(MakeTile(_status, Good), 0, 0);
        grid.Controls.Add(MakeTile(_cycles, Tile), 1, 0);
        grid.Controls.Add(MakeTile(_temp, Tile), 0, 1);
        grid.Controls.Add(MakeTile(_pressure, Tile), 1, 1);

        // Dock order: Fill first, then the edges, so the edges are laid out before the grid.
        Controls.Add(grid);
        Controls.Add(_clock);
        Controls.Add(header);
        Controls.Add(footer);

        SystemEvents.SessionSwitch += OnSessionSwitch;
        FormClosed += delegate
        {
            SystemEvents.SessionSwitch -= OnSessionSwitch;   // static event: always detach
            _log.Write("stopped");
        };

        _timer.Interval = 1000;
        _timer.Tick += OnTick;
        _timer.Start();
        Render();

        _log.Write("started title=\"" + title + "\" fullscreen=" + fullscreen +
                   " session=" + Process.GetCurrentProcess().SessionId);
    }

    private static Label MakeTile(Label label, Color color)
    {
        label.Dock = DockStyle.Fill;
        label.Margin = new Padding(12);
        label.BackColor = color;
        label.Font = new Font("Segoe UI", 26f, FontStyle.Bold);
        label.TextAlign = ContentAlignment.MiddleCenter;
        return label;
    }

    private void OnSessionSwitch(object sender, SessionSwitchEventArgs e)
    {
        if (e.Reason == SessionSwitchReason.SessionLock) _sessionLocked = true;
        else if (e.Reason == SessionSwitchReason.SessionUnlock) _sessionLocked = false;
    }

    private void OnTick(object sender, EventArgs e)
    {
        _ticks++;
        if (_ticks % 2 == 0) _cycleCount++;
        _tempC = Math.Max(175.0, Math.Min(190.0, _tempC + (_rnd.NextDouble() - 0.5) * 0.6));
        _barG = Math.Max(3.9, Math.Min(4.5, _barG + (_rnd.NextDouble() - 0.5) * 0.04));
        Render();
        CheckVisibility();
        if (_ticks % 30 == 0) Heartbeat();
    }

    private void Render()
    {
        _clock.Text = DateTime.Now.ToString("yyyy-MM-dd  HH:mm:ss", CultureInfo.InvariantCulture);
        _status.Text = "STATUS\r\nRUNNING";
        _cycles.Text = "CYCLE COUNT\r\n" + _cycleCount.ToString("N0", CultureInfo.InvariantCulture);
        _temp.Text = "MOLD TEMP\r\n" + _tempC.ToString("0.0", CultureInfo.InvariantCulture) + " \u00B0C";   // escaped: csc reads BOM-less files in the ANSI code page
        _pressure.Text = "AIR PRESSURE\r\n" + _barG.ToString("0.00", CultureInfo.InvariantCulture) + " bar";
    }

    private void CheckVisibility()
    {
        bool saver = ScreenSaverRunning();
        bool locked = _sessionLocked;
        bool wasHidden = _wasSaver || _wasLocked;

        if (saver && !_wasSaver)
        {
            if (!wasHidden) _hiddenSince = DateTime.Now;
            _log.Event(3201, EventLogEntryType.Warning,
                "HMI screen hidden: the screen saver started after about " + IdleSeconds() +
                " s without keyboard/mouse input. Operators cannot see the line status.");
        }
        if (locked && !_wasLocked)
        {
            if (!wasHidden && !saver) _hiddenSince = DateTime.Now;
            _log.Event(3202, EventLogEntryType.Warning,
                "HMI screen hidden: the workstation was locked. Unlocking needs the user's password at the device.");
        }
        if (wasHidden && !saver && !locked)
        {
            int secs = (int)(DateTime.Now - _hiddenSince).TotalSeconds;
            _log.Event(3203, EventLogEntryType.Information,
                "HMI screen visible again after " + secs + " s hidden.");
        }
        _wasSaver = saver;
        _wasLocked = locked;
    }

    private void Heartbeat()
    {
        string state = _wasSaver ? "hidden(screen saver)" : _wasLocked ? "hidden(locked)" : "visible";
        _log.Write("heartbeat " + state + " idle=" + IdleSeconds() + "s cycles=" + _cycleCount);
    }

    private static bool ScreenSaverRunning()
    {
        int running = 0;
        return SystemParametersInfoGet(SPI_GETSCREENSAVERRUNNING, 0, ref running, 0) && running != 0;
    }

    private static long IdleSeconds()
    {
        LastInputInfo info = new LastInputInfo();
        info.cbSize = (uint)Marshal.SizeOf(typeof(LastInputInfo));
        if (!GetLastInputInfo(ref info)) return -1;
        uint idleMs = unchecked((uint)Environment.TickCount - info.dwTime);
        return idleMs / 1000;
    }
}
