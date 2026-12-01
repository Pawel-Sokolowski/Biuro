"""Desktop compatibility for Saldeo imports during independent server updates."""
from app.remote.client import OfficePermissionDenied
from app.remote.state import client
from app.utils import saldeo_client_emails


def _call_import(operation, *args, **kwargs):
    connection = client()
    try:
        return operation(*args, **kwargs)
    except OfficePermissionDenied as exc:
        if connection is not None and 'saldeo_client_emails' not in connection.server_features:
            raise OfficePermissionDenied(
                'Serwer biura odrzucił import i nie potwierdza obsługi tej funkcji. '
                'Sprawdź, czy usługa HTTPS Biuro została zaktualizowana do wersji z importem '
                'adresów Saldeo i uruchomiona ponownie. Zaloguj się ponownie po aktualizacji.'
            ) from exc
        raise


def preview_client_emails(actor_id, *, on_progress=None):
    return _call_import(saldeo_client_emails.preview_client_emails, actor_id, on_progress=on_progress)


def apply_client_emails(selections, actor_id):
    return _call_import(saldeo_client_emails.apply_client_emails, selections, actor_id)
