# Ręczne przypomnienia i rozliczenia MT940

Widok miesięczny ma dwa niezależne filtry: **Dokumenty** (Wszystkie / Dostarczone /
Niedostarczone) i **Etap** (Wszystkie / Brak / Zatwierdzone / Zaksięgowane /
Wysłane wyniki). Można je łączyć, np. Dostarczone + Zaksięgowane. Etap dotyczy
aktualnego działu — księgowości albo kadr.

W **Księgowość/Kadry → Widok miesięczny** wybierz miesiąc, zaznacz jedną firmę
i kliknij **Przypomnij o dokumentach…**. Wiadomość dotyczy wskazanego miesiąca,
także archiwalnego. Termin to dzień ustawiony w kartotece firmy, liczony
w następnym miesiącu.
Przycisku nie ma w widoku całego roku. Oznaczony komplet dokumentów zatrzymuje
przypomnienie, również gdy status zmieni się podczas edycji wiadomości.

W **Faktury → Wystawione** zaznacz jedną fakturę i kliknij **Przypomnij o płatności…**.
Przypomnienie jest dostępne dla wystawionych faktur i zaliczek z dodatnim saldem
po upływie terminu płatności. Uwzględnia częściową zapłatę. Anulowane,
usunięte do kosza i w pełni zapłacone faktury nie są wysyłane. Jeśli dane faktury,
kwota lub adres klienta zmienią się po otwarciu wiadomości, otwórz ją ponownie.
Wysyłka ręcznych i automatycznych przypomnień o płatności jest możliwa po
dzisiejszym imporcie MT940 obejmującym wczorajsze operacje lub po ręcznym
wpisaniu dziś wpłaty bankowej z wczoraj.

Oba przyciski otwierają zwykłe okno tworzenia wiadomości z zapisanym szablonem.
Przypomnienie o dokumentach otwiera jedną wiadomość z poprawnymi adresami
z **Kontaktów** firmy w polu **UDW**. Przy braku poprawnych Kontaktów używane
jest starsze pole e-mail firmy. Gdy brakuje adresu, edytor otwiera się z pustym
polem **UDW**.
Przypomnienie o płatności preferuje aktualny **adres e-mail do wysyłki faktur** firmy,
następnie adres z faktury, starszy kontakt firmy/kontrahenta lub jednoznaczny kontakt
z tabeli kontaktów. Puste pola i same spacje nie przesłaniają dalszych adresów.
Można poprawić odbiorców, temat, treść i wybrać przypisane konto nadawcze.
Pracownik potrzebuje dostępu do odpowiedniego modułu i konta pocztowego;
nie wymaga uprawnień administratora ani osobnego dostępu do finansów.
Wysyłka następuje dopiero po **Wyślij**, w tle. Kopia trafia do Wysłanych;
niepotwierdzony zapis IMAP jest sygnalizowany bez ponawiania dostarczonego maila.

Ręczne przypomnienia działają także przy wyłączonym harmonogramie automatycznym.
Program zapisuje próbę przed wysłaniem, wspólnie dla wszystkich komputerów.
Potwierdzona wysyłka lub niepewny wynik SMTP blokuje kolejną próbę tego dnia.
Po potwierdzonym błędzie przed dostarczeniem, np. błędzie logowania SMTP,
można ponowić próbę po usunięciu przyczyny. Przy niepewnym wyniku sprawdź folder Wysłane.

Okno **Rozlicz MT940** domyślnie pokazuje nierozliczone wpływy PLN. Przelew znika
z kolejki po przypisaniu całej kwoty; częściowo rozliczony pozostaje z resztą.
Zapis importu i rozliczenia pozostają w historii. Przełącznik **Pokaż wszystkie
zaimportowane operacje, także rozliczone i wypływy** umożliwia ich podgląd.
