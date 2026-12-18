# Automatyczne przypomnienia e-mail

W **Ustawienia → Poczta i powiadomienia → Automatyczne e-maile** administrator
może włączyć osobno przypomnienia o dokumentach i płatnościach. Domyślnie obie
reguły są wyłączone. W **Konta e-mail** wybierz nadawcę i kliknij **Ustaw jako
główne do wysyłania**. Biuro używa tego konta do automatycznych i ręcznych
przypomnień. Ręczna wysyłka wymaga dostępu pracownika do tego konta.

- Dokumenty: termin za poprzedni miesiąc wynika z dnia dostarczania dokumentów
  w kartotece firmy. Domyślnie jest to 7. dzień następnego miesiąca. Domyślne
  pierwsze przypomnienie jest dzień po terminie firmy, potem co 3 dni. Sprawdzane
  są wyłącznie aktywne firmy z przypisaną księgową, również bez utworzonego
  wiersza statusu miesięcznego. Firmy obsługiwane wyłącznie kadrowo lub bez
  przypisanej księgowej są pomijane. Obsługa kadr nie jest warunkiem przypomnienia.
  Zaznaczenie „Dokumenty dostarczone” zatrzymuje wysyłkę. Dokumenty dotyczą
  poprzedniego miesiąca; po rozpoczęciu kolejnego miesiąca reguła przechodzi
  do kolejnego okresu, bez wysyłania przypomnień o starszych okresach.
- Przypomnienia o płatnościach dotyczą faktur z pozostałą kwotą do zapłaty,
  już po terminie. W dniu wysyłki trzeba wpisać wpłatę bankową z wczoraj lub
  zaimportować wyciąg MT940 obejmujący wczorajsze operacje. Domyślne odstępy
  to `0, 2, 3`, potem co 3 dni. Ustawienie `0` pozwala wysłać przypomnienie
  najwcześniej dzień po terminie. Saldo uwzględnia zarejestrowane płatności
  i kompensaty. Sprawdzane są wystawione faktury zwykłe i zaliczkowe;
  robocze, proformy, korekty, anulowane i kosz są pomijane. Pełna zapłata zatrzymuje wysyłkę.
- Każda reguła ma własne dni tygodnia, godzinę w strefie `Europe/Warsaw`, wybór
  wysyłania w polskie święta ustawowe i szablon. Niedozwolone dni przesuwają
  termin na najbliższy dozwolony dzień. Zbieżne terminy dają jedną wiadomość.
  `0` w polu powtarzania wyłącza dalsze cykliczne przypomnienia.
- Szablony można dodawać, edytować i wybierać osobno dla obu reguł. Pola:
  `{firma}`, `{miesiac}`, `{termin}`, `{numer}`, `{pozostalo}`. Podgląd używa
  danych przykładowych i niczego nie wysyła. Numer i saldo dotyczą płatności.
- Przypomnienie o dokumentach to jedna wiadomość dla firmy. Wszystkie poprawne
  adresy z jej Kontaktów trafiają do UDW. Starszy adres firmy jest używany,
  gdy brak poprawnych adresów w Kontaktach. Dla spółki cywilnej z przypisanymi
  wspólnikami Biuro używa adresów wspólników. Dla płatności pierwszeństwo
  ma aktualny adres do faktur firmy, następnie adres z faktury i zwykły adres
  firmy/kontrahenta albo jednoznaczny zapisany kontakt. Same spacje są pomijane.
  Kilka adresów można oddzielić przecinkiem albo średnikiem (maks. 10).

W instalacji HTTPS terminy sprawdza worker. Domyślny odstęp wynosi minutę.
Po przerwie worker wybiera jedno najnowsze zaległe przypomnienie na firmę
lub fakturę. Włączenie reguły płatności obejmuje również już zaległe faktury.
Wspólna historia w PostgreSQL zapobiega powielaniu prób za ten sam termin.
Worker tuż przed każdą wysyłką ponownie sprawdza dozwolony dzień, godzinę
i stan dokumentów albo saldo faktury. Zaległe pozycje wracają do kolejki
w następnym dozwolonym terminie.

## Wysyłka przy zamkniętej aplikacji

Zainstaluj komponent **Biuro Worker** z instalatora i skonfiguruj wspólną bazę
PostgreSQL oraz klucz szyfrowania. W **Zadaniach** włącz worker i **Przypomnienia
e-mail**, a w ustawieniach automatycznych e-maili odpowiednie reguły. Główne konto
do wysyłania jest wspólne z programem. Nie trzeba dodawać osobnego zadania
Windows dla przypomnień. Szczegóły w [konfiguracji workera](worker-configuration.md).

Historia w ustawieniach pokazuje 100 ostatnich prób. `sent` oznacza potwierdzoną
wysyłkę SMTP, `failed` błąd, a `sending` próbę rozpoczętą (może wymagać sprawdzenia
po przerwaniu procesu). Potwierdzony błąd przed dostarczeniem, np. błąd logowania
SMTP, pozwala ponowić przypomnienie podczas następnego sprawdzania harmonogramu.
Po niejednoznacznym wyniku SMTP obowiązuje kolejny zaplanowany termin.
Gdy worker otrzyma sygnał zamknięcia, kończy bieżącą próbę.
Przed następną wysyłką sprawdzi historię po ponownym uruchomieniu. Brak
adresu odbiorcy trafia do logu diagnostycznego, a błędny adres jest
logowany jako ostrzeżenie. Samo zapisanie ustawień ani testy nie wysyłają wiadomości.
