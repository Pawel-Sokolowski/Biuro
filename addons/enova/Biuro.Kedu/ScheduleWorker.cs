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
    private const string JobName = "Biuro — eksport KEDU";
    [Context] public Session Session { get; set; } = null!;
    [Context] public ScheduleParameters Parameters { get; set; } = null!;

    [Action("Biuro/KEDU — zainstaluj harmonogram", Mode = ActionMode.SingleSession | ActionMode.ConfirmSave)]
    public string Install()
    {
        string instance = Parameters.Instance.Trim();
        if (instance.Length == 0)
            throw new ArgumentException("Wskaż instancję Harmonogramu Zadań.");
        using var config = Session.Login.CreateSession(false, true, JobName);
        var existing = config.GetBusiness().TaskDefs.CreateView();
        existing.Condition = new FieldCondition.Equal("Name", JobName);
        if (existing.Cast<TaskDefinition>().Any())
            throw new InvalidOperationException("Harmonogram Biuro — eksport KEDU już istnieje.");

        using (var transaction = config.Logout(true))
        {
            var task = config.AddRow(new TaskDefinition("Pracownicy"));
            task.Name = JobName;
            task.IsVisibleInScheduler = true;
            task.OtherMethods = """
                [Soneta.Business.AutoAction("Eksport KEDU do Biuro", true)]
                public void BiuroKeduExport()
                {
                    Biuro.Kedu.ExportJob.Run(Session);
                }
                """;
            var schedule = config.AddRow(new ScheduleDefinition());
            schedule.Name = JobName;
            schedule.TaskDefinition = task;
            schedule.ScheduleType = ScheduleTypeEnum.UseCycleDefinition;
            schedule.DefaultAutoAction = false;
            schedule.AutoActionName = schedule.GetListAutoActionName().Single(a => a.MethodName == "BiuroKeduExport");
            schedule.CycleDefinition.Typ = DefinicjaCykluTyp.Dzienny;
            schedule.CycleDefinition.Czas = Parameters.Time;
            schedule.StartDate = Date.Today.AddDays(1);
            schedule.HzInstance = instance;
            schedule.Locked = true;
            transaction.CommitUI();
        }
        config.Save();
        return "Utworzono wyłączony harmonogram eksportu KEDU dla tej bazy.";
    }
}
