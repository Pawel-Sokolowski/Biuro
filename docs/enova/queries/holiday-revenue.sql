-- Accepted and pending personal annual PIT forms used for the ZUS holiday revenue check.
-- Return the stored XML to the server-side reader only. No raw XML is saved.
WITH Period AS (SELECT CAST(? AS date) AS DateFrom, CAST(? AS date) AS DateTo),
TaxReturns AS (
    SELECT d.ID, d.OkresTo
    FROM dbo.Deklaracje d
    LEFT JOIN dbo.DefDokumentow f ON f.ID = d.Definicja
    CROSS JOIN Period p
    CROSS APPLY (SELECT UPPER(REPLACE(REPLACE(
        LEFT(d.NumerSymbol, CHARINDEX(N'/', CONCAT(d.NumerSymbol, N'/')) - 1), N'-', N''), N' ', N'')) AS FormKey) n
    WHERE d.OkresTo >= p.DateFrom AND d.OkresTo < p.DateTo
      AND COALESCE(d.Deklaracja, 0) = 0
      AND (n.FormKey IN (N'PIT28', N'PIT36', N'PIT36L')
           OR UPPER(REPLACE(REPLACE(f.Symbol, N'-', N''), N' ', N'')) IN (N'PIT28', N'PIT36', N'PIT36L'))
)
SELECT r.ID AS source_id, YEAR(r.OkresTo) AS tax_year,
       d.Body AS declaration_xml, filing.accepted,
       CONVERT(nvarchar(64), TRY_CONVERT(datetimeoffset, u.Body.value(
           '(//*[local-name()="DataWytworzeniaPotwierdzenia"]/text())[1]', 'nvarchar(64)')), 127) AS accepted_at
FROM TaxReturns r
CROSS APPLY (
    SELECT TOP (1) x.ID, x.StatusEDeklaracji, x.Dokument, x.Potwierdzenie
    FROM dbo.EDeklaracje x WHERE x.Deklaracja = r.ID ORDER BY x.ID DESC
) e
CROSS APPLY (SELECT CAST(e.Dokument AS nvarchar(max)) AS Body, CAST(e.Potwierdzenie AS nvarchar(max)) AS Receipt) d
CROSS APPLY (SELECT TRY_CONVERT(xml, CASE WHEN LEFT(d.Receipt, 5) = N'<?xml' AND CHARINDEX(N'?>', d.Receipt) > 0
    THEN SUBSTRING(d.Receipt, CHARINDEX(N'?>', d.Receipt) + 2, 2147483647) ELSE d.Receipt END) AS Body) u
OUTER APPLY (
    SELECT TOP (1) x.StatusETransmisji FROM dbo.ETransmisje x
    WHERE x.EDeklaracja = e.ID AND x.Typ = 2 ORDER BY x.Czas DESC, x.ID DESC
) t
CROSS APPLY (SELECT CASE WHEN
    (t.StatusETransmisji = 200 OR (e.StatusEDeklaracji = 4 AND t.StatusETransmisji IS NULL))
    AND NULLIF(u.Body.value('(//*[local-name()="NumerReferencyjny"]/text())[1]', 'nvarchar(256)'), N'') IS NOT NULL
    THEN CAST(1 AS bit) ELSE CAST(0 AS bit) END AS accepted) filing
WHERE COALESCE(e.StatusEDeklaracji, 0) NOT IN (99, 100)
  AND (t.StatusETransmisji IS NULL OR t.StatusETransmisji < 400 OR t.StatusETransmisji > 499)
  AND (filing.accepted = 1 OR t.StatusETransmisji IN (200, 301, 302, 303, 304)
       OR e.StatusEDeklaracji IN (3, 4))
  AND DATALENGTH(d.Body) BETWEEN 1 AND 1000000
ORDER BY r.OkresTo, r.ID;
