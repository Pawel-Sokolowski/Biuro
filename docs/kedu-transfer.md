# Enova → KEDU → Płatnik

Paczki `Biuro-KEDU-Enova-2512.11.13` i `Biuro-KEDU-Platnik-Inbox` instaluje się osobno na odpowiednich maszynach. Pierwsza uruchamia eksport przez Harmonogram Zadań enova. Druga cyklicznie sprawdza udział SMB i przygotowuje pliki do kreatora importu w Płatniku. Automatyczne wykonanie i potwierdzenie tego kreatora wymaga jeszcze jego przejścia na testowej kartotece i zapisu kontrolek właściwej wersji Płatnika.

## Wspólny udział i rozpoznawanie płatników

1. Utwórz prywatny udział SMB dla uprawnionych kont usługi Biuro, Harmonogramu Zadań enova i operatora Płatnika. Enova odczytuje `routes.json` i zapisuje `outbox`. Skrzynka Płatnika czyta udział i zapisuje dane robocze lokalnie. Certyfikaty, hasła i inne klucze przechowuj w ustawieniach usług na właściwych maszynach.
2. Na workerze Biuro ustaw `BIO_KEDU_ROUTE_SHARE` na ścieżkę tego udziału. Włączone zadanie Płatnika odświeża `routes.json` z zapisanych powiązań Enovy i aktualnego katalogu płatników Płatnika. Pierwszy zapis z repozytorium można też uruchomić przez `python -m app.integrations.platnik.kedu_routes '\\serwer\KEDU'` z bieżącą konfiguracją workera.
3. **Uzupełnij brakujące dane wszystkich firm z rejestrów** pobiera dane spółki cywilnej z GUS i potwierdzone powiązania wspólników z CEIDG po NIP-ie spółki. Dla każdej kartoteki w Płatniku Biuro używa NIP-u płatnika. Jeden źródłowy NIP i jedna baza spółki w Enovie mogą więc odpowiadać kilku kartotekom Płatnika. Brak kartoteki lub niejednoznaczność wykluczają płatnika z mapowania.

## Enova VM

Po rozpakowaniu pierwszej paczki uruchom `Install-EnovaKedu.ps1 -AddonsDirectory <katalog> -Share <ścieżka-UNC>` w PowerShell z uprawnieniami administratora. Dodatek wymaga enova365 2512.11.13. Wskaż katalog dodatków ładowany również przez usługę Harmonogramu. Uruchom ponownie procesy enova i Harmonogramu po instalacji.

W każdej rozpoznanej bazie firmy wybierz na liście Pracownicy **Czynności → Biuro → KEDU — zainstaluj harmonogram**, wskaż instancję HZ i godzinę, następnie włącz harmonogram w Opcjach po sprawdzeniu pierwszego uruchomienia. Instalacja dodatku jest wspólna dla VM, definicję zadania zapisuje się w każdej bazie objętej eksportem.

Zadanie odczytuje zatwierdzone DRA z bieżącego i poprzedniego miesiąca oraz załączone raporty. Używa eksportu Sonety w formacie KEDU 5.7. Weryfikuje NIP i fizyczną nazwę bazy enova, następnie zapisuje odrębny plik KEDU dla każdego płatnika i deklaracji. Ten sam zapis zatwierdzonej deklaracji nie tworzy kolejnego pliku przy każdym uruchomieniu.

## Płatnik VM

Na koncie Windows używanym do obsługi Płatnika rozpakuj drugą paczkę i uruchom `Install-PlatnikKedu.ps1 -Share <ścieżka-UNC>`. Zadanie sprawdza pliki co pięć minut, kiedy użytkownik jest zalogowany. W `%LOCALAPPDATA%\BiuroKeduPlatnik\skrzynka\stan.json` zapisuje gotowe i odrzucone pozycje, z NIP-em płatnika, symbolem, miesiącem i numerem zestawu.

Do próbnego importu wybierz kartotekę wskazaną w `stan.json` i plik z katalogu `do_importu`. Po udanym imporcie uruchom `Biuro-KeduInbox.exe --share <ścieżka-UNC> --local <katalog-skrzynka> --schema 5.7 --confirm-import <nazwa-pliku>`. Skrzynka zachowuje potwierdzenie na tym komputerze. Sprzeczne wersje tego samego numeru trafiają do sprawdzenia. Korekta z własnym numerem jest odrębnym zestawem.

W kroku 3 z 6 kreatora przycisk **Przeglądaj** otwiera okno wyboru pliku. W polu **Nazwa pliku** można wkleić pełną ścieżkę do XML i nacisnąć **Otwórz**. Aby użyć ścieżki z lokalnej skrzynki, otwórz krok 3 w odpowiedniej kartotece z pustą listą plików i uruchom polecenie z opcją `--select-file`:

```powershell
& .\dist\Biuro-KeduInbox.exe --share '\\serwer\KEDU' --local "$env:LOCALAPPDATA\BiuroKeduPlatnik\skrzynka" --schema 5.7 --select-file '<nazwa-pliku>'
```

Program sprawdza aktualny symbol płatnika i wprowadza ścieżkę do jednego pliku. Po wybraniu pliku dalszy import wykonuje operator w kreatorze.

Do podłączenia automatycznego importu potrzebny jest zapis przejścia **Kreatora importu dokumentów** w Płatniku. Paczka Płatnika zawiera do tego osobny plik `dist\PlatnikWizardCapture.exe`. Z otwartym Płatnikiem uruchom go przed otwarciem kreatora. Na kartotece testowej przejdź przez wybór pliku demonstracyjnego do komunikatu o wyniku importu i zakończ przechwytywanie przez Ctrl+C. Narzędzie zapisuje metadane kontrolek w `%LOCALAPPDATA%\Biuro\diagnostics`. Do odbioru automatyzacji potrzebna jest próba na obu VM.
