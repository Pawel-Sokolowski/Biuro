# Połączenie stanowisk z usługą Biuro

Stanowisko pracownika podaje adres HTTPS (albo HTTP wyłącznie w zaufanej sieci
lokalnej), e-mail i hasło pracownika.
Nie wymaga PostgreSQL, DB_URL ani BIO_ENCRYPTION_KEY. Nie istnieje funkcja pobierania
lub synchronizowania klucza. Serwer wykonuje operacje na bazie i połączenia z pocztą,
Enovą, Płatnikiem, KSeF i e-ZLA z użyciem swoich lokalnych danych dostępu.

## Uruchomienie na serwerze Windows

1. W istniejącym panelu `Biuro.exe --worker-setup` zachowaj konfigurację bazy
   i dotychczasowy klucz szyfrowania na koncie uruchamiającym worker. Dane te
   nie są przekazywane stanowiskom. Kopia zapasowa klucza należy do administratora.
2. W zakładce **Usługa HTTPS/HTTP** włącz usługę, wybierz adres nasłuchu i port (domyślnie
   8443), podaj ścieżki do certyfikatu PEM i prywatnego klucza TLS PEM. Certyfikat
   musi odpowiadać nazwie serwera i być zaufany na komputerach pracowników.
   Certyfikat TLS jest odrębnym kluczem od klucza szyfrowania danych Biuro.
3. Zapisz ustawienia i uruchom ponownie worker na tym samym koncie Windows.
   Worker uruchamia HTTPS niezależnie od włączenia poszczególnych zadań importu.
4. Zezwól komputerom biura/VPN na połączenie z portem HTTPS. PostgreSQL i pliki
   konfiguracyjne udostępniaj wyłącznie serwerowi. Stanowiskom podaj np.
   `https://biuro.example.internal:8443`.
5. Uruchom zwykłe Biuro na stanowisku, wpisz adres i zaloguj się kontem pracownika.
   Opcja zapamiętania logowania zapisuje token sesji w Menedżerze poświadczeń
   Windows, bez hasła pracownika, hasła bazy lub klucza biura.
6. Po przełączeniu istniejących stanowisk usuń z ich dawnych plików `.env`
   wpisy `DB_URL` i `BIO_ENCRYPTION_KEY`. Zachowaj konfigurację i klucz na serwerze.
   Aplikacja pracownika nie odczytuje tych plików.

Opcjonalnie samą usługę uruchamia `Biuro.exe --api-server` lub
`python main.py --api-server`, korzystając z tej samej konfiguracji serwerowej:
`BIO_API_BIND`, `BIO_API_PORT`, `BIO_API_CERT`, `BIO_API_TLS_KEY`.
`BIO_API_ENABLED=1` włącza usługę wewnątrz workera; samodzielne `--api-server`
uruchamia ją bez zadań importu.

Dane CEIDG i GUS pobiera usługa na serwerze. W `%LOCALAPPDATA%\Biuro\worker.env`
konta Windows uruchamiającego usługę ustaw `CEIDG_API_KEY` i `GUS_API_KEY`.
Opcjonalne `CEIDG_BASE_URL` i `GUS_API_URL` pozwalają wskazać inny adres rejestru.
Domyślny adres CEIDG to `https://dane.biznes.gov.pl/api/ceidg/v3`.
Brakujące ustawienia rejestrów usługa może odczytać z własnego pliku `.env`.
Po zmianie konfiguracji uruchom usługę ponownie i sprawdź **Pobierz dane** w kartotece firmy.

### Połączenie HTTP bez certyfikatu (wyłącznie w zaufanej sieci lokalnej)

Jeśli tymczasowo nie chcesz wdrażać certyfikatu na stanowiskach, możesz użyć
HTTP w zaufanej sieci lokalnej. **Hasła, sesje i wszystkie dane lecą wtedy jawnym
tekstem** — osoby mające dostęp do tej sieci mogą je przechwycić. Nie używaj HTTP
przez Internet ani VPN współdzielony z osobami postronnymi; HTTPS pozostaje
zalecanym trybem.

1. Na serwerze w zakładce **Usługa HTTPS/HTTP** włącz usługę i zaznacz **Zezwól na
   HTTP tylko w sieci lokalnej**. Ustaw **Adres nasłuchu** na konkretny prywatny
   adres LAN serwera, np. `192.168.1.116` — nie `0.0.0.0`. Usuń ścieżki certyfikatu
   i klucza TLS, jeśli są wpisane. Zapisz ustawienia i uruchom ponownie worker.
   Alternatywnie ustaw w `%LOCALAPPDATA%\Biuro\worker.env` (albo w środowisku usługi):

   ```
   BIO_API_ENABLED=1
   BIO_API_BIND=192.168.1.116
   BIO_API_ALLOW_PLAIN_HTTP=1
   ```

   Bezpiecznik serwera odmawia uruchomienia HTTP na adresie publicznym lub
   wildcard. Zezwól stanowiskom na połączenie z portem usługi w zaporze Windows.
2. Na stanowisku w oknie logowania zaznacz **Zezwól na niezabezpieczone HTTP w sieci
   lokalnej (bez certyfikatu)** i podaj adres `http://`, np.
   `http://192.168.1.116:8443`. Wybór zostaje zapamiętany na tym komputerze.
   Możesz też uruchomić aplikację z parametrem `--allow-plain-http` albo ustawić
   `BIO_ALLOW_PLAIN_HTTP=1`; wtedy zgoda jest wstępnie zaznaczona.

Bez jawnej zgody klient odrzuca adres `http://`, a serwer bez certyfikatu nie
wystartuje. Te zabezpieczenia zapobiegają przypadkowemu połączeniu bez szyfrowania.

Pierwszego administratora, aktualizację schematu i lokalną konfigurację klucza
wykonuje się na serwerze. `--direct` jawnie uruchamia lokalny panel administracyjny
z konfiguracją serwera; aplikacja pracownika nie wraca automatycznie do tego trybu
w przypadku niedostępności HTTPS. `--migrate` / `--worker-migrate` pozostają
lokalnymi poleceniami serwera.

Pierwsze logowanie OAuth Google oraz logowanie Saldeo z 2FA wykonaj lokalnie w
panelu workera na serwerze. Późniejsze operacje wykorzystują zapisane tam sesje.
Niestandardowe pliki SQL przesłane przez administratora są przechowywane na
serwerze; dołączone do instalatora zapytania nadal działają domyślnie.

## Sesje i uprawnienia

Po zalogowaniu klient ponownie wykorzystuje połączenia HTTPS. Worker
domyślnie utrzymuje połączenie przez 30 sekund bezczynności. Gdy zostanie
zamknięte, kolejna operacja otwiera nowe w ramach tej samej sesji pracownika.
Limit bezczynności i połączeń ustawisz w `worker.env` przez
`BIO_API_IDLE_TIMEOUT` i `BIO_API_CONNECTIONS`. Pule workera do PostgreSQL
są odrębne od połączeń komputerów pracowników.

W domenie AD DS można dostarczyć publiczny certyfikat zaufanego urzędu CA
przez zasadę komputera **Zasady klucza publicznego → Zaufane główne urzędy
certyfikacji**. Certyfikat HTTPS workera powinien zawierać używaną nazwę DNS
lub adres IP w SAN. Sprawdź logowanie na stanowisku domenowym po zastosowaniu
GPO. Klient korzysta z zaufania systemu Windows. Prywatny klucz certyfikatu
HTTPS pozostaje na VM workera.

Serwer przechowuje wyłącznie skrót tokena sesji. Zwykła sesja wygasa po 12 godzinach,
zapamiętana po 14 dniach. Wylogowanie unieważnia token; dezaktywacja pracownika
lub zmiana/reset hasła odbiera dostęp istniejącym sesjom przy następnym żądaniu.
Każda operacja ponownie sprawdza uprawnienia i przypisanie poczty/rozmowy/wydarzenia.
Identyfikator wykonującego operację jest nadawany przez serwer.

API udostępnia zamknięty katalog operacji biznesowych. Nie przyjmuje SQL, nazw
funkcji spoza katalogu, połączeń z bazą ani ścieżek do pobrania dowolnego pliku
serwera. Importy i eksporty używają plików przypisanych do konkretnej sesji.
Długie operacje przekazują postęp i obsługują przerwanie.

**Mój czas** w nagłówku pokazuje czas pracownika ze wszystkich firm i stoper
ogólny, z filtrem miesiąca. Pracownik może poprawiać własne rekordy. Wybór innego pracownika w tym widoku
oraz edycja cudzych rekordów wymaga uprawnień finansowych lub administratora. Edycja **Od–do**
wylicza czas i aktualizuje sumy miesięczne; w rekordach importowanych odejmuje
zapisaną przerwę. Importowany rekord obejmuje jeden dzień. Pozostaje też podanie
samego czasu trwania. Zmiany i usunięcia są zapisywane w audycie.
