"""Read Płatnik payer symbols for an explicit, local information update."""
from collections import Counter, defaultdict

from app.integrations.platnik.gui_evidence import label
from app.integrations.platnik.holidays import connect, load, sql_operation
from app.integrations.platnik.insurance import scope_xml


PAYER_INFORMATION = """
    WITH Input AS (SELECT CAST(? AS xml) AS nips),
    Scope AS (
        SELECT n.value('(text())[1]', 'nvarchar(10)') AS nip
        FROM Input i CROSS APPLY i.nips.nodes('/p/n') AS refs(n)
    ), Symbols AS (
        SELECT ID, NAZWASKR,
               COUNT_BIG(*) OVER (PARTITION BY
                   LTRIM(RTRIM(CONVERT(nvarchar(256),NAZWASKR))) COLLATE Latin1_General_100_CI_AS) AS copies
        FROM dbo.PLATNIK WHERE ID > 0
    )
    SELECT TOP (100001) s.nip, p.NAZWASKR, p.copies
    FROM Symbols p
    CROSS APPLY (
        SELECT TOP (1) i.NIP FROM dbo.PLATN_IDENT i
        WHERE i.ID_PLATNIK=p.ID ORDER BY i.DATAOD DESC, i.ID DESC
    ) current_identity
    CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(
        UPPER(CONVERT(nvarchar(64),current_identity.NIP)), N'-',N''),N' ',N''),
        NCHAR(9),N''),NCHAR(10),N''),NCHAR(13),N''),NCHAR(160),N'') AS nip) clean
    JOIN Scope s ON s.nip=CASE WHEN LEFT(clean.nip,2)=N'PL'
        THEN SUBSTRING(clean.nip,3,64) ELSE clean.nip END
    ORDER BY s.nip,p.ID
"""


def read_payer_catalogue(nips):
    """Only current identities qualify, including payers without any sent sets."""
    skipped = dict.fromkeys(('missing_payer', 'ambiguous_payer', 'missing_symbol', 'ambiguous_symbol'), 0)
    scope = set(nips)
    if not scope:
        return [], skipped
    config = load()
    with sql_operation(config, 'Lista płatników do pobrania informacji'):
        connection = connect(config)
        try:
            rows = connection.cursor().execute(PAYER_INFORMATION, scope_xml(scope)).fetchall()
        finally:
            connection.close()
    if len(rows) > 100000:
        raise ValueError('Lista płatników Płatnika przekracza 100000 kartotek.')
    candidates = defaultdict(list)
    symbols = Counter()
    for nip, raw_symbol, copies in rows:
        if nip in scope:
            symbol = str(raw_symbol or '').strip()
            candidates[nip].append((symbol, copies))
            if symbol:
                symbols[label(symbol)] += 1
    plan = []
    for nip in sorted(scope):
        matches = candidates[nip]
        if not matches:
            skipped['missing_payer'] += 1
        elif len(matches) != 1:
            skipped['ambiguous_payer'] += 1
        else:
            symbol, copies = matches[0]
            if not symbol:
                skipped['missing_symbol'] += 1
            elif copies != 1 or symbols[label(symbol)] != 1:
                skipped['ambiguous_symbol'] += 1
            else:
                plan.append({'nip': nip, 'symbol': symbol})
    return plan, skipped
