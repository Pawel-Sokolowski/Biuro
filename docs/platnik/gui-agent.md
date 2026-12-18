# Agent Płatnika w interaktywnej sesji Windows

Agent odczytuje status już istniejących zestawów DRA i RCA oraz identyfikator
elektronicznego potwierdzenia widoczny w Płatniku. Po włączeniu pobierania
agent może też pobrać i zarejestrować potwierdzenie z ZUS. W Biuro wyniki są
w osobnej kolumnie **Agent Płatnika**. Dotyczą wysyłki zestawu. Status poszczególnego
dokumentu, odczytany z dotychczasowego źródła, ma własną kolumnę.

```text
Składki ZUS (miesięcznie) → kolejka PostgreSQL → agent Windows → Płatnik
                           ↑____________________________________|
```

## Koniec dnia na komputerze kadr

### Informacje i status zestawu

W **Kadry → Sprawdzanie → Informacje i status w Płatniku…** są odczyty
uruchamiane na komputerze z otwartym Płatnikiem. Biuro wykrywa jego proces, okna
i przyciski na tym samym pulpicie. Profil i identyfikatory kontrolek służą
osobnemu przyciskowi **Odczytaj skonfigurowany rejestr Płatnika**.

- **Pobierz informacje dla wszystkich płatników** pobiera przez konfigurację
  SQL Płatnika listę płatników powiązanych z firmami dostępnymi dla użytkownika
  Biura. Agent wybiera płatników alfabetycznie według symbolu Płatnika, sprawdza
  ich NIP w panelu identyfikacyjnym i potwierdza w rejestrze akcją **Wybierz do
  kontekstu** albo dwuklikiem zweryfikowanego wiersza. Jeśli właściwy płatnik
  jest już otwarty, agent zamyka sam rejestr i przechodzi do aktualizacji.
  Jeśli rejestr pozostał otwarty, można wznowić z tego okna. Po wyświetleniu
  raportu agent przechodzi do następnej kartoteki. Gdy
  **Podpisz** jest nieaktywne, agent zaznacza pole o zapoznaniu się
  z regulaminem dostępu. Jeśli po odświeżeniu stanu nadal nie ma aktywnej opcji
  podpisania ani wysłania, agent wybiera **Anuluj**, zamyka rozpoznane okno wyniku
  i kontynuuje kolejkę. Status w Biurze podaje postęp, pominięte pozycje oraz listę
  płatników, dla których nie udało się pobrać najnowszych danych.
  Agent potwierdza rozpoznane pytanie o aktualizację danych, podpisuje żądanie
  pobrania zapisanym PIN-em certyfikatu i wysyła podpisane żądanie. Jednoznaczne
  okno Płatnika informujące, że dane są aktualne, jest potwierdzane jako wynik
  zakończony. Jeśli okno **Aktualizacja programu i danych płatnika** od razu
  wyświetla wynik lub zmienia **Pobierz aktualizacje** na **Zamknij** i wyłącza
  **Anuluj**, agent zamyka okno wyniku przed wybraniem kolejnego płatnika.
  Rozpoznany komunikat o terminie składania dokumentów korygujących
  jest potwierdzany przyciskiem **OK** (bez zaznaczania „Nie pokazuj więcej”).
  Okno z samym **OK**, blokujące żądanie, także jest potwierdzane;
  komunikaty wymagające wyboru pozostają do obsłużenia przez operatora. Po zatrzymaniu
  kolejki lub przekroczeniu czasu oczekiwania dokończ otwartą aktualizację w
  Płatniku, zamknij jej okno i wybierz **Wznów pobieranie informacji**. Biuro
  zapisuje potwierdzoną aktualizację każdego płatnika na tym komputerze i
  odczytuje bieżącą listę przy wznowieniu, także po restarcie programu.
  Płatnicy z pominiętą lub niepotwierdzoną aktualizacją trafiają do kolejnej próby.
  Przycisk **Rozpocznij aktualizację od nowa** rozpoczyna pełny przebieg od razu.
- **Pobierz informacje dla bieżącego płatnika** uruchamia ten sam przebieg dla
  wybranej kartoteki i zamyka rozpoznane okno wyniku po zakończeniu.
- **Sprawdź otwarty zestaw w ZUS** uruchamia pobranie potwierdzenia tylko dla
  zestawu otwartego w **Zestawy wysłane**. Biuro pokazuje numer zestawu i wynik
  rejestracji potwierdzenia. Żeby wczytać dane do raportu Biura, wybierz
  **Pobierz wyniki do Biuro przez SQL** dla potrzebnego miesiąca.

### Wysyłka i potwierdzenia

1. Na komputerze kadr zapisz PIN przez **Ustawienia → Płatnik — połączenie →
   PIN certyfikatu Płatnika…**. Możesz też użyć **PIN certyfikatu…** w oknie
   wysyłki. To poświadczenie bieżącego konta Windows.
   Przy wymianie certyfikatu zapisz PIN nowego certyfikatu lub usuń wpis.
2. Na komputerze z Płatnikiem wybierz w Biuro **Kadry → Sprawdzanie →
   Informacje i status w Płatniku…**.
3. Włącz w Płatniku opcję **Automatyczna wysyłka** — jest wymagana przez
   grupowy kreator potwierdzania. W Biuro kliknij
   **Wyślij wszystkie widoczne zestawy i sprawdź potwierdzenia**. Gdy Biuro
   poprosi o ręczne otwarcie menu, wybierz w Płatniku
   **Narzędzia → Wyślij za wielu płatników** i kliknij ponownie w Biuro.
   Agent otwiera **Lista zestawów**, wybiera **Zaznacz wszystkie** i
   zatwierdza **OK**, więc zakres obejmuje wszystkie zestawy widoczne na
   liście (aktywny filtr Płatnika może go ograniczyć). Następnie agent
   kontynuuje sprawdzanie, podpisanie i przekazanie zestawów przez kreator.
   Po zakończeniu wysyłki automatycznie uruchamia grupowy kreator pobierania
   i rejestracji dostępnych potwierdzeń, zaznacza widoczne zestawy i na końcu
   odświeża statusy wszystkich płatników w Biuro przez SQL. Jeśli Płatnik
   wyświetli komunikat wymagający decyzji, obsłuż go i kliknij
   **Wznów otwarty kreator**. Ponowne żądanie PIN-u na tym samym etapie
   wymaga sprawdzenia przez operatora. Zakończenie kreatora nie oznacza,
   że ZUS udostępnił już potwierdzenie każdego zestawu — Biuro pokazuje
   aktualny status odczytany przez SQL.
4. Jeśli potwierdzenia nie były dostępne podczas wysyłki, można później
   kliknąć **Pobierz potwierdzenia wszystkich firm**. Biuro odczytuje przez
   SQL listę wysłanych zestawów z identyfikatorem przesyłki i bez daty
   potwierdzenia. Agent przełącza kolejnych płatników, sprawdza ich NIP
   i pobiera oraz rejestruje potwierdzenia dla zestawów. Po zakończeniu
   Biuro odświeża statusy i UPO przez SQL.

Wysyłka dotyczy zestawów zaznaczonych w Płatniku. Zaznaczenie firm w Biuro
określa zakres odczytu uruchomionego przyciskiem **Pobierz wyniki do Biuro
przez SQL**. Agent potrzebuje aktywnego pulpitu Windows. Jeżeli menu Płatnika
jest rysowane przez aplikację, agent rozpoznaje etykiety lokalnie za pomocą
modelu języka polskiego dołączonego do Biuro. Profil tabeli jest potrzebny
w osobnym trybie odczytu rejestru.
[Instrukcja ZUS, rozdziały 5.6.14.1 i 5.6.14.2](https://pobierz.zus.pl/dystrybucja/a1_10_02_002/dokumentacja/Dok_Uzytk_A1_10.02.002_wersja_7.8.pdf)

### Odczyt po wysyłce

1. Na komputerze kadr otwórz Płatnika i zakończ pracę dla właściwych płatników.
   Jeśli wysyłkę wykonano bezpośrednio w Płatniku, sprawdź raport wysyłki.
2. Dla wysłanych zestawów użyj **Narzędzia → Pobierz i rejestruj
   potwierdzenie**. Sprawdź wynik kreatora w Płatniku. Jeśli chcesz powierzyć
   ten krok agentowi, skonfiguruj i przetestuj osobny widok zestawów wysłanych.
3. W Biuro otwórz **Kadry → Sprawdzanie → Odczytaj skonfigurowany rejestr Płatnika**.
   Uruchom raz pod koniec dnia. Odczyt obejmuje
   bieżący i poprzedni miesiąc według czasu polskiego oraz zaznaczone firmy.
   Przy braku zaznaczenia obejmuje firmy dostępne w Biuro dla użytkownika.
4. Po ręcznym zarejestrowaniu potwierdzeń możesz także wybrać **Pobierz
   formularze ZUS z Płatnika…** w **Sprawdzaniu** albo **Pobierz wyniki do
   Biuro przez SQL** w oknie wysyłki.
   Biuro odczyta statusy i UPO z bazy Płatnika używając zapisanego połączenia SQL.

W raporcie **Składki ZUS (miesięcznie)** kolumna **Agent Płatnika** pokazuje
wyniki odczytu z pulpitu Windows. Odczyt SQL aktualizuje raport deklaracji.

Agent kończy pracę po opróżnieniu kolejki. Ponowne uruchomienie tego samego
dnia pozwala dokończyć zaległe lub nieudane odczyty. Wyniki GUI już zapisane
tego dnia nie są ponownie zlecane.

Przy przejściu ze starej wersji zatrzymaj i wyłącz zadania
`Biuro-Platnik-Worker` oraz `Biuro-Platnik-GUI-Agent`, jeśli są zarejestrowane
na serwerze lub komputerze kadr. Zaktualizuj serwer Biuro i komputer kadr.
Główny `Biuro-Background-Worker` nadal obsługuje zadania serwerowe.

## Baza i konto

1. Zaktualizuj serwer Biuro i wykonaj migrację `20261121_08` poleceniem
   `python migrate_db.py`.
2. Przygotuj osobny login PostgreSQL na potrzeby agenta. Konto właściciela
   schematu nadaje dostęp do dwóch funkcji kolejki. Login agenta powinien mieć
   możliwość połączenia z bazą oraz uprawnienia z poniższego skryptu.
3. Na komputerze kadr administrator Biuro może wpisać adres, port, bazę
   i dedykowany login PostgreSQL w **Ustawienia → Płatnik — połączenie**. Dane muszą
   wskazywać tę samą bazę, z której korzysta zalogowane Biuro.
   Na koncie Windows agenta użyj usługi libpq
   `biuro_platnik_agent` w `%APPDATA%\postgresql\.pg_service.conf`.
   Ustaw `host`, `port`, `dbname` i `user` zgodnie z konfiguracją Biuro.
   Hasło przechowuj w pliku haseł libpq dostępnym dla tego konta Windows.
   Przy połączeniu sieciowym użyj TLS z weryfikacją nazwy serwera i jego
   certyfikatu.
   [Konfiguracja usług libpq](https://www.postgresql.org/docs/current/libpq-pgservice.html)
   · [Plik haseł libpq](https://www.postgresql.org/docs/current/libpq-pgpass.html)

```sh
psql -d biuro -v schema=public -v agent_role=biuro_platnik_agent -f scripts/grant_platnik_gui_agent.sql
```

Funkcja przydziału blokuje pobieranie drugiego zadania do czasu zakończenia
pierwszego lub wygaśnięcia dzierżawy. Zapisy wyniku wymagają aktualnego tokenu.
Po przerwaniu procesu zadanie wraca do kolejki, a następne przerwanie po trzeciej
próbie jest widoczne jako błąd. Wynik i historia zleceń są związane z firmą,
NIP-em płatnika i okresem.

## Profil Płatnika

1. Zainstaluj oficjalnego Płatnika na Windows i połącz go z używaną bazą SQL
   Server. Zaloguj dedykowane konto Windows i sprawdź uprawnienia do odczytu
   rejestru w Płatniku.
2. Skopiuj [przykład profilu](gui-agent.example.json) do lokalnego katalogu
   agenta. Uzupełnij ścieżkę EXE i dokładny tytuł lub klasę głównego okna.
   W instalacji z `p2.exe` i `P2start.exe` podaj `p2.exe` jako **Plik Płatnika**
   (`executable`) oraz `P2start.exe` jako **Program uruchamiający** (`launcher`).
   Jeśli tytuł zmienia się po wybraniu płatnika, użyj samej klasy okna.
   Etykiety w przykładzie służą do zilustrowania formatu.
3. W Płatniku otwórz rejestr dokumentów lub zestawów z widocznymi polami
   NIP-u, miesiąca, formularza, numeru deklaracji, identyfikatora zestawu,
   stanu i potwierdzenia. Numer deklaracji jest częścią identyfikatora
   rozliczenia, niezależną od numeru zestawu. Dla etykiety `sent` potrzebna
   jest również kolumna z datą i godziną wysyłki.
4. Polecenie `describe` pokazuje typ i identyfikator widocznych kontrolek.
   Uzupełnij identyfikator rejestru, pozycje nagłówków od zera oraz dokładne
   wartości stanów. W trybie UIA pole **Tabela rejestru** przyjmuje
   `class=NazwaKlasy`, jeśli klasa jednoznacznie wskazuje tabelę i jej
   `AutomationId` zmienia się między sesjami. **Wczytaj z Płatnika…** podaje
   wzorce UIA dostępne dla wykrytych tabel. Po uzupełnieniu pól wybierz
   **Sprawdź odczyt tabeli** przy otwartym rejestrze z danymi. Przycisk
   sprawdza nagłówki i odczyt pierwszego wiersza bez wyświetlania jego danych
   ani pobierania zadania z kolejki.

```powershell
py -3.14 -m venv "$env:LOCALAPPDATA\Biuro\PlatnikAgent\venv"
$agentPython = "$env:LOCALAPPDATA\Biuro\PlatnikAgent\venv\Scripts\python.exe"
& $agentPython -m pip install -r requirements-platnik-agent.txt
& $agentPython -m app.integrations.platnik.gui_agent describe --config C:\Biuro\platnik-agent.json
```

### Osobne okno PIN sterownika certyfikatu

Jeśli sterownik karty wyświetla własne okno PIN podczas podpisywania, uzupełnij
pola **Sterownik PIN** w profilu agenta lub dodaj poniższe pole na najwyższym
poziomie pliku `%LOCALAPPDATA%\Biuro\platnik-agent.json`.
Podstaw pełną ścieżkę działającego EXE sterownika, dokładny tytuł, klasę okna
oraz etykietę jego przycisku zatwierdzającego.

```json
{
  "certificate_driver_pin": {
    "executable": "C:\\Ścieżka\\SterownikCertyfikatu.exe",
    "title": "Dokładny tytuł okna PIN",
    "class_name": "#32770",
    "button": "OK"
  }
}
```

Biuro używa PIN-u zapisanego w Menedżerze poświadczeń Windows podczas wysyłki
zestawów lub podpisywania żądania aktualizacji. Windows musi wskazać otwarte
okno podpisu Płatnika jako właściciela okna sterownika lub jego okna nadrzędnego.
Okno musi mieć jedno dostępne, maskowane pole PIN i jedno pasujące zatwierdzenie.
Przy braku tego powiązania, ponownej prośbie o PIN lub nierozpoznanym układzie
dokończ operację ręcznie. PIN nie należy
do pliku JSON. Rejestr diagnostyczny kreatora obejmuje okna procesu Płatnika.

UIA używa `GridPattern` i `TablePattern`; opcjonalne `tabs` to kolejność
zakładek UIA wybieranych po AutomationId. Backend `win32` obsługuje klasyczną
tabelę `SysListView32` z nagłówkami. Wersje Płatnika mogą inaczej eksponować
kontrolki lub pokazywać część pól w osobnym oknie. Taki przypadek wymaga
sprawdzenia na docelowej instalacji i dostosowania odczytu. Jeśli rejestr nie
spełnia profilu, agent zwraca błąd zamiast przypisywać status.

## Pobieranie potwierdzeń z ZUS

Aby agent pobierał potwierdzenia podczas **Odczytaj skonfigurowany rejestr Płatnika**,
dodaj do lokalnego profilu sekcję `confirmation_download`.
Profil bez tej sekcji działa w trybie odczytu. Sekcja opisuje tabelę
**Zestawy wysłane**. Numer zestawu musi odpowiadać numerowi w tytule okna
**Zestaw dokumentów nr …**. Jeżeli tabela zawiera identyfikator
potwierdzenia, dodaj też kolumnę `receipt`, aby agent porównał oba pola.

```json
"confirmation_download": {
  "tabs": ["AutomationId zakładki Zestawy wysłane"],
  "grid": {"auto_id": "AutomationId tabeli Zestawy wysłane"},
  "columns": {
    "set_id": {"index": 0, "header": "Numer zestawu"}
  }
}
```

Wartości w przykładzie wymagają dopasowania do instalacji Windows.
Główne `tabs` w profilu UIA muszą wskazywać drogę powrotną do
rejestru deklaracji, gdy widok Zestawy wysłane wymaga przełączenia
zakładek. W profilu Win32 użyj `control_id` lub `class_name` dla
widocznej tabeli i pomiń `tabs`. Pobieranie korzysta z natywnego menu
Płatnika i polskiego kreatora potwierdzania.

Agent wybiera zestawy DRA/RCA dla zleconego NIP-u i miesiąca. Pobiera
potwierdzenie tylko dla zestawu o stanie `sent` i z zapisanym
identyfikatorem potwierdzenia. Uruchamia polecenie **Pobierz i rejestruj
potwierdzenie**. Płatnik weryfikuje podpis ZUS i rejestruje pobrany dokument,
a agent odczytuje zaktualizowany stan z Płatnika i przekazuje go do Biuro. Plik potwierdzenia
pozostaje zapisany przez Płatnika w jego bazie i katalogu przesyłek.
[Instrukcja Płatnika, rozdział 5.6.7](https://pobierz.zus.pl/dystrybucja/a1_10_02_002/dokumentacja/Dok_Uzytk_A1_10.02.002_wersja_7.8.pdf)

Jeśli trzeba sprawdzić zgodność instalacji z agentem, uruchom przechwytywanie
z aktywnego pulpitu Płatnika. Otwórz **Zestawy wysłane** i przejdź przez kreator
**Pobierz i rejestruj potwierdzenie** dla jednego wysłanego zestawu. Zakończ
przechwytywanie przez Ctrl+C. Plik zawiera metadane kontrolek i wzorce UIA.

```powershell
& $agentPython -m app.integrations.platnik.gui_agent capture-walkthrough
```

## Test profilu i instalacji

Na komputerze kadr wybierz w **Ustawienia → Płatnik — połączenie** przycisk
**Test agenta GUI krok po kroku (bez importu)**. Sprawdza profil, dostęp do
kolejki PostgreSQL, aktywny pulpit, okno Płatnika i widoki. Do sprawdzenia
dostępu do komórek użyj też **Sprawdź odczyt tabeli** przy otwartym rejestrze.
Dla `TdxDBGrid` bez obsługi UIA Grid i Table użyj ręcznego kreatora oraz
przycisku **Pobierz wyniki przez SQL**.

Po pierwszym przebiegu porównaj zestaw i UPO dla jednej firmy z rejestrem
Płatnika. Plik `agent.log` obok profilu zawiera identyfikator zadania i wynik
techniczny. Opcjonalnie instalacja źródłowa może przetworzyć już zapisaną
kolejkę poleceniem:

```powershell
& $agentPython -m app.integrations.platnik.gui_agent daily --config C:\Biuro\platnik-agent.json
```
