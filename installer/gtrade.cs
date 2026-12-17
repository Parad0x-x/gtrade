// One source, two programs. Setup (with the app packed inside) installs or updates; without it, this is the tray app that
// keeps the desk running, and /uninstall removes it. Built by build.ps1 with the C# 5 compiler that ships with Windows.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("gtrade")]
[assembly: AssemblyProduct("gtrade")]
[assembly: AssemblyVersion(Desk.Version)]

static class Desk
{
    public const string Version = "0.1.0";
    const string Title = "gtrade", Id = "gtrade";
    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\" + Id;
    const int FirstPort = 8050; // Not 8040, so it never meets a desk run from source.

    static readonly string Local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
    static readonly string Programs = Path.Combine(Local, "Programs", Id);
    static readonly string Data = Path.Combine(Local, Id); // Outside the program folder, so updates and uninstall keep it.
    static readonly string Exe = Path.Combine(Programs, Id + ".exe");
    static readonly string PortFile = Path.Combine(Data, "port.txt");
    static readonly string Shortcut = Path.Combine(Environment.GetEnvironmentVariable("APPDATA"),
        @"Microsoft\Windows\Start Menu\Programs", Title + ".lnk");

    static bool quiet;

    [STAThread]
    static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        quiet = Array.IndexOf(args, "/quiet") >= 0;
        try
        {
            ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
            if (Assembly.GetExecutingAssembly().GetManifestResourceInfo("payload.zip") != null) return Install();
            if (Array.IndexOf(args, "/uninstall") >= 0) return Uninstall(args);
            return Run(Array.IndexOf(args, "/background") >= 0);
        }
        catch (Exception e)
        {
            if (quiet) Console.Error.WriteLine(e.Message);
            else MessageBox.Show(e.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    // Setup

    static int Install()
    {
        if (!Environment.Is64BitOperatingSystem || Environment.OSVersion.Version.Major < 10)
            throw new Exception("gtrade needs 64-bit Windows 10 or 11.");
        bool update = File.Exists(Exe), autostart;
        using (var key = Registry.CurrentUser.OpenSubKey(RunKey))
            autostart = !update || (key != null && key.GetValue(Id) != null);
        if (quiet)
        {
            CopyFiles(autostart);
            return 0;
        }
        string text = (update ? "This updates gtrade. Your paper history and connections are kept.\n\n"
                              : "This installs gtrade for your Windows login only. No administrator rights are needed.\n\n")
            + "It starts on paper: nothing real is bought or sold unless you turn trading on yourself. "
            + "It opens as a page in your browser and keeps running next to the clock.";
        bool done = false;
        Ask(text, update ? "Update" : "Install", "Start with Windows", autostart, on => { CopyFiles(on); done = true; });
        if (done) Process.Start(Exe);
        return done ? 0 : 2;
    }

    static void CopyFiles(bool autostart)
    {
        Stop();
        string fresh = Programs + ".new", old = Programs + ".old";
        Remove(fresh);
        Remove(old);
        using (var zip = new ZipArchive(Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip")))
            zip.ExtractToDirectory(fresh);
        // Swap whole folders, so a failed update leaves the old version working.
        if (Directory.Exists(Programs)) Directory.Move(Programs, old);
        try { Directory.Move(fresh, Programs); }
        catch { if (Directory.Exists(old)) Directory.Move(old, Programs); throw; }
        try { Remove(old); } catch (IOException) { } catch (UnauthorizedAccessException) { }

        using (var key = Registry.CurrentUser.CreateSubKey(RunKey))
            if (autostart) key.SetValue(Id, "\"" + Exe + "\" /background"); else key.DeleteValue(Id, false);
        using (var key = Registry.CurrentUser.CreateSubKey(UninstallKey))
        {
            key.SetValue("DisplayName", Title);
            key.SetValue("DisplayVersion", Version);
            key.SetValue("DisplayIcon", Exe);
            key.SetValue("InstallLocation", Programs);
            key.SetValue("UninstallString", "\"" + Exe + "\" /uninstall");
            key.SetValue("QuietUninstallString", "\"" + Exe + "\" /uninstall /quiet");
            key.SetValue("EstimatedSize", 130000, RegistryValueKind.DWord);
            key.SetValue("NoModify", 1, RegistryValueKind.DWord);
            key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
        }
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic link = shell.CreateShortcut(Shortcut);
        link.TargetPath = Exe;
        link.Save();
    }

    static int Uninstall(string[] args)
    {
        if (Application.ExecutablePath.StartsWith(Programs + "\\", StringComparison.OrdinalIgnoreCase))
        {
            // A running program cannot delete itself, so a copy does it.
            string copy = Path.Combine(Path.GetTempPath(), Id + "-uninstall.exe");
            File.Copy(Application.ExecutablePath, copy, true);
            Process.Start(new ProcessStartInfo(copy, string.Join(" ", args)) { UseShellExecute = false });
            return 0;
        }
        if (quiet)
        {
            RemoveAll(Array.IndexOf(args, "/deletedata") >= 0);
            return 0;
        }
        bool done = false;
        Ask("This removes gtrade from this PC.\n\nIf a real hedge is open, cancel and buy it back first. Nothing will do it for you "
            + "once this is gone. Also delete the API key on Coinbase if you no longer need it.",
            "Uninstall", "Also delete my paper history and saved connections", false, on => { RemoveAll(on); done = true; });
        if (done) MessageBox.Show("gtrade was removed." + (Directory.Exists(Data) ? "\n\nYour history was kept in " + Data : ""), Title);
        return done ? 0 : 2;
    }

    static void RemoveAll(bool data)
    {
        Stop();
        for (int i = 0; ; i++)
        {
            try { Remove(Programs); break; } // First: if it fails, the entry in Windows Settings stays so it can be tried again.
            catch (Exception) { if (i == 20) throw; Thread.Sleep(500); }
        }
        using (var key = Registry.CurrentUser.CreateSubKey(RunKey)) key.DeleteValue(Id, false);
        Registry.CurrentUser.DeleteSubKeyTree(UninstallKey, false);
        File.Delete(Shortcut);
        if (data) Remove(Data);
    }

    static void Remove(string folder)
    {
        if (Directory.Exists(folder)) Directory.Delete(folder, true);
    }

    static void Stop()
    {
        EventWaitHandle quit;
        if (EventWaitHandle.TryOpenExisting(@"Local\" + Id + "-quit", out quit)) using (quit) quit.Set();
        for (int i = 0; i < 40; i++)
        {
            Mutex running;
            if (!Mutex.TryOpenExisting(@"Local\" + Id, out running)) return;
            running.Dispose();
            Thread.Sleep(500);
        }
        throw new Exception("gtrade is still running. Right-click its icon next to the clock, choose Quit, then try again.");
    }

    static void Ask(string text, string action, string option, bool on, Action<bool> work)
    {
        using (var form = new Form { Text = Title, ClientSize = new Size(460, 250), FormBorderStyle = FormBorderStyle.FixedDialog,
            MaximizeBox = false, MinimizeBox = false, StartPosition = FormStartPosition.CenterScreen, Font = new Font("Segoe UI", 10),
            AutoScaleMode = AutoScaleMode.Dpi, Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath) })
        {
            var words = new Label { Text = text, Location = new Point(20, 18), Size = new Size(420, 145) };
            var box = new CheckBox { Text = option, Checked = on, Location = new Point(20, 168), Size = new Size(420, 26) };
            var go = new Button { Text = action, Location = new Point(220, 204), Size = new Size(110, 32) };
            var no = new Button { Text = "Cancel", Location = new Point(340, 204), Size = new Size(100, 32), DialogResult = DialogResult.Cancel };
            go.Click += (s, e) =>
            {
                go.Enabled = no.Enabled = box.Enabled = false;
                words.Text = "Working. This takes a few seconds...";
                form.Refresh();
                try { work(box.Checked); form.Close(); }
                catch (Exception x)
                {
                    words.Text = text;
                    go.Enabled = no.Enabled = box.Enabled = true;
                    MessageBox.Show(form, x.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
                }
            };
            form.Controls.AddRange(new Control[] { words, box, go, no });
            form.AcceptButton = go;
            form.CancelButton = no;
            form.ShowDialog();
        }
    }

    // Tray app

    static Process python;
    static volatile bool quitting;
    static readonly object logLock = new object();

    static int Run(bool background)
    {
        bool first;
        using (var running = new Mutex(false, @"Local\" + Id, out first))
        {
            if (!first)
            {
                if (!background) OpenPage();
                return 0;
            }
            using (var quit = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\" + Id + "-quit"))
            using (var tray = new NotifyIcon { Text = Title, Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath) })
            {
                Directory.CreateDirectory(Data);
                int port = FreePort();
                File.WriteAllText(PortFile, port.ToString());
                IntPtr job = KillWithMe();
                new Thread(() => KeepRunning(port, job)) { IsBackground = true }.Start();

                tray.ContextMenuStrip = new ContextMenuStrip();
                tray.ContextMenuStrip.Items.Add("Open", null, (s, e) => OpenPage());
                tray.ContextMenuStrip.Items.Add("Quit", null, (s, e) =>
                {
                    if (MessageBox.Show("Quit gtrade? It stops watching until you open it again, and a real hedge would not be bought back "
                        + "while it is closed. More than a few minutes also restarts the 72 hour paper count.", Title, MessageBoxButtons.OKCancel) == DialogResult.OK)
                        Application.Exit();
                });
                tray.DoubleClick += (s, e) => OpenPage();
                tray.Visible = true;
                var timer = new System.Windows.Forms.Timer { Interval = 300 };
                timer.Tick += (s, e) => { if (quit.WaitOne(0)) Application.Exit(); };
                timer.Start();
                if (!background) OpenPage();
                Application.Run();

                quitting = true;
                tray.Visible = false;
                lock (logLock) { }
                try { if (python != null && !python.HasExited) { python.Kill(); python.WaitForExit(5000); } }
                catch (InvalidOperationException) { }
                GC.KeepAlive(job);
            }
        }
        return 0;
    }

    static int FreePort()
    {
        for (int port = FirstPort; port < FirstPort + 20; port++)
        {
            var test = new TcpListener(IPAddress.Loopback, port) { ExclusiveAddressUse = true };
            try { test.Start(); test.Stop(); return port; }
            catch (SocketException) { }
        }
        throw new Exception("No free port between " + FirstPort + " and " + (FirstPort + 19) + ".");
    }

    static void OpenPage()
    {
        new Thread(() =>
        {
            for (int i = 0; i < 60; i++)
            {
                try
                {
                    string url = "http://127.0.0.1:" + File.ReadAllText(PortFile);
                    var ask = (HttpWebRequest)WebRequest.Create(url);
                    ask.Timeout = 2000;
                    ask.Proxy = null;
                    using (var page = ask.GetResponse()) page.GetResponseStream().CopyTo(Stream.Null);
                    Process.Start(url);
                    return;
                }
                catch (WebException) { }
                catch (IOException) { }
                Thread.Sleep(1000);
            }
            MessageBox.Show("gtrade did not start. Details are in " + Path.Combine(Data, "desk.log"), Title);
        }) { IsBackground = false }.Start();
    }

    static void KeepRunning(int port, IntPtr job)
    {
        var cold = new List<string> { "api.exchange.coinbase.com", "api.coinbase.com", "api.binance.com", "fapi.binance.com", "www.okx.com", "api.telegram.org" };
        Warm(cold);
        while (!quitting)
        {
            try
            {
                var start = new ProcessStartInfo(Path.Combine(Programs, @"python\python.exe"),
                    // UTF-8, or one unusual character from Grok would stop a message on some Windows languages.
                    "-X utf8 -u -m hedge_desk app --settings \"" + Path.Combine(Programs, @"app\settings.txt") + "\" --portfolio \""
                    + Path.Combine(Programs, @"app\sample.csv") + "\" --db \"" + Path.Combine(Data, "desk.db") + "\" --port " + port)
                { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
                  StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8, WorkingDirectory = Data };
                start.EnvironmentVariables["PATH"] = Path.Combine(Programs, "node") + ";" + start.EnvironmentVariables["PATH"];
                lock (logLock)
                {
                    if (quitting) return;
                    python = Process.Start(start);
                }
                AssignProcessToJobObject(job, python.Handle);
                python.OutputDataReceived += (s, e) => Log(e.Data);
                python.ErrorDataReceived += (s, e) => Log(e.Data);
                python.BeginOutputReadLine();
                python.BeginErrorReadLine();
                while (!python.WaitForExit(60000))
                    // Python reads the trusted certificates once at start, so it must start again after Windows adds one.
                    if (cold.Count > 0 && Warm(cold)) { python.Kill(); python.WaitForExit(); break; }
            }
            catch (Exception e) { Log(e.Message); }
            if (quitting) return;
            Log("Stopped. Starting again in 10 seconds.");
            Thread.Sleep(10000);
        }
    }

    // A new Windows PC fetches trusted root certificates only when Windows itself first meets a site. Python cannot ask for
    // that, so its first price check would fail. Returns true if a site that failed before now works.
    static bool Warm(List<string> hosts)
    {
        return hosts.RemoveAll(host =>
        {
            try
            {
                var ask = (HttpWebRequest)WebRequest.Create("https://" + host + "/");
                ask.Method = "HEAD";
                ask.Timeout = 5000;
                ask.AllowAutoRedirect = false;
                using (ask.GetResponse()) { }
                return true;
            }
            catch (WebException e) { return e.Response != null; } // Any answer at all means the certificate was accepted.
        }) > 0;
    }

    static void Log(string line)
    {
        if (line == null) return;
        lock (logLock)
        {
            try
            {
                string path = Path.Combine(Data, "desk.log");
                if (File.Exists(path) && new FileInfo(path).Length > 1000000) File.Delete(path);
                File.AppendAllText(path, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss ") + line + Environment.NewLine);
            }
            catch (IOException) { }
        }
    }

    // Windows ends Python with this program, even if it crashes. Grok Bot, if the desk opened it, is left running.

    [StructLayout(LayoutKind.Sequential)]
    struct JobLimits
    {
        public long ProcessTime, JobTime;
        public uint Flags;
        public UIntPtr MinSet, MaxSet;
        public uint Processes;
        public UIntPtr Affinity;
        public uint Priority, Scheduling;
        public ulong Io1, Io2, Io3, Io4, Io5, Io6;
        public UIntPtr ProcessMemory, JobMemory, PeakProcess, PeakJob;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr security, string name);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr job, int kind, ref JobLimits limits, int size);
    [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

    static IntPtr KillWithMe()
    {
        IntPtr job = CreateJobObject(IntPtr.Zero, null);
        var limits = new JobLimits { Flags = 0x2000 | 0x1000 }; // Kill on close; children of Python are not included.
        SetInformationJobObject(job, 9, ref limits, Marshal.SizeOf(typeof(JobLimits)));
        return job;
    }
}
