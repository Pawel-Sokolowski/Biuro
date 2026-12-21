using Biuro.Kedu;
using Soneta.Business;
using Soneta.Business.Db;
using Soneta.Types;

[assembly: Worker(typeof(BulkScheduleWorker), typeof(DBItems))]

namespace Biuro.Kedu;

public sealed class BulkScheduleParameters : ContextBase
{
    public BulkScheduleParameters(Context context) : base(context) { }
    [Caption("Instancja Harmonogramu Zadań")] public string Instance { get; set; } = "";
    [Caption("Codziennie o godzinie")] public Time Time { get; set; } = new(6, 0);
    [Caption("Włącz nowe harmonogramy")] public bool EnableOnCreate { get; set; }
}

public sealed class BulkScheduleWorker
{
    [Context] public Context Context { get; set; } = null!;
    [Context] public BulkScheduleParameters Parameters { get; set; } = null!;

    [Action("Biuro/KEDU — zainstaluj harmonogram w wybranych bazach",
        Mode = ActionMode.SingleSession | ActionMode.ReadOnlySession | ActionMode.Progress)]
    public string Install()
    {
        if (Context[typeof(DBItem[]), false] is not DBItem[] { Length: > 0 } databases)
            throw new InvalidOperationException("Zaznacz bazy, dla których chcesz zainstalować harmonogram.");

        string instance = ScheduleInstaller.ValidateInstance(Parameters.Instance);
        using var routes = KeduRoutes.Read();
        var log = new Log("Biuro KEDU — instalacja harmonogramów", true);
        int created = 0;
        int skipped = 0;
        int failed = 0;
        foreach (var database in databases)
        {
            string name = "Wybrana baza";
            try
            {
                if (database.GetObjectRight() == AccessRights.Denied)
                {
                    skipped++;
                    log.WriteLine("Pominięto bazę bez uprawnień dostępu.");
                    continue;
                }

                name = database.Name;
                using var target = new DBItemContext(database);
                target.Init();
                if (!routes.TryGetPayers(target.Session, out _, out _))
                {
                    skipped++;
                    log.WriteLine($"{name} — pominięto, brak zatwierdzonego mapowania KEDU.");
                    continue;
                }

                if (!ScheduleInstaller.TryInstall(target.Session, instance, Parameters.Time, Parameters.EnableOnCreate))
                {
                    skipped++;
                    log.WriteLine($"{name} — pominięto, istnieje już definicja zadania lub harmonogram.");
                    continue;
                }

                created++;
                string state = Parameters.EnableOnCreate ? "włączony" : "wyłączony";
                log.WriteLine($"{name} — utworzono harmonogram, stan {state}.");
            }
            catch (Exception error)
            {
                failed++;
                log.WriteLine($"{name} — błąd instalacji ({error.GetType().Name}).");
            }
        }

        string summary = $"Utworzono {created}, pominięto {skipped}, błędy {failed}.";
        log.WriteLine(summary);
        return $"{summary} Szczegóły są w dzienniku instalacji harmonogramów.";
    }
}
