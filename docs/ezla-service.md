# Automatyczne raporty e-ZLA z ZUS

Pobieranie działa jako osobne zadanie istniejącego workera. Wykorzystuje usługę
SOAP `PobierzRaporty` opisaną w [instrukcji ZUS dla producentów programów kadrowo-płacowych](https://bip.zus.pl/documents/493361/0/e-ZLA+Instrukcja+skorzystania+z++us%C5%82ugi+do+rapot%C3%B3w+dla+p%C5%82atnika.pdf/25964652-2ad6-af1b-71fc-a5f49e6d3875).
Nie wymaga otwierania PUE/eZUS ani podpisu na karcie/USB. Pobiera już wygenerowane
raporty; ich generowanie i zakres muszą być wcześniej ustawione w ZUS.

## Konfiguracja w Biuro

1. Administrator otwiera **Ustawienia → ZUS — e-ZLA**.
2. Wpisuje wspólny dedykowany login/e-mail usługi raportów i hasło usługi.
   Nie jest to hasło konta pocztowego ani zwykły login do PUE.
3. Wpisuje osobne hasło szyfrowania ZIP ustawione dla raportów w ZUS.
4. Zaznacza firmy, włącza automatyczne pobieranie i zapisuje ustawienia.
   Puste pola haseł przy kolejnej edycji zachowują zapisane wartości.
5. Zaznacza wiersz firmy i używa **Sprawdź usługę i ZIP**. Test działa z tego
   komputera, uwzględnia bieżące pola i nie zapisuje pobranych raportów.
   Jeżeli ZUS nie zwróci żadnego raportu, test potwierdza połączenie, ale nie hasło ZIP.
6. W **Worker w tle** włącza zadania i pozycję **Pobieranie raportów e-ZLA z ZUS**.
   Worker rozpoczyna tygodniowy przebieg w poniedziałek o ustawionej godzinie
   i ponawia zgłoszone błędy przy kolejnych sprawdzeniach.
   **Pobierz teraz** na stronie e-ZLA uruchamia zapisany zakres firm bez oczekiwania
   na worker. Nie używa niezapisanych pól formularza.
7. **Kadry → Sprawdzanie → Raport: e-ZLA → Odśwież** pokazuje raporty na każdym
   komputerze połączonym z tą samą bazą Biuro i właściwym kluczem szyfrowania.

Serwer workera i komputery korzystające z testu potrzebują połączenia HTTPS z
`pue.zus.pl` na porcie **8500**. TLS pozostaje weryfikowany. Usługa ma też publiczne
techniczne uwierzytelnienie HTTP wskazane przez ZUS; program obsługuje je sam,
nie wpisuje się go zamiast dedykowanego loginu płatnika.

## Daty, zapis i ponawianie

Pierwsze pobranie obejmuje raporty wygenerowane w ostatnich 30 dniach. Kolejne
zaczyna się dzień przed datą ostatniego poprawnego sprawdzenia, z ograniczeniem
do okna 30 dni. To daty generowania raportów, nie okresy nieobecności pracowników.
Przerwa dłuższa niż 30 dni może wymagać ręcznego odzyskania starszych raportów.

Raport ZIP jest dekodowany w pamięci, a jego `raport.xml` walidowany. Program
obsługuje szyfrowanie ZIP/AES, nie rozpakowuje ścieżek archiwum na dysk i nie
importuje pojedynczych załączników XML zamiast raportu. Oryginalne bajty XML są
zapisywane w PostgreSQL jako szyfrogram przy użyciu wspólnego `BIO_ENCRYPTION_KEY`.
Nie zapisujemy nazwisk, identyfikatorów pracowników ani treści zwolnień jawnie
w metadanych synchronizacji. Hasła usługi i ZIP również są szyfrowane.
Archiwum ZIP nie jest przechowywane; zachowany XML jest dokładną treścią raportu.
Kopie bazy zawierają zaszyfrowane raporty, a ich odczyt wymaga właściwego klucza.

Zapis jest atomowy dla firmy. NIP raportu musi zgadzać się z kartoteką firmy.
Identyczny XML jest rozpoznawany po skrócie i nie jest zapisywany drugi raz.
Korekty, anulowania i różne wersje raportów pozostają osobnymi danymi do kontroli.
Nie traktujemy nowszego raportu jako automatycznej zgody na zmianę nieobecności.

Błąd firmy nie zatrzymuje pozostałych. Nie przesuwa daty ostatniego sukcesu ani
nie usuwa wcześniejszych raportów. W zestawieniu widać błąd i ostatnie poprawne
sprawdzenie. Kod 101 dotyczy loginu/hasła usługi/NIP, a błąd odczytu ZIP może
wskazywać inne hasło szyfrowania. Brak raportów nie potwierdza braku zwolnień.

## Powiadomienia dla kadrowej

Po zapisaniu nowego raportu zawierającego zwolnienia w menu **Powiadomienia**
pojawia się wpis, np. `Ezla - Alfa - 02.12.2026`. Data oznacza dzień wygenerowania
raportu przez ZUS. Raporty tej samej firmy z jednego dnia mają wspólny wpis.
Lista obejmuje do 100 najnowszych wpisów z ostatnich 30 dni.

Wpis widzi tylko aktywna osoba przypisana w polu **Kadrowa** w kartotece firmy,
jeśli ma dostęp do **Sprawdzania**. Uprawnienia administratora nie wystarczą.
Po zmianie przypisania lista aktualizuje się przy kolejnym odświeżeniu.
Kliknięcie otwiera **Kadry → Sprawdzanie → e-ZLA** dla właściwej firmy i miesiąca.
Otwarcie powiadomienia nie zapisuje nieobecności w Enovie.

## Import do Enovy

Worker Biuro automatycznie pobiera raporty z ZUS i zapisuje je w Biuro.
**Import do Enovy uruchamiasz ręcznie.** Na liście pracowników wybierz
**Czynności → Biuro → e-ZLA — pobierz i sprawdź**. Dodatek pobierze raporty przez
HTTPS i dopasuje pracowników według PESEL-u. Domyślnie działa w trybie podglądu.
Aby zapisać nieobecności, powtórz czynność z wyłączoną opcją **Tylko podgląd**.
Po zapisie dodatek wysyła potwierdzenia do Biuro. Wynik dla dokumentu znajdziesz
w kolumnie **Import w enova** w **Kadry → Sprawdzanie → e-ZLA**.
[Instalacja dodatku i wyłączenie starszych harmonogramów](../addons/enova/README.md)

Nie wykonano rzeczywistego połączenia do ZUS z danymi biura podczas prac nad kodem.
Przewidziano test z poziomu ustawień aplikacji. Testy transportu, ZIP/AES, zapisu,
ponawiania i uprawnień korzystają z syntetycznych danych i atrap usługi w GitHub CI.

## Panel workera i przerwy

W **Ustawienia → Worker w tle** dostępny jest panel z podzakładkami **Status**,
**Logi**, **e-ZLA**. Można otworzyć go osobno przyciskiem na tej stronie albo
uruchomić zainstalowane `Biuro.exe --worker-panel` (dla źródeł: `python main.py --worker-panel`). Panel wymaga zalogowania administratora. Korzysta z tej samej
konfiguracji bazy co aplikacja. Nie uruchamia kolejnego procesu roboczego;
zamknięcie okna nie zatrzymuje zainstalowanego workera.

Status pokazuje sygnał życia, aktywne zadania, start/koniec i następne sprawdzenie.
Logi to ostatnie 200 zdarzeń rozpoczęcia/zakończenia/błędu zapisanych w bazie,
dostępne także z innego PC. Szczegółowe pliki logów są na komputerze workera;
przycisk folderu otwiera folder na bieżącym komputerze. Podzakładka e-ZLA pokazuje
firmy, ostatnie próby/sukcesy, liczbę nowych raportów i błędy. Widać aktualną firmę,
etap pobierania/zapisu oraz odliczanie do wznowienia po przerwie. Odczyt panelu
wykonuje się w tle, co 5 sekund; ukryty panel nie odpytuje bazy.

**ZUS — e-ZLA** ma regulowaną przerwę między firmami (domyślnie 2 s) oraz po błędzie
(domyślnie 30 s). Kolejka działa po jednej firmie, a blokada bazy zapobiega
nakładaniu się ręcznego pobrania i workera. Przerwę przerywa zamknięcie procesu
workera; nie blokuje ona innych zadań ani interfejsu. Każde zadanie workera czeka
pełny skonfigurowany interwał po zakończeniu poprzedniego przebiegu, również po
błędzie — długie przebiegi nie powodują serii natychmiastowych powtórzeń.

## Błędy HTTP, SOAP i sieci

Komunikat obejmuje numer HTTP, np. 401 (uwierzytelnienie transportowe),
403 (odmowa dostępu), 407 (proxy), 429 (limit żądań), 500/502/503/504 (serwer
lub brama). Numer sam nie dowodzi, czy odpowiedź pochodzi z ZUS, czy pośrednika.
HTTP 401 dotyczy warstwy HTTP z publicznymi danymi transportowymi podanymi w
instrukcji ZUS, a nie bezpośrednio hasła ZIP. Błędny login usługi/hasło/NIP to
kod biznesowy 101 zwrócony w SOAP.

Odpowiedzi błędów są czytane do limitu 1 MiB, bez wyświetlania HTML, nagłówków,
faultstring ani treści zawierających potencjalne sekrety. Dla HTTP 500 rozpoznajemy
SOAP Fault Client/Server i znane kody biznesowe, zachowując osobno numer HTTP
w statusie firmy. Nie przyjmujemy sukcesu przy odpowiedzi HTTP innej niż 200.
Panel workera i Kadry/e-ZLA odtwarzają bezpieczny opis także po restarcie.

Brak połączenia, przekroczenie czasu i błąd certyfikatu TLS mają odrębne komunikaty.
Weryfikacja TLS i blokada przekierowań pozostają włączone. Sam stary komunikat
„błąd HTTP” nie pozwala ustalić przyczyny: po aktualizacji ponów test usługi i podaj
numer HTTP oraz bezpieczny opis. Nie przesyłaj loginu, haseł ani odpowiedzi ZIP/XML.

## Instrukcja obowiązująca od 13 lutego 2026 r.

Porównano przekazane przez użytkownika dokumenty: DOCX z 13.07.2021 oraz nowy PDF
`ccdbcd11-e6f3-46f4-0325-3f1bba207922.pdf` (str. 2–3 i 7–10).
W obu dokumentach wymagany jest nagłówek SOAP 1.1:
`SOAPAction: "zus_channel_platnikRaportyZla_wsdlPlatnikRaportyZla_Binder_pobierzRaporty"`.
Dotychczasowy pusty nagłówek był błędem adaptera. Żądania wysyłamy do endpointu
operacji; adres z `?wsdl` służy do opisu usługi, nie do pobierania raportów.
Login/hasło transportowe, parametry operacji i odrębne hasło ZIP pozostają bez zmian.

Nowy raport może zawierać `liczbaDokumentowEzlaK` i `dokumentyEzlaK` z
`dataZwolnieniaDo`. Podgląd pokazuje je jako **Skrócenie e-ZLA/K**, do ręcznego
powiązania z dokumentem pierwotnym. Nie tworzymy z nich zwykłych nieobecności.
Jeśli ZUS zwraca tylko liczbę ZLA/K bez szczegółów, raport wymaga sprawdzenia;
w raporcie cyklicznym PUE/eZUS trzeba włączyć dołączanie ZLA/K w formie XML.
Oryginalny raport jest nadal zachowywany w postaci zaszyfrowanej, bez modyfikacji.
