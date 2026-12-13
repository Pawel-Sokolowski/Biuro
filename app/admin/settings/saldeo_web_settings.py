"""Saldeo browser settings plus a durable, company-scoped notification history."""
import json
import subprocess
import sys
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QFormLayout, QLineEdit, QCheckBox,
    QComboBox, QSpinBox, QPushButton, QLabel, QTableWidget, QTableWidgetItem, QAbstractItemView, QFileDialog)
from app.utils.background import TaskRunner
from app.db.dao_app_settings import get_setting
from app.integrations.saldeo_web.settings import load, save
from app.integrations.saldeo_web.history import list_history, parse

LABELS = {'pending':'Oczekuje', 'applied':'Zapisano komplet', 'needs_mapping':'Do przypisania',
          'ignored':'Inne powiadomienie', 'ok':'Historia sprawdzona', 'partial':'Historia niepełna — sprawdź stronicowanie',
          'login_required':'Wymagane logowanie / 2FA', 'error':'Błąd odczytu — sprawdź przeglądarkę i selektory',
          'disabled':'Wyłączony', 'browser_busy':'Przeglądarka zajęta', 'interrupted':'Przerwano',
          'running':'Sprawdzanie w toku'}
STAGES = {'starting':'Przygotowanie', 'opening_history':'Otwieranie historii Saldeo',
          'opening_summary':'Odczyt zbiorczych rozliczeń firm',
          'settlement_summary_read':'Odczytano zbiorcze rozliczenie firm',
          'login_required':'Wymagane logowanie', 'history_page_read':'Odczytano stronę historii',
          'verifying_operations':'Sprawdzanie zaznaczenia kompletu w widokach firm',
          'rows_not_found':'Nie znaleziono wpisów zgodnych z selektorem',
          'paginator_not_found':'Nie znaleziono kontrolki stronicowania',
          'history_complete':'Historia odczytana', 'interrupted':'Przerwano',
          'page_limit':'Osiągnięto limit stron', 'pagination_loop':'Wykryto zapętlone stronicowanie',
          'history_restore_failed':'Nie udało się wrócić do historii'}
REASONS = {'rows_not_found':'Historia pokazała stronę/paginator, ale nie wpisy. Sprawdź selektor wpisu lub pustej historii.',
           'paginator_not_found':'Nie znaleziono skonfigurowanej kontrolki stronicowania; odczyt może być niepełny.',
           'paginator_not_configured':'Nie skonfigurowano stronicowania; odczyt nie jest pełny.',
           'pagination_loop':'Strona historii została wykryta ponownie; przerwano, aby uniknąć zapętlenia.',
           'history_restore_failed':'Nie udało się wrócić do właściwej strony historii po sprawdzeniu kompletu.',
           'page_limit':'Zwiększ maksymalną liczbę stron.',
           'item_limit':'Osiągnięto limit 5000 wyników; odczyt nie jest pełny.'}

VERIFICATION_REASONS = {
    'operation_context_missing': 'brak firmy lub miesiąca w operacji',
    'action_ambiguous': 'brak jednoznacznego przycisku „Przejdź”',
    'destination_mismatch': 'otwarto inny widok',
    'destination_timeout': 'widok dokumentów nie załadował się na czas',
    'destination_context_ambiguous': 'niejednoznaczny widok dokumentów',
    'destination_context_mismatch': 'brak danych firmy lub okresu w adresie widoku',
    'destination_company_mismatch': 'nazwa firmy w widoku nie pasuje do operacji ani kartoteki Biuro',
    'destination_period_mismatch': 'otwarto inny miesiąc',
    'completion_marker_ambiguous': 'niejednoznaczne oznaczenie kompletu',
    'completion_not_confirmed': 'nie rozpoznano zaznaczenia kompletu',
    'previous_period_unverified': 'brak potwierdzenia poprzedniego miesiąca',
    'previous_period_restore_failed': 'nie udało się wrócić z poprzedniego miesiąca',
    'history_restore_failed': 'nie udało się wrócić do Listy operacji',
}


def status_summary(status, fallback):
    state = LABELS.get(status.get('state'), fallback)
    stage = STAGES.get(status.get('stage'))
    if stage:
        state += ' — ' + stage
    details = []
    for key, label in (('pages','strony'), ('rows_seen','wpisy'), ('scanned','odczytane'),
                       ('operations','komplety w historii'), ('verified','potwierdzone kompletne'),
                       ('inferred','wnioskowane lokalnie'),
                       ('incomplete','niekompletne'),
                       ('unverified','niepotwierdzone'),
                       ('recognized','komplety'), ('new','nowe'), ('applied','zastosowane')):
        value = status.get(key)
        if type(value) is int:
            details.append(f'{label}: {value}')
    reason = REASONS.get(status.get('reason')) or status.get('reason')
    error = status.get('error_type')
    details.extend(value for value in (reason, f'Błąd: {error}' if error else '') if value)
    summary = state
    if status.get('checked_at'):
        summary += '; ostatnie sprawdzenie: ' + str(status['checked_at'])
    summary += ('\n' + '; '.join(details)) if details else ''
    reasons = status.get('unverified_reasons')
    if isinstance(reasons, dict):
        counts = [f'{count} — {VERIFICATION_REASONS[key]}' for key, count in reasons.items()
                  if key in VERIFICATION_REASONS and type(count) is int and count > 0]
        if counts:
            summary += '\nPowody braku potwierdzenia\n' + '\n'.join(counts)
    settlement = status.get('settlement_summary')
    if isinstance(settlement, dict):
        if settlement.get('state') == 'ok':
            summary += (
                f"\nZbiorcze rozliczenie za {settlement['period']} obejmuje {settlement['companies']} firm. "
                f"Wyniki księgowe wysłano dla {settlement['accounting']} firm, kadrowe dla {settlement['payroll']}, "
                f"a dokumenty dostarczyło {settlement['documents']}."
            )
            if 'new_accounting' in settlement:
                summary += (f"\nNowo wykryte wysyłki księgowe {settlement['new_accounting']}, "
                            f"kadrowe {settlement['new_payroll']}.")
                if documents := settlement.get('new_documents'):
                    summary += f" Oznaczono dostarczenie dokumentów dla {documents} firm."
                if unmatched := settlement['unknown_company'] + settlement['ambiguous_company']:
                    summary += f" Wymaga dopasowania {unmatched} wierszy."
        elif settlement.get('state') == 'partial':
            summary += f"\nZbiorcze rozliczenie odczytano częściowo ({settlement['visible']} z {settlement['total']} firm)."
        elif settlement.get('state') == 'period_unverified':
            summary += '\nNie udało się potwierdzić poprzedniego miesiąca w zbiorczym rozliczeniu Saldeo.'
        else:
            summary += '\nZbiorcze rozliczenie wymaga sprawdzenia widoku lub zalogowania w Saldeo.'
    return summary


def event_result_label(row):
    if row['state'] == 'applied':
        basis = row.get('completion_basis')
        if basis == 'verified':
            return 'Zapisano — potwierdzono w Saldeo'
        if basis == 'inferred_previous_month':
            return 'Zapisano lokalnie — wnioskowanie; Saldeo bez zmian'
        if basis in (None, 'legacy'):
            return 'Zapisano historycznie — bez bieżącej weryfikacji'
    return LABELS.get(row['state'], row['state'])


def event_source_period(row):
    if source := row.get('source_period'):
        return source, 'Miesiąc sprawdzony na liście dokumentów w Saldeo.'
    if row.get('completion_basis') in (None, 'legacy'):
        reported = parse(row.get('body') or '')
        if reported and reported[1] == row.get('miesiac'):
            return reported[1], 'Miesiąc z zapisanego powiadomienia Saldeo. Stan listy dokumentów nie był zapisany.'
    return None, 'W historii nie zapisano miesiąca źródłowego Saldeo.'


class SaldeoHistory(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.runner = TaskRunner(self)
        layout = QVBoxLayout(self)
        self.status = QLabel('Historia powiadomień Saldeo')
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            'Odebrano w Biuro', 'Data źródłowa', 'Firma Saldeo', 'Miesiąc Biuro',
            'Miesiąc Saldeo', 'Wynik', 'Treść'])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        refresh = QPushButton('Odśwież historię')
        refresh.clicked.connect(self.refresh)
        layout.addWidget(refresh)
        self.timer = QTimer(self)
        self.timer.setInterval(10000)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        self.runner.invalidate()
        super().hideEvent(event)

    def refresh(self):
        def read():
            status = json.loads(get_setting('saldeo_web_status') or '{}')
            return list_history(self.actor_id), status if isinstance(status, dict) else {}
        self.runner.submit(read, self.render,
                           lambda _: self.status.setText('Nie udało się odczytać historii. Sprawdź połączenie i aktualizację bazy.'), key='saldeo-history')

    def render(self, payload):
        rows, status = payload
        self.status.setText(status_summary(status, 'Jeszcze nie sprawdzono') +
                            f'\nHistoria Saldeo — ostatnie {len(rows)} zdarzeń. Dopasowanie używa nazwy skróconej firmy Saldeo, takiej samej jak automatyzacja e-maili; wpisy „Do przypisania” są ponawiane po poprawieniu mapowania.')
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            period, period_tip = event_source_period(row)
            values = [row['detected_at'], row['source_time'], row['company_name'], row['miesiac'],
                      period, event_result_label(row), row['body']]
            for c, value in enumerate(values):
                self.table.setItem(r, c, QTableWidgetItem(str(value or '—')))
            self.table.item(r, 4).setToolTip(period_tip)
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(6, 450)


class SaldeoWebSettings(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        from app.security.authorization import is_administrator
        if not is_administrator(actor_id):
            raise PermissionError('Tylko administrator konfiguruje Saldeo.')
        self.actor_id = actor_id
        self.runner = TaskRunner(self)
        layout = QVBoxLayout(self)
        note = QLabel('Monitoring odczytuje historię wewnątrz Saldeo, również przeczytane wpisy. '
                      'Dla operacji „Komplet dokumentów” sprawdza aktualny stan listy dokumentów dla tej firmy i miesiąca; '
                      'brak jednoznacznego potwierdzenia nie zapisuje kompletu. W przypadku obecnego miesiąca sprawdzany '
                      'jest także poprzedni; ewentualne wnioskowanie zapisuje się wyłącznie w Biuro i nie zmienia Saldeo. '
                      'Edge lub Chrome musi być zainstalowany na serwerze. Sesja przeglądarki jest lokalna '
                      'dla konta Windows workera. Po potwierdzeniu zalogowania okno przeglądarki zamknie się automatycznie. '
                      'Selektory CSS muszą odpowiadać rzeczywistemu widokowi historii Saldeo; nie są zgadywane. '
                      'Nie wskazuj listy pokazującej wyłącznie nieprzeczytane wpisy. '
                      'Podczas ręcznego logowania rozpoznajemy jednoznaczne pola formularza, bez odczytu wpisanych haseł. '
                      'CSS pola loginu oznacza np. input[qa-id="username"], a nie cały HTML. '
                      'Po zamknięciu przeglądarki otwórz ustawienia ponownie, aby wczytać rozpoznane pola.')
        note.setWordWrap(True)
        layout.addWidget(note)
        config = load()
        self.enabled = QCheckBox('Włącz monitoring historii Saldeo')
        self.enabled.setChecked(config['enabled'])
        layout.addWidget(self.enabled)
        self.settlement_summary = QCheckBox('Odczytuj też zbiorcze rozliczenie firm')
        self.settlement_summary.setChecked(config.get('summary_enabled', False))
        self.settlement_summary.setToolTip('Przepisz wysłane wyniki do Księgowości i Kadr za poprzedni miesiąc.')
        layout.addWidget(self.settlement_summary)
        form = QFormLayout()
        self.fields = {}
        for key, label in (('login_url','Adres logowania HTTPS'), ('history_url','Adres pełnej historii powiadomień'),
                           ('username','Login (opcjonalne automatyczne logowanie)'),
                           ('logged_in_selector','CSS: element widoczny po zalogowaniu'),
                           ('item_selector','CSS: pojedynczy wpis historii'), ('empty_selector','CSS: pusta historia (opcjonalny, potwierdzony)'),
                           ('next_selector','CSS: przycisk następnej strony'), ('open_selector','CSS: otwórz dzwonek/listę (opcjonalne)'),
                           ('username_selector','CSS: pole loginu'), ('password_selector','CSS: pole hasła'),
                           ('submit_selector','CSS: przycisk logowania')):
            field = QLineEdit(config[key])
            self.fields[key] = field
            form.addRow(label, field)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText('Puste zachowuje zapisane hasło; 2FA wymaga ręcznego logowania')
        form.addRow('Hasło Saldeo (opcjonalne)', self.password)
        self.channel = QComboBox()
        for label, value in (('Automatycznie — Chrome / Edge','auto'), ('Microsoft Edge','msedge'), ('Google Chrome','chrome')):
            self.channel.addItem(label, value)
        self.channel.setCurrentIndex(max(0,self.channel.findData(config['channel'])))
        form.addRow('Przeglądarka', self.channel)
        self.executable = QLineEdit(config.get('executable_path',''))
        self.executable.setPlaceholderText('Opcjonalnie: pełna ścieżka do chrome.exe / msedge.exe')
        form.addRow('Plik przeglądarki', self.executable)
        browse = QPushButton('Wybierz plik przeglądarki .exe')
        browse.clicked.connect(self.choose_browser)
        form.addRow(browse)
        detect = QPushButton('Sprawdź wykrywanie przeglądarki')
        detect.clicked.connect(self.detect_browser)
        form.addRow(detect)
        self.pages, self.pause = QSpinBox(), QSpinBox()
        self.pages.setRange(1,100)
        self.pages.setValue(config['max_pages'])
        self.pause.setRange(1,60)
        self.pause.setValue(config['pause_seconds'])
        self.pause.setSuffix(' s')
        form.addRow('Maksymalnie stron na przebieg', self.pages)
        form.addRow('Przerwa między stronami', self.pause)
        layout.addLayout(form)
        self.status = QLabel('Monitoring wymaga także włączenia zadania Saldeo w Zadaniach workera.')
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        for title, action in (('Zapisz ustawienia Saldeo', self.save),
                              ('Otwórz przeglądarkę — zaloguj się na tym komputerze', self.login)):
            button = QPushButton(title)
            button.clicked.connect(action)
            layout.addWidget(button)
        self.check_button = QPushButton('Sprawdź i zapisz powiadomienia teraz')
        self.check_button.clicked.connect(self.check)
        layout.addWidget(self.check_button)
        layout.addWidget(SaldeoHistory(actor_id))

    def persist(self):
        config = {key:field.text().strip() for key,field in self.fields.items()}
        config.update(enabled=self.enabled.isChecked(),summary_enabled=self.settlement_summary.isChecked(),
                      channel=self.channel.currentData(),executable_path=self.executable.text().strip(),
                      max_pages=self.pages.value(),pause_seconds=self.pause.value())
        save(config,self.actor_id,self.password.text())
        self.password.clear()

    def save(self):
        try:
            self.persist()
            self.status.setText('Zapisano. Skonfiguruj i sprawdź widok na koncie Saldeo przed włączeniem automatu.')
        except (ValueError,PermissionError) as error:
            self.status.setText(str(error))

    def choose_browser(self):
        from app.remote.state import client
        if client() is not None:
            self.status.setText('Ścieżkę przeglądarki ustaw lokalnie w panelu workera na serwerze.')
            return
        path,_ = QFileDialog.getOpenFileName(self,'Wybierz Chrome lub Edge','','Program (*.exe)')
        if path:
            self.executable.setText(path)

    def detect_browser(self):
        from app.remote.state import client
        if client() is not None:
            self.status.setText('Przeglądarkę wykryj lokalnie w panelu workera na serwerze.')
            return
        from app.integrations.saldeo_web.executable import resolve
        try:
            path = resolve({'channel':self.channel.currentData(),'executable_path':self.executable.text()})
            self.status.setText('Wykryto na tym komputerze: ' + path + '. Zapisz ustawienia przed otwarciem przeglądarki.')
        except ValueError as error:
            self.status.setText(str(error))

    def login(self):
        from app.remote.state import client
        if client() is not None:
            self.status.setText('Pierwsze logowanie Saldeo i 2FA wykonaj w panelu workera na serwerze.')
            return
        try:
            self.persist()
        except (ValueError,PermissionError) as error:
            self.status.setText('Nie otwarto logowania: '+str(error))
            return
        args = [sys.executable, '--saldeo-login'] if getattr(sys,'frozen',False) else [sys.executable, '-m', 'app.integrations.saldeo_web.login']
        try:
            process = subprocess.Popen(args)
        except OSError:
            self.status.setText('Nie udało się uruchomić okna logowania.')
            return
        self.login_timer = QTimer(self)
        self.login_timer.setInterval(1000)
        def completed():
            if process.poll() is None:
                return
            self.login_timer.stop()
            config = load()
            for key in ('username_selector','password_selector','submit_selector'):
                if not self.fields[key].text().strip() and config.get(key):
                    self.fields[key].setText(config[key])
            if process.returncode==0:
                self.status.setText('Potwierdzono zalogowanie w Saldeo. Sesję zapisano dla tego konta Windows. Możesz sprawdzić monitoring.')
            elif process.returncode==2:
                self.status.setText('Nie potwierdzono zalogowania. Dokończ 2FA/CAPTCHA albo sprawdź dane logowania i selektor zalogowanej strony.')
            else:
                self.status.setText('Nie ukończono logowania. Sprawdź komunikat okna logowania, konto administratora i dostęp do profilu przeglądarki.')
        self.login_timer.timeout.connect(completed)
        self.login_timer.start()
        saved = load()
        if saved.get('username') and saved.get('password_enc'):
            message = 'Program spróbuje raz użyć zapisanego loginu i hasła. 2FA/CAPTCHA dokończ ręcznie.'
        else:
            message = 'Brak zapisanego loginu lub hasła — zaloguj się ręcznie w otwartej przeglądarce.'
        self.status.setText(message+' Po potwierdzeniu sesji okno zamknie się automatycznie.')

    def check(self):
        from app.integrations.saldeo_web.sync import run_now
        from app.remote.state import client

        connection = client()
        if connection is not None and 'saldeo_run_now' not in connection.server_features:
            self.status.setText('Zaktualizuj usługę Biuro na serwerze i zaloguj się ponownie, aby zlecić odczyt Saldeo.')
            return
        self.check_button.setEnabled(False)
        self.status.setText('Uruchamianie odczytu Saldeo…')
        self.runner.submit(lambda: run_now(self.actor_id), self.done, self.failed)

    def done(self, result):
        self.check_button.setEnabled(True)
        self.status.setText(status_summary(result, 'Sprawdzono Saldeo'))

    def failed(self, _):
        self.check_button.setEnabled(True)
        try:
            status = json.loads(get_setting('saldeo_web_status') or '{}')
            if not isinstance(status, dict):
                status = {}
        except (TypeError, ValueError):
            status = {}
        self.status.setText(status_summary(
            status, 'Nie udało się sprawdzić Saldeo. Sprawdź logowanie, widok i dostęp do serwera.'
        ))
