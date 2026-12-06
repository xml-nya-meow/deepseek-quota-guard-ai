// BuildInfo is generated from the verified portable ZIP at build time.
// The same small PE is also the installed launcher; only Setup.exe carries a ZIP.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

namespace DeepSeekQuotaSetup {
    internal sealed class Paths {
        internal const string Product = "DeepSeekQuotaGuardAI";
        internal readonly string Program, Home, TestRoot;

        internal Paths(string testRoot) {
            TestRoot = testRoot;
            if (testRoot == null) {
                string local = KnownDirectory(Environment.SpecialFolder.LocalApplicationData);
                Program = Path.Combine(local, "Programs", Product);
                Home = Path.Combine(local, Product, "用户数据");
            } else {
                Program = Path.Combine(testRoot, "Programs", Product);
                Home = Path.Combine(testRoot, "Data");
            }
        }

        internal string ShortcutDirectory() {
            return TestRoot == null ? KnownDirectory(Environment.SpecialFolder.DesktopDirectory) :
                                      Path.Combine(TestRoot, "Desktop");
        }

        static string KnownDirectory(Environment.SpecialFolder folder) {
            string path = Environment.GetFolderPath(folder);
            if (string.IsNullOrWhiteSpace(path) || !Path.IsPathRooted(path))
                throw new DirectoryNotFoundException("无法定位当前用户的 Windows 目录：" + folder);
            return path;
        }

        internal static Paths FromLauncher(string exe) {
            string directory = Path.GetDirectoryName(exe);
            Paths normal = new Paths(null);
            if (Setup.Same(directory, normal.Program)) return normal;
            DirectoryInfo programs = Directory.GetParent(directory);
            if (programs != null && programs.Parent != null) {
                Paths test = new Paths(programs.Parent.FullName);
                if (Setup.Same(directory, test.Program)) return test;
            }
            throw new InvalidDataException("请通过安装时创建的桌面快捷方式启动。");
        }
    }

    // ZipArchive offsets in a ZIP64 file are relative to the payload, not the PE.
    internal sealed class Payload : Stream {
        readonly FileStream file;
        readonly long start, length;
        internal Payload(FileStream file, long start, long length) {
            this.file = file; this.start = start; this.length = length;
            Position = 0;
        }
        public override bool CanRead { get { return true; } }
        public override bool CanSeek { get { return true; } }
        public override bool CanWrite { get { return false; } }
        public override long Length { get { return length; } }
        public override long Position { get { return file.Position - start; } set { Seek(value, SeekOrigin.Begin); } }
        public override long Seek(long offset, SeekOrigin origin) {
            long next = checked((origin == SeekOrigin.Begin ? 0L : origin == SeekOrigin.Current ? Position : length) + offset);
            if (next < 0 || next > length) throw new InvalidDataException("安装包 ZIP 范围无效。");
            file.Position = checked(start + next);
            return next;
        }
        public override int Read(byte[] array, int index, int count) {
            return file.Read(array, index, (int)Math.Min(count, length - Position));
        }
        public override void Flush() {}
        public override void SetLength(long value) { throw new NotSupportedException(); }
        public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }
    }

    internal static class Setup {
        const string Owner = ".quota-setup-owner";
        const string OwnerValue = "DeepSeekQuotaGuardAI Windows per-user installation v1";
        const string Complete = ".quota-complete";
        const string StageOwner = ".quota-extraction";
        const string App = "DeepSeekQuotaGuardAI.exe";
        const string Launcher = "Launch.exe";
        const string Pointer = "current.txt";
        const string Title = "DeepSeek 额度管理";
        static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);
        static readonly Regex Id = new Regex(@"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$");
        static readonly Regex Hash = new Regex(@"^[a-f0-9]{64}$");
        // The shell and process launcher receive normal absolute paths. Use the
        // Win32 extended form for the unpacked version tree, whose Chromium
        // resource names can exceed MAX_PATH even under a short user profile.
        static string FilePath(string path) {
            if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) return path;
            string full = Path.GetFullPath(path);
            return full.StartsWith(@"\\", StringComparison.Ordinal) ? @"\\?\UNC\" + full.Substring(2) : @"\\?\" + full;
        }
        internal static bool Same(string a, string b) {
            return string.Equals(Path.GetFullPath(a).TrimEnd('\\'), Path.GetFullPath(b).TrimEnd('\\'),
                                 StringComparison.OrdinalIgnoreCase);
        }
        static void Plain(string path) {
            for (string item = Path.GetFullPath(path); item != null; item = Path.GetDirectoryName(item)) {
                try {
                    if ((File.GetAttributes(item) & FileAttributes.ReparsePoint) != 0)
                        throw new IOException("安装路径包含文件系统链接：" + item);
                } catch (FileNotFoundException) {} catch (DirectoryNotFoundException) {}
            }
        }
        static string ReadSmall(string path) {
            Plain(path);
            if (new FileInfo(path).Length > 4096) throw new InvalidDataException("安装记录大小异常。");
            return File.ReadAllText(path, Utf8);
        }
        static void WriteNew(string path, string value) {
            using (FileStream file = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                byte[] bytes = Utf8.GetBytes(value);
                file.Write(bytes, 0, bytes.Length);
                file.Flush(true);
            }
        }
        static string Temporary(string folder, string suffix) {
            return Path.Combine(folder, ".quota-" + Guid.NewGuid().ToString("N") + suffix);
        }
        static void Publish(string temporary, string destination) {
            Plain(destination);
            if (File.Exists(destination)) File.Replace(temporary, destination, null);
            else File.Move(temporary, destination);
        }
        static string Digest(byte[] bytes) {
            return BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
        }
        static void CheckRoot(Paths paths, bool create) {
            Plain(paths.Program);
            string owner = Path.Combine(paths.Program, Owner);
            if (create) {
                Directory.CreateDirectory(paths.Program);
                if (!File.Exists(owner) && Directory.GetFileSystemEntries(paths.Program).Length == 0)
                    WriteNew(owner, OwnerValue);
            }
            if (!File.Exists(owner) || ReadSmall(owner) != OwnerValue)
                throw new IOException("程序目录已有其他内容或缺少安装记录，请核对：" + paths.Program);
        }
        static string Current(Paths paths) {
            string release = ReadSmall(Path.Combine(paths.Program, Pointer)).Trim();
            if (!Id.IsMatch(release)) throw new InvalidDataException("当前安装版本标识无效。");
            string directory = Path.Combine(paths.Program, "versions", release);
            if (!Hash.IsMatch(ReadSmall(Path.Combine(directory, Complete))))
                throw new InvalidDataException("当前安装版本缺少完整性记录。");
            string app = Path.Combine(directory, App);
            Plain(app);
            if (!File.Exists(app)) throw new FileNotFoundException("找不到已安装的主程序。", app);
            return app;
        }
        static void LockRoot(Paths paths, Action action) {
            string key;
            using (var hasher = SHA256.Create()) key = Digest(hasher.ComputeHash(
                Encoding.UTF8.GetBytes(Path.GetFullPath(paths.Program).ToUpperInvariant())));
            using (var mutex = new Mutex(false, @"Local\DeepSeekQuotaSetup-" + key)) {
                bool locked;
                try { locked = mutex.WaitOne(0); } catch (AbandonedMutexException) { locked = true; }
                if (!locked) throw new IOException("此安装正在更新或启动，请稍后再试。");
                try { action(); } finally { mutex.ReleaseMutex(); }
            }
        }
        static bool AppRunning(Paths paths) {
            string prefix = Path.Combine(paths.Program, "versions") + Path.DirectorySeparatorChar;
            foreach (Process process in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(App))) {
                using (process) {
                    try {
                        string name = process.MainModule.FileName;
                        if (Path.GetFullPath(name).StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) return true;
                    } catch (InvalidOperationException) {} catch (System.ComponentModel.Win32Exception) {}
                }
            }
            return false;
        }
        static void StartApp(Paths paths) {
            string app = Current(paths);
            Plain(paths.Home);
            Directory.CreateDirectory(paths.Home);
            ProcessStartInfo info = new ProcessStartInfo(app, "--data-dir \"" + paths.Home + "\"");
            info.WorkingDirectory = Path.GetDirectoryName(app);
            info.UseShellExecute = false;
            using (Process process = Process.Start(info)) {
                if (process == null) throw new IOException("未能启动应用。");
            }
        }
        static void Shortcut(Paths paths) {
            // A pre-existing unrelated shortcut with the same display name survives.
            string target = Path.Combine(paths.Program, Launcher);
            string desktop = paths.ShortcutDirectory();
            Directory.CreateDirectory(desktop);
            dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
            for (int i = 0; i < 50; ++i) {
                string name = i == 0 ? Title : Title + " (" + (i + 1) + ")";
                string path = Path.Combine(desktop, name + ".lnk");
                if (File.Exists(path) || Directory.Exists(path)) {
                    dynamic existing;
                    try {
                        Plain(path);
                        existing = shell.CreateShortcut(path);
                        string previous = existing.TargetPath;
                        if (string.IsNullOrEmpty(previous) || !Same(previous, target)
                                || (string)existing.Arguments != "--launch-installed") continue;
                    } catch (Exception) { continue; } // Leave unrelated entries in place.
                    string icon = existing.IconLocation;
                    if (string.IsNullOrEmpty(icon) || icon.StartsWith(",", StringComparison.Ordinal)) {
                        existing.IconLocation = target + ",0";
                        existing.Save();
                    }
                    return;
                }
                string temporary = Temporary(desktop, ".lnk");
                try {
                    dynamic link = shell.CreateShortcut(temporary);
                    link.TargetPath = target;
                    link.Arguments = "--launch-installed";
                    link.IconLocation = target + ",0";
                    link.WorkingDirectory = paths.Program;
                    link.Description = Title;
                    link.Save();
                    File.Move(temporary, path);
                } finally { if (File.Exists(temporary)) File.Delete(temporary); }
                return;
            }
            throw new IOException("桌面上存在过多同名快捷方式。");
        }
        static void InstallLauncher(Paths paths, FileStream package, long size) {
            string destination = Path.Combine(paths.Program, Launcher);
            string temporary = Temporary(paths.Program, ".exe");
            try {
                package.Position = 0;
                using (var output = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                    byte[] buffer = new byte[65536];
                    long left = size;
                    while (left > 0) {
                        int got = package.Read(buffer, 0, (int)Math.Min(buffer.Length, left));
                        if (got == 0) throw new EndOfStreamException();
                        output.Write(buffer, 0, got);
                        left -= got;
                    }
                    output.Flush(true);
                }
                Publish(temporary, destination);
            } finally { if (File.Exists(temporary)) File.Delete(temporary); }
        }
        static void ClearStage(string path) {
            Plain(path);
            if (!Directory.Exists(path)) return;
            if (Directory.GetFileSystemEntries(path).Length != 0 &&
                    ReadSmall(Path.Combine(path, StageOwner)) != OwnerValue)
                throw new IOException("临时解包目录有不属于本安装器的内容。");
            // Do not recurse through a link even if it was introduced after an interruption.
            var folders = new Stack<string>();
            folders.Push(path);
            while (folders.Count > 0) {
                foreach (string item in Directory.GetFileSystemEntries(folders.Pop())) {
                    FileAttributes attr = File.GetAttributes(item);
                    if ((attr & FileAttributes.ReparsePoint) != 0)
                        throw new IOException("临时解包目录包含链接，请核对：" + item);
                    if ((attr & FileAttributes.Directory) != 0) folders.Push(item);
                }
            }
            Directory.Delete(path, true);
        }
        static string EntryName(string full) {
            const string prefix = Paths.Product + "/";
            if (!full.StartsWith(prefix, StringComparison.Ordinal) || full.IndexOf('\\') >= 0)
                throw new InvalidDataException("安装包目录结构不正确。");
            string relative = full.Substring(prefix.Length).TrimEnd('/');
            if (relative == "") return "";
            foreach (string part in relative.Split('/')) {
                if (part == "" || part == "." || part == ".." || part.EndsWith(" ") || part.EndsWith(".")
                        || part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
                    throw new InvalidDataException("安装包包含无效文件名。");
            }
            return relative.Replace('/', Path.DirectorySeparatorChar);
        }
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool CreateHardLink(string newName, string existingName, IntPtr security);

        static Dictionary<string, string> AssetHashes() {
            var result = new Dictionary<string, string>(StringComparer.Ordinal);
            using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("asset-hashes.tsv")) {
                if (stream == null) return result;
                using (var reader = new StreamReader(stream, Utf8)) {
                    string row;
                    while ((row = reader.ReadLine()) != null) {
                        int split = row.IndexOf('\t');
                        if (split != 64 || !Hash.IsMatch(row.Substring(0, split)))
                            throw new InvalidDataException("内置资产清单不完整。");
                        string name = row.Substring(split + 1);
                        if (!name.StartsWith("operator-ai/", StringComparison.Ordinal) &&
                            !name.StartsWith("local-ai/", StringComparison.Ordinal) &&
                            !name.StartsWith("_internal/browser-runtime/", StringComparison.Ordinal))
                            throw new InvalidDataException("内置资产位置无效。");
                        result.Add(EntryName(Paths.Product + "/" + name), row.Substring(0, split));
                    }
                }
            }
            return result;
        }
        static bool ReuseAsset(string previous, string target, string name, long length,
                              Dictionary<string, string> hashes) {
            string expected;
            if (previous == null || !hashes.TryGetValue(name, out expected)) return false;
            string source = Path.Combine(previous, name);
            try {
                Plain(source);
                // Keep the source open without sharing write/delete until the link exists.
                using (var input = new FileStream(source, FileMode.Open, FileAccess.Read, FileShare.Read,
                                                  262144, FileOptions.SequentialScan))
                using (var sha = SHA256.Create()) {
                    if (input.Length != length || Digest(sha.ComputeHash(input)) != expected) return false;
                    return CreateHardLink(target, source, IntPtr.Zero);
                }
            } catch (IOException) { return false; }
            catch (UnauthorizedAccessException) { return false; }
        }
        static void Files(ZipArchive archive, string directory, bool extract, string previous,
                          Action<int, string> progress) {
            var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var hashes = previous == null ? null : AssetHashes();
            long bytes = 0;
            foreach (var entry in archive.Entries) bytes = checked(bytes + entry.Length);
            long written = 0;
            int shown = -1;
            byte[] buffer = new byte[262144];
            foreach (var entry in archive.Entries) {
                string relative = EntryName(entry.FullName);
                if (relative.Length == 0) continue;
                if (!names.Add(relative) || relative == Complete || relative == StageOwner)
                    throw new InvalidDataException("安装包内有重复或保留的文件名。");
                string target = Path.Combine(directory, relative);
                if (entry.FullName.EndsWith("/")) {
                    if (extract) Directory.CreateDirectory(target);
                    continue;
                }
                if (extract) {
                    Directory.CreateDirectory(Path.GetDirectoryName(target));
                    if (ReuseAsset(previous, target, relative, entry.Length, hashes)) {
                        written += entry.Length;
                        int percent = 12 + (int)(82.0 * written / Math.Max(1L, bytes));
                        if (percent != shown) { shown = percent; progress(percent, "正在复用已核验的模型和浏览器文件…"); }
                        continue;
                    }
                    using (Stream input = entry.Open())
                    using (var output = new FileStream(target, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                        int count;
                        while ((count = input.Read(buffer, 0, buffer.Length)) != 0) {
                            output.Write(buffer, 0, count);
                            written += count;
                            int percent = 12 + (int)(82.0 * written / Math.Max(1L, bytes));
                            if (percent != shown) { shown = percent; progress(percent, "正在展开程序、模型和浏览器…"); }
                        }
                        if (output.Length != entry.Length) throw new InvalidDataException("解包的文件长度不符。");
                    }
                } else {
                    Plain(target);
                    FileInfo item = new FileInfo(target);
                    if (!item.Exists || item.Length != entry.Length)
                        throw new InvalidDataException("已安装的文件不完整：" + relative);
                }
            }
            if (!names.Contains(App) || !names.Contains("BUILD-INFO.json")
                    || !names.Contains("_internal") || !names.Contains("operator-ai") || !names.Contains("local-ai"))
                throw new InvalidDataException("安装包缺少应用、模型或浏览器组件。");
        }
        static void Install(Paths paths, string exe, bool launch, Action<int, string> progress) {
            LockRoot(paths, delegate {
                if (!Id.IsMatch(BuildInfo.ReleaseId) || !Hash.IsMatch(BuildInfo.ZipSha256))
                    throw new InvalidDataException("安装器构建标识无效。");
                CheckRoot(paths, true);
                if (AppRunning(paths))
                    throw new IOException("额度管理器仍在运行。请通过窗口正常关闭，随后重新打开安装包。");
                string versions = FilePath(Path.Combine(paths.Program, "versions"));
                string release = Path.Combine(versions, BuildInfo.ReleaseId);
                string stage = Path.Combine(versions, ".extracting");
                Plain(versions);
                Directory.CreateDirectory(versions);
                ClearStage(stage);
                string previous = File.Exists(Path.Combine(paths.Program, Pointer)) ?
                    FilePath(Path.GetDirectoryName(Current(paths))) : null;
                using (var package = File.OpenRead(exe)) {
                    long offset = package.Length - BuildInfo.PayloadLength;
                    if (offset <= 0 || BuildInfo.PayloadLength < 22) throw new InvalidDataException("安装包不完整。");
                    using (var payload = new Payload(package, offset, BuildInfo.PayloadLength)) {
                        progress(3, "正在校验安装包…");
                        using (var hash = SHA256.Create())
                            if (Digest(hash.ComputeHash(payload)) != BuildInfo.ZipSha256)
                                throw new InvalidDataException("安装包校验失败，请重新取得完整的安装包。");
                        payload.Position = 0;
                        using (var zip = new ZipArchive(payload, ZipArchiveMode.Read, true, Encoding.UTF8)) {
                            Plain(release);
                            if (Directory.Exists(release)) {
                                if (ReadSmall(Path.Combine(release, Complete)) != BuildInfo.ZipSha256)
                                    throw new InvalidDataException("同名版本目录已有不同的安装记录。");
                                Files(zip, release, false, null, progress);
                            } else {
                                Directory.CreateDirectory(stage);
                                WriteNew(Path.Combine(stage, StageOwner), OwnerValue);
                                try {
                                    Files(zip, stage, true, previous, progress);
                                    WriteNew(Path.Combine(stage, Complete), BuildInfo.ZipSha256);
                                    Directory.Move(stage, release);
                                } finally { ClearStage(stage); }
                            }
                        }
                    }
                    progress(96, "正在创建桌面入口…");
                    InstallLauncher(paths, package, offset);
                    Shortcut(paths);
                }
                string temporary = Temporary(paths.Program, ".txt");
                try {
                    WriteNew(temporary, BuildInfo.ReleaseId);
                    Publish(temporary, Path.Combine(paths.Program, Pointer));
                } finally { if (File.Exists(temporary)) File.Delete(temporary); }
                if (launch) { progress(100, "正在启动额度管理器…"); StartApp(paths); }
            });
        }
        [STAThread]
        static int Main(string[] args) {
            AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
            AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
            string exe = Assembly.GetExecutingAssembly().Location;
            bool quiet = Array.IndexOf(args, "--quiet") >= 0;
            try {
                if ((args.Length == 1 && args[0] == "--launch-installed") ||
                    (args.Length == 0 && string.Equals(Path.GetFileName(exe), Launcher,
                                                       StringComparison.OrdinalIgnoreCase) &&
                     File.Exists(Path.Combine(Path.GetDirectoryName(exe), Owner)))) {
                    Paths paths = Paths.FromLauncher(exe);
                    LockRoot(paths, delegate { CheckRoot(paths, false); StartApp(paths); });
                    return 0;
                }
                string test = null;
                bool launch = true;
                for (int i = 0; i < args.Length; i++) {
                    if (args[i] == "--quiet") continue;
                    if (args[i] == "--no-launch") launch = false;
                    else if (args[i] == "--test-root" && test == null && i + 1 < args.Length) {
                        string input = args[++i];
                        if (!Path.IsPathRooted(input) || Same(input, Path.GetPathRoot(input)))
                            throw new ArgumentException("测试目录必须使用绝对路径。");
                        test = Path.GetFullPath(input);
                    } else throw new ArgumentException("未知的安装参数。");
                }
                Paths target = new Paths(test);
                if (quiet) { Install(target, exe, launch, delegate {}); return 0; }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                using (var form = new InstallForm(BuildInfo.Version, target.Program)) {
                    form.Shown += delegate {
                        var worker = new Thread(delegate() {
                            try { Install(target, exe, launch, form.Progress); form.Finish(null); }
                            catch (Exception error) { form.Finish(error); }
                        });
                        worker.SetApartmentState(ApartmentState.STA);
                        worker.Start();
                    };
                    Application.Run(form);
                    return form.Ok ? 0 : 1;
                }
            } catch (Exception error) {
                if (quiet) Console.Error.WriteLine(error.Message);
                else MessageBox.Show(error.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
        }
    }

    internal sealed class InstallForm : Form {
        readonly Label status = new Label();
        readonly ProgressBar bar = new ProgressBar();
        bool done;
        internal bool Ok { get; private set; }
        internal InstallForm(string version, string path) {
            Text = "安装 DeepSeek 额度管理";
            using (Stream resource = Assembly.GetExecutingAssembly().GetManifestResourceStream("app.ico")) {
                if (resource != null) {
                    using (var image = new Icon(resource)) Icon = (Icon)image.Clone();
                }
            }
            Font = SystemFonts.MessageBoxFont;
            StartPosition = FormStartPosition.CenterScreen;
            AutoScaleMode = AutoScaleMode.Font;
            MinimumSize = Size = new Size(540, 210);
            MaximizeBox = false;
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, Padding = new Padding(16), ColumnCount = 1 };
            layout.Controls.Add(new Label { AutoSize = true, Text = "DeepSeek 额度管理  " + version });
            layout.Controls.Add(new Label { AutoSize = true, Text = path });
            status.AutoSize = true;
            status.Text = "准备安装";
            layout.Controls.Add(status);
            bar.Dock = DockStyle.Top;
            layout.Controls.Add(bar);
            Controls.Add(layout);
            FormClosing += delegate(object sender, FormClosingEventArgs e) { if (!done) e.Cancel = true; };
        }
        internal void Progress(int percent, string text) {
            BeginInvoke(new Action(delegate { status.Text = text; bar.Value = Math.Max(0, Math.Min(100, percent)); }));
        }
        internal void Finish(Exception error) {
            BeginInvoke(new Action(delegate {
                done = true;
                Ok = error == null;
                if (error != null) MessageBox.Show(this, error.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Error);
                Close();
            }));
        }
    }
}
