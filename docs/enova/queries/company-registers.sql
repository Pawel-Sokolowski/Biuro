-- Biuro passes the same inclusive start and exclusive end as other Enova readers.
-- The standard register uses the active record on the day of import.
DECLARE @start date = ?, @finish date = ?;
DECLARE @today date = CONVERT(date, GETDATE());

IF OBJECT_ID('dbo.BiuroKartoteki', 'V') IS NOT NULL
BEGIN
    DECLARE @remaining nvarchar(60) = CASE WHEN COL_LENGTH('dbo.BiuroKartoteki', 'remaining_amount') IS NOT NULL
        THEN N'remaining_amount' ELSE N'NULL' END;
    DECLARE @viewQuery nvarchar(max) = N'SELECT kind, source_id, registration, vin, vat_percent, cost_percent,
        name, address, area_m2, cost_share, inventory_number, start_date, annual_rate,
        method, deductible_percent, ' + @remaining + N' AS remaining_amount, notes FROM dbo.BiuroKartoteki';
    EXEC sp_executesql @viewQuery;
    RETURN;
END;

DECLARE @vehicles nvarchar(max) = N'SELECT CAST(NULL AS nvarchar(10)) AS kind,
    CAST(NULL AS nvarchar(100)) AS source_id, CAST(NULL AS nvarchar(100)) AS registration,
    CAST(NULL AS nvarchar(100)) AS vin WHERE 1 = 0';
IF COL_LENGTH('dbo.Pojazdy', 'NrRejestracyjny') IS NULL
   AND COL_LENGTH('dbo.SrodkiTrwale', 'Nazwa') IS NULL
    THROW 50000, N'Brak obsługiwanych kartotek w bazie Enovy.', 1;
IF COL_LENGTH('dbo.Pojazdy', 'NrRejestracyjny') IS NOT NULL
BEGIN
    DECLARE @history nvarchar(max) = N'';
    DECLARE @vin nvarchar(100) = N'CAST(NULL AS nvarchar(100))';
    IF COL_LENGTH('dbo.VehiclesHis', 'Vehicle') IS NOT NULL
       AND COL_LENGTH('dbo.VehiclesHis', 'VIN') IS NOT NULL
       AND COL_LENGTH('dbo.VehiclesHis', 'AktualnoscFrom') IS NOT NULL
       AND COL_LENGTH('dbo.VehiclesHis', 'AktualnoscTo') IS NOT NULL
    BEGIN
        SET @history = N' OUTER APPLY (SELECT TOP (1) h.VIN FROM dbo.VehiclesHis h
            WHERE h.Vehicle = p.ID AND @today BETWEEN h.AktualnoscFrom AND h.AktualnoscTo
            ORDER BY h.AktualnoscFrom DESC, h.ID DESC) h';
        SET @vin = N'h.VIN';
    END;
    SET @vehicles = N'SELECT N''vehicles'' AS kind, CONVERT(nvarchar(100), p.ID) AS source_id,
        p.NrRejestracyjny AS registration, ' + @vin + N' AS vin FROM dbo.Pojazdy p' + @history
        + N' WHERE NULLIF(LTRIM(RTRIM(p.NrRejestracyjny)), N'''') IS NOT NULL';
    IF COL_LENGTH('dbo.Pojazdy', 'Wycofany') IS NOT NULL
        SET @vehicles += N' AND p.Wycofany = 0';
END;

DECLARE @assets nvarchar(max) = N'SELECT CAST(NULL AS nvarchar(20)) AS kind,
    CAST(NULL AS nvarchar(100)) AS source_id, CAST(NULL AS nvarchar(300)) AS name,
    CAST(NULL AS nvarchar(100)) AS inventory_number, CAST(NULL AS date) AS start_date,
    CAST(NULL AS decimal(7,4)) AS annual_rate, CAST(NULL AS nvarchar(40)) AS method WHERE 1 = 0';
IF COL_LENGTH('dbo.SrodkiTrwale', 'Nazwa') IS NOT NULL
   AND COL_LENGTH('dbo.SrodkiTrwale', 'NumerInwentarzowy') IS NOT NULL
BEGIN
    DECLARE @assetHistory nvarchar(max) = N'';
    DECLARE @rate nvarchar(100) = N'CAST(NULL AS decimal(7,4))';
    DECLARE @method nvarchar(max) = N'CAST(NULL AS nvarchar(40))';
    DECLARE @startDate nvarchar(max) = N'CAST(NULL AS date)';
    DECLARE @rateColumn sysname = CASE
        WHEN COL_LENGTH('dbo.SrodkiTrwaleHist', 'PodatkowaStawka') IS NOT NULL THEN N'PodatkowaStawka'
        WHEN COL_LENGTH('dbo.SrodkiTrwaleHist', 'Podatkowa_Stawka') IS NOT NULL THEN N'Podatkowa_Stawka' END;
    DECLARE @methodColumn sysname = CASE
        WHEN COL_LENGTH('dbo.SrodkiTrwaleHist', 'PodatkowaMetoda') IS NOT NULL THEN N'PodatkowaMetoda'
        WHEN COL_LENGTH('dbo.SrodkiTrwaleHist', 'Podatkowa_Metoda') IS NOT NULL THEN N'Podatkowa_Metoda' END;
    IF COL_LENGTH('dbo.SrodkiTrwale', 'DataRozpoczeciaAmortyzacjiPodatkowa') IS NOT NULL
        SET @startDate = N'CASE WHEN s.DataRozpoczeciaAmortyzacjiPodatkowa >= ''19000101''
                           THEN CONVERT(date, s.DataRozpoczeciaAmortyzacjiPodatkowa) END';
    IF COL_LENGTH('dbo.SrodkiTrwaleHist', 'Srodek') IS NOT NULL
       AND COL_LENGTH('dbo.SrodkiTrwaleHist', 'AktualnoscFrom') IS NOT NULL
       AND COL_LENGTH('dbo.SrodkiTrwaleHist', 'AktualnoscTo') IS NOT NULL
    BEGIN
        SET @assetHistory = N' OUTER APPLY (SELECT TOP (1) '
            + COALESCE(N'h.' + QUOTENAME(@rateColumn), N'NULL') + N' AS tax_rate, '
            + COALESCE(N'h.' + QUOTENAME(@methodColumn), N'NULL') + N' AS tax_method
            FROM dbo.SrodkiTrwaleHist h WHERE h.Srodek = s.ID
              AND @today BETWEEN h.AktualnoscFrom AND h.AktualnoscTo
            ORDER BY h.AktualnoscFrom DESC, h.ID DESC) h';
        SET @rate = N'CONVERT(decimal(7,4), 100 * h.tax_rate)';
        SET @method = N'CASE h.tax_method WHEN 0 THEN N''Brak'' WHEN 1 THEN N''Jednorazowa''
            WHEN 2 THEN N''Liniowa'' WHEN 3 THEN N''Degresywna'' END';
    END;
    SET @assets = N'SELECT N''depreciation'' AS kind, CONVERT(nvarchar(100), s.ID) AS source_id,
        s.Nazwa AS name, s.NumerInwentarzowy AS inventory_number, ' + @startDate + N' AS start_date, '
        + @rate + N' AS annual_rate, ' + @method + N' AS method FROM dbo.SrodkiTrwale s'
        + @assetHistory + N' WHERE NULLIF(LTRIM(RTRIM(s.Nazwa)), N'''') IS NOT NULL';
END;

DECLARE @query nvarchar(max) = N'
    WITH vehicles AS (' + @vehicles + N'), assets AS (' + @assets + N')
    SELECT kind, source_id, registration, vin, CAST(NULL AS nvarchar(300)) AS name,
        CAST(NULL AS nvarchar(100)) AS inventory_number, CAST(NULL AS date) AS start_date,
        CAST(NULL AS decimal(7,4)) AS annual_rate, CAST(NULL AS nvarchar(40)) AS method FROM vehicles
    UNION ALL
    SELECT kind, source_id, NULL, NULL, name, inventory_number, start_date, annual_rate, method FROM assets';
EXEC sp_executesql @query, N'@today date', @today;
