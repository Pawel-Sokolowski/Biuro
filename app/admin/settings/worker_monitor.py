"""A basic worker interface that observes the existing runner rather than starting another."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from PyQt6.QtCore import QTimer, QUrl, Qt
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                            QTabWidget, QTableWidget, QTableWidgetItem, QAbstractItemView, QCheckBox, QComboBox)
from app.services.worker_monitor import snapshot
from app.integrations.ezla.service import ServiceError
from app.utils.background import TaskRunner

JOB_LABELS = {'platnik_gui': 'Płatnik GUI — sprawdzanie wysyłki', 'checking_refresh':'Sprawdzanie — ręczne pobrania', 'platnik':'Płatnik — ZUS i wakacje składkowe', 'mail': 'Poczta', 'reminders': 'Przypomnienia', 'invoices': 'Faktury',
              'saldeo': 'Saldeo — powiadomienia', 'enova': 'Odczyt z Enovy po zmianie etapu',
              'enova_weekly': 'Enova — odczyt tygodniowy', 'ezla': 'e-ZLA ZUS', 'ksef_import': 'Pobieranie KSeF'}
STATES = {'running': 'W trakcie', 'ok': 'Zakończono', 'partial': 'Częściowo wykonano',
          'failed': 'Błąd', 'started': 'Rozpoczęto', 'skipped': 'Bez pobierania',
          'not_reported': 'Brak raportu z workera'}
DETAIL_COUNTS = {'accounts': 'konta', 'companies': 'firmy', 'failed': 'błędy',
                 'queued': 'w kolejce', 'sent': 'wysłano', 'rows': 'wpisy',
                 'unmatched': 'niedopasowane', 'months': 'miesiące',
                 'pages': 'strony', 'rows_seen': 'wiersze', 'scanned': 'odczytane',
                 'recognized': 'rozpoznane komplety', 'applied': 'zastosowane'}

MODES = {'waiting': 'Oczekiwanie na godzinę odczytu', 'checked_today': 'Sprawdzono już dzisiaj',
         'checked_this_week': 'Sprawdzono już w tym tygodniu',
         'disabled': 'Wyłączono w ustawieniach usługi', 'not_configured': 'Brak konfiguracji usługi',
         'busy': 'Odczyt już trwa', 'idle': 'Kolejka pusta', 'retry_waiting': 'Oczekiwanie na ponowienie',
         'empty': 'Brak firm do odczytu', 'cancelled': 'Przerwano',
         'incomplete_week': 'Tydzień rozpoczęty, brak potwierdzenia zakończenia'}


def state_label(value):
    result = value.get('result') or {}
    mode = value.get('mode') or (result.get('mode') if isinstance(result, dict) else None)
    return MODES.get(mode) or STATES.get(value.get('state'), value.get('state'))


def status_detail(value):
    details = []
    result = value.get('result')
    if isinstance(result, dict):
        for key, label in DETAIL_COUNTS.items():
            count = result.get(key)
            if type(count) is int:
                details.append(f'{label}: {count}')
    if value.get('still_running'):
        details.append('wątek nadal działa po limicie czasu')
    return '; '.join(details) or '—'


class WorkerMonitor(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        from app.security.authorization import is_administrator
        if not is_administrator(actor_id):
            raise PermissionError('Brak dostępu do panelu workera.')
        self.actor_id = actor_id
        self.reader = TaskRunner(self)
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.summary = QLabel('Panel odczytuje stan workera z bazy Biuro. Nie uruchamia drugiej kopii.')
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        bar.addWidget(self.summary, 1)
        self.refresh_button = QPushButton('Pobierz pełny stan teraz')
        self.refresh_button.clicked.connect(self.refresh)
        self.refresh_button.setToolTip('Pobiera od razu zapisane statusy wszystkich zadań; nie uruchamia ich ponownie.')
        bar.addWidget(self.refresh_button)
        live_logs = QPushButton('Otwórz bieżące logi')
        live_logs.clicked.connect(lambda: self.tabs.setCurrentWidget(self.log_page))
        bar.addWidget(live_logs)
        layout.addLayout(bar)
        self.instance_info = QLabel()
        self.instance_info.setWordWrap(True)
        self.instance_info.setTextFormat(Qt.TextFormat.PlainText)
        self.instance_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.instance_info)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        status_page = QWidget()
        status_layout = QVBoxLayout(status_page)
        self.progress = QLabel()
        self.progress.setWordWrap(True)
        self.progress.setTextFormat(Qt.TextFormat.PlainText)
        self.jobs = self._table(['Zadanie', 'Stan', 'Szczegóły', 'Start', 'Koniec', 'Następne sprawdzenie', 'Typ błędu'])
        status_layout.addWidget(self.jobs)
        self.tabs.addTab(status_page, 'Status')
        log_page = QWidget()
        log_layout = QVBoxLayout(log_page)
        controls = QHBoxLayout()
        self.log_filter = QComboBox()
        self.log_filter.addItem('Wszystkie zadania', '')
        for key, label in JOB_LABELS.items():
            self.log_filter.addItem(label, key)
        self.follow_logs = QCheckBox('Śledź nowe zdarzenia')
        self.follow_logs.setChecked(True)
        controls.addWidget(self.log_filter)
        controls.addWidget(self.follow_logs)
        controls.addStretch()
        log_layout.addLayout(controls)
        self.logs = self._table(['Data', 'Zadanie', 'Firma', 'Zdarzenie', 'Typ błędu'])
        self._log_data = None
        self.log_filter.currentIndexChanged.connect(self.render_logs)
        log_layout.addWidget(self.logs)
        log_note = QLabel('Bieżący postęp i ostatnie 500 zdarzeń są dostępne z każdego komputera. Odświeżanie co 2 sekundy. '
                          'Szczegółowe pliki logów znajdują się na komputerze, na którym działa worker.')
        log_note.setWordWrap(True)
        log_layout.addWidget(log_note)
        local_logs = QPushButton('Otwórz folder logów na tym komputerze')
        local_logs.clicked.connect(self.open_logs)
        log_layout.addWidget(local_logs)
        self.log_page = log_page
        self.ezla = self._table(['Firma', 'NIP', 'Pobieranie', 'Stan', 'Ostatnia próba',
                                 'Ostatni sukces', 'Nowe raporty', 'Błąd'])
        ezla_page = QWidget()
        ezla_layout = QVBoxLayout(ezla_page)
        ezla_layout.addWidget(self.progress)
        ezla_layout.addWidget(self.ezla)
        self.tabs.addTab(ezla_page, 'e-ZLA')
        import_page = QWidget()
        import_layout = QVBoxLayout(import_page)
        import_note = QLabel('Worker pobiera raporty e-ZLA z ZUS do Biuro. '
                             'Import uruchamiasz ręcznie na liście pracowników w Enovie. '
                             'Wybierz Czynności → Biuro → e-ZLA — pobierz i sprawdź. '
                             'Po sprawdzeniu podglądu powtórz czynność z wyłączoną opcją „Tylko podgląd”. '
                             'Wyniki znajdziesz w Biuro w Kadry → Sprawdzanie → e-ZLA → Import w enova.')
        import_note.setWordWrap(True)
        import_layout.addWidget(import_note)
        import_layout.addStretch()
        self.tabs.addTab(import_page, 'Import do Enovy')
        self.job_views = {}
        for keys, title in ((('enova','enova_weekly','checking_refresh'), 'Odczyt z Enovy'),
                            (('mail',), 'Poczta'),
                            (('invoices', 'reminders'), 'Faktury i przypomnienia'),
                            (('ksef_import',), 'KSeF'), (('platnik',), 'Płatnik')):
            page = QWidget()
            page_layout = QVBoxLayout(page)
            note = QLabel('Ostatni zapisany stan zadań. Brak wpisu oznacza, że worker nie zgłosił jeszcze przebiegu.')
            note.setWordWrap(True)
            page_layout.addWidget(note)
            table = self._table(['Zadanie', 'Stan', 'Szczegóły', 'Start', 'Koniec', 'Następne sprawdzenie', 'Typ błędu'])
            page_layout.addWidget(table)
            if 'enova' in keys:
                page_layout.addWidget(QLabel('Odczyty Enovy oczekujące na ponowienie'))
                self.enova_retries = self._table(['Firma', 'Miesiąc', 'Liczba prób', 'Ponowienie od', 'Powód'])
                self._retry_rows = []
                page_layout.addWidget(self.enova_retries)
            self.job_views[keys] = table
            self.tabs.addTab(page, title)
        from app.admin.settings.saldeo_web_settings import SaldeoHistory
        self.tabs.addTab(SaldeoHistory(actor_id), 'Saldeo')
        self.tabs.addTab(log_page, 'Logi')
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh)

    @staticmethod
    def _table(headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        return table

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        self.reader.invalidate()
        super().hideEvent(event)

    def refresh(self, *_):
        self.reader.submit(lambda: snapshot(self.actor_id), self.render, self.failed, key='worker-monitor')

    def failed(self, error):
        self.summary.setText('Nie udało się odczytać stanu workera. Sprawdź połączenie z bazą i uprawnienia.')

    @staticmethod
    def _fill(table, rows):
        table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(str(value if value not in (None, '') else '—')))
        table.resizeColumnsToContents()

    def render(self, data):
        heartbeat = data['heartbeat']
        now = datetime.now(ZoneInfo('Europe/Warsaw'))
        checked = heartbeat.get('checked_at')
        try:
            stale = not checked or now - datetime.fromisoformat(checked) > timedelta(minutes=2)
        except (ValueError, TypeError):
            stale = True
        state = 'Brak aktualnego sygnału workera' if stale else 'Worker aktywny'
        enabled = 'zadania włączone' if heartbeat.get('enabled') else 'zadania wyłączone'
        self.summary.setText(f'{state}; {enabled}. Ostatni sygnał: {checked or "—"}.')
        instance = heartbeat.get('instance') or {}
        if instance:
            label = 'Ostatnio zgłoszony proces' if stale else 'Działający worker'
            self.instance_info.setText(
                f"{label}: {instance.get('host','—')}, PID {instance.get('pid','—')}, wersja {instance.get('version','—')}, kompilacja {instance.get('build_id','—')}\n"
                f"Uruchomiony: {instance.get('started_at','—')}\nPlik: {instance.get('executable','—')}\n"
                f"Konfiguracja: {instance.get('config_file','—')}\n"
                f"Harmonogram odczytany: {heartbeat.get('settings_checked_at') or '—'}. "
                'Ustawienia usług są używane przy następnym przebiegu zadania.')
        else:
            self.instance_info.setText('Worker nie zgłosił jeszcze identyfikatora procesu i wersji. '
                                       'Panel odczytuje stan tej bazy Biuro; nie uruchamia kolejnego workera.')
        jobs = heartbeat.get('jobs', {})
        if not isinstance(jobs, dict):
            jobs = {}
        job_rows = {}
        for name, label in JOB_LABELS.items():
            value = jobs.get(name, {'state': 'not_reported'})
            if not isinstance(value, dict):
                value = {'state': 'not_reported'}
            job_rows[name] = [label, state_label(value), status_detail(value),
                value.get('started_at'), value.get('finished_at'), value.get('next_run_at'), value.get('error_type')]
        self._fill(self.jobs, list(job_rows.values()))
        for keys, table in self.job_views.items():
            self._fill(table, [job_rows[key] for key in keys])
        self._log_data = data
        self.render_logs()
        progress = data['progress']
        names = {row['id']: row['nazwa'] for row in data['companies']}
        from app.services.enova_stage import ERROR_MESSAGES
        retries = [[names.get(row['company_id'], row['company_id']), row['period'], row['attempts'],
                    row['next_attempt_at'], ERROR_MESSAGES.get(row['last_error'], row['last_error'])]
                   for row in data.get('enova_retries', ())]
        if retries != self._retry_rows:
            self._fill(self.enova_retries, retries)
            self._retry_rows = retries
        message = 'e-ZLA: ' + str(progress.get('stage') or 'Oczekiwanie na pobieranie')
        if progress.get('stale'):
            message += ' [zapis sprzed przerwanego przebiegu]'
        if progress.get('company_id'):
            message += ' — ' + str(names.get(progress['company_id'], progress['company_id']))
        if progress.get('total') is not None:
            message += f" ({progress.get('position', progress.get('processed', 0))}/{progress['total']})"
        if progress.get('resume_at'):
            try:
                seconds = max(0, int((datetime.fromisoformat(progress['resume_at']) - now).total_seconds()))
                message += f'; wznowienie za {seconds} s'
            except (ValueError, TypeError):
                pass
        if jobs.get('ezla', {}).get('state') == 'failed':
            message += ' [ostatni przebieg e-ZLA zakończony błędem]'
        if progress.get('checked_at'):
            message += '; stan z ' + progress['checked_at']
        if stale:
            message += ' [ostatni zapisany stan; worker nie potwierdza aktualności]'
        if not data['ezla_enabled']:
            message += ' [pobieranie e-ZLA wyłączone w ustawieniach]'
        self.progress.setText(message)
        rows = []
        for row in data['companies']:
            sync = row['sync']
            error = str(ServiceError(sync.get('error_code'), http_status=sync.get('http_status'))) if sync.get('state') == 'failed' else ''
            rows.append([row['nazwa'], row['nip'], 'Tak' if row['id'] in data['ezla_companies'] else 'Nie',
                         STATES.get(sync.get('state'), 'Nie sprawdzono'), sync.get('checked_at'),
                         sync.get('last_success'), sync.get('new_reports'), error])
        self._fill(self.ezla, rows)

    def render_logs(self, *_):
        if self._log_data is None:
            return
        from app.services.worker_activity import STAGES
        from app.services.enova_stage import ERROR_MESSAGES as ENOVA_ERRORS
        from app.integrations.platnik.insurance import ERROR_MESSAGES as PLATNIK_ERRORS
        from app.integrations.platnik.links import ERROR_MESSAGES as LINK_ERRORS
        errors = {'enova': ENOVA_ERRORS, 'platnik': PLATNIK_ERRORS | LINK_ERRORS}
        data = self._log_data
        names = {row['id']: row['nazwa'] for row in data['companies']}
        selected = self.log_filter.currentData()
        scroll = self.logs.verticalScrollBar().value()
        rows = []
        for event in data['events']:
            if selected and event.get('job') != selected:
                continue
            message = STAGES.get(event.get('stage')) or state_label(event)
            if event.get('count') is not None:
                message += f"; raporty/dokumenty: {event['count']}"
            rows.append([event.get('at'), JOB_LABELS.get(event.get('job'), event.get('job')),
                         names.get(event.get('company_id'), event.get('company_id')), message,
                         errors.get(event.get('job'), {}).get(event.get('error_type'), event.get('error_type'))])
        self._fill(self.logs, rows)
        if self.follow_logs.isChecked():
            self.logs.scrollToBottom()
        else:
            self.logs.verticalScrollBar().setValue(scroll)

    def open_logs(self):
        from app.config import get_data_dir
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(get_data_dir() / 'logs')))
