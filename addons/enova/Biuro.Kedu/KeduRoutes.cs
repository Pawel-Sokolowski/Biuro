using System.Text.Json;
using Soneta.Business;
using Soneta.Business.App;
using Soneta.Core;

namespace Biuro.Kedu;

internal sealed class KeduRoutes : IDisposable
{
    private readonly JsonDocument document;

    private KeduRoutes(string share, JsonDocument document)
    {
        Share = share;
        this.document = document;
    }

    internal string Share { get; }

    internal static KeduRoutes Read()
    {
        string share = ExportJob.ReadSetting("BIURO_KEDU_SHARE")
            ?? throw new InvalidOperationException("Ustaw BIURO_KEDU_SHARE dla konta usługi Harmonogramu.");
        if (!Path.IsPathFullyQualified(share))
            throw new InvalidOperationException("BIURO_KEDU_SHARE wymaga pełnej ścieżki UNC lub lokalnej.");

        var document = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(share, "routes.json")));
        try
        {
            if (document.RootElement.GetProperty("version").GetInt32() != 1)
                throw new InvalidDataException("Nieobsługiwana wersja mapowania KEDU.");
            if (document.RootElement.GetProperty("companies").ValueKind != JsonValueKind.Object)
                throw new InvalidDataException("Nieprawidłowa lista firm w mapowaniu KEDU.");
            return new KeduRoutes(share, document);
        }
        catch
        {
            document.Dispose();
            throw;
        }
    }

    internal bool TryGetPayers(Session session, out string companyNip, out HashSet<string> payers)
    {
        companyNip = Nip(session.GetCore().Config.Firma.Pieczątka.NIP);
        payers = [];
        if (!document.RootElement.GetProperty("companies").TryGetProperty(companyNip, out var route))
            return false;
        if (session.Login.Database is not SqlDatabase database ||
            !string.Equals(route.GetProperty("database").GetString(), database.DatabaseName,
                StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("Nazwa bieżącej bazy enova różni się od zapisanej w mapowaniu KEDU.");
        payers = route.GetProperty("payers").EnumerateArray().Select(payer => Nip(payer.GetString())).ToHashSet();
        return payers.Count > 0;
    }

    internal static string Nip(string? value)
    {
        string digits = new((value ?? "").Where(char.IsAsciiDigit).ToArray());
        if (digits.Length != 10)
            throw new InvalidDataException("Brak dziesięciocyfrowego NIP-u.");
        return digits;
    }

    public void Dispose() => document.Dispose();
}
