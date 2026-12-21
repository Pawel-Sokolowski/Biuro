# Enova → KEDU → Płatnik

Rozpakuj paczki `Biuro-KEDU-Enova-2512.11.13` i `Biuro-KEDU-Platnik-Inbox`
z GitHub Actions. Każda zawiera jeden instalator EXE na odpowiednią maszynę.
Enova eksportuje przez Harmonogram Zadań, a skrzynka Płatnika cyklicznie sprawdza
udział SMB i przygotowuje pliki do kreatora importu. Automatyczne wykonanie
i potwierdzenie kreatora wymaga próby na testowej kartotece i zapisu kontrolek
właściwej wersji Płatnika.

## Panele na maszynach wirtualnych

Instalatory dodają w menu Start osobne skróty **Biuro KEDU - Enova** i
**Biuro KEDU - Platnik**. Panel otwiera okna, w których zapisuje się poświadczenia,
i wyświetla lokalny log zadania.

- **Konto zadania Windows** otwiera Usługi na VM Enovy oraz Harmonogram zadań na
  VM Płatnika. Wybierz usługę Harmonogramu Zadań enova i kartę **Logowanie** albo
  zadanie **Biuro - skrzynka KEDU Platnik** i kartę **Ogólne**. Instaluj skrzynkę
  Płatnika na koncie Windows, które będzie jej używać.
- **Poświadczenia SMB** otwiera Menedżer poświadczeń Windows. Dla konta domenowego
  z nadanymi prawami do udziału wystarczy logowanie tym kontem. Osobny login do
  udziału zapisz jako **Poświadczenie systemu Windows** dla nazwy serwera SMB.
  Otwórz Menedżer na koncie Windows, pod którym działa zadanie lub usługa.
- **Operator enova365 / Płatnik** otwiera aplikację do logowania. Operatora
  używanego przez Harmonogram Zadań ustaw w konfiguracji HZ w enova. Na VM
  Płatnika administrator lub operator loguje się w samym Płatniku przed użyciem
  kreatora. Ścieżkę programu można podać w instalatorze. Gdy skrót jest
  niejednoznaczny, panel umożliwia wybór pliku EXE.
- **Odśwież log** pokazuje ostatnie wpisy eksportera lub skrzynki KEDU. Log
  skrzynki jest w katalogu `skrzynka/logi`. Log eksportu jest w
  `%ProgramData%/Biuro/Kedu/Enova/logi`. Jeśli SonetaServer działa jako usługa
  na osobnym koncie, wskaż jej nazwę w ustawieniach instalatora Enovy.
  Instalator nada zapis logu temu kontu. Po zmianie konta usługi uruchom instalator
  z nazwą usługi ponownie, żeby zaktualizować prawo zapisu.

## Wspólny udział i rozpoznawanie płatników

1. Utwórz prywatny udział SMB dla uprawnionych kont usługi Biuro, Harmonogramu Zadań enova i operatora Płatnika. Enova odczytuje `routes.json` oraz pliki potwierdzone i zapisuje nowe XML. Konto skrzynki Płatnika potrzebuje prawa odczytu udziału oraz przenoszenia plików do podkatalogów `wprowadzone` na tym samym udziale. Certyfikaty, hasła i inne klucze przechowuj w ustawieniach usług na właściwych maszynach.
2. Na workerze Biuro ustaw `BIO_KEDU_ROUTE_SHARE` na ścieżkę tego udziału. Włączone zadanie Płatnika odświeża `routes.json` z zapisanych powiązań Enovy i aktualnego katalogu płatników Płatnika. Pierwszy zapis z repozytorium można też uruchomić przez `python -m app.integrations.platnik.kedu_routes '\\serwer\KEDU'` z bieżącą konfiguracją workera.
3. **Uzupełnij brakujące dane wszystkich firm z rejestrów** pobiera dane spółki cywilnej z GUS i potwierdzone powiązania wspólników z CEIDG po NIP-ie spółki. Dla każdej kartoteki w Płatniku Biuro używa NIP-u płatnika. Jeden źródłowy NIP i jedna baza spółki w Enovie mogą więc odpowiadać kilku kartotekom Płatnika. Brak kartoteki lub niejednoznaczność wykluczają płatnika z mapowania.

Własne składki wspólnika trafiają do jego kartoteki w Płatniku według NIP-u
wspólnika zapisanego w DRA. Przy eksporcie jego deklaracji NIP spółki wskazuje
bazę źródłową Enovy. Jeżeli spółka rozlicza pracowników lub zleceniobiorców,
jej deklaracja za ubezpieczonych stanowi osobny zestaw z NIP-em spółki. Jeżeli
brakuje jednoznacznego powiązania wspólnika z kartoteką Płatnika, jego zestaw
pozostaje poza importem, nawet gdy kartoteka spółki istnieje.

### Katalogi na udziale SMB

W obu instalatorach oraz na workerze Biuro ustaw tę samą ścieżkę, np.
`\\serwer\KEDU` albo `\\serwer\KEDU\1.DO PŁATNIKA`. Plik `routes.json`
znajduje się bezpośrednio w katalogu wskazanym w ustawieniach. Jeśli wskażesz
katalog nadrzędny, Biuro użyje podkatalogu `1.DO PŁATNIKA` na pliki XML.

Dla zestawu za listopad 2026 plik do importu trafia do
`1.DO PŁATNIKA/2026/2026.11/`. Po potwierdzeniu importu do Płatnika skrzynka
przenosi go do `1.DO PŁATNIKA/2026/2026.11/wprowadzone/`. Rok i miesiąc
pochodzą z deklaracji. Katalog miesiąca zawiera zestawy wszystkich firm.

## Enova VM

Uruchom `Biuro-KEDU-Enova-Setup.exe` i zaakceptuj podniesienie uprawnień.
Dodatek wymaga enova365 2512.11.13. Wpisz ścieżkę UNC udziału SMB i wskaż
katalog dodatków ładowany przez enova oraz usługę Harmonogramu. Gdy automatyczne
wykrywanie usługi nie jest jednoznaczne, podaj jej nazwę systemową.
Uruchom ponownie enova i Harmonogram po instalacji, żeby wczytały dodatek.

### Zbiorcze utworzenie harmonogramów

W bazie głównej enova365 otwórz **Opcje → Systemowe → Praca na wielu bazach → Bazy danych**.
Zaznacz bazy firm, w których możesz konfigurować harmonogramy, a następnie wybierz
**Czynności → Biuro → KEDU — zainstaluj harmonogram w wybranych bazach**.
W polach **Instancja HZ** i **Codziennie o godzinie** podaj wspólną instancję
i godzinę eksportu.
W konfiguracji tej instancji HZ uwzględnij wszystkie wybrane bazy oraz operatora
uprawnionego do eksportu w każdej z nich. Instalator dodatku uruchamiasz raz na VM.

Przed uruchomieniem akcji udostępnij `routes.json` na SMB i zapewnij odczyt
pliku z konta Windows, na którym otwierasz bazę główną. Dodatek sprawdza
NIP firmy i fizyczną nazwę bazy. W każdej dopasowanej bazie tworzy osobny
harmonogram ze startem od następnego dnia. Zaznacz **Włącz nowe harmonogramy**,
aby je aktywować i dodać pierwsze wywołanie do kolejki HZ. Domyślnie opcja
jest odznaczona.

Raport pokazuje utworzone harmonogramy i ich stan, pominięte bazy oraz błędy.
Po uzupełnieniu mapowania lub poprawieniu uprawnień możesz powtórzyć akcję.
Istniejące harmonogramy zachowują zapisane ustawienia, w tym stan włączenia.

Na próbę wybierz dwie dopasowane bazy testowe i uruchom akcję z zaznaczoną
opcją **Włącz nowe harmonogramy**.
Sprawdź w obu bazach godzinę, instancję HZ, datę rozpoczęcia oraz pierwsze
wywołanie w kolejce HZ.
Powtórz akcję i sprawdź, czy obie bazy zostały pominięte, a ustawienia się zgadzają.
Po pierwszym zaplanowanym przebiegu sprawdź log eksportu i pliki testowych
zatwierdzonych DRA w katalogu odpowiadającym okresowi deklaracji.

Aby skonfigurować jedną bazę, wybierz na liście **Pracownicy** akcję
**Czynności → Biuro → KEDU — zainstaluj harmonogram**, wskaż instancję HZ i godzinę.
Akcja tworzy wyłączony harmonogram. Po jego odblokowaniu użyj akcji
**Uruchom harmonogramy** na definicji zadania i sprawdź kolejkę HZ.

Zadanie odczytuje zatwierdzone DRA z bieżącego i poprzedniego miesiąca oraz załączone raporty. Używa eksportu Sonety w formacie KEDU 5.7. Weryfikuje NIP i fizyczną nazwę bazy enova, następnie zapisuje odrębny plik KEDU dla każdego płatnika i deklaracji. Ten sam zapis zatwierdzonej deklaracji nie tworzy kolejnego pliku przy każdym uruchomieniu.

## Płatnik VM

Na koncie Windows używanym do obsługi Płatnika uruchom
`Biuro-KEDU-Platnik-Setup.exe` i podaj tę samą ścieżkę UNC. Zadanie sprawdza
pliki co pięć minut, kiedy użytkownik jest zalogowany. W
`%LOCALAPPDATA%\BiuroKeduPlatnik\skrzynka\stan.json` zapisuje gotowe
i odrzucone pozycje, z NIP-em płatnika, symbolem, miesiącem i numerem zestawu.

Do próbnego importu wybierz kartotekę wskazaną w `stan.json` i plik z katalogu `do_importu`. Po udanym imporcie uruchom `Biuro-KeduInbox.exe --share <ścieżka-UNC> --local <katalog-skrzynka> --schema 5.7 --confirm-import <nazwa-pliku>`. Skrzynka zachowuje potwierdzenie na tym komputerze. Sprzeczne wersje tego samego numeru trafiają do sprawdzenia. Korekta z własnym numerem jest odrębnym zestawem.

Po potwierdzeniu importu do Płatnika skrzynka przenosi oryginalny XML na tym
samym udziale SMB do podkatalogu `wprowadzone` w miesiącu deklaracji. Zachowuje
nazwę pliku, dzięki czemu Enova rozpoznaje go przy kolejnym eksporcie.
W razie problemu z zapisem na udziale lokalne potwierdzenie zostaje zachowane.
Kolejny przebieg ponawia przeniesienie, a szczegóły pozostają w `stan.json`.
Przy aktualizacji obu paczek najpierw uaktualnij skrzynkę na VM Płatnika,
a potem dodatek i uruchom ponownie Harmonogram Zadań Enovy. Zachowaj
dotychczasową ścieżkę udziału podczas aktualizacji. Skrzynka nadal odczytuje
starsze zestawy z `outbox/<NIP bazy Enovy>` i po potwierdzeniu przenosi je do
`zaimportowane/<NIP bazy Enovy>`. Ponawia też przeniesienie plików z wcześniejszym
lokalnym potwierdzeniem, jeśli ich zawartość nadal odpowiada dokumentowi na udziale.

W kroku 3 z 6 kreatora przycisk **Przeglądaj** otwiera okno wyboru pliku. W polu **Nazwa pliku** można wkleić pełną ścieżkę do XML i nacisnąć **Otwórz**. Aby użyć ścieżki z lokalnej skrzynki, otwórz krok 3 w odpowiedniej kartotece z pustą listą plików i uruchom polecenie z opcją `--select-file`:

```powershell
& "$env:LOCALAPPDATA\BiuroKeduPlatnik\program\Biuro-KeduInbox.exe" --share '\\serwer\KEDU' --local "$env:LOCALAPPDATA\BiuroKeduPlatnik\skrzynka" --schema 5.7 --select-file '<nazwa-pliku>'
```

Program sprawdza aktualny symbol płatnika i wprowadza ścieżkę do jednego pliku. Po wybraniu pliku dalszy import wykonuje operator w kreatorze.

### Próba importu według NIP-u w jednej sesji

W testowej bazie Płatnika na MSSQL przygotuj dwie istniejące kartoteki i dwa
osobne pliki KEDU. Przy próbie dla spółki cywilnej użyj deklaracji własnych
składek dwóch wspólników z tej samej bazy Enovy. Sprawdź przed próbą, czy tych
deklaracji jeszcze nie ma.

1. Z otwartym i zalogowanym Płatnikiem uruchom `PlatnikWizardCapture.exe`
   z katalogu `program` zainstalowanej skrzynki KEDU.
2. W Płatniku otwórz **Import dokumentów** z menu. Wczytaj pliki kolejno w tej
   samej sesji bez ręcznej zmiany kartoteki. Zostaw widoczne na kilka sekund
   opcje kreatora oraz raport lub komunikat, który pojawi się po **Zakończ**.
   Jeśli kreator prosi o utworzenie albo zmianę kartoteki, odnotuj to i przerwij próbę.
3. Zakończ przechwytywanie przez Ctrl+C i sprawdź, czy obie deklaracje pojawiły
   się w kartotekach przypisanych do NIP-ów z plików. Zachowaj osobny wynik dla
   każdego pliku.

JSON w `%LOCALAPPDATA%\Biuro\diagnostics` zawiera strukturę okien, rozpoznane
zwroty z kreatora i raportu oraz dostępny stan pól wyboru. Operator sprawdza
wynik importu przed użyciem polecenia `--confirm-import`.
