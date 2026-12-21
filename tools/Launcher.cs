// Windows' in-box .NET Framework compiler builds both entry points.
// The interpreter remains a normal console executable so QProcess has working pipes.
using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;
using System.Reflection;

[assembly: AssemblyCompany("Voice Contributors")]
[assembly: AssemblyProduct("Voice")]
#if PLUGINS
[assembly: AssemblyTitle("Voice Plugins")]
#else
[assembly: AssemblyTitle("Voice")]
#endif

internal static class Launcher
{
    [STAThread]
    static int Main(string[] args)
    {
        bool check = args.Length == 1 && args[0] == "--check";
        string root = AppDomain.CurrentDomain.BaseDirectory;
#if PLUGINS
        string module = "package_plugins";
#else
        string module = "voice";
#endif
        try {
            if (args.Length != 0 && !check) return 2;
            var info = new ProcessStartInfo {
                FileName = Path.Combine(root, @"runtime\python.exe"),
                WorkingDirectory = root,
                Arguments = "-B -X utf8 -m " + (check ? "package_check " + module : module),
                UseShellExecute = false,
                CreateNoWindow = true
            };
            // A different Qt installation in PATH must not load its own plugins here.
#if PLUGINS
            info.EnvironmentVariables.Remove("VOICE_CHAT_API_KEY");
            info.EnvironmentVariables.Remove("VOICE_DISCORD_TOKEN");
#endif
            info.EnvironmentVariables.Remove("QT_PLUGIN_PATH");
            info.EnvironmentVariables.Remove("QT_QPA_PLATFORM_PLUGIN_PATH");
            info.EnvironmentVariables.Remove("QML2_IMPORT_PATH");
            string asio = Path.Combine(root, @"runtime\Lib\site-packages\_sounddevice_data\portaudio-binaries\libportaudio64bit-asio.dll");
            if (!File.Exists(asio)) info.EnvironmentVariables.Remove("SD_ENABLE_ASIO");
            using (Process child = Process.Start(info)) {
                child.WaitForExit();
                if (child.ExitCode != 0 && !check)
                    ShowError(child.ExitCode.ToString());
                return child.ExitCode;
            }
        } catch (Exception e) {
            if (!check) ShowError(e.Message);
            return 1;
        }
    }

    static void ShowError(string detail)
    {
        MessageBox.Show("Voice 无法正常运行。请先完整解压，再重试。\n" +
                        "若最近改过插件，可在 Plugins.exe 中恢复上次配置。\n\n" + detail,
                        "Voice", MessageBoxButtons.OK, MessageBoxIcon.Error);
    }
}
