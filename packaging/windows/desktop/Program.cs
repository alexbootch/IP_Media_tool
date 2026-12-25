using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Text;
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
    private readonly string python = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
        @"IP Media Tool\runtime\python-3.13.17\python.exe");
    private readonly string logPath = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        @"IP Media Tool Launcher\desktop.log");
    private readonly object logLock = new object();
    private readonly Label status;
    private readonly Button open;
    private Process backend;
    private bool stopping;
    private bool allowClose;

    /// <summary>Offer browser access, diagnostics and graceful stop in a native Windows window.</summary>
    public DesktopWindow()
    {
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
            if (!File.Exists(python))
                throw new FileNotFoundException("Встанови Windows-рантайм IP Media Tool.");
            if (!Directory.Exists(Path.Combine(root, "vendor")) || !Directory.Exists(Path.Combine(root, "src")))
                throw new DirectoryNotFoundException("Розпакуй весь Windows-пакет IP Media Tool в одну папку.");
            var start = new ProcessStartInfo(python, "-B -u -m converter.control.windows_desktop") {
                WorkingDirectory = root, CreateNoWindow = true, UseShellExecute = false,
                RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            start.EnvironmentVariables["PYTHONPATH"] = Path.Combine(root, "src") + ";" + Path.Combine(root, "vendor");
            start.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            var process = new Process { StartInfo = start, EnableRaisingEvents = true };
            process.OutputDataReceived += ReadOutput;
            process.ErrorDataReceived += ReadOutput;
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
        }
        catch (Exception error)
        {
            AppendLog(error.Message);
            status.Text = "Запуск не вдався. " + error.Message;
        }
    }

    /// <summary>Capture service messages and open the default browser after authenticated readiness.</summary>
    private void ReadOutput(object sender, DataReceivedEventArgs args)
    {
        if (args.Data == null)
            return;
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
        OnUi(ShowReady);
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
    private void ShowReady()
    {
        if (stopping || backend == null || backend.HasExited)
            return;
        status.Text = "Працює  ·  " + WebUrl;
        open.Enabled = true;
        OpenWeb(this, EventArgs.Empty);
    }

    /// <summary>Report an unexpected backend exit while keeping the log accessible.</summary>
    private void BackendExited(object sender, EventArgs args)
    {
        OnUi(ShowExited);
    }

    /// <summary>Disable browser actions after the owned process exits.</summary>
    private void ShowExited()
    {
        if (stopping)
            return;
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
        try { backend.StandardInput.Close(); }
        catch (IOException) { }
        catch (InvalidOperationException) { }
        try
        {
            if (!await Task.Run(() => backend.WaitForExit(30000)))
            {
                AppendLog("Graceful shutdown timed out. Stopping the owned backend process.");
                if (!backend.HasExited)
                    backend.Kill();
                await Task.Run(() => backend.WaitForExit(3000));
            }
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
