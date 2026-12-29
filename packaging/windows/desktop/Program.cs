using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using System.Web.Script.Serialization;

internal static class Program
{
    /// <summary>Open one IP Media Tool window per interactive Windows session.</summary>
    [STAThread]
    private static void Main()
    {
        bool first;
        using (var single = new Mutex(true, @"Local\IPMediaToolDesktopWindow", out first))
        {
            if (!first)
            {
                MessageBox.Show("IP Media Tool уже запущено.", "IP Media Tool");
                return;
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new DesktopWindow());
        }
    }
}

internal sealed class DesktopWindow : Form
{
    private const string WebUrl = "https://127.0.0.1:8080/";
    private readonly string root = AppDomain.CurrentDomain.BaseDirectory;
    private readonly string runtimeDirectory = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
        @"IP Media Tool\runtime");
    private readonly string logPath = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        @"IP Media Tool Launcher\desktop.log");
    private readonly string updates = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        @"IP Media Tool Runtime\updates");
    private static readonly Regex BundleName = new Regex(@"\A([1-9][0-9]{0,17})-[a-f0-9]{32}\z");
    private readonly object logLock = new object();
    private readonly Label status;
    private readonly Button open;
    private Process backend;
    private bool stopping;
    private bool allowClose;
    private readonly bool updatesEnabled;
    private string activeBundle;
    private string trialBundle;

    /// <summary>Offer browser access, diagnostics and graceful stop in a native Windows window.</summary>
    public DesktopWindow()
    {
        using (var identity = WindowsIdentity.GetCurrent())
            updatesEnabled = !new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator);
        Text = "IP Media Tool";
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(560, 156);
        MinimumSize = new Size(570, 195);
        Font = SystemFonts.MessageBoxFont;
        MaximizeBox = false;

        status = new Label { Text = "Запуск runtime і вебсервісу…", AutoSize = true, Margin = new Padding(0, 0, 0, 12) };
        open = new Button { Text = "Відкрити вебінтерфейс", AutoSize = true, Enabled = false };
        var log = new Button { Text = "Журнал", AutoSize = true };
        var stop = new Button { Text = "Зупинити й вийти", AutoSize = true };
        open.Click += OpenWeb;
        log.Click += OpenLog;
        stop.Click += ExitWindow;

        var actions = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
        actions.Controls.AddRange(new Control[] { open, log, stop });
        var layout = new FlowLayoutPanel {
            Dock = DockStyle.Fill, Padding = new Padding(18), FlowDirection = FlowDirection.TopDown, WrapContents = false
        };
        layout.Controls.Add(status);
        layout.Controls.Add(actions);
        Controls.Add(layout);
        Shown += StartBackend;
        FormClosing += StopBackend;
    }

    /// <summary>Start the bundled application using the installed private Python without a console.</summary>
    private void StartBackend(object sender, EventArgs args)
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(logPath));
            File.WriteAllText(logPath, "", Encoding.UTF8);
            if (updatesEnabled && File.Exists(Path.Combine(updates, "current.txt")))
            {
                string bundle = File.ReadAllText(Path.Combine(updates, "current.txt")).Trim();
                if (BundleBuild(bundle) > ReadBuild(root) && BundlePath(bundle) != null)
                    activeBundle = bundle;
            }
        }
        catch (IOException error) { AppendLog(error.Message); }
        catch (UnauthorizedAccessException error) { AppendLog(error.Message); }
        StartBackend(activeBundle);
    }

    /// <summary>Launch either the installed application or a validated per-user bundle.</summary>
    private void StartBackend(string bundle)
    {
        try
        {
            string appRoot = bundle == null ? root : BundlePath(bundle);
            if (appRoot == null)
                throw new DirectoryNotFoundException("Папка оновлення недоступна.");
            string python = ResolvePython();
            if (!File.Exists(python))
                throw new FileNotFoundException("Встанови Windows-рантайм IP Media Tool.");
            if (!Directory.Exists(Path.Combine(appRoot, "vendor")) || !Directory.Exists(Path.Combine(appRoot, "src")))
                throw new DirectoryNotFoundException("Розпакуй весь Windows-пакет IP Media Tool в одну папку.");
            var start = new ProcessStartInfo(python, "-B -u -m converter.control.windows_desktop") {
                WorkingDirectory = appRoot, CreateNoWindow = true, UseShellExecute = false,
                RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            start.EnvironmentVariables["PYTHONPATH"] = Path.Combine(appRoot, "src") + ";" + Path.Combine(appRoot, "vendor");
            start.EnvironmentVariables.Remove("IP_MEDIA_TOOL_DESKTOP_UPDATES");
            start.EnvironmentVariables.Remove("IP_MEDIA_TOOL_UPDATE_GIT");
            if (updatesEnabled)
            {
                start.EnvironmentVariables["IP_MEDIA_TOOL_DESKTOP_UPDATES"] = "1";
                start.EnvironmentVariables["IP_MEDIA_TOOL_UPDATE_GIT"] = Path.Combine(root, @"update-tools\mingit\cmd\git.exe");
            }
            start.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            var process = new Process { StartInfo = start, EnableRaisingEvents = true };
            process.OutputDataReceived += ReadOutput;
            process.ErrorDataReceived += ReadError;
            process.Exited += BackendExited;
            try
            {
                if (!process.Start())
                    throw new InvalidOperationException("Не вдалося запустити Python IP Media Tool.");
            }
            catch
            {
                process.Dispose();
                throw;
            }
            backend = process;
            backend.BeginOutputReadLine();
            backend.BeginErrorReadLine();
            if (trialBundle != null)
                WatchTrial(process, trialBundle);
        }
        catch (Exception error)
        {
            AppendLog(error.Message);
            status.Text = "Запуск не вдався. " + error.Message;
            if (trialBundle != null)
                RestorePreviousRelease();
        }
    }

    /// <summary>Use the interpreter validated by Setup or the legacy private runtime path.</summary>
    private string ResolvePython()
    {
        string marker = Path.Combine(runtimeDirectory, "python-path.txt");
        if (File.Exists(marker))
        {
            string recorded = File.ReadAllText(marker).Trim();
            string programFiles = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles)
                .TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            if (Path.IsPathRooted(recorded))
            {
                string fullPath = Path.GetFullPath(recorded);
                if (fullPath.StartsWith(programFiles, StringComparison.OrdinalIgnoreCase) &&
                    String.Equals(Path.GetFileName(fullPath), "python.exe", StringComparison.OrdinalIgnoreCase) &&
                    File.Exists(fullPath))
                    return fullPath;
            }
        }
        return Path.Combine(runtimeDirectory, @"python-3.13.17\python.exe");
    }

    /// <summary>Capture service messages and open the default browser after authenticated readiness.</summary>
    private void ReadOutput(object sender, DataReceivedEventArgs args)
    {
        if (args.Data == null)
            return;
        var process = (Process)sender;
        const string updateRequest = "IPMT_UPDATE_READY ";
        if (args.Data.StartsWith(updateRequest, StringComparison.Ordinal))
        {
            string bundle = args.Data.Substring(updateRequest.Length);
            OnUi(() => StartUpdate(process, bundle));
            return;
        }
        const string adminRequest = "IPMT_ADMIN_REQUIRED ";
        if (args.Data.StartsWith(adminRequest, StringComparison.Ordinal))
        {
            string message = args.Data.Substring(adminRequest.Length);
            OnUi(() => ConfigureAdmin(message));
            return;
        }
        if (args.Data != "IPMT_DESKTOP_READY")
        {
            AppendLog(args.Data);
            return;
        }
        OnUi(() => ShowReady(process));
    }

    /// <summary>Log child stderr without interpreting it as launcher control messages.</summary>
    private void ReadError(object sender, DataReceivedEventArgs args)
    {
        if (args.Data != null)
            AppendLog(args.Data);
    }

    /// <summary>Read the numeric release marker produced by the Windows workflow.</summary>
    private static long ReadBuild(string directory)
    {
        string filename = Path.Combine(directory, "windows-build.txt");
        long build;
        return File.Exists(filename) && Int64.TryParse(File.ReadAllText(filename).Trim(), out build) ? build : 0;
    }

    /// <summary>Accept only release directory names generated by the Windows updater.</summary>
    private static long BundleBuild(string bundle)
    {
        if (bundle == null)
            return 0;
        var match = BundleName.Match(bundle);
        return match.Success ? Int64.Parse(match.Groups[1].Value) : 0;
    }

    /// <summary>Resolve a per-user release with a matching build marker and Setup base.</summary>
    private string BundlePath(string bundle)
    {
        long build = BundleBuild(bundle);
        if (!updatesEnabled || build == 0)
            return null;
        string releases = Path.Combine(updates, "releases");
        string directory = Path.Combine(releases, bundle);
        foreach (string path in new[] { Path.GetDirectoryName(updates), updates, releases, directory })
        {
            if (!Directory.Exists(path) || (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                return null;
        }
        if (ReadBuild(directory) != build)
            return null;
        string installedSetup = Path.Combine(root, "windows-setup-files.json");
        string bundleSetup = Path.Combine(directory, "windows-setup-files.json");
        if (!File.Exists(installedSetup) || !File.Exists(bundleSetup) ||
            (File.GetAttributes(bundleSetup) & FileAttributes.ReparsePoint) != 0 ||
            !String.Equals(File.ReadAllText(installedSetup), File.ReadAllText(bundleSetup), StringComparison.Ordinal))
            return null;
        return directory;
    }

    /// <summary>Stop active workers before trying a newer verified application bundle.</summary>
    private async void StartUpdate(Process process, string bundle)
    {
        if (!updatesEnabled || stopping || trialBundle != null || process != backend || process.HasExited)
            return;
        try
        {
            if (BundleBuild(bundle) <= Math.Max(ReadBuild(root), BundleBuild(activeBundle)) || BundlePath(bundle) == null)
                return;
            stopping = true;
            open.Enabled = false;
            status.Text = "Зупинка нод для оновлення…";
            await StopOwnedBackend(process);
            backend = null;
            if (process.ExitCode != 0)
            {
                process.Dispose();
                trialBundle = bundle;
                RestorePreviousRelease();
                return;
            }
            process.Dispose();
            trialBundle = bundle;
            stopping = false;
            status.Text = "Запуск нової версії…";
            StartBackend(bundle);
        }
        catch (Exception error)
        {
            AppendLog(error.Message);
            stopping = false;
            status.Text = "Не вдалося перезапустити застосунок. Подробиці в журналі.";
        }
    }

    /// <summary>Persist the selected bundle only after it has started the web and worker services.</summary>
    private void SaveActiveRelease(string bundle)
    {
        string path = Path.Combine(updates, "current.txt");
        string temporary = Path.Combine(updates, Guid.NewGuid().ToString("N") + ".tmp");
        try
        {
            File.WriteAllText(temporary, bundle, Encoding.ASCII);
            if (File.Exists(path))
                File.Replace(temporary, path, null);
            else
                File.Move(temporary, path);
        }
        finally { File.Delete(temporary); }
    }

    /// <summary>Keep the active release and its predecessor in the per-user update cache.</summary>
    private void PruneReleases(string previous)
    {
        try
        {
            foreach (string path in Directory.EnumerateDirectories(Path.Combine(updates, "releases")))
            {
                string bundle = Path.GetFileName(path);
                if (bundle != activeBundle && bundle != previous && BundlePath(bundle) != null)
                    Directory.Delete(path, true);
            }
        }
        catch (IOException error) { AppendLog(error.Message); }
        catch (UnauthorizedAccessException error) { AppendLog(error.Message); }
    }

    /// <summary>Restart the previously selected build after an update startup failure.</summary>
    private void RestorePreviousRelease()
    {
        string failed = trialBundle;
        trialBundle = null;
        stopping = false;
        try { File.WriteAllText(Path.Combine(updates, "failed.txt"), BundleBuild(failed).ToString(), Encoding.ASCII); }
        catch (IOException error) { AppendLog(error.Message); }
        catch (UnauthorizedAccessException error) { AppendLog(error.Message); }
        status.Text = "Відновлення попередньої версії…";
        StartBackend(activeBundle);
    }

    /// <summary>Roll back if the candidate hangs before signalling readiness.</summary>
    private async void WatchTrial(Process process, string bundle)
    {
        await Task.Delay(TimeSpan.FromSeconds(75));
        if (trialBundle == bundle && backend == process && !stopping)
            RejectTrial(process);
    }

    /// <summary>Stop an unusable candidate and restart the last working build.</summary>
    private async void RejectTrial(Process process)
    {
        stopping = true;
        open.Enabled = false;
        try
        {
            await StopOwnedBackend(process);
            backend = null;
            process.Dispose();
            RestorePreviousRelease();
        }
        catch (Exception error)
        {
            AppendLog(error.Message);
            stopping = false;
            status.Text = "Не вдалося відновити попередню версію. Подробиці в журналі.";
        }
    }

    /// <summary>Collect the initial credentials locally and send them only through the backend pipe.</summary>
    private void ConfigureAdmin(string message)
    {
        if (stopping || backend == null || backend.HasExited)
            return;
        using (var dialog = new AdminSetupDialog(message))
        {
            if (dialog.ShowDialog(this) != DialogResult.OK)
            {
                Close();
                return;
            }
            try
            {
                var credentials = new[] { dialog.Username, dialog.Password };
                var serialized = new JavaScriptSerializer().Serialize(credentials);
                backend.StandardInput.WriteLine(Convert.ToBase64String(Encoding.UTF8.GetBytes(serialized)));
                backend.StandardInput.Flush();
            }
            catch (IOException error)
            {
                AppendLog(error.Message);
                status.Text = "Не вдалося передати налаштування. Подробиці в журналі.";
            }
        }
    }

    /// <summary>Enable browser access if the ready process is still owned by this window.</summary>
    private void ShowReady(Process process)
    {
        if (stopping || process != backend || process.HasExited)
            return;
        bool updated = trialBundle != null;
        if (updated)
        {
            string previous = activeBundle;
            try
            {
                SaveActiveRelease(trialBundle);
                activeBundle = trialBundle;
                trialBundle = null;
            }
            catch (Exception error)
            {
                AppendLog(error.Message);
                RejectTrial(process);
                return;
            }
            PruneReleases(previous);
        }
        status.Text = "Працює  ·  " + WebUrl;
        open.Enabled = true;
        if (!updated)
            OpenWeb(this, EventArgs.Empty);
    }

    /// <summary>Report an unexpected backend exit while keeping the log accessible.</summary>
    private void BackendExited(object sender, EventArgs args)
    {
        OnUi(() => ShowExited((Process)sender));
    }

    /// <summary>Disable browser actions after the owned process exits.</summary>
    private void ShowExited(Process process)
    {
        if (stopping || process != backend)
            return;
        backend = null;
        process.Dispose();
        if (trialBundle != null)
        {
            RestorePreviousRelease();
            return;
        }
        open.Enabled = false;
        status.Text = "Застосунок завершився. Подробиці в журналі.";
    }

    /// <summary>Marshal notifications from redirected process streams onto the window thread.</summary>
    private void OnUi(Action action)
    {
        try { BeginInvoke(action); }
        catch (InvalidOperationException) { /* The window already closed. */ }
    }

    /// <summary>Write a diagnosis from either child stream to the per-user launcher log.</summary>
    private void AppendLog(string text)
    {
        try
        {
            lock (logLock)
                File.AppendAllText(logPath, text + Environment.NewLine, Encoding.UTF8);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    /// <summary>Open the local HTTPS URL in the user's configured browser.</summary>
    private void OpenWeb(object sender, EventArgs args)
    {
        try { Process.Start(new ProcessStartInfo(WebUrl) { UseShellExecute = true }); }
        catch (Exception error) { MessageBox.Show(error.Message, Text); }
    }

    /// <summary>Show the local launcher and service output in Notepad.</summary>
    private void OpenLog(object sender, EventArgs args)
    {
        try { Process.Start("notepad.exe", "\"" + logPath + "\""); }
        catch (Exception error) { MessageBox.Show(error.Message, Text); }
    }

    /// <summary>Route the explicit stop button through the same path as closing the window.</summary>
    private void ExitWindow(object sender, EventArgs args)
    {
        Close();
    }

    /// <summary>Request shutdown over the private pipe and wait without blocking the window.</summary>
    private async void StopBackend(object sender, FormClosingEventArgs args)
    {
        if (allowClose || backend == null)
            return;
        args.Cancel = true;
        if (stopping)
            return;
        stopping = true;
        open.Enabled = false;
        status.Text = "Зупинка вебсервісу та воркерів…";
        try
        {
            await StopOwnedBackend(backend);
        }
        catch (InvalidOperationException) { /* The process exited while it was being stopped. */ }
        catch (Exception error)
        {
            AppendLog(error.Message);
            MessageBox.Show(error.Message, Text);
        }
        finally
        {
            backend.Dispose();
            allowClose = true;
            Close();
        }
    }

    /// <summary>Request the backend shutdown and bound the wait for the process exit.</summary>
    private async Task StopOwnedBackend(Process process)
    {
        try { process.StandardInput.Close(); }
        catch (IOException) { }
        catch (InvalidOperationException) { }
        if (await Task.Run(() => process.WaitForExit(30000)))
            return;
        AppendLog("Graceful shutdown timed out. Stopping the owned backend process.");
        if (!process.HasExited)
            process.Kill();
        if (!await Task.Run(() => process.WaitForExit(3000)))
            throw new TimeoutException("Воркер не завершився.");
    }
}

internal sealed class AdminSetupDialog : Form
{
    private readonly TextBox username = new TextBox { Width = 320, MaxLength = 64 };
    private readonly TextBox password = new TextBox { Width = 320, MaxLength = 128, UseSystemPasswordChar = true };
    private readonly TextBox confirm = new TextBox { Width = 320, MaxLength = 128, UseSystemPasswordChar = true };
    private readonly Label feedback = new Label { AutoSize = true, MaximumSize = new Size(320, 0) };

    public string Username { get { return username.Text.Trim(); } }
    public string Password { get { return password.Text; } }

    /// <summary>Show first-run account setup with masked password fields.</summary>
    public AdminSetupDialog(string message)
    {
        Text = "Створення адміністратора IP Media Tool";
        StartPosition = FormStartPosition.CenterParent;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        MinimizeBox = false;
        AutoSize = true;
        AutoSizeMode = AutoSizeMode.GrowAndShrink;
        Font = SystemFonts.MessageBoxFont;
        var save = new Button { Text = "Створити", AutoSize = true };
        var cancel = new Button { Text = "Скасувати", AutoSize = true, DialogResult = DialogResult.Cancel };
        save.Click += Save;
        AcceptButton = save;
        CancelButton = cancel;
        feedback.Text = message;
        var actions = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
        actions.Controls.AddRange(new Control[] { save, cancel });
        var fields = new FlowLayoutPanel {
            AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(16)
        };
        fields.Controls.AddRange(new Control[] {
            new Label { Text = "Логін", AutoSize = true }, username,
            new Label { Text = "Пароль (12–128 символів)", AutoSize = true }, password,
            new Label { Text = "Повторіть пароль", AutoSize = true }, confirm, feedback, actions
        });
        Controls.Add(fields);
    }

    /// <summary>Require matching passwords before sending credentials to the backend.</summary>
    private void Save(object sender, EventArgs args)
    {
        if (Username.Length == 0 || Password.Length < 12 || Password != confirm.Text)
        {
            feedback.Text = "Вкажіть логін і двічі введіть однаковий пароль від 12 символів.";
            return;
        }
        DialogResult = DialogResult.OK;
    }
}
