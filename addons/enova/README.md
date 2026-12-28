# Biuro e-ZLA — enova365 2512.11.13

Import uruchamiasz ręcznie na liście pracowników w Enovie. Dodatek pobiera e-ZLA zapisane przez worker Biuro i tworzy nieobecności przez oficjalny model biznesowy Sonety. Biblioteki są przypięte do **2512.11.13 / .NET 8**. Paczka z GitHub Actions zawiera wyłącznie `Biuro.Ezla.dll`, `Biuro.Ezla.UI.dll` i tę instrukcję. Nie zawiera bibliotek uruchomieniowych Sonety, schematów klientów, konfiguracji ani kluczy.

Wymaga serwera HTTPS Biuro z endpointem `/api/v1/enova/ezla`, skonfigurowanego pobierania e-ZLA w workerze Biuro i konta Biuro z dostępem do Sprawdzania oraz prawem eksportu danych. Klucz szyfrujący, dane ZUS i dane SQL pozostają na serwerze Biuro. Dodatek otrzymuje wyłącznie uwierzytelnioną, czasową sesję oraz raporty wskazanej firmy.

## Aktualizacja wersji z harmonogramem

**Przed wymianą bibliotek** wycofaj stare zadania importu e-ZLA. Aktualizacja dodatku nie usuwa definicji zapisanych w bazach Enovy ani poświadczeń z komputera usługi.

1. W każdej objętej importem bazie Enovy wyłącz w Opcjach harmonogram **Biuro — import e-ZLA**. Wyłącz też własne harmonogramy importu e-ZLA. Sprawdź kolejkę Harmonogramu Zadań (HZ) i poczekaj na zakończenie trwających importów.
2. Usuń nieużywane harmonogramy i definicje tego importu. Z własnych definicji usuń wywołania starej metody `Biuro.Ezla.EzlaJob.Run(Session)`, której nowa wersja już nie zawiera.
3. Na każdym komputerze usługi usuń z jej środowiska zmienne `BIURO_EZLA_URL`, `BIURO_EZLA_EMAIL`, `BIURO_EZLA_PASSWORD` i `BIURO_EZLA_DEFINITION`. Jeżeli do tego zadania służyło osobne konto Biuro, wyłącz je po sprawdzeniu, że nie korzystają z niego inne usługi.
4. Wymień obie biblioteki we wszystkich instalacjach dodatku i uruchom ponownie procesy Enovy oraz usługę HZ, aby przestały korzystać ze starego kodu i poświadczeń. Sprawdź podgląd ręczny i upewnij się, że kolejka HZ nie zawiera następnych importów e-ZLA.

Pobieranie raportów z ZUS przez worker Biuro działa niezależnie. Zachowaj jego ustawienia.

## Instalacja i podgląd

1. Pobierz artefakt `Biuro.Ezla-enova-2512.11.13` z zielonego przebiegu GitHub Actions. Umieść obie DLL w katalogu dodatków używanym przez instalację enova. Uruchom ponownie Enovę, aby załadowała DLL.
2. Otwórz firmę enova. Jej NIP w pieczątce firmy musi jednoznacznie odpowiadać firmie w Biuro. Spółka cywilna ma **jedną bazę enova**. Indywidualne NIP-y wspólników identyfikują płatnika raportu, a nie osobne bazy JDG. Wszystkie zwolnienia wspólników są pobierane pod NIP-em spółki i trafiają do jej otwartej bazy; nie trzeba tworzyć firm ani baz indywidualnych. NIP jest odczytywany z enova, nie wpisywany swobodnie w oknie importu. Biuro weryfikuje także NIP płatnika, w tym indywidualny NIP wspólnika zapisany przy spółce cywilnej.
3. Na liście pracowników wybierz **Czynności → Biuro → e-ZLA — pobierz i sprawdź**. Podaj adres `https://serwer:8443`, e-mail i hasło Biuro, zakres miesięcy i istniejącą definicję nieobecności. Domyślnie **Tylko podgląd** jest włączone. Hasło nie jest zapisywane w ustawieniach operatora ani bazie enova.
4. Sprawdź wyniki. Aby zapisać nieobecności, uruchom ponownie z wyłączonym podglądem. Dodatek ponownie pobierze raporty i zweryfikuje stan bazy w nowej transakcji. Nie zapisuje innych zmian z otwartego formularza.

Certyfikat HTTPS musi być zaufany przez system konta uruchamiającego Enovę. Dodatek nie wyłącza weryfikacji certyfikatu i nie podąża za przekierowaniami z hasłem/sesją. Certyfikat publiczny urzędu certyfikacji nie jest kluczem szyfrującym Biuro.

## Wynik importu

Po zapisaniu nieobecności dodatek przekazuje potwierdzenia do **Kadry → Sprawdzanie → e-ZLA**.
Kolumna **Import w enova** pokazuje potwierdzenie istniejącej lub dodanej nieobecności,
pozycje do sprawdzenia i dokumenty bez potwierdzenia. Jeżeli wysyłka potwierdzenia
nie powiedzie się po zapisie w Enovie, ponownie uruchom import za ten sam okres
z wyłączoną opcją **Tylko podgląd**. Dodatek porówna nieobecności i prześle wynik.
Sam podgląd nie wysyła potwierdzeń. Wymagany jest aktualny serwer Biuro i obie biblioteki dodatku.

## Reguły importu i ograniczenia

- Dopasowanie po PESEL przez indeks Sonety. Brak lub wiele kartotek oznacza sprawdzenie ręczne; nazwisko nie jest używane do zgadywania. Osoby z paszportem i właściciele bez kartoteki pracownika wymagają obsługi w enova.
- Importuje wystawione zwolnienia chorobowe, kody A–E, datę wystawienia oraz odcinki pobytu w szpitalu. Stosuje konwencję standardowego importu PUE Sonety 2512: data dostarczenia odpowiada dacie wystawienia, a pole ZLA.Data zawiera datę wygenerowania raportu. Kody B/C/D/E zachowują właściwą przyczynę; natywny setter kodu A ustawia kontynuację okresu zasiłkowego. Źródło XML jest zapisywane przy nieobecności **wyłącznie dla tego dokumentu**, nie całego raportu z innymi pracownikami.
- Opieka, anulowania, korekty, e-ZLA/K, zwolnienia wsteczne, nieznane statusy/kody i konflikty istniejących nieobecności są pokazywane do sprawdzenia; dodatek ich samodzielnie nie nadpisuje ani nie usuwa. Przed dodaniem uwzględnia statusy tego samego dokumentu ze wszystkich pobranych raportów. Konflikt dwóch wystawionych wersji przerywa zapis całej partii.
- Ponowny import zgodnych nieobecności jest pomijany. Zmieniony okres tego samego numeru i nakładające się inne nieobecności nie są nadpisywane. Zapis odbywa się w transakcji. Dodatek informuje operatora o błędach i konfliktach zapisu.
- Log zawiera liczniki raportów, dokumentów i dodanych odcinków, bez PESEL, treści medycznej, haseł i tokenów. Szczegóły decyzji są dostępne w podglądzie ręcznym. Błędów importu nie wolno traktować jako potwierdzenia pobrania nowych danych z ZUS.

## Weryfikacja

GitHub Actions buduje dodatek i uruchamia testy parsera oraz reguł importu na syntetycznych raportach. Testy usługi Biuro sprawdzają uwierzytelnienie, uprawnienia, izolację firm, integralność raportów i statusy anulowania. Podgląd, konfigurację definicji zwolnień i zapis nieobecności sprawdź na instalacji testowej enova 2512.11.13.

Źródła: [oficjalne wskazówki programistyczne Soneta](https://github.com/soneta/soneta-erp-skills/blob/main/skills/programming/SKILL.md), [bezpieczny kod](https://github.com/soneta/soneta-erp-skills/blob/main/skills/programming/references/safe-code.md), [biblioteki 2512.11.13](https://www.nuget.org/packages/Soneta.Products.Modules/2512.11.13).
