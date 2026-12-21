using Biuro.Kedu;
using Soneta.Business;
using Soneta.Business.Db;
using Soneta.Core;
using Soneta.Core.Schedule;
using Soneta.Kadry;
using Soneta.Types;

[assembly: Worker(typeof(ScheduleWorker), typeof(Pracownicy))]

namespace Biuro.Kedu;

public sealed class ScheduleParameters : ContextBase
{
    public ScheduleParameters(Context context) : base(context) { }
    [Caption("Instancja Harmonogramu Zadań")] public string Instance { get; set; } = "";
    [Caption("Codziennie o godzinie")] public Time Time { get; set; } = new(6, 0);
}

public sealed class ScheduleWorker
{
    [Context] public Session Session { get; set; } = null!;
    [Context] public ScheduleParameters Parameters { get; set; } = null!;

    [Action("Biuro/KEDU — zainstaluj harmonogram", Mode = ActionMode.SingleSession | ActionMode.ConfirmSave)]
    public string Install()
    {
        string instance = ScheduleInstaller.ValidateInstance(Parameters.Instance);
        if (!ScheduleInstaller.TryInstall(Session, instance, Parameters.Time, enabled: false))
            throw new InvalidOperationException("Harmonogram Biuro — eksport KEDU już istnieje.");
        return "Utworzono wyłączony harmonogram eksportu KEDU dla tej bazy.";
    }
}

internal static class ScheduleInstaller
{
    private const string JobName = "Biuro — eksport KEDU";

    internal static string ValidateInstance(string value)
    {
        string instance = value.Trim();
        if (instance.Length == 0)
            throw new ArgumentException("Wskaż instancję Harmonogramu Zadań.");
        return instance;
    }

    internal static bool TryInstall(Session owner, string instance, Time time, bool enabled)
    {
        using var config = owner.Login.CreateSession(false, true, JobName);
        var existing = config.GetBusiness().TaskDefs.CreateView();
        existing.Condition = new FieldCondition.Equal("Name", JobName);
        if (existing.Cast<TaskDefinition>().Any() || config.GetCore().ScheduleDefs.ByName[JobName] is not null)
            return false;

        TaskDefinition task;
        ScheduleDefinition schedule;
        using (var transaction = config.Logout(true))
        {
            task = config.AddRow(new TaskDefinition("Pracownicy"));
            task.Name = JobName;
            task.IsVisibleInScheduler = true;
            task.OtherMethods = """
                [Soneta.Business.AutoAction("Eksport KEDU do Biuro", true)]
                public void BiuroKeduExport()
                {
                    Biuro.Kedu.ExportJob.Run(Session);
                }
                """;
            schedule = config.AddRow(new ScheduleDefinition());
            schedule.Name = JobName;
            schedule.TaskDefinition = task;
            schedule.ScheduleType = ScheduleTypeEnum.UseCycleDefinition;
            schedule.DefaultAutoAction = false;
            schedule.AutoActionName = schedule.GetListAutoActionName().Single(a => a.MethodName == "BiuroKeduExport");
            schedule.CycleDefinition.Typ = DefinicjaCykluTyp.Dzienny;
            schedule.CycleDefinition.Czas = time;
            schedule.StartDate = Date.Today.AddDays(1);
            schedule.HzInstance = instance;
            schedule.Locked = !enabled;
            transaction.CommitUI();
        }
        if (enabled)
        {
            // Save the definitions and the first call together using the native HZ action.
            new TaskDefinitionRunScheduleWorker { TaskDefinition = task }.RunScheduleDefs();
            if (schedule.ScheduleItems.IsEmpty)
                throw new InvalidOperationException("Harmonogram Zadań nie zaplanował pierwszego wywołania.");
        }
        config.Save();
        return true;
    }
}
