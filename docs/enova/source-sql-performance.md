# Pomiary zapytań Enovy i Płatnika

Uruchom z katalogu repozytorium na kopii bazy SQL Server z reprezentatywną
historią. Użyj środowiska z zależnościami z `requirements-enova.lock`,
sterownikiem Microsoft ODBC i kontem z uprawnieniami SELECT. Ustaw
`BIURO_SQLSERVER_PROFILE_DSN` na connection string wybranej bazy. Polecenia
uruchamiają wbudowane zapytania Biura, wypisują liczbę wierszy i statystyki IO
oraz czasu SQL Server. Data końcowa jest wyłączna.

```sh
python -m scripts.profile_source_sql enova-counts 2026-11-01 2026-12-01 --nip "$COMPANY_NIP" --ledger KPIR --vat
python -m scripts.profile_source_sql enova-declarations 2026-01-01 2027-01-01 --nip "$COMPANY_NIP"
python -m scripts.profile_source_sql platnik-monthly 2026-11-01 2026-12-01 --nip "$COMPANY_NIP"
python -m scripts.profile_source_sql platnik-annual 2025-01-01 2026-01-01 --nip "$COMPANY_NIP"
```

Dla Płatnika można powtarzać `--nip`. Dobierz ten sam okres i listę płatników
przed i po zmianie. Opcja `--plan wynik.sqlplan` zapisuje rzeczywisty plan do
nowego pliku i wymaga uprawnienia SHOWPLAN. Plik planu może zawierać parametry,
w tym NIP, i nazwy obiektów bazy. Przechowuj go lokalnie.

Porównaj logiczne odczyty i rzeczywistą liczbę wykonań operatorów dla miesiąca
i pełnego roku. W Enovie sprawdź powtarzające się odczyty Dziennika i
DokEwidencja oraz sortowania do TOP (1) w EDeklaracje i ETransmisje. W Płatniku
sprawdź liczbę odczytów ZESTAW_DOKUM oraz liczbę wierszy przed i po filtrze
okresu. Przed rozważeniem nowego indeksu porównaj jego klucze z istniejącymi.
