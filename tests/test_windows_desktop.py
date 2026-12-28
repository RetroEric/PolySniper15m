import base64
import sys

import pytest

from terminal.venue import CredentialError, read_user_data, save_credentials


@pytest.mark.skipif(sys.platform != "win32", reason="Windows current-user private file protection")
def test_windows_credentials_round_trip_without_plaintext(tmp_path, monkeypatch):
    monkeypatch.delenv("ROUNDLINE_SECRET_KEY", raising=False)
    path = tmp_path / "UserData.json"
    secret = base64.b64encode(bytes(range(32))).decode()
    assert save_credentials("offline-test", secret, user_data=path, connect_on_startup=True)
    assert secret.encode() not in path.read_bytes()
    assert read_user_data(path, startup_only=True) == ("offline-test", secret)

    path.write_text('{"key_id":"offline-test","secret_key":"plaintext"}', encoding="utf-8")
    with pytest.raises(CredentialError):
        read_user_data(path)
