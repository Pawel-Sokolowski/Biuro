-- Annual owner revenue stored in Enova's Przychody oraz dochody dla form opodatkowania.
-- Read-only. Older schemas without these flat columns return no evidence.
DECLARE @start date = CAST(? AS date), @end date = CAST(? AS date);
IF COL_LENGTH('dbo.PrzychodyZDzial', 'Rok') IS NULL
   OR COL_LENGTH('dbo.PrzychodyZDzial', 'Pracownik') IS NULL
   OR COL_LENGTH('dbo.PrzychodyZDzial', 'KartaPodatkowaPrzychod') IS NULL
   OR COL_LENGTH('dbo.PrzychodyZDzial', 'RyczaltPrzychod') IS NULL
   OR COL_LENGTH('dbo.PrzychodyZDzial', 'WgOgolnychZasadPrzychod') IS NULL
   OR COL_LENGTH('dbo.PracHistorie', 'Pracownik') IS NULL
   OR COL_LENGTH('dbo.PracHistorie', 'NIP') IS NULL
   OR COL_LENGTH('dbo.Pracownicy', 'Typ') IS NULL
BEGIN
    SELECT CAST(NULL AS varchar(10)) AS nip, CAST(NULL AS int) AS tax_year,
           CAST(NULL AS decimal(16, 2)) AS revenue WHERE 1 = 0;
    RETURN;
END;

EXEC sys.sp_executesql N'
WITH RawIdentities AS (
    SELECT h.Pracownik, REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(
        UPPER(LTRIM(RTRIM(h.NIP))), N''-'', N''''), N'' '', N''''),
        NCHAR(9), N''''), NCHAR(10), N''''), NCHAR(13), N''''), NCHAR(160), N'''') AS value
    FROM dbo.PracHistorie h JOIN dbo.Pracownicy a ON a.ID = h.Pracownik AND a.Typ = 2
), Identities AS (
    SELECT Pracownik, CASE WHEN LEFT(value, 2) = N''PL'' THEN SUBSTRING(value, 3, 32) ELSE value END AS nip
    FROM RawIdentities
), Owners AS (
    SELECT Pracownik, MIN(nip) AS nip
    FROM Identities
    WHERE LEN(nip) = 10 AND nip COLLATE Latin1_General_100_BIN2 NOT LIKE N''%[^0-9]%''
    GROUP BY Pracownik HAVING COUNT(DISTINCT nip) = 1
), UniqueNips AS (
    SELECT nip FROM Owners GROUP BY nip HAVING COUNT(*) = 1
)
SELECT o.nip, r.Rok AS tax_year,
       CAST(COALESCE(r.KartaPodatkowaPrzychod, 0) + COALESCE(r.RyczaltPrzychod, 0)
            + COALESCE(r.WgOgolnychZasadPrzychod, 0) AS decimal(16, 2)) AS revenue
FROM dbo.PrzychodyZDzial r JOIN Owners o ON o.Pracownik = r.Pracownik
JOIN UniqueNips n ON n.nip = o.nip
WHERE r.Rok >= YEAR(@start) AND r.Rok < YEAR(@end)
  AND (COALESCE(r.KartaPodatkowaPrzychod, 0) <> 0 OR COALESCE(r.RyczaltPrzychod, 0) <> 0
       OR COALESCE(r.WgOgolnychZasadPrzychod, 0) <> 0)
ORDER BY o.nip, r.Rok;',
N'@start date, @end date', @start, @end;
