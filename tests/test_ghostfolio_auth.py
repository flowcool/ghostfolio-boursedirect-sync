from dataclasses import replace
from unittest.mock import Mock

import pytest
import requests
from test_pdf_buy import settings as settings

from ghostfolio_boursedirect_sync import ghostfolio


@pytest.fixture
def access_settings(settings):
    return replace(settings, ghost_token=None, ghost_access_token="synthetic-access-token")


def test_exchange_access_token_returns_session_token(access_settings, monkeypatch, caplog):
    session_token = "synthetic-session-token"
    post = Mock(return_value=Mock(status_code=200, json=Mock(return_value={"authToken": session_token})))
    monkeypatch.setattr(requests, "post", post)

    with caplog.at_level("DEBUG"):
        assert ghostfolio.exchange_token(access_settings) == session_token

    post.assert_called_once_with(
        "http://ghostfolio.test/api/v1/auth/anonymous",
        json={"accessToken": access_settings.ghost_access_token},
        timeout=(10, 30),
        allow_redirects=False,
    )
    assert access_settings.ghost_access_token not in caplog.text
    assert session_token not in caplog.text


@pytest.mark.parametrize("status", [401, 403, None], ids=["unauthorized", "forbidden", "connection-error"])
def test_exchange_access_token_reports_redacted_failure(access_settings, monkeypatch, caplog, status):
    access_token = access_settings.ghost_access_token
    if status is None:
        post = Mock(side_effect=requests.ConnectionError(f"offline: {access_token}"))
        expected = "ghostfolio_unreachable"
    else:
        response = Mock(status_code=status, text=f"rejected: {access_token}")
        post = Mock(return_value=response)
        expected = f"ghostfolio_auth_failed HTTP {status}"
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(ghostfolio.time, "sleep", Mock())

    with caplog.at_level("DEBUG"), pytest.raises(ghostfolio.GhostfolioAccessError, match=f"^{expected}$"):
        ghostfolio.exchange_token(access_settings)

    assert post.call_count == (4 if status is None else 1)
    assert access_token not in caplog.text
