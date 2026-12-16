"""Operator controls for local Płatnik actions and ZUS status import."""
from hashlib import sha256
import json
from pathlib import Path
from threading import Event

from PyQt6.QtCore import QLockFile, QSettings, QStandardPaths, Qt, pyqtSignal
from PyQt6.QtWidgets import (QDialog, QFormLayout, QLabel, QLineEdit, QMessageBox,
                             QPushButton, QVBoxLayout)

from app.integrations.platnik.gui_filing import automation, start
from app.integrations.platnik.gui_evidence import ERRORS, ReadError
from app.integrations.platnik.gui_pin import forget_pin, read_pin, save_pin
from app.utils.background import CommandRunner


def _information_payer_key(payer):
    return sha256(f"{payer['nip']}:{payer['symbol']}".encode()).hexdigest()


def _information_lock():
    folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)) / 'Biuro'
    folder.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(folder / 'platnik-information.lock'))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise ValueError('Aktualizacja Płatnika jest już uruchomiona albo zapis postępu jest niedostępny.')
    return lock


def open_pin_settings(parent):
    dialog = QDialog(parent)
    dialog.setWindowTitle('Płatnik — PIN certyfikatu')
    layout = QVBoxLayout(dialog)
    notice = QLabel('PIN jest przechowywany w Menedżerze poświadczeń bieżącego konta Windows. '
                    'Zapisz PIN certyfikatu, którego używasz w Płatniku na tym komputerze.')
    notice.setWordWrap(True)
    layout.addWidget(notice)
    form = QFormLayout()
    pin = QLineEdit()
    pin.setEchoMode(QLineEdit.EchoMode.Password)
    pin.setMaxLength(64)
    form.addRow('Nowy PIN', pin)
    layout.addLayout(form)
    status = QLabel()
    layout.addWidget(status)

    def update_status():
        try:
            status.setText('PIN zapisany.' if read_pin() is not None else 'Brak zapisanego PIN-u.')
        except (OSError, UnicodeError):
            status.setText('Menedżer poświadczeń Windows jest niedostępny.')

    def save():
        try:
            save_pin(pin.text())
        except ValueError as error:
            QMessageBox.warning(dialog, 'Płatnik', str(error))
        except OSError:
            QMessageBox.warning(dialog, 'Płatnik', 'Nie udało się zapisać PIN-u.')
        finally:
            pin.clear()
        update_status()

    def forget():
        pin.clear()
        try:
            forget_pin()
        except (OSError, UnicodeError):
            QMessageBox.warning(dialog, 'Płatnik', 'Nie udało się usunąć PIN-u.')
        update_status()

    for title, action in (('Zapisz PIN', save), ('Usuń zapisany PIN', forget), ('Zamknij', dialog.accept)):
        button = QPushButton(title)
        button.clicked.connect(action)
        layout.addWidget(button)
    update_status()
    dialog.exec()


class PlatnikFilingDialog(QDialog):
    information_progress = pyqtSignal(int, int, str)
    information_notice = pyqtSignal(str)

    def __init__(self, sync_results, show_result, parent=None, *, receipt_plan=None, information_plan=None,
                 information_scope=()):
        super().__init__(parent)
        self.setWindowTitle('Płatnik — informacje i status zestawów')
        self.resize(540, 400)
        self.runner = CommandRunner(self)
        self.session = None
        self.running = False
        self.sync_results, self.show_result = sync_results, show_result
        self.receipt_plan = receipt_plan
        self.information_plan = information_plan
        self._information_key = 'platnik/information/' + sha256(json.dumps(information_scope).encode()).hexdigest()
        self._information_stop = None
        self._information_current = ''
        self.information_progress.connect(self._show_information_progress)
        self.information_notice.connect(self._show_information_notice)
        layout = QVBoxLayout(self)
        instructions = QLabel(
            'Wysyłka grupowa wymaga kontekstu płatnika upoważnionego i certyfikatu. Agent zaznacza wszystkie '
            'zestawy widoczne na liście Płatnika, a następnie je podpisuje i wysyła; aktywny filtr ogranicza listę. '
            'Po wysyłce automatycznie uruchamia grupowe pobieranie dostępnych potwierdzeń i odświeża statusy; '
            'w Płatniku musi być włączona opcja Automatyczna wysyłka. '
            'Przy pobieraniu dla wszystkich agent sam przełącza kolejnych płatników w Płatniku. '
            'Aby sprawdzić jeden zestaw, otwórz go w widoku „Zestawy wysłane”.'
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        self.status = QLabel('Wybierz operację dla otwartego Płatnika.')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.all_information = self._button(layout, 'Pobierz informacje dla wszystkich płatników', self._download_all_information)
        self.restart_information = self._button(layout, 'Rozpocznij aktualizację od nowa',
                                                lambda: self._download_all_information(restart=True))
        self.stop_information = self._button(layout, 'Zatrzymaj kolejkę', self._stop_information)
        self.information = self._button(layout, 'Pobierz informacje dla bieżącego płatnika', self._download_information)
        self.set_status = self._button(layout, 'Sprawdź otwarty zestaw w ZUS', self._check_open_set)
        self.receipts = self._button(layout, 'Pobierz potwierdzenia wszystkich firm', self._download_receipts)
        self.refresh = self._button(layout, 'Pobierz wyniki do Biuro przez SQL', lambda: self._sync())
        self.send = self._button(layout, 'Wyślij wszystkie widoczne zestawy i sprawdź potwierdzenia',
                                 lambda: self._start('send'))
        self.resume = self._button(layout, 'Wznów otwarty kreator', self._resume)
        self.pin_settings = self._button(layout, 'PIN certyfikatu…', lambda: open_pin_settings(self))
        self._set_running(False)

    @staticmethod
    def _button(layout, title, action):
        button = QPushButton(title)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def _set_running(self, running):
        self.running = running
        for button in (self.all_information, self.information, self.set_status, self.send,
                       self.receipts, self.refresh, self.pin_settings, self.restart_information):
            button.setEnabled(not running)
        stopping_available = running and self._information_stop is not None
        self.stop_information.setVisible(stopping_available)
        self.stop_information.setEnabled(stopping_available and not self._information_stop.is_set())
        if not running:
            self._information_stop = None
            settings = QSettings('Biuro', 'OfficeManager')
            resumable = self.information_plan is not None and bool(self._completed_information(settings))
            self.all_information.setText('Wznów pobieranie informacji' if resumable else
                                         'Pobierz informacje dla wszystkich płatników')
            self.restart_information.setVisible(resumable)
        self.resume.setEnabled(not running and self.session is not None)

    def reject(self):
        if not self.running:
            super().reject()

    def _completed_information(self, settings):
        return set(settings.value(self._information_key, [], type=list))

    def _save_information(self, settings, completed):
        if completed:
            settings.setValue(self._information_key, sorted(completed))
        else:
            settings.remove(self._information_key)
        settings.sync()
        if settings.status() != settings.Status.NoError:
            raise ReadError('ReadFailed', detail='Nie udało się zapisać postępu aktualizacji Płatnika na tym komputerze.')

    def _download_all_information(self, *, restart=False):
        if self.session is not None:
            self.status.setText('Najpierw zakończ otwarty kreator Płatnika.')
            return
        if self.information_plan is None:
            self.status.setText('Zaktualizuj usługę Biuro na serwerze i zaloguj się ponownie, aby pobrać listę płatników.')
            return

        self._information_current = ''
        self._information_stop = stop = Event()

        def work():
            from app.integrations.platnik.gui_information import download_all_information

            lock = _information_lock()
            try:
                plan = self.information_plan()
                payers = plan['payers']
                active = {_information_payer_key(payer) for payer in payers}
                settings = QSettings('Biuro', 'OfficeManager')
                saved = self._completed_information(settings)
                completed = set() if restart else saved & active
                if completed != saved:
                    self._save_information(settings, completed)
                pending = [payer for payer in payers if _information_payer_key(payer) not in completed]

                def record_confirmed(payer):
                    key = _information_payer_key(payer)
                    self._save_information(settings, completed | {key})
                    completed.add(key)

                result = {}
                if pending:
                    with automation():
                        result = download_all_information(pending, progress=self.information_progress.emit,
                                                          notice=self.information_notice.emit, stop=stop,
                                                          record_confirmed=record_confirmed)
                remaining = len(active - completed)
                if not remaining and completed and not (result.get('interrupted') or result.get('error')):
                    self._save_information(settings, set())
                return result, sum(plan['skipped'].values()), len(completed), remaining
            finally:
                lock.unlock()

        def done(payload):
            result, skipped, completed, remaining = payload
            details = [f'Potwierdzono aktualność danych płatników: {completed}.']
            if skipped:
                details.append(f'Pominięto z powodu danych płatnika: {skipped}.')
            if result.get('unavailable'):
                details.append('Najnowszych danych nie udało się pobrać dla: ' +
                               ', '.join(result['unavailable']) + '.')
            if remaining:
                details.append(f'Pozostało: {remaining}.')
                self.all_information.setText('Wznów pobieranie informacji')
            details.extend(message for message in (result.get('error'), result.get('message')) if message)
            self.status.setText(' '.join(details))

        self._run(work, done, 'Płatnik — przygotowuję listę płatników…')

    def _show_information_progress(self, index, total, symbol):
        if self._information_stop is not None and not self._information_stop.is_set():
            self._information_current = f'Płatnik {index} z {total} · {symbol}.'
            self.status.setText(f'{self._information_current} Pobieram informacje z ZUS…')

    def _show_information_notice(self, message):
        if self._information_stop is not None and not self._information_stop.is_set():
            self.status.setText(f'{self._information_current} {message}'.strip())

    def _stop_information(self):
        if self._information_stop is not None:
            self._information_stop.set()
            self.stop_information.setEnabled(False)
            self.status.setText('Zatrzymuję kolejkę Płatnika…')

    def _download_information(self):
        if self.session is not None:
            self.status.setText('Najpierw zakończ otwarty kreator Płatnika.')
            return

        def work():
            from app.integrations.platnik.gui_information import download_information

            with automation():
                return download_information()

        self._run(work, self.status.setText, 'Płatnik — pobieram informacje z ZUS…')

    def _check_open_set(self):
        if self.session is not None:
            self.status.setText('Najpierw zakończ otwarty kreator Płatnika.')
            return

        def work():
            from app.integrations.platnik.gui_company_receipts import download_open_set_receipt

            with automation():
                return download_open_set_receipt()

        def done(result):
            number = result['set_number']
            if result['registered']:
                text = f'Zestaw nr {number} — potwierdzenie ZUS zarejestrowano w Płatniku.'
            else:
                text = f'Zestaw nr {number} — Płatnik nie zarejestrował potwierdzenia. Sprawdź raport kreatora.'
            self.status.setText(text)

        self._run(work, done, 'Płatnik — sprawdzam status otwartego zestawu w ZUS…')

    def _download_receipts(self):
        if self.session is not None:
            self.status.setText('Najpierw zakończ otwarty kreator Płatnika.')
            return
        if self.receipt_plan is None:
            self.status.setText('Zaktualizuj usługę Biuro na serwerze i zaloguj się ponownie.')
            return

        def work():
            from app.integrations.platnik.gui_company_receipts import download_company_receipts

            plan = self.receipt_plan()
            with automation():
                return download_company_receipts(plan)

        def done(result):
            text = f"Zarejestrowane potwierdzenia: {result['registered']} z {result['total']}."
            if result['unavailable']:
                text += f" Nie zarejestrowano po pobieraniu: {result['unavailable']}."
            if result['not_found']:
                text += f" Nie znaleziono płatnika lub zestawu: {result['not_found']}."
            if result['error']:
                text += ' ' + result['error']
            if result['registered'] or result['error'] is None:
                self._sync(all_companies=True, receipt_status=text)
            else:
                self.status.setText(text)

        self._run(work, done, 'Płatnik — przełączam firmy i pobieram potwierdzenia. Agent steruje kursorem…')

    def _start(self, mode):
        if self.session is not None:
            self.status.setText('Najpierw wznów otwarty kreator lub zamknij go w Płatniku i wznów, aby zakończyć ten przebieg.')
            return

        def work():
            with automation():
                session, message = start(mode)
                return (self._advance_and_follow_up(session) if session else
                        (None, {'closed': False, 'message': message}))

        message = ('Pobieram i rejestruję potwierdzenia w Płatniku. Kursor jest używany przez agenta…'
                   if mode == 'receipt' else 'Trwa obsługa kreatora Płatnika…')
        self._run(work, self._wizard_done, message)

    def _resume(self):
        session = self.session
        if session is not None:
            def work():
                with automation():
                    return self._advance_and_follow_up(session)

            self._run(work, self._wizard_done, 'Wznawiam kreator Płatnika…')

    def _advance_and_follow_up(self, session):
        result = self._advance(session)
        if (session.wizard.mode != 'send' or session.wizard.first != 2
                or not result['closed'] or not result['finished']):
            return session, result
        try:
            receipt_session, receipt_message = start('receipt')
        except (ReadError, ValueError) as error:
            detail = (error.detail or ERRORS[error.code]) if isinstance(error, ReadError) else str(error)
            return session, {
                'closed': True,
                'finished': True,
                'message': ('Kreator wysyłki zakończył pracę, ale nie udało się uruchomić '
                            f'grupowego pobierania potwierdzeń: {detail}'),
            }
        if receipt_session is None:
            return session, {
                'closed': True,
                'finished': True,
                'message': ('Kreator wysyłki zakończył pracę, ale nie uruchomiono '
                            'grupowego pobierania potwierdzeń: '
                            f'{receipt_message or "Płatnik nie zgłosił przyczyny."}'),
            }
        receipt_result = dict(self._advance(receipt_session))
        if receipt_result['closed'] and receipt_result['finished']:
            receipt_result['message'] = (
                'Kreator wysyłki i grupowego pobierania potwierdzeń zakończył pracę. '
                'Odświeżam statusy wszystkich płatników.'
            )
        else:
            receipt_result['message'] = (
                'Kreator wysyłki zakończył pracę. '
                + receipt_result.get('message', 'Wznów grupowe pobieranie potwierdzeń w Płatniku.')
            )
        return receipt_session, receipt_result

    @staticmethod
    def _advance(session):
        try:
            return session.advance()
        except ReadError as error:
            return {'closed': False, 'message': error.detail or ERRORS[error.code]}
        except Exception:
            return {'closed': False, 'message': 'Nie udało się wykonać kroku. Sprawdź stan kreatora w Płatniku przed wznowieniem.'}

    def _wizard_done(self, outcome):
        session, result = outcome
        self.session = None if result['closed'] else session
        self._set_running(False)
        if not result['closed']:
            self.status.setText(result['message'])
        elif not result['finished']:
            self.status.setText('Kreator został zamknięty. Sprawdź wynik w Płatniku.')
        elif session.wizard.mode == 'receipt':
            self._sync(all_companies=session.wizard.first == 2, receipt_status=(
                result.get('message') or
                'Kreator grupowego pobierania potwierdzeń zakończył pracę; odświeżam statusy płatników.'
            ))
        elif result.get('message'):
            self._sync(all_companies=True, receipt_status=result['message'])
        else:
            self.status.setText('Kreator wysyłki zakończył się. Sprawdź raport w Płatniku.')

    def _sync(self, *, all_companies=False, receipt_status=''):
        def done(result):
            from app.accounting.refresh_ui import STATES
            self.show_result(result)
            self.status.setText(' '.join(filter(None, (receipt_status, 'Płatnik SQL — ' + STATES[result['state']]))))

        self._run(lambda: self.sync_results(all_companies=all_companies), done, 'Pobieram statusy wysyłek i UPO do Biuro…')

    def _run(self, work, done, message):
        self._set_running(True)
        self.status.setText(message)

        def finished(result):
            self._set_running(False)
            done(result)

        def failed(error):
            self._set_running(False)
            if isinstance(error, ReadError):
                text = error.detail or ERRORS[error.code]
            elif isinstance(error, ValueError):
                text = str(error)
            else:
                text = 'Operacja nie powiodła się. Sprawdź Płatnika i połączenie z Biuro.'
            self.status.setText(text)

        self.runner.submit(work, finished, failed)
