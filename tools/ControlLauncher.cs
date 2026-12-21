// Console companion to Voice.exe. Keep the caller's working directory and
// inherited standard handles, including a pipe containing a UTF-8 JSON patch.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;

[assembly: AssemblyCompany("Voice Contributors")]
[assembly: AssemblyProduct("Voice")]
[assembly: AssemblyTitle("Voice Settings")]

internal static class ControlLauncher
{
    static string Quote(string value)
    {
        var text = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in value) {
            if (c == '\\') {
                slashes++;
                continue;
            }
            text.Append('\\', c == '"' ? slashes * 2 + 1 : slashes);
            text.Append(c);
            slashes = 0;
        }
        return text.Append('\\', slashes * 2).Append('"').ToString();
    }

    static int Main(string[] args)
    {
        var root = AppDomain.CurrentDomain.BaseDirectory;
        var command = new StringBuilder("-B -I -X utf8 -m voice.settings_cli");
        foreach (string arg in args) command.Append(' ').Append(Quote(arg));
        var info = new ProcessStartInfo {
            FileName = Path.Combine(root, @"runtime\python.exe"),
            Arguments = command.ToString(),
            UseShellExecute = false
        };
        foreach (string name in new string[] { "VOICE_CHAT_API_KEY", "VOICE_DISCORD_TOKEN",
                 "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QML2_IMPORT_PATH" })
            info.EnvironmentVariables.Remove(name);
        string asio = Path.Combine(root, @"runtime\Lib\site-packages\_sounddevice_data\portaudio-binaries\libportaudio64bit-asio.dll");
        if (!File.Exists(asio)) info.EnvironmentVariables.Remove("SD_ENABLE_ASIO");
        try {
            using (Process child = Process.Start(info)) {
                child.WaitForExit();
                return child.ExitCode;
            }
        } catch (Exception) {
            Console.Error.WriteLine("VoiceCtl could not start. Extract the complete Voice ZIP first.");
            return 1;
        }
    }
}
