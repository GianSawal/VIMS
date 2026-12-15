import pytest

from config.csp import POLICY


@pytest.mark.django_db
def test_csp_on_api_and_error_pages_not_on_admin(client):
    assert client.get('/api/auth/me/').headers['Content-Security-Policy'] == POLICY
    assert client.get('/api/no-such-page/').headers['Content-Security-Policy'] == POLICY   # Django's HTML 404
    assert 'Content-Security-Policy' not in client.get('/django-admin/login/').headers
