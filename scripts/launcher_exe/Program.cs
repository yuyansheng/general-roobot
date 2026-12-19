using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;

class Program
{
    static int Main(string[] args)
    {
        string exePath = Assembly.GetExecutingAssembly().Location;
        string exeName = Path.GetFileNameWithoutExtension(exePath).ToLowerInvariant();
        string key = exeName.StartsWith("dafeiyu-") ? exeName.Substring("dafeiyu-".Length) : exeName;
        string root = Path.GetDirectoryName(exePath);
        while (!string.IsNullOrEmpty(root) && !File.Exists(Path.Combine(root, "scripts", "start_components.ps1")))
        {
            root = Path.GetDirectoryName(root);
        }
        if (string.IsNullOrEmpty(root))
        {
            Console.WriteLine("Cannot find project root (scripts/start_components.ps1).");
            return 1;
        }

        string component = "all";
        if (key == "ollama") component = "ollama";
        else if (key == "feiyu") component = "feiyu";
        else if (key == "core") component = "core";
        else if (key == "launcher") component = "launcher";
        else if (key == "voice") component = "voice";
        else if (key == "qq-sdk") component = "qq_sdk";
        else if (key == "qq") component = "qq";
        else if (key == "pet") component = "pet";
        else if (key == "file") component = "file";
        else if (key == "data") component = "data";
        else if (key == "emoji") component = "emoji";
        else if (key == "logs") component = "logs";
        else if (key == "status") component = "status";
        else if (key == "log") component = "log";
        else if (key == "bot") component = "bot";
        else if (key == "all") component = "all";
        if (args.Length > 0)
        {
            component = args[0];
        }
        bool pause = args.Length == 0;

        string script = Path.Combine(root, "scripts", "start_components.ps1");
        var info = new ProcessStartInfo
        {
            FileName = "powershell.exe",
            Arguments = "-NoProfile -ExecutionPolicy Bypass -File \"" + script + "\" " + component,
            WorkingDirectory = root,
            UseShellExecute = false
        };
        using (Process process = Process.Start(info))
        {
            if (process == null)
            {
                Console.WriteLine("Failed to start PowerShell.");
                return 1;
            }
            process.WaitForExit();
            int exitCode = process.ExitCode;
            if (pause)
            {
                Console.WriteLine("Press Enter to close...");
                Console.ReadLine();
            }
            return exitCode;
        }
    }
}
