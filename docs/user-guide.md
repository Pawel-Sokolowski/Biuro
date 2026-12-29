# Instrukcja modułów Biuro

Aktualne wymagania, instalację stanowiska i konfigurację serwera opisuje [README](../README.md).

## Pulpit i szybkie wyszukiwanie

Na ekranie logowania przytrzymaj **Pokaż**, aby sprawdzić wpisane hasło.
Po zwolnieniu przycisku hasło znów będzie ukryte.

Na **Pulpicie** kliknij **Aktywne firmy**, **Nieprzeczytane e-maile** lub
**Moje otwarte zadania**, aby przejść do odpowiedniego modułu. Licznik poczty
uwzględnia te same widoczne foldery co karta **E-mail**.

Kliknij dwukrotnie zadanie, wydarzenie lub firmę na liście albo zaznacz
pozycję i naciśnij **Enter**. Wybranie firmy z listy **Firmy bez dokumentów**
otwiera **Księgowość → Widok miesięczny** z filtrem brakujących dokumentów
za miesiąc widoczny na pulpicie. Skróty działają w ramach Twoich uprawnień.

W module **Klienci → Firmy** naciśnij **Ctrl+F** i wpisz nazwę firmy lub NIP.
Pełny NIP możesz wkleić ze spacjami, łącznikami lub prefiksem PL.
Wyniki pojawią się po krótkiej przerwie w pisaniu. **Enter** uruchamia
wyszukiwanie od razu. Naciśnij **↓**, aby zaznaczyć pierwszy wynik, a potem
**Enter**, aby otworzyć kartę firmy. **Wyczyść filtry** usuwa tekst
wyszukiwania i przywraca wszystkie statusy.

## Kopie zapasowe

Program czyta logi kopii z pliku lub z konta systemowego. W poczcie rozpoznaje log Cobian w treści i w załącznikach tekstowych. Worker zapisuje daty udanych kopii po synchronizacji konta. Datę bazy odczytuje z nazwy pliku, np. `Firma_20261021.BAK`.

**Ustawienia → Baza danych i kopie → „Sprawdź z ostatniego maila”** pobiera najnowszy mail, zapisuje datę ostatniej kopii w firmach i pokazuje tabelę *Nazwa firmy | Data | Błąd (TAK/NIE)*. Data jest widoczna w kolumnie „Ostatni backup” na liście klientów.

## Statusy rozliczeń Saldeo

Statusy rozliczeń i dostarczenia dokumentów pochodzą z zalogowanej strony Saldeo. Włącz odczyt zbiorczego rozliczenia w ustawieniach Saldeo na workerze. W ustawieniach firm administrator może sprawdzić dopasowanie tematów istniejących wiadomości do pola **Nazwa firmy w Saldeo (maile)**.

## Poczta i powiadomienia

W ustawieniach konta wybierz **SSL/TLS** lub **STARTTLS** dla IMAP i SMTP.
Opcja **Brak** może ujawnić hasło i treść poczty podczas przesyłania.
Po zmianie loginu, serwera, portu albo szyfrowania wpisz ponownie hasło.

Przeniesienie wiadomości do innego folderu na tym samym koncie zmienia jej
położenie na serwerze IMAP. Dotyczy to również przenoszenia przez filtry.
Przypisanie pracownika i oznaczenie **Zrobione** zmieniają tylko stan w Biuro.
Jeśli Biuro nie potwierdzi przeniesienia, przed ponowieniem sprawdź oba foldery
w poczcie WWW. Na starszych serwerach oryginał może pozostać oznaczony jako
usunięty do czasu oczyszczenia folderu.

Pełne pobieranie uruchamia się **wyłącznie ręcznie** w **Ustawienia → Moje
ustawienia → Synchronizacja poczty**. Wybierz jedno konto albo **Wszystkie
dostępne konta** i użyj **Pobierz pełne wiadomości z 2 lat**. Każdy użytkownik
może pobierać swoje przypisane konta; administrator ma dostęp do wszystkich
kont. Opcja jest także dostępna dla wybranego konta w administracyjnych
ustawieniach poczty.

Pobieranie działa w tle i zapisuje pełne wiadomości wraz z załącznikami z
ostatnich 730 dni ze wszystkich wybieralnych folderów. Można pracować w innych
modułach lub zminimalizować okno. Po przerwaniu uruchom opcję w ustawieniach
ponownie — zapisane już wiadomości zostaną pominięte. Otwarcie aplikacji ani
nieukończona poprzednia synchronizacja nie uruchamiają pełnego pobierania.
Postęp pokazuje folder, liczbę sprawdzonych wiadomości i czas działania.

Później program sprawdza nowe wiadomości co dwie minuty we wszystkich folderach.
Różne konta synchronizują się niezależnie; operacje jednego konta są kolejkowane,
a nie uruchamiane równocześnie. Nieudane odświeżenie folderów nie usuwa lokalnej
poczty. Obok pełnego nazwiska pracownika jest liczba przypisanych mu
nieprzeczytanych wiadomości na wybranym koncie. Liczniki przypisań są odświeżane
co 15 sekund oraz po odczytaniu/przypisaniu wiadomości.

Status przeczytania jest pobierany z IMAP przy każdym automatycznym sprawdzeniu,
również dla starszych zapisanych wiadomości i folderów bez zmiany liczników.
Zmiany w Thunderbirdzie lub poczcie WWW pojawiają się po następnej synchronizacji.

Nowe wiadomości czatu są sprawdzane co 3 sekundy i wyświetlane jako powiadomienia
Windows z nadawcą i podglądem — także przy zminimalizowanym oknie, pełnym ekranie
lub otwartym innym module. Kliknięcie przywraca okno i otwiera właściwą rozmowę.
Dotyczy kanałów i rozmów prywatnych, również wiadomości z samym załącznikiem.
Własne wiadomości oraz stara historia po uruchomieniu aplikacji nie wywołują
powiadomień. Aplikacja musi działać; banery podlegają ustawieniom powiadomień Windows.

Administrator może skonfigurować szablony i harmonogramy przypomnień o dokumentach
i płatnościach w **Ustawienia → Automatyczne e-maile**. Szczegóły:
[automatyczne przypomnienia](automatic-email-reminders.md).

Przycisk **Powiadomienia** w nagłówku pokazuje przypisane e-maile i otwarte
zadania. Kliknięcie przenosi do wiadomości lub zaznacza zadanie na liście.
Tylko kadrowa przypisana do firmy z dostępem do **Sprawdzania** otrzymuje też
[powiadomienia o nowych raportach e-ZLA](ezla-service.md#powiadomienia-dla-kadrowej).
Stan odczytania powiadomień jest zapisywany dla użytkownika na tym komputerze;
oznaczenie powiadomienia jako odczytane nie kończy zadania ani nie oznacza
wiadomości e-mail jako przeczytanej.

## Historyczne liczby dokumentów z Excela

W **Raporty → Importuj liczbę dokumentów (Excel)** można wczytać roczny XLSX
z kolumnami `Firma`, `NIP`, `Razem`, `styczeń 2026r.`, `luty 2026r.` itd.
Firmy są dopasowywane po NIP, sumy roczne są pomijane, puste miesiące pozostają
bez zmian, a zero jest importowane jako zero. Kadry nadal są pobierane z faktur
z podziałem UoP/UZ/UoD. [Instrukcja i zasady nadpisywania](historical-document-counts.md).

## Rozliczenia i KSeF

### Wygląd i katalog usług

Każdy użytkownik ma dostęp do **Ustawienia → Moje ustawienia → Wygląd**.
Można wybrać jasny lub ciemny motyw oraz kolor akcentu. Zmiany działają od razu
i są zapisywane osobno dla każdego konta na danym komputerze. Ustawienia
administracyjne nadal wymagają odpowiednich uprawnień.

Podczas wystawiania faktury przycisk **Dodaj z katalogu usług** otwiera
wyszukiwalną listę usług dodatkowych. W zakładce roboczych faktur pozycje
edytuje się bezpośrednio w dolnej tabeli: nazwa, ilość, jednostka, cena netto,
VAT i kategoria. W tym samym panelu można zapisać daty wystawienia, sprzedaży,
termin płatności, przyczynę korekty i podstawę zwolnienia z VAT.
Zmiany pozycji zapisują się automatycznie, a wartości netto i brutto
są przeliczane. Obok tabeli można wybrać usługę z katalogu i jej ilość,
dodać nową pozycję lub usunąć wybraną.
Wybierz usługę i ilość; nazwa, cena netto i VAT są pobierane z katalogu.
Po dodaniu można edytować pozycję. Katalog jest zarządzany przez administratora
w **Ustawienia → Usługi dodatkowe**. Dodanie pozycji z katalogu nie tworzy
wpisu w ewidencji wykonanych czynności.

W formularzu nowego kontrahenta przycisk **Pobierz dane po NIP (GUS / CEIDG)**
uzupełnia dane firmy z rejestrów. Pobieranie działa w tle, wymaga konfiguracji
źródeł danych i nie zapisuje kontrahenta automatycznie. Dane można sprawdzić
i poprawić przed zapisaniem.

Pole **Zdrowotna wliczona do ceny** oznacza, że opłata jest już zawarta w cenie
księgowości: nie zwiększa ceny i nie tworzy osobnej pozycji zdrowotnej na fakturze.
Gdy pole jest odznaczone, zdrowotna jest naliczana osobno według konfiguracji.

### Uzgadnianie płatności

W **Fakturach wystawionych** przycisk **Rozlicz ING MT940** importuje wyciąg
do kolejki uzgodnień. Wybierz przelew, fakturę i kwotę, a następnie potwierdź
przypisanie. Można podzielić przelew na kilka faktur lub rozliczyć część salda.
Rozliczenie wymaga ręcznego potwierdzenia. Wpływy w PLN można powiązać z fakturami,
a wypływy ze zwrotami na korektach ujemnych. Storna i inne waluty są widoczne
w historii importów. Data zapłaty pochodzi z daty księgowania, a przy jej braku
z daty waluty.

**Zapłata gotówką** proponuje pozostałe saldo i pozwala wskazać rzeczywistą
datę otrzymania pieniędzy. Księgowy widok miesięczny pokazuje numer faktury
i datę pełnego rozliczenia przed „Kompletem”, dla faktur dotyczących wybranego
miesiąca. Szczegóły częściowych wpłat są dostępne w podpowiedzi komórki.

Pod pozycjami faktury oraz w PDF znajduje się podsumowanie według stawek VAT:
netto, podatek i brutto, z osobnym wierszem sumy.

Pobieranie i wysyłka KSeF wymagają certyfikatu i klucza prywatnego w ustawieniach;
token nie zastępuje certyfikatu. Zaznacz dokumenty i użyj **Wyślij zaznaczone do
KSeF** (wystawione) lub **Wystaw i wyślij do KSeF** (robocze). Numer faktury
można wcześniej uzupełnić i zapisać nad tabelą pozycji. Program generuje FA(3)
z danych faktury i sprawdza go lokalnie z dołączonym schematem XSD.
Po potwierdzeniu środowiska wysyłka i sprawdzanie przyjęcia działają w tle.
Po przyjęciu numer pojawia się w tabeli oraz podglądzie/PDF; przyjęty XML jest
pobierany do katalogu danych aplikacji `ksef/<środowisko>/<NIP>/<numer>.xml`.
Ponowne sprawdzanie i pobieranie nie wysyła faktury drugi raz. Stan niepewnej
wysyłki jest zachowywany również po zamknięciu programu. **Status wysyłki KSeF**
pozwala wznowić sprawdzanie, gdy automatyczne próby się zakończą.
Generator obsługuje krajowe faktury PLN oraz korekty, ze stawkami 23/22, 8/7,
5 i 0%; zwolnienie wymaga podania podstawy prawnej. Nieobsługiwane procedury
lub brakujące dane zatrzymują wysyłkę z komunikatem.

### Wysyłka PDF do klienta

W formularzu firmy sekcja **Faktury i ceny → Adres e-mail do wysyłki faktur**
pozwala wskazać adres rozliczeniowy, np. `invoices@firma.com`. Ma on pierwszeństwo
przed ogólnym adresem kontaktowym. Formularz firmy jest podzielony na zakładki,
a przyciski zapisu pozostają widoczne poza przewijaną treścią.

Zaznacz **Po przyjęciu w KSeF wyślij PDF do klienta** przed wysyłką dokumentów.
Program pokaże nadawcę i odbiorców do zatwierdzenia. Kolejność jest następująca:
przyjęcie w KSeF, nadanie numeru, pobranie i sprawdzenie XML, wygenerowanie PDF
z numerem i urzędowym QR, wysyłka z zatwierdzonego konta pocztowego. PDF powstaje
na podstawie przyjętego XML. Adresaci są utrwalani w kolejce.

Przycisk **Wyślij PDF e-mailem** obsługuje dokumenty przyjęte w KSeF oraz
faktury wystawione lokalnie dla osób fizycznych i firm. W podglądzie każda
faktura ma osobny adres odbiorcy i wskazane źródło PDF. Dla faktury lokalnej
Biuro tworzy PDF z zapisanego dokumentu i wysyła go pocztą bez połączenia
z KSeF. Faktury oczekujące na przyjęcie są pomijane. Stan wysyłki jest widoczny
w tabeli faktur.
Komunikat **Wysłano PDF · sprawdź kopię** oznacza potwierdzony odbiór przez
SMTP i brak potwierdzenia zapisu lub synchronizacji kopii w folderze Wysłane.
Niepewny wynik SMTP wymaga sprawdzenia; program nie ponawia automatycznie
wiadomości, która mogła już dotrzeć. Nowa wersja wymaga jednokrotnego uruchomienia
**Biuro – aktualizacja bazy** po instalacji.

**Pobierz z KSeF** pobiera sprzedażowe faktury VAT oraz korekty FA(3) z wybranego miesiąca.
Nabywca jest łączony z firmą po NIP-ie. Dokument o tym samym numerze KSeF lub
numerze faktury otrzymuje dane identyfikacyjne KSeF po potwierdzeniu zgodności
kwot netto i brutto, a jego treść i płatności
pozostają przy dotychczasowym ID. Jeśli żaden numer nie pasuje, program tworzy
osobny dokument z treścią, datami, pozycjami i kwotami z KSeF. Niepewny NIP lub kilka pasujących
faktur wymaga wyjaśnienia i nie powoduje automatycznego nadpisania. Po
synchronizacji program pokazuje takie dokumenty w osobnej tabeli. Firmę można
wyszukać po nazwie lub NIP-ie i przypisać ręcznie bez ponownego pobierania XML-a.
Synchronizacja najpierw pobiera i deduplikuje listę sprzedaży. XML-e już
zapisanych numerów KSeF są pomijane, dlatego po przerwaniu kolejne uruchomienie
wznawia pobieranie brakujących dokumentów. Przy ponad 10 brakujących
dokumentach program korzysta z zalecanego przez MF eksportu paczkowego
`/invoices/exports`, pobiera i weryfikuje skróty zaszyfrowanych części, a
następnie odszyfrowuje paczkę lokalnie. Dla mniejszej liczby respektuje pełny
`Retry-After` KSeF. Synchronizacja działa w tle i pokazuje liczbę znalezionych
oraz przetworzonych faktur, więc nie blokuje okna programu.

W tabeli wystawionych faktur numer faktury i przycisk **Podgląd** otwierają
lokalny widok dokumentu z pełnymi danymi sprzedawcy i nabywcy, pozycjami,
kodem QR oraz opcją **Zapisz PDF**. Dane sprzedawcy i logo ustawia się w
**Ustawieniach faktur**. Podgląd wypełnia szerokość okna, a zapis PDF korzysta
z pionowej strony A4. Techniczna kolumna ID jest ukryta. XSD FA(3)
służy do walidacji danych, a wygląd podglądu generuje program. Kliknięcie
numeru KSeF otwiera urzędowy adres weryfikacyjny z NIP-em sprzedawcy, datą
wystawienia i skrótem XML, jeżeli zostały zapisane podczas wysyłki lub pobrania.
Starszy dokument bez tych danych zostanie uzupełniony przy kolejnej
synchronizacji KSeF; do tego czasu otworzy się formularz wyszukiwania.
Miesiąc dokumentu KSeF zawsze wynika z daty wystawienia; migracja naprawia też
starsze wpisy zapisane w innym miesiącu. W Fakturach i Widoku miesięcznym miesiąc
wybiera się tym samym małym kalendarzem z przyciskami miesięcy i zmianą roku.

## Czynności dodatkowe i kolejne faktury

Zakładka **Czynności dodatkowe** w Zadaniach (dostępna także z Faktur) pokazuje
czynności według klienta, miesiąca i stanu. Można utworzyć czynność razem
z zadaniem albo powiązać ją z istniejącym zadaniem tej samej firmy. Wykonanie
wynika ze statusu zadania; planowane i anulowane czynności nie są fakturowane.

Zwykłe **Generuj faktury** po wystawieniu faktury podstawowej tworzy kolejną
fakturę tylko za nowe, jeszcze nieujęte czynności dodatkowe. Działa to również
po wystawieniu wcześniejszych faktur dodatkowych. Ponowne generowanie korzysta
z istniejącego szkicu i nie nalicza ponownie tych samych czynności.

Nowe pozycje kadrowe mają nazwy „Usługa kadrowo-płacowa – UZ”,
„Usługa kadrowo-płacowa – UoP”, „Usługa płacowa – UZ” lub
„Usługa płacowa – UoP”, zgodnie z wybranym zakresem cennika. Stała opłata
ma nazwę „Usługa kadrowo-płacowa”. Wystawione dokumenty zachowują swoje nazwy.

Korekty nie są eksportowane jako zwykłe faktury z ujemnymi pozycjami.
Przycisk **Korekta w Saldeo** pokazuje dane faktury pierwotnej i zmiany
do wprowadzenia w Saldeo. Po rzeczywistym wystawieniu korekty można zapisać
jej numer w programie, potwierdzając ten fakt. Korekty wystawione w KSeF są
importowane przez **Pobierz z KSeF** i, gdy numer faktury pierwotnej jest
jednoznaczny, zostają z nią powiązane. Ścieżka Saldeo nie importuje korekty
automatycznie i nie zmienia znaków wartości.

W imporcie ING pola opisu przelewu, nadawcy, referencji i rachunku są odrębne.
Przy niepoprawnych polskich znakach wybierz kodowanie pliku (UTF-8,
Windows-1250, ISO-8859-2 lub CP852); program pamięta wybór. Rozpoznany numer
faktury, NIP, rachunek lub jednoznaczna nazwa kontrahenta zawęża jego faktury,
również z wcześniejszych miesięcy. Opcja **Wszystkie faktury** pozwala wybrać
inny dokument ręcznie. Samo dopasowanie nie zapisuje płatności.
Pole rozpoznanego kontrahenta jest edytowalną listą: można wpisać fragment
nazwy, wybrać właściwego klienta i ograniczyć listę faktur do niego. Automatyczne
rozpoznanie pozostaje wyłącznie propozycją do ręcznego potwierdzenia.

Przegląd możliwości użycia bibliotek: [docs/library-review.md](library-review.md).

## Zakończenie roku, JPK_V7M i raporty

**Zakończenie roku podatkowego.** W **Widoku miesięcznym** wybór miesiąca ma
przycisk **Cały rok**. Po jego wybraniu tabele Księgowość/Kadry zastępuje lista
firm z rocznymi deklaracjami (np. PIT-28, PIT-36, PIT-36L, CIT-8, CIT-8E)
i ich stanem: złożona lub do złożenia, data złożenia, kwota, nr UPO i uwagi.
Wiersz można oznaczyć jako złożony albo edytować (dwuklik); dostępne są filtry
„Tylko niezłożone” i wyszukiwanie klienta. Wybór miesiąca przywraca zwykły widok.

Deklaracja roczna firmy jest dobierana automatycznie z pola **Forma
opodatkowania** w karcie firmy: ryczałt → PIT-28, skala → PIT-36, liniowy →
PIT-36L, księgi rachunkowe → CIT-8, CIT estoński → CIT-8E. Pole **Deklaracja
roczna** w karcie firmy pozwala to nadpisać, a **Dodatkowe deklaracje roczne**
(np. `PIT-4R, PIT-11`) dopisuje kolejne. Firmy bez rozpoznanej deklaracji są
zliczone nad tabelą. Stan zapisuje tabela `zakonczenie_roku`; programu nie
łączy z e-Deklaracjami, więc nr UPO wpisuje się ręcznie.

**JPK_V7M (Enova).** W wystawionych fakturach przycisk **JPK_V7M (Enova)**
generuje ewidencję sprzedaży z numerami KSeF (`NrKSeF`) dla zaznaczonych
faktur z jednego miesiąca. Przed zapisaniem sprawdź miesiąc i listę numerów
w oknie eksportu oraz uzupełnij kod urzędu i e-mail. Program zapisuje
`JPK_V7M_<miesiąc>.xml`. To plik ewidencji VAT bez pozycji
i płatności, więc Enova zaimportuje go jako wpisy rejestru VAT, a nie pełne
faktury. Struktura odpowiada schemie JPK_V7M (3).

**Faktury i KSeF.** Lista rozliczeń i pobieranie z KSeF działają dla wszystkich
firm (metoda kasowa); bez wybranej firmy pobranie pyta o numer faktury lub KSeF.
Miesiąc w Fakturach można ustawić na **Cały rok**. Metoda kasowa trafia do XML
jako `P_16`. Daty w fakturach, wpłatach i widoku miesięcznym mają format
`dd-MM-rrrr` (np. `29-10-2026`), by nie mylić ich z numerem `FV/10/10/2026`.

**Raport rentowności.** Domyślnie obejmuje cały bieżący rok (od 01 do 12);
zakres „Od/Do” można skrócić (wybór jest miesięczny).

**Czynności dodatkowe.** Kolumna **Faktura** stoi tuż za miesiącem i pokazuje
numer faktury, do której dopisano czynność (albo „faktura robocza”).

### Wspólna stopka poczty i dane pracownika

W **Ustawienia → Konta e-mail → Globalny wzór stopki…** administrator edytuje
wspólny wzór. Pola `{imie}`, `{nazwisko}` i `{telefon}` są zastępowane danymi
pracownika piszącego wiadomość, niezależnie od konta nadawcy. Wzór można
uzupełnić zdjęciem lub logo przez wklejenie obrazu albo **Dodaj zdjęcie / logo…**.
Obrazy są zapisywane w szablonie, a przy wysyłce dołączane do HTML jako obrazy MIME/CID.

Stopkę widać od razu w treści nowej wiadomości, odpowiedzi i przekazania.
Przycisk **Moja stopka…** umożliwia zapisanie własnego telefonu i pokazuje podgląd;
zmiana telefonu aktualizuje stopkę w otwartym edytorze. Administrator może zmienić
telefon pracownika przez **Użytkownicy → Stopka**. Imię i nazwisko pochodzą z konta
pracownika. Zmiana globalnego wzoru obowiązuje w nowo otwieranych wiadomościach.
Dawne indywidualne treści stopek pozostają w bazie, ale nowe wiadomości używają
wspólnego wzoru. Wymagana jest aktualizacja schematu do `2026-11-02.1`.

## Wystawianie i historia dokumentów

W **Fakturach roboczych** zaznacz dokumenty i kliknij **Wystaw faktury**.
Program nadaje numery, zapisuje wystawienie i otwiera zakładkę **Faktury wystawione**;
nie pyta o plik Excel. Eksport XLSX do Saldeo jest osobną opcją dla wystawionych dokumentów.
Wysyłka do KSeF pozostaje oddzielną czynnością.

Wystawionych faktur nie usuwa się ani nie zmienia ich numerów. **Anuluj fakturę**
wymaga przyczyny i zachowuje cały dokument, numer, autora i czas operacji.
Dotyczy wyłącznie dokumentów niewprowadzonych do obrotu, bez historii płatności
ani trwającej/przyjętej wysyłki KSeF; pozostałe dokumenty wymagają korekty.
Anulowane dokumenty mają oznaczenie w tabeli i PDF, nie są rozliczane ani eksportowane.
Usunięcie szkicu zwalnia jego rezerwację numeru. Usunięcie wystawionej faktury
do kosza również zwalnia numer, jeśli dokument nie ma numeru KSeF ani wysyłki
w toku lub o nierozstrzygniętym wyniku. Dokument pozostaje w koszu i audycie;
przywrócenie jest blokowane, jeśli numer zajął już inny dokument.
Obliczenia pozycji korzystają z Decimal i zaokrąglania HALF_UP do groszy;
nowe zapisy sum faktur są przechowywane jako NUMERIC(18,2).

## Roczne rozliczenie według roku i wspólnika

W karcie firmy, w sekcji **Roczne rozliczenie**, wybierz **Rok** i **Rozliczenie dla**
(firma lub wspólnik), a następnie zaznacz odpowiednie deklaracje. Wspólników dodaje się
w zakładce **Wspólnicy**. Przykład: dla 2025 r. Anna może mieć PIT-36, a Jan PIT-36L.
Można zaznaczyć kilka deklaracji. Selekcje różnych lat i osób są niezależne;
przełączanie zachowuje niezapisane zmiany, a przycisk zapisu firmy utrwala je razem.
W zakończeniu roku deklaracja każdego wspólnika ma osobny stan złożenia, datę i UPO,
także gdy oboje składają ten sam formularz.

Istniejące ustawienia firmy są punktem wyjścia dla nieskonfigurowanych lat.
Pierwsze otwarcie listy roku utrwala dostępne dane; program nie odtwarza nieznanej
historii sprzed tej zmiany. Zapisane lata nie zmieniają się po zmianie danych lub statusu
firmy. Zapisane złożenia pozostają widoczne również po odznaczeniu obowiązku.

## Bezpieczny reset hasła

**Nie pamiętam hasła** wysyła jednorazowy kod ważny 15 minut; dotychczasowe hasło
pozostaje aktywne. W oknie logowania wybierz **Mam kod resetowania**, wklej kod i podaj
nowe hasło dwukrotnie. Dopiero wykorzystanie kodu zmienia hasło i unieważnia zapisane
sesje. W bazie przechowywany jest wyłącznie skrót kodu.

Po instalacji tej wersji uruchom **Biuro – aktualizacja bazy** (`python migrate_db.py`).

Katalog **Rocznego rozliczenia** zawiera także obowiązki ZUS (DRA/RCA — roczne zdrowotne,
IWA, ZSWA, informacja roczna dla ubezpieczonego) oraz PFRON (DEK-R, INF-2).
Pełna lista i sprawdzone źródła urzędowe: [docs/annual-declarations.md](annual-declarations.md).


### Wzór numeracji faktur i wspólne importy bankowe

W **Ustawienia → Faktury** ustaw wzór numeracji, np.
`{prefix}/{number:04d}/{month:02d}/{year}` → `FV/0001/11/2026`.
`prefix` wynosi FV (zwykłe), FZAL (zaliczkowe), FKOR (korekty) albo PRO (proforma).
Każdy rodzaj ma osobny licznik. Starszy wzór z wpisanym na stałe `FV/` jest
automatycznie dostosowywany dla pozostałych rodzajów; wzory bez pola `prefix`
otrzymują dla nich osobny prefiks.
Bez pola `month` numeracja jest roczna. Numer nadawany jest przy wystawianiu;
zmiana wzoru nie zmienia numerów już nadanych. Po zwolnieniu ostatniego numeru
przez usunięcie dokumentu kolejna faktura może użyć tego numeru. Usunięcie dokumentu
ze środka serii nie zmienia numerów późniejszych faktur ani nie cofa licznika.
W podglądzie wysyłki roboczy dokument nie jest oznaczany numerem technicznym `#ID`.

**Faktury → Rozlicz MT940** pokazuje wspólne importy wszystkim pracownikom
z uprawnieniami do finansów. Pole „Pokaż wszystkie zaimportowane operacje” obejmuje
również rozliczone operacje, wypływy i inne waluty. Ich przypisywanie jako wpłat PLN
jest zablokowane. Przycisk „Wczytaj kolejne 1000 operacji” udostępnia starsze wpisy.
Pod listą widnieje źródło danych i liczba zapisanych operacji, przydatne przy
porównywaniu widoczności na dwóch stanowiskach.


### Ręczne oznaczanie zapłaty

W **Faktury → Wystawione** przycisk **Zapłacono** zapisuje wpłatę bez importowania
wyciągu MT940. Kwota domyślna to pełne pozostałe saldo (dla niezapłaconej faktury:
kwota brutto); można ją zmienić. Data zapłaty jest wybierana z kalendarza z nawigacją
między miesiącami i może być wcześniejsza niż data wystawienia faktury.
Można wskazać przelew/wpłatę ręczną albo gotówkę. Wpłata trafia do wspólnej ewidencji
rozliczeń i można ją cofnąć w zakładce Rozliczenia.

Filtr **Płatność** rozróżnia: wszystkie, zapłacone, częściowo zapłacone i niezapłacone.
Niezapłacone obejmują wszystkie faktury z dodatnim pozostałym saldem, również częściowe
wpłaty. Filtr uwzględnia łącznie płatności ręczne, gotówkę i rozliczenia MT940.


### Jakość PDF i weryfikacja KSeF

Eksport PDF używa metryk projektowych czcionek i stałego układu niezależnego od
skalowania ekranu; tekst pozostaje wektorowy, z osadzonymi fontami. Obok kodu QR
znajduje się klikalne łącze weryfikacyjne tej faktury, także w PDF wysyłanym e-mailem.
Adres odpowiada adresowi zakodowanemu w QR; środowiska testowe nie prowadzą do produkcji.

W **Ustawienia → Faktury** uzupełnij REGON, kraj i e-mail sprzedawcy. Dane te są
wyświetlane w podglądzie i PDF. Danych własnego biura nie dopisujemy jako danych
kontaktowych innego sprzedawcy w dokumentach KSeF. Zapisane wcześniej pliki PDF
pozostają bez zmian — po aktualizacji wygeneruj PDF ponownie.


Podstawowa czcionka podglądu i PDF faktury ma 12 pt. Opisy i dane
weryfikacyjne również mają minimum 12 pt; szerokości kolumn i odstępy są dopasowane do większego
tekstu. Celem jest lepsza czytelność przy powiększeniu 100%; wygląd wygładzania
nadal zależy od ekranu i ustawień czytnika PDF. Po aktualizacji wygeneruj plik ponownie.


**Zadania** otwierają się z filtrem **Nowe i w toku** oraz przypisaniem do
zalogowanego pracownika, również dla administratora. Można ręcznie wybrać inne
statusy lub pracownika. Dane sprzedawcy (w tym REGON i e-mail) są na górze
przewijanej strony **Ustawienia → Faktury i KSeF**. Po aktualizacji kodu uruchom
aplikację ponownie — Sync Project nie przeładowuje już otwartych okien.


Powiadomienia systemowe o nowych e-mailach pokazują konto, nadawcę i temat.
Przy większej liczbie wiadomości zawierają krótką listę i liczbę pozostałych,
bez dodatkowego pobierania treści wiadomości.


### Odświeżanie faktur i sprawdzanie KSeF

Otwarcie lub odświeżenie listy faktur nie uruchamia zapytań do KSeF, również na
stanowisku bez lokalnych kopii XML. Po wysłaniu dokumentu program sprawdza status
jeden raz. Jeżeli numer nie jest jeszcze nadany, kolejne sprawdzenie następuje po
minucie. Przyjęte faktury nie są ponownie wysyłane; ponowienie po błędzie pobrania
XML dotyczy samego pobrania. Przycisk **Status wysyłki KSeF** pozwala ręcznie
wznowić sprawdzanie, np. po ponownym uruchomieniu aplikacji.

Aktualizacja danych zachowuje zaznaczenie i pozycję przewijania według ID faktury.
Niezmienione tabele nie są budowane ponownie, a otwarty edytor pozycji nie jest
przerywany przez odświeżenie. Filtr płatności jest zapamiętywany osobno dla każdego
pracownika i przywracany po ponownym otwarciu widoku.
Obok filtra płatności znajduje się pole **Nr faktury**. Wpisanie fragmentu numeru
od razu zawęża listę w ramach wybranego statusu płatności, bez rozróżniania wielkości
liter. Przycisk czyszczenia pola usuwa wyszukiwanie; odświeżenie zachowuje wpisany tekst.

Filtr **Rodzaj** zawęża listę do faktur sprzedażowych albo korekt i działa razem
z numerem oraz statusem płatności. Te trzy filtry korzystają z wczytanych danych;
przycisk **Odśwież** pobiera aktualne faktury i płatności z bazy. Faktury robocze
i wystawione są pobierane jednym zapytaniem z dotychczasową kontrolą dostępu.
Zakładka **Czynności dodatkowe** wczytuje dane dopiero po jej otwarciu.

Kolumna nabywcy pokazuje nazwę skróconą (pełną, jeżeli brak skrótu) i ma co najmniej
240 px szerokości. Nagłówki kwot to **Netto** i **Brutto**. Numer faktury oraz statusy
zajmują mniej miejsca, a szerokość numeru KSeF wynika z metryki jego czcionki.
Log `Invoice refresh` podaje czas odczytu faktur oraz obsługi tabel i płatności,
co pozwala rozróżnić opóźnienia bazy od budowania widoku na danym stanowisku.

### Aktualizacje w tle i powiadomienia poczty

Synchronizacja poczty aktualizuje liczniki folderów oraz etykiety pracowników bez
odtwarzania całego drzewa i przycisków. Zachowuje otwartą wiadomość, zaznaczenie,
zwinięte wątki, filtry oraz pozycję czytania według ID wiadomości, również gdy
nowe maile pojawią się na początku listy. **Odśwież widok** również zachowuje
kontekst i nie uruchamia synchronizacji sieciowej.

Podobne zasady dotyczą pulpitu, kalendarza i widoku miesięcznego. Kalendarz nie
włącza ponownie odznaczonych źródeł po synchronizacji, a niezmieniona siatka nie
jest budowana ponownie. Czat dopisuje nowe wiadomości bez wymiany wcześniejszych
dymków; czytanie historii i tekst wpisywany w edytorze pozostają na miejscu.

W Windows każde powiadomienie o pojedynczym nowym mailu ma własny cel, więc
kliknięcie starszego powiadomienia w trakcie działania aplikacji otwiera właściwą
wiadomość. Dostęp do konta i tożsamość wiadomości są ponownie sprawdzane;
sam UID nie służy do wyszukania celu. Powiadomienie zbiorcze otwiera zakładkę
E-mail lub Czat. Gdy system korzysta z ikony w zasobniku, kilka wiadomości z
jednej partii pojawia się w jednym powiadomieniu. Instalator oznacza skrót
identyfikatorem `Biuro.OfficeManager`; po
aktualizacji zależności przebuduj EXE i instalator, aby dołączyć projekcje WinRT XML.

Biuro zapisuje zaszyfrowane kopie wysyłanej poczty, faktur i przypomnień razem z
załącznikami przed wysyłką SMTP. Po przyjęciu wiadomości kopia trafia do folderu **Wysłane**
oraz do wybranego folderu klienta, jeśli skonfigurowano taki folder. Podczas
synchronizacji poczty Biuro ponawia zapis oczekujących kopii. Sprawdza ich
`Message-ID` w folderze IMAP, aby nie dodać drugi raz kopii po utracie
odpowiedzi serwera. Po niejednoznacznym wyniku SMTP kopia pozostaje w bazie
w oczekiwaniu na potwierdzenie. Zmiana wymaga aktualizacji bazy Biuro.

### Mail masowy do klientów

W zakładce **E-mail** przyciski **Synchronizacja wiadomości**, **Odśwież widok**
i **Mail masowy** są obok siebie. Mail masowy pozwala wybrać konto nadawcze,
wpisać temat i treść oraz zaznaczyć firmy. Można filtrować po formie działalności,
typie rozliczania, formie opodatkowania, nazwie, NIP-ie i adresie e-mail.
Domyślnie widoczne są aktywne firmy; opcję tę można wyłączyć.

Odbiorcy pochodzą z kontaktowego adresu firmy (`adres_email`). Kolumna
**Adres email** w głównym Excelu jest automatycznie importowana właśnie do tego
pola oraz kontaktów firmy. Adresy do faktur są odrębnym ustawieniem.
Firmy bez poprawnego kontaktowego adresu są widoczne, ale nie można ich zaznaczyć.
Zmiana filtrów odznacza firmy poza wynikiem, a powtarzające się adresy są łączone.
Filtr **Termin dostarczenia dokumentów minął** pokazuje firmy bez oznaczonego
kompletu za wybrany miesiąc, po upływie indywidualnego terminu. Domyślny termin
to 7. dzień następnego miesiąca. Z tym filtrem Biuro wysyła jedną wiadomość,
umieszczając w **UDW** wszystkie unikalne adresy z Kontaktów zaznaczonych firm.

Przed wysłaniem wyświetlane jest potwierdzenie z pełną listą firm i adresów oraz
treścią wiadomości. W zwykłej kampanii każdy unikalny adres otrzymuje osobną
wiadomość z własnym adresem w polu **Do**. Kopia każdej wiadomości trafia do **Wysłanych**.
W **Opcjach dodatkowych** można zmienić domyślną wielkość partii (25 wiadomości)
i przerwę między partiami (60 sekund).

Wysyłka działa poza wątkiem interfejsu. **Zatrzymaj wysyłkę** i zamykanie okna
wstrzymują wysyłkę po bieżącej wiadomości. Konto i zatwierdzone adresy są
ponownie sprawdzane przed wysłaniem każdej wiadomości. Po błędzie SMTP nie ma
automatycznych ponowień — wynik mógł nie dotrzeć mimo przyjęcia wiadomości.
Raport rozróżnia wysłane, niepotwierdzone i niewysłane adresy i można zapisać go do CSV.
Po zakończeniu nową kampanię rozpoczyna się przez ponowne otwarcie okna.

### Ilości w raporcie dziennym

Raport dzienny oraz jego eksport Excel zawierają **Miesiąc rozliczeniowy**,
**Śr. dokumentów / mies.** i **Umowy (miesiąc)**. Średnia dokumentów obejmuje
zapisane dla firmy miesiące z liczbą większą od zera, do miesiąca rozliczeniowego
danego wpisu czasu włącznie. Rzeczywiste dokumenty mają pierwszeństwo przed
ręczną/importowaną liczbą dla tego samego miesiąca. Miesiące zerowe i przyszłe
nie wchodzą do średniej; brak obserwacji jest oznaczany kreską.

Umowy to suma UoP, UZ i UoD za miesiąc rozliczeniowy, z dotychczasowym przenoszeniem
ostatniej znanej wartości. Te ilości są kontekstem firmy, a nie dzienną produkcją
pracownika; nie należy sumować ich między wierszami czynności. Wpisy ogólne bez
firmy mają puste pola. Praca nad różnymi okresami tej samej firmy pozostaje
rozdzielona, nawet jeśli wykonano ją jednego dnia.

### Globalna książka adresowa

Przycisk **E-mail → Kontakty** otwiera wspólną książkę adresową pracowników
z dostępem do poczty. Można dodawać, edytować, usuwać i wyszukiwać kontakty
niezależne od kart firm. Kliknięcie lub prawy przycisk na adresie w nagłówku
wiadomości otwiera menu **Dodaj do książki adresowej…**, kopiowania adresu
i pisania wiadomości. Formularz ma uzupełnioną nazwę i e-mail; istniejący kontakt
otwiera się do edycji.

**Importuj CSV…** obsługuje podane polskie nagłówki eksportu Thunderbirda, także
ich angielskie odpowiedniki, pliki UTF-8 (z BOM lub bez), UTF-16 i Windows-1250
oraz separatory przecinek, średnik i tabulator. Wszystkie 37 pól eksportu jest
zachowywanych, w tym drugi e-mail, telefony, adresy domowe/służbowe, urodziny,
informacje dodatkowe i notatki. Nieznane kolumny również są przechowywane.

Import pokazuje podgląd i pominięte niepoprawne wiersze przed zatwierdzeniem.
Duplikaty są dopasowywane po podstawowym e-mailu bez rozróżniania wielkości liter;
kolejny import uzupełnia puste pola zamiast nadpisywać ręcznie wpisane dane.
Zapis jest wspólny w bazie, a równoczesna edycja przez drugiego pracownika jest
wykrywana przed zapisaniem lub usunięciem kontaktu.

W polach **Do**, **Kopia** i **Ukryta kopia** po wpisaniu co najmniej dwóch znaków
pojawiają się podpowiedzi nazw, pseudonimów, firm i adresów. Wybór kontaktu działa
również przy wielu odbiorcach oraz nazwach zawierających przecinki. Wyszukiwanie
i import pracują w tle, a nieaktualna podpowiedź nie zastąpi nowszego wpisu.

Ta funkcja wymaga migracji bazy **20261105_01**. Po aktualizacji kodu lub EXE
uruchom `python migrate_db.py` (w instalacji: skrót aktualizacji bazy lub
`Biuro.exe --migrate`) przed uruchomieniem nowej wersji aplikacji.


### Worker bez otwartego programu i wspólny klucz

Konfiguracja zadań w tle, uruchamianie na serwerze i naprawa haseł poczty na innych
komputerach: [docs/background-worker.md](background-worker.md).
