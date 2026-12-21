# Biuro

Biuro to aplikacja Windows dla biura rachunkowego. Pracownicy obsługują klientów, rozliczenia, kadry, faktury i pocztę w jednym oknie. Wspólna usługa Biuro łączy stanowiska przez HTTPS z PostgreSQL i uruchamia zadania integracyjne w tle.

[Instalacja i aktualizacja](#instalacja-i-aktualizacja) · [Integracje](#integracje-i-automatyzacja) · [Transfer KEDU](#transfer-kedu) · [Instrukcja modułów](docs/user-guide.md)

## Widok miesięczny

W Księgowości i Kadrach wybierasz miesiąc, pracownika i etap. Licznik nad tabelą i numeracja **LP.** pokazują aktualnie wyświetlane firmy. W jednym wierszu widać komplet dokumentów, etap i przypisany czas pracy. Księgowość pokazuje również VAT, numer faktury i datę rozliczenia.

[![Księgowość w Biuro z numerami klientów, filtrami i statusem dokumentów](docs/screenshots/widok-miesieczny.png)](docs/screenshots/widok-miesieczny.png)

## Galeria

Zrzuty pochodzą z Biuro uruchomionego na fikcyjnych danych. Kliknij obraz, żeby zobaczyć pełny rozmiar.

| Pulpit | Sprawdzanie |
| --- | --- |
| [![Pulpit Biuro z zadaniami, kalendarzem i kompletnością dokumentów](docs/screenshots/pulpit.png)](docs/screenshots/pulpit.png) | [![Tabela Sprawdzania z dokumentami pogrupowanymi według typu](docs/screenshots/sprawdzanie.png)](docs/screenshots/sprawdzanie.png) |
| Podsumowanie miesiąca, zadania i nadchodzące terminy. | Zestawienia dokumentów, porównanie okresów oraz kontrola deklaracji i UPO. |
| **Klienci → Kartoteki** | **Faktury** |
| [![Kartoteki środków trwałych, pojazdów i lokali wybranej firmy](docs/screenshots/kartoteki.png)](docs/screenshots/kartoteki.png) | [![Faktury wystawione z numerami, kwotami i saldem](docs/screenshots/faktury.png)](docs/screenshots/faktury.png) |
| Środki trwałe, pozostała amortyzacja, pojazdy i udziały w kosztach lokali. | Faktury robocze i wystawione, rozliczanie płatności, KSeF i eksport PDF. |

<details>
<summary>Kadry — widok miesięczny</summary>

[![Kadry w Biuro z liczbą umów, etapem i czasem pracy](docs/screenshots/kadry.png)](docs/screenshots/kadry.png)

</details>

## Integracje i automatyzacja

- **SaldeoSMART.** Worker sprawdza listę operacji i potwierdza komplety dokumentów. Zbiorcze rozliczenie poprzedniego miesiąca zasila etap **Wysłane wyniki** osobno w Księgowości i Kadrach. Biuro dopasowuje skrót firmy z ostatniego nawiasu i zachowuje datę pierwszego wykrycia. [Monitoring Saldeo](docs/saldeo-worker.md)
- **Enova365.** Worker odczytuje dokumenty po zmianie etapu dla wskazanej firmy i miesiąca. Reguły liczenia zależą od formy księgowości i ustawień firmy. Domyślna lista dla KH obejmuje m.in. OT i LT. Sprawdzanie pokazuje status JPK oraz odrębne daty wysłania i UPO. W Kartotekach można pobrać dane środków trwałych i odliczeń. [Konfiguracja i reguły Enovy](docs/enova/README.md)
- **Płatnik i e-ZLA.** Sprawdzanie obsługuje m.in. DRA, RCA, zgłoszenia i roczne IWA oraz ZSWA. Administrator może zatwierdzić powiązania kartotek, a zakres roczny ustawić dla firmy i jej wspólników. [Płatnik](docs/platnik/README.md) · [e-ZLA](docs/ezla-service.md) · [Deklaracje roczne](docs/annual-declarations.md)
- **Poczta i przypomnienia.** Biuro synchronizuje skrzynki i przypisania wiadomości. Dokumenty do dostarczenia oraz nierozliczone faktury można objąć przypomnieniami, a czynności planować w zadaniach i kalendarzu. [Poczta i powiadomienia](docs/user-guide.md#poczta-i-powiadomienia) · [Automatyczne przypomnienia](docs/automatic-email-reminders.md)

### Transfer KEDU

1. Na VM Enovy uruchom `Biuro-KEDU-Enova-Setup.exe` dla enova365 2512.11.13. Na VM Płatnika uruchom `Biuro-KEDU-Platnik-Setup.exe` na koncie Windows operatora. [Instalatory KEDU z GitHub Actions](https://github.com/Pawel-Sokolowski/Biuro/actions/workflows/kedu.yml)
2. W obu instalatorach podaj tę samą ścieżkę UNC udziału SMB i ustaw ją na workerze Biuro w `BIO_KEDU_ROUTE_SHARE`. Worker zapisuje na udziale mapowanie `routes.json`. [Konfiguracja udziału](docs/kedu-transfer.md#wspólny-udział-i-rozpoznawanie-płatników)
3. W bazie głównej Enovy otwórz **Opcje → Systemowe → Praca na wielu bazach → Bazy danych**. Zaznacz bazy firm i wybierz **Czynności → Biuro → KEDU — zainstaluj harmonogram w wybranych bazach**. Podaj instancję HZ i godzinę. Opcja **Włącz nowe harmonogramy** planuje pierwszy eksport na następny dzień. [Konfiguracja Harmonogramu Zadań](docs/kedu-transfer.md#zbiorcze-utworzenie-harmonogramów)

Enova eksportuje zatwierdzone zestawy w formacie KEDU 5.7. Skrzynka wskazuje kartotekę według NIP-u z DRA. Przy spółce cywilnej zestawy wspólników i samej spółki mogą pochodzić z jednej bazy Enovy i trafić do odrębnych kartotek Płatnika. [Instrukcja importu i potwierdzania](docs/kedu-transfer.md#płatnik-vm)

| Zestaw za listopad 2026 | Katalog na udziale SMB |
| --- | --- |
| Oczekuje na import | `1.DO PŁATNIKA/2026/2026.11/` |
| Operator potwierdził import do Płatnika | `1.DO PŁATNIKA/2026/2026.11/wprowadzone/` |

Rok i miesiąc katalogu wynikają z okresu deklaracji. Przy aktualizacji najpierw zaktualizuj skrzynkę Płatnika, a potem dodatek Enovy. [Pełna instrukcja transferu KEDU](docs/kedu-transfer.md)

### Rozliczanie faktur z wyciągiem MT940

W **Faktury → Rozlicz ING MT940** wybierz wyciąg banku. Biuro wczytuje go w tle i podsumowuje nowe operacje, duplikaty oraz pominięte przelewy własne. Otwarta faktura jest wyszukiwana po numerze z tytułu przelewu. Wybierz fakturę, sprawdź kwotę i potwierdź przypisanie. [Instrukcja faktur i płatności](docs/user-guide.md#rozliczenia-i-ksef) · [Uprawnienia do faktur](docs/invoice-permissions.md)

## Instalacja i aktualizacja

| Gdzie | Co jest potrzebne |
| --- | --- |
| Stanowisko pracownika | Program Biuro, adres HTTPS i konto pracownika |
| Serwer | Worker Biuro, usługa HTTPS i dostęp do źródeł używanych przez biuro |
| Baza Biuro | PostgreSQL dostępny z serwera workera |

1. Pobierz pakiet `Biuro-Windows-installer` z zakończonego zadania **windows-release**. Na stanowisku wybierz **Program Biuro**, a na koncie Windows serwera zainstaluj również składnik workera. [Pakiety z GitHub Actions](https://github.com/Pawel-Sokolowski/Biuro/actions/workflows/tests.yml)
2. Na serwerze otwórz `Biuro.exe --worker-setup`. Ustaw PostgreSQL i wspólny klucz Biuro. Przy aktualizacji zachowaj dotychczasowy klucz i konfigurację konta workera. [Konfiguracja workera](docs/worker-configuration.md)
3. Włącz usługę HTTPS. Domyślny port to `8443`. Certyfikat powinien odpowiadać nazwie lub adresowi IP używanemu przez pracowników. Jeżeli używasz adresu IP, musi on występować w polu SAN certyfikatu. [Połączenie stanowisk z serwerem](docs/office-server.md)
4. Zaloguj się na stanowisku adresem usługi i kontem pracownika. Biuro zapamiętuje ostatni działający adres. Instalator przygotowany z parametrem `DefaultServerUrl` może uzupełnić go już przy pierwszym uruchomieniu. [Budowanie instalatora](packaging/README.md)

### Migracja PostgreSQL

Podczas aktualizacji schematu na serwerze z wgraną konfiguracją workera uruchom `Biuro.exe --worker-migrate`. Ze źródeł użyj `python migrate_db.py` z połączeniem `DB_URL` wskazującym bazę Biuro. Polecenia wykonują zaległe migracje Alembic dla skonfigurowanej bazy i schematu. Przed migracją zachowaj kopię PostgreSQL i klucz Biuro. [Kopia zapasowa i odtworzenie](docs/database-recovery.md) · [Migracje w repozytorium](app/db/migrations/versions)

<details>
<summary>Wybrane wcześniejsze migracje</summary>

- `20261121_02` przenosi historię Sprawdzania i oczekujące odczyty do indeksowanych tabel. Na czas tej migracji zatrzymaj HTTPS i zadania workera używające bazy.
- `20261121_03` dodaje indeksy dla MT940, rachunków własnych, faktur i wyszukiwania po NIP.
- `20261121_05` indeksuje wyszukiwanie faktur po numerze i zapisuje terminy ponowień odczytów Enovy.
- `20261121_06` zapisuje zatwierdzone powiązania kartotek Płatnika.
- `20261211_01` dodaje datę pierwszego wykrycia wyników Saldeo osobno dla Księgowości i Kadr.

</details>

## Dokumentacja

| Temat | Instrukcje |
| --- | --- |
| Praca w Biuro | [Moduły programu](docs/user-guide.md) · [Przypomnienia](docs/manual-reminders.md) · [Komplety dokumentów](docs/client-document-packs.md) |
| Rozliczenia | [Zakres deklaracji miesięcznych i kwartalnych](docs/monthly-obligations.md) · [Deklaracje roczne](docs/annual-declarations.md) · [Liczba dokumentów z Excela](docs/historical-document-counts.md) |
| Serwer | [Zadania workera i diagnostyka](docs/background-worker.md) · [Połączenie HTTPS](docs/office-server.md) · [Odzyskiwanie bazy](docs/database-recovery.md) |
| Rozwój | [Budowa pakietu Windows](packaging/README.md) · [Pomiary klienta HTTPS](docs/remote-performance.md) |

<details>
<summary>Odtworzenie zaznaczeń deklaracji z Enovy i Płatnika</summary>

Na serwerze workera uruchom podgląd odtworzenia CIT-8, ZUS IWA i ZUS ZSWA. Po sprawdzeniu wyniku użyj `--apply`. Zapisane złożenia, daty i UPO są zachowywane, a poprzednie ustawienia trafiają do audytu.

```powershell
python -m scripts.odtworz_zaznaczenia_deklaracji --year 2025
python -m scripts.odtworz_zaznaczenia_deklaracji --year 2025 --apply
```

`--company-id` ogranicza operację do jednej firmy, a `--worker-env` wskazuje plik konfiguracji workera. [Skrypt odtworzenia deklaracji](scripts/odtworz_zaznaczenia_deklaracji.py)

</details>

## Uruchomienie ze źródeł

Klient używa Pythona 3.14 i zależności z `requirements.lock`. PostgreSQL jest potrzebny na serwerze i w testach bazodanowych. Serwer odczytujący bazy Enovy i Płatnika potrzebuje sterownika ODBC dla SQL Server.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --require-hashes -r requirements.lock
python main.py
```

`python main.py` otwiera klienta HTTPS. `python main.py --worker-setup` otwiera konfigurację serwera, a `python main.py --worker` uruchamia zadania w tle. [Instrukcja workera](docs/background-worker.md)

### Testy i zrzuty

Skieruj `DB_URL` na testową bazę PostgreSQL i ustaw tymczasowy `BIO_ENCRYPTION_KEY`. Testy i generator zrzutów tworzą izolowane schematy. GitHub Actions uruchamia też testy SQL Server oraz buduje i sprawdza instalator Windows.

```powershell
python -m pip install --require-hashes -r requirements.lock -r requirements-test.lock
python run_tests.py
python -m unittest tests.test_payment_safety tests.test_payment_ui_safety tests.test_remote_rendering
python scripts/make_screenshots.py widok-miesieczny pulpit sprawdzanie kartoteki faktury kadry
```

[Workflow Python i Windows](.github/workflows/tests.yml) · [Workflow SQL Server](.github/workflows/import-sql.yml)

Kod aplikacji jest w `app/`, narzędzia administracyjne w `scripts/`, a testy w `tests/`. Wersja aplikacji i instalatora pochodzi z `app/VERSION`.
