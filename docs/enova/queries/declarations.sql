-- Bundled accounting declaration reader. Verified tables: Soneta EnovaDB Deklaracje.business.xml.
-- Read only; latest numbered declaration/correction per reporting month and normalized form.
-- Personal annual forms retain distinct source IDs even when the recipient is unavailable.
-- Internal enum values verified in Soneta.Deklaracje 2506.0.0, 2606.0.1, 2610.0.2.
-- Enova states and MF response codes are separate namespaces.
-- Transmission attempts are NOT declaration submission dates. Stamp is rowversion, not a date.
-- Only MF response 200 plus a downloaded UPO reference counts as accepted.
WITH Parameters AS (
    SELECT CAST(? AS date) AS DateFrom, CAST(? AS date) AS DateTo
),
Months AS (
    SELECT DateFrom AS MonthStart FROM Parameters WHERE DateFrom < DateTo
    UNION ALL
    SELECT DATEADD(month, 1, m.MonthStart)
    FROM Months AS m CROSS JOIN Parameters AS p
    WHERE DATEADD(month, 1, m.MonthStart) < p.DateTo
),
RawNips AS (
    SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(LTRIM(RTRIM(NIP))),
           N'-', N''), N' ', N''), NCHAR(9), N''), NCHAR(10), N''), NCHAR(13), N''), NCHAR(160), N'') AS Value
    FROM dbo.HstDanychFirmy
    WHERE Termin=(SELECT MAX(Termin) FROM dbo.HstDanychFirmy WHERE Termin<=CONVERT(date,GETDATE()))
),
NormalizedNips AS (
    SELECT CASE WHEN LEFT(Value, 2) = N'PL' THEN SUBSTRING(Value, 3, 32) ELSE Value END AS nip
    FROM RawNips
),
ValidNips AS (
    SELECT DISTINCT nip FROM NormalizedNips
    WHERE LEN(nip) = 10 AND nip NOT LIKE N'%[^0-9]%'
),
Company AS (
    SELECT nip FROM ValidNips
    UNION ALL
    -- Worker supplies the saved company mapping only when company history has no valid NIP.
    -- Never reinterpret PESEL or replace a conflicting valid NIP.
    SELECT mapped.nip
    FROM (SELECT CONVERT(nvarchar(32), SESSION_CONTEXT(N'biuro_company_nip')) AS nip) mapped
    WHERE LEN(mapped.nip) = 10 AND mapped.nip NOT LIKE N'%[^0-9]%'
      AND NOT EXISTS (SELECT 1 FROM ValidNips)
),
SourceDocuments AS (
    SELECT d.ID, d.OkresTo, d.NumerNumer, d.NumerSymbol, d.Bufor, d.Podmiot, d.PodmiotType,
           COALESCE(NULLIF(UPPER(REPLACE(REPLACE(e.XmlDocument.value(
               '(//*[local-name()="KodFormularza"]/text())[1]', 'nvarchar(64)'), N'-', N''), N' ', N'')), N''),
               CASE WHEN nr.FormKey IN (N'CIT8', N'CIT8R', N'CIT8E', N'PIT11', N'PIT4R', N'PIT8AR',
                                        N'PIT28', N'PIT36', N'PIT36L') THEN nr.FormKey END,
               NULLIF(UPPER(REPLACE(REPLACE(f.Symbol, N'-', N''), N' ', N'')), N''), nr.FormKey) AS FormKey,
           e.ID AS ElectronicID, e.StatusEDeklaracji
    FROM dbo.Deklaracje d
    LEFT JOIN dbo.DefDokumentow f ON f.ID = d.Definicja
    OUTER APPLY (
        SELECT TOP (1) x.ID, x.StatusEDeklaracji,
               TRY_CONVERT(xml, CASE WHEN LEFT(CAST(x.Dokument AS nvarchar(max)), 5) = N'<?xml' AND CHARINDEX(N'?>', CAST(x.Dokument AS nvarchar(max))) > 0
                   THEN SUBSTRING(CAST(x.Dokument AS nvarchar(max)), CHARINDEX(N'?>', CAST(x.Dokument AS nvarchar(max))) + 2, 2147483647) ELSE CAST(x.Dokument AS nvarchar(max)) END) AS XmlDocument
        FROM dbo.EDeklaracje x WHERE x.Deklaracja = d.ID ORDER BY x.ID DESC
    ) e
    CROSS APPLY (SELECT UPPER(REPLACE(REPLACE(
        LEFT(d.NumerSymbol, CHARINDEX(N'/', CONCAT(d.NumerSymbol, N'/')) - 1), N'-', N''), N' ', N'')) AS FormKey) nr
    CROSS JOIN Parameters p
    WHERE d.OkresTo >= p.DateFrom AND d.OkresTo < p.DateTo
      AND (d.Deklaracja IS NULL OR d.Deklaracja = 0)
),
Forms AS (
    SELECT *, CASE
        WHEN FormKey IN (N'VAT7', N'VAT7K', N'VAT7D') THEN N'VAT'
        WHEN FormKey IN (N'VATUE', N'VATUEK') THEN N'VAT-UE'
        WHEN FormKey IN (N'PIT5', N'PIT5L', N'PIT', N'PPE') THEN N'PIT'
        WHEN FormKey IN (N'CIT2', N'CIT') THEN N'CIT'
        WHEN FormKey IN (N'CIT8', N'CIT8R') THEN N'CIT-8'
        WHEN FormKey = N'CIT8E' THEN N'CIT-8E'
        WHEN FormKey IN (N'PIT11', N'PIT4R', N'PIT8AR', N'PIT28', N'PIT36', N'PIT36L')
            THEN STUFF(FormKey, 4, 0, N'-')
        WHEN FormKey IN (N'VAT8', N'VAT9M', N'VAT12', N'VAT27') THEN STUFF(FormKey, 4, 0, N'-')
        ELSE NULL END AS FormName
    FROM SourceDocuments
),
Ranked AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY YEAR(OkresTo), MONTH(OkresTo), FormName,
                                CASE WHEN FormName IN (N'PIT-11', N'PIT-28', N'PIT-36', N'PIT-36L') THEN ID ELSE 0 END
                                ORDER BY NumerNumer DESC, ID DESC) AS Position
    FROM Forms WHERE FormName IS NOT NULL
),
Results AS (
    SELECT d.*, t.StatusETransmisji, x.Confirmation,
           x.Confirmation.value('(//*[local-name()="NumerReferencyjny"]/text())[1]', 'nvarchar(256)') AS Receipt,
           employee.ID AS EmployeeID,
           COALESCE(employee_name.Name, recipient_name.Name) AS EmployeeName
    FROM Ranked d
    LEFT JOIN dbo.EDeklaracje e ON e.ID = d.ElectronicID
    -- Podmiot is polymorphic. A record with the same ID in a different table
    -- cannot identify an employee.
    LEFT JOIN dbo.Pracownicy employee ON d.FormName = N'PIT-11'
        AND d.PodmiotType = N'Pracownicy' AND employee.ID = d.Podmiot
    CROSS APPLY (SELECT NULLIF(LTRIM(RTRIM(employee.Imie)), N'') + N' '
        + NULLIF(LTRIM(RTRIM(employee.Nazwisko)), N'') AS Name) employee_name
    -- For older filings without an employee link, read only the taxpayer name
    -- from the filed PIT-11. Podmiot1 is the payer, and UPO identifies the filing.
    CROSS APPLY (SELECT CASE WHEN d.FormName = N'PIT-11' AND employee_name.Name IS NULL
        THEN LTRIM(CAST(e.Dokument AS nvarchar(max))) END AS Body) filing
    CROSS APPLY (SELECT TRY_CONVERT(xml, CASE WHEN LEFT(filing.Body, 5) = N'<?xml' AND CHARINDEX(N'?>', filing.Body) > 0
        THEN SUBSTRING(filing.Body, CHARINDEX(N'?>', filing.Body) + 2, 2147483647) ELSE filing.Body END) AS Document) xml_filing
    CROSS APPLY (SELECT NULLIF(LTRIM(RTRIM(xml_filing.Document.value(
        '(/*[local-name()="Deklaracja"]/*[local-name()="Podmiot2"]/*[local-name()="OsobaFizyczna"]/*[local-name()="ImiePierwsze"]/text())[1]', 'nvarchar(64)'))), N'') + N' '
        + NULLIF(LTRIM(RTRIM(xml_filing.Document.value(
        '(/*[local-name()="Deklaracja"]/*[local-name()="Podmiot2"]/*[local-name()="OsobaFizyczna"]/*[local-name()="Nazwisko"]/text())[1]', 'nvarchar(128)'))), N'') AS Name) recipient_name
    CROSS APPLY (SELECT CAST(e.Potwierdzenie AS nvarchar(max)) AS Body) u
    CROSS APPLY (SELECT TRY_CONVERT(xml, CASE WHEN LEFT(u.Body, 5) = N'<?xml' AND CHARINDEX(N'?>', u.Body) > 0
        THEN SUBSTRING(u.Body, CHARINDEX(N'?>', u.Body) + 2, 2147483647) ELSE u.Body END) AS Confirmation) x
    OUTER APPLY (
        SELECT TOP (1) x.StatusETransmisji FROM dbo.ETransmisje x
        WHERE x.EDeklaracja = d.ElectronicID AND x.Typ = 2 ORDER BY x.Czas DESC, x.ID DESC
    ) t
    WHERE d.Position = 1
)
SELECT c.nip, CONVERT(char(7), d.OkresTo, 120) AS miesiac,
       CASE WHEN d.FormName IN (N'PIT-11', N'PIT-4R', N'PIT-8AR') THEN N'payroll'
            ELSE N'accounting' END AS department, d.FormName AS form, d.FormKey AS form_variant,
       CONVERT(nvarchar(32), d.ID) AS source_id,
       CASE WHEN d.EmployeeName IS NOT NULL THEN CONVERT(nvarchar(32), d.EmployeeID) END AS employee_id,
       d.EmployeeName AS employee_name,
       CASE WHEN d.NumerSymbol LIKE N'%/%' THEN d.NumerSymbol END AS document_number,
       CASE WHEN d.StatusEDeklaracji = 100 THEN N'cancelled'
            WHEN d.StatusETransmisji BETWEEN 400 AND 499 THEN N'rejected'
            WHEN d.StatusEDeklaracji = 99 THEN N'failed'
            WHEN d.StatusETransmisji = 200 AND NULLIF(d.Receipt, N'') IS NOT NULL THEN N'accepted'
            WHEN d.StatusEDeklaracji = 4 AND d.StatusETransmisji IS NULL
                 AND NULLIF(d.Receipt, N'') IS NOT NULL THEN N'accepted'
            WHEN d.StatusETransmisji IN (301,302,303,304) THEN N'processing'
            WHEN d.StatusEDeklaracji = 1 OR d.ElectronicID IS NULL THEN N'prepared'
            WHEN d.StatusEDeklaracji = 2 THEN N'not_sent'
            WHEN d.StatusEDeklaracji = 3 THEN N'sent'
            ELSE N'unknown' END AS status,
       CAST(NULL AS datetime) AS sent_at,
       -- Data utworzenia dokumentu w Enovie (miesiac to okres rozliczeniowy,
       -- więc bez tego nie widać, kiedy deklaracja powstała). Kolumna opcjonalna:
       -- odczyt działa także bez niej.
       CONVERT(nvarchar(64), TRY_CONVERT(datetimeoffset, (SELECT TOP (1) y.Wartosc
           FROM (SELECT CAST(NULL AS nvarchar(64)) AS Wartosc) y WHERE 1 = 0)), 127) AS created_at,
       COALESCE(d.Receipt, N'') AS upo,
       CONVERT(nvarchar(64), TRY_CONVERT(datetimeoffset, d.Confirmation.value('(//*[local-name()="DataWytworzeniaPotwierdzenia"]/text())[1]', 'nvarchar(64)')), 127) AS upo_at,
       CONCAT(N'Enova=', d.StatusEDeklaracji, N'; MF=', d.StatusETransmisji) AS raw_status
FROM Results d CROSS JOIN Company c
ORDER BY d.OkresTo, d.FormName
OPTION (MAXRECURSION 36);
