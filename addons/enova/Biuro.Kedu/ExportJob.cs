using System.Security.Cryptography;
using System.Text;
using System.Xml.Linq;
using Soneta.Business;
using Soneta.Deklaracje;
using Soneta.Deklaracje.ZUS;

namespace Biuro.Kedu;

public static class ExportJob
{
    private static readonly XNamespace KeduNamespace = "http://www.zus.pl/2026/KEDU_5_7";

    private static readonly object LogLock = new();

    // Called by Harmonogram Zadań in the company's own enova session.
    public static void Run(Session owner)
    {
        var log = new Log("Biuro KEDU", false);
        try
        {
            WriteLog(log, "Rozpoczęto eksport KEDU.");
            Export(owner, log);
        }
        catch (Exception error)
        {
            WriteLog(log, $"Eksport KEDU nie zakończył się pomyślnie ({error.GetType().Name}).");
            throw;
        }
    }

    private static void Export(Session owner, Log log)
    {
        using var routes = KeduRoutes.Read();
        using var session = owner.Login.CreateSession(true, false, "Biuro KEDU — eksport");
        if (!routes.TryGetPayers(session, out string companyNip, out var allowed))
        {
            WriteLog(log, "Bieżąca baza nie ma zatwierdzonego mapowania KEDU.");
            return;
        }
        var today = Soneta.Types.Date.Today;
        var month = new DateTime(today.Year, today.Month, 1);
        var first = month.AddMonths(-1);
        var end = month.AddMonths(1);
        var view = session.GetDeklaracje().Deklaracje.CreateView();
        view.Condition = new FieldCondition.GreaterEqual("Okres.To", new Soneta.Types.Date(first.Year, first.Month, first.Day))
            & new FieldCondition.Less("Okres.To", new Soneta.Types.Date(end.Year, end.Month, end.Day));

        var directory = Path.Combine(routes.Share, "outbox", companyNip);
        var archive = Path.Combine(routes.Share, "zaimportowane", companyNip);
        Directory.CreateDirectory(directory);
        int published = 0;
        int skipped = 0;
        int unchanged = 0;
        int failed = 0;
        foreach (var declaration in view.OfType<DRA>().Where(row => row.Zatwierdzona && !row.Anulowany))
        {
            try
            {
                StringBuilder buffer = new();
                KEDU.ToStream(WersjePlikuKEDU.v15, buffer, declaration);
                string xml = buffer.ToString();
                var root = XDocument.Parse(xml).Root;
                if (root?.Name != KeduNamespace + "KEDU")
                    throw new InvalidDataException("Nieznana wersja dokumentu KEDU.");
                var payer = KeduRoutes.Nip(root.Elements(KeduNamespace + "ZUSDRA").Single()
                    .Element(KeduNamespace + "II")?.Element(KeduNamespace + "p1")?.Value);
                if (!allowed.Contains(payer))
                {
                    skipped++;
                    continue;
                }

                // Soneta changes the creation date in the envelope on every export.
                // Key the file by document content so reruns publish the same file once.
                string canonical = string.Join("\n", root.Elements().Where(e => e.Name != KeduNamespace + "naglowek.KEDU")
                    .Select(e => e.ToString(SaveOptions.DisableFormatting)));
                var hash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical))).ToLowerInvariant();
                string filename = hash + ".xml";
                string destination = Path.Combine(directory, filename);
                string imported = Path.Combine(archive, filename);
                if (File.Exists(destination) || File.Exists(imported))
                {
                    unchanged++;
                    continue;
                }
                string temporary = Path.Combine(directory, Guid.NewGuid().ToString("N") + ".tmp");
                try
                {
                    File.WriteAllText(temporary, xml, new UTF8Encoding(false));
                    if (File.Exists(imported))
                    {
                        unchanged++;
                        continue;
                    }
                    try
                    {
                        File.Move(temporary, destination);
                        published++;
                    }
                    catch (IOException) when (File.Exists(destination)) { unchanged++; }
                }
                finally { File.Delete(temporary); }
            }
            catch (Exception error) when (error is InvalidDataException or InvalidOperationException
                or IOException or System.Xml.XmlException or ArgumentException)
            {
                failed++;
                // Never put XML data or filesystem credentials in the scheduler log.
                WriteLog(log, $"Błąd eksportu zestawu ({error.GetType().Name}).");
            }
        }

        WriteLog(log, $"KEDU: zapisano {published}, już w udziale {unchanged}, bez dopasowania {skipped}, błędy {failed}.");
        if (failed > 0)
            throw new InvalidOperationException("Część zestawów KEDU nie została wyeksportowana. Sprawdź log zadania.");
    }

    internal static string? ReadSetting(string name) => Environment.GetEnvironmentVariable(name)
        ?? (OperatingSystem.IsWindows() ? Environment.GetEnvironmentVariable(name, EnvironmentVariableTarget.Machine) : null);

    private static void WriteLog(Log log, string message)
    {
        log.WriteLine(message);
        string? path = ReadSetting("BIURO_KEDU_ENOVA_LOG");
        if (string.IsNullOrEmpty(path) || !Path.IsPathFullyQualified(path)) return;
        try
        {
            lock (LogLock)
            {
                var file = new FileInfo(path);
                if (file.Exists && file.Length >= 256 * 1024)
                    File.Move(path, path + ".1", overwrite: true);
                File.AppendAllText(path, $"{DateTimeOffset.Now:yyyy-MM-dd HH:mm:ss zzz} {message}{Environment.NewLine}");
            }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            log.WriteLine($"Nie można zapisać lokalnego logu panelu ({error.GetType().Name}).");
        }
    }
}
