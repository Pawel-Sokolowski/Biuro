using System.Globalization;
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
    private const string TransferFolder = "1.DO PŁATNIKA";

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

        string share = Path.GetFullPath(routes.Share);
        string transferRoot = TransferRoot(share);
        string legacyPending = Path.Combine(share, "outbox", companyNip);
        string legacyImported = Path.Combine(share, "zaimportowane", companyNip);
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
                var dra = root.Elements(KeduNamespace + "ZUSDRA").Single();
                var payer = KeduRoutes.Nip(dra.Element(KeduNamespace + "II")?.Element(KeduNamespace + "p1")?.Value);
                if (!allowed.Contains(payer))
                {
                    skipped++;
                    continue;
                }

                var period = SettlementMonth(dra);
                string directory = Path.Combine(transferRoot, period.ToString("yyyy", CultureInfo.InvariantCulture),
                    period.ToString("yyyy.MM", CultureInfo.InvariantCulture));

                // Soneta changes the creation date in the envelope on every export.
                // Key the file by document content so reruns publish the same file once.
                string canonical = string.Join("\n", root.Elements().Where(e => e.Name != KeduNamespace + "naglowek.KEDU")
                    .Select(e => e.ToString(SaveOptions.DisableFormatting)));
                var hash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical))).ToLowerInvariant();
                string filename = hash + ".xml";
                string destination = Path.Combine(directory, filename);
                string[] duplicates =
                [
                    destination,
                    Path.Combine(directory, "wprowadzone", filename),
                    Path.Combine(legacyPending, filename),
                    Path.Combine(legacyImported, filename)
                ];
                if (duplicates.Any(File.Exists))
                {
                    unchanged++;
                    continue;
                }
                Directory.CreateDirectory(directory);
                string temporary = Path.Combine(directory, Guid.NewGuid().ToString("N") + ".tmp");
                try
                {
                    File.WriteAllText(temporary, xml, new UTF8Encoding(false));
                    if (duplicates.Any(File.Exists))
                    {
                        unchanged++;
                        continue;
                    }
                    try
                    {
                        File.Move(temporary, destination);
                        published++;
                    }
                    catch (IOException) when (duplicates.Any(File.Exists)) { unchanged++; }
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

    private static string TransferRoot(string share)
    {
        char[] separators = [Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar];
        string trimmed = share.TrimEnd(separators);
        // GetFileName returns an empty string for a UNC share root.
        string name = trimmed[(trimmed.LastIndexOfAny(separators) + 1)..];
        return string.Equals(name, TransferFolder, StringComparison.OrdinalIgnoreCase)
            ? share : Path.Combine(share, TransferFolder);
    }

    private static DateOnly SettlementMonth(XElement dra)
    {
        var field = dra.Elements(KeduNamespace + "I").Elements(KeduNamespace + "p2")
            .Elements(KeduNamespace + "p2").Single();
        string value = field.Value.Trim();
        if (field.HasElements || value.Length != 6 || !value.All(char.IsAsciiDigit)
            || !DateOnly.TryParseExact(value, "MMyyyy", CultureInfo.InvariantCulture, DateTimeStyles.None, out var period))
            throw new InvalidDataException("Nieprawidłowy miesiąc rozliczeniowy w deklaracji DRA.");
        return period;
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
