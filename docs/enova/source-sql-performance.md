# Pomiary zapytań Enovy i Płatnika

Uruchom z katalogu repozytorium na kopii bazy SQL Server z reprezentatywną
historią. Użyj środowiska z zależnościami z `requirements-enova.lock`,
sterownikiem Microsoft ODBC i kontem z uprawnieniami SELECT. Profiler wczytuje
`.env` Biura. Gdy nie ustawiono `BIURO_SQLSERVER_PROFILE_DSN`, używa `DB_URL`
do odczytania ustawień połączenia SQL Server zapisanych w Biurze. Dla Enovy
wybiera bazę z powiązania NIP, a dla Płatnika bazę z ustawień Płatnika.
Zapisane hasło wymaga klucza `BIO_ENCRYPTION_KEY`. Gdy w ustawieniach
brakuje zapisanego hasła, można podać parę `sql_user` i `sql_password` w `.env`.

Aby wskazać inną bazę SQL Server, ustaw `BIURO_SQLSERVER_PROFILE_DSN` w
`.env` lub w środowisku terminala. Polecenia wypisują liczbę wierszy oraz
statystyki IO i czasu SQL Server. Data końcowa jest wyłączna.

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
Po zapisaniu planu skrypt wypisuje najbardziej obciążone operatory według
logicznych odczytów, przeczytane i zwrócone wiersze oraz liczbę wykonań.
Pokazuje też szacunki SQL Server dotyczące brakujących indeksów. Raport nie
wypisuje wartości parametrów ani nie zmienia indeksów.

Porównaj logiczne odczyty i rzeczywistą liczbę wykonań operatorów dla miesiąca
i pełnego roku. W Enovie sprawdź powtarzające się odczyty Dziennika i
DokEwidencja oraz sortowania do TOP (1) w EDeklaracje i ETransmisje. W Płatniku
sprawdź liczbę odczytów ZESTAW_DOKUM oraz liczbę wierszy przed i po filtrze
okresu. Przed rozważeniem nowego indeksu porównaj jego klucze z istniejącymi.

## Pomiary całego zestawu odczytów

Dodaj `--workflow` do `enova-counts`, `platnik-monthly` lub `platnik-annual`.
Enova mierzy osobno dokumenty, deklaracje, listy płac, JPK, terminy kadrowe
i katalog typów dokumentów. Terminy kadrowe używają daty początkowej jako
daty odniesienia i takiego samego horyzontu jak adapter aplikacji. Płatnik
mierzy kartoteki płatników, deklaracje oraz, dla importu miesięcznego, dostępne
odczyty właścicieli i ubezpieczeń.

Ten tryb uruchamia wbudowane zapytania bez zapisywania wyników w Biurze.
Zakres Płatnika obejmuje NIP-y podane w poleceniu, więc przy wielu kartotekach
powiązanych z jedną firmą podaj każdy NIP oddzielnym `--nip`. Wyniki nie
obejmują lokalnej walidacji, zapisu, danych z pamięci podręcznej ani
niestandardowych zamienników SQL. Do zapisu planu pojedynczego zapytania
uruchom polecenie bez `--workflow`.

## Wszystkie firmy

```powershell
python -m scripts.profile_source_sql enova-counts 2026-11-01 2026-12-01 --all-companies --workflow --repeat 2
python -m scripts.profile_source_sql platnik-monthly 2026-11-01 2026-12-01 --all-companies --workflow --repeat 2
```

Tryb korzysta z konfiguracji Biura. Enova przechodzi kolejno przez zapisane
mapowania baz, dobiera formę księgowości i VAT dla danej firmy oraz wypisuje
medianę, p95, maksimum i sumę dla każdego etapu i całego odczytu w każdym
przebiegu. Nie wymusza czyszczenia pamięci podręcznej SQL Server. Płatnik
wykonuje jeden wspólny odczyt na przebieg, więc jego statystyki dotyczą
przebiegów całej partii. Pomiary wykluczają nieudane odczyty, które są
raportowane osobno. Tryb nie obsługuje jawnego DSN ani zapisu planów.

### Czas kompilacji a czas wykonania

Aby porównać dwa przebiegi samego zliczania dokumentów:

```powershell
python -m scripts.profile_source_sql enova-counts 2026-11-01 2026-12-01 --all-companies --repeat 2
```

Porównaj w obu przebiegach wiersze `[SQL Server compile]` i
`[SQL Server execution]`. Są to czasy zgłoszone przez SQL Server przez
`SET STATISTICS TIME`. Liczba próbek `n` może być mniejsza niż liczba
udanych odczytów, jeśli sterownik nie zwrócił komunikatu w rozpoznawanym
angielskim formacie. Jawne zero jest uwzględniane w statystykach.
