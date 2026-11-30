"""Read the sent sets that Płatnik can retrieve by transmission identifier."""
from app.integrations.platnik.holidays import connect, load, sql_operation
from app.integrations.platnik.insurance import scope_xml
from app.utils.nip import normalize_nip


def pending_receipts(payers):
    config = load()
    with sql_operation(config, 'Lista zestawów oczekujących na potwierdzenie'):
        connection = connect(config)
        try:
            rows = connection.cursor().execute("""
                WITH Input AS (SELECT CAST(? AS xml) AS nips),
                Scope AS (
                    SELECT n.value('(text())[1]', 'nvarchar(10)') AS nip
                    FROM Input i CROSS APPLY i.nips.nodes('/p/n') AS refs(n)
                )
                SELECT TOP (5001) s.nip, p.ID, p.NAZWASKR, z.NUMER,
                       (SELECT COUNT(*) FROM dbo.ZESTAW other
                        WHERE other.ID_PLATNIK=p.ID AND other.NUMER=z.NUMER)
                FROM dbo.PLATNIK p
                CROSS APPLY (
                    SELECT TOP (1) i.NIP FROM dbo.PLATN_IDENT i
                    WHERE i.ID_PLATNIK=p.ID ORDER BY i.DATAOD DESC, i.ID DESC
                ) identity_row
                JOIN Scope s ON s.nip=REPLACE(REPLACE(LTRIM(RTRIM(identity_row.NIP)), '-', ''), ' ', '')
                JOIN dbo.ZESTAW z ON z.ID_PLATNIK=p.ID
                WHERE z.DATA_WYS IS NOT NULL AND z.DATA_POTW IS NULL
                  AND NULLIF(LTRIM(RTRIM(z.ID_POTW)), '') IS NOT NULL
                ORDER BY s.nip, p.ID, z.DATA_WYS DESC, z.NUMER DESC
            """, scope_xml(payers)).fetchall()
        finally:
            connection.close()
    if len(rows) > 5000:
        raise ValueError('Lista Płatnika przekracza 5000 zestawów oczekujących na potwierdzenie.')
    plan, identities = {}, {}
    for raw_nip, payer_id, symbol, number, copies in rows:
        nip = normalize_nip(raw_nip)
        symbol = str(symbol or '').strip()
        if not symbol or number is None or number < 1 or copies != 1:
            raise ValueError('Płatnik zwrócił zestaw bez jednoznacznego symbolu płatnika lub numeru zestawu.')
        if identities.setdefault(nip, payer_id) != payer_id:
            raise ValueError('W Płatniku są oczekujące zestawy w kilku kartotekach z tym samym NIP-em.')
        item = plan.setdefault(nip, {'nip': nip, 'symbol': symbol, 'sets': []})
        item['sets'].append(str(number))
    return list(plan.values())
