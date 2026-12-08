import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import unittest
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication, QDialog, QFormLayout, QLineEdit, QPushButton

from app.admin.settings import user_settings


class EmployeeEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(['employee-editor-tests'])

    def test_edit_dialog_includes_address_and_pesel_instead_of_separate_upl_action(self):
        logic = Mock()
        logic.get_users.return_value = [dict(id=12, email='employee@example.test',
                                             imie='Ewa', nazwisko='Testowa', aktywny=1)]
        logic.get_user.return_value = dict(email='employee@example.test', imie='Ewa', nazwisko='Testowa')
        logic.get_roles.return_value = [{'id': 3, 'nazwa': 'Manager'}]
        logic.get_user_role.return_value = 3
        with patch.object(user_settings, 'GlobalSettingsLogic', return_value=logic), \
             patch('app.employees.authority_profiles.load',
                   return_value={'address': 'Stara 1', 'pesel': '90010112345', 'nip': '1234567890',
                                 'birth_date': '1990-01-01', 'identity_number': 'ABC123',
                                 'identity_country': 'PL', 'identity_type': '1'}), \
             patch('app.employees.authority_profiles.save') as save, \
             patch.object(user_settings.QMessageBox, 'information'):
            settings = user_settings.UsersSettings(actor_id=1)
            self.addCleanup(settings.close)
            settings.table.selectRow(0)

            def accept(dialog):
                form = dialog.layout()
                fields = {}
                for row in range(form.rowCount()):
                    label = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
                    field = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
                    if label and field and isinstance(field.widget(), QLineEdit):
                        fields[label.widget().text()] = field.widget()
                self.assertEqual(fields['Adres zamieszkania:'].text(), 'Stara 1')
                self.assertEqual(fields['PESEL:'].text(), '90010112345')
                self.assertEqual(fields['NIP:'].text(), '1234567890')
                self.assertEqual(fields['Data urodzenia (RRRR-MM-DD):'].text(), '1990-01-01')
                self.assertEqual(fields['Seria i numer dokumentu tożsamości:'].text(), 'ABC123')
                self.assertEqual(fields['Kraj wydania (np. PL):'].text(), 'PL')
                self.assertEqual(fields['Typ dokumentu: 1 — dowód, 2 — paszport:'].text(), '1')
                fields['Adres zamieszkania:'].setText('Nowa 2/3')
                fields['PESEL:'].setText('80010112345')
                return QDialog.DialogCode.Accepted

            with patch.object(QDialog, 'exec', new=accept):
                settings._edit_selected()

            save.assert_called_once_with(12, {
                'address': 'Nowa 2/3', 'pesel': '80010112345', 'nip': '1234567890',
                'birth_date': '1990-01-01', 'identity_number': 'ABC123',
                'identity_country': 'PL', 'identity_type': '1',
            }, 1)
            self.assertFalse(any(button.text() == 'Dane do PEL / UPL'
                                 for button in settings.findChildren(QPushButton)))
            self.assertIsNotNone(self.app)
