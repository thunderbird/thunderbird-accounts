from unittest.mock import MagicMock, patch

from celery.signals import worker_process_shutdown
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings

from thunderbird_accounts.telemetry.client import submit_event
from thunderbird_accounts.telemetry.tasks import poll_keycloak_events, process_stalwart_events

import thunderbird_accounts.telemetry.client as telemetry_module

RUNS = 5


def _submit_one(event):
    submit_event(distinct_id='hashed-id', event='thundermail.test')
    return True


@override_settings(POSTHOG_API_KEY='phc_test', POSTHOG_HOST='https://ph.test')
class ClientLifecycleTestCase(TestCase):
    def setUp(self):
        telemetry_module._make_client.cache_clear()
        cache.delete(settings.KEYCLOAK_SEEN_EVENTS_CACHE_KEY)
        self.addCleanup(telemetry_module._make_client.cache_clear)
        self.addCleanup(cache.delete, settings.KEYCLOAK_SEEN_EVENTS_CACHE_KEY)

        posthog_patcher = patch('thunderbird_accounts.telemetry.client.Posthog')
        self.mock_posthog_class = posthog_patcher.start()
        self.addCleanup(posthog_patcher.stop)
        self.mock_posthog_class.side_effect = lambda *args, **kwargs: MagicMock()

        cache_clear_patcher = patch.object(
            telemetry_module._make_client, 'cache_clear', wraps=telemetry_module._make_client.cache_clear
        )
        self.mock_cache_clear = cache_clear_patcher.start()
        self.addCleanup(cache_clear_patcher.stop)

    def _run_stalwart_task(self):
        with patch('thunderbird_accounts.telemetry.tasks._process_stalwart_event', side_effect=_submit_one):
            for _ in range(RUNS):
                result = process_stalwart_events([{'id': 'e1', 'type': 'auth.success'}])
                self.assertEqual(result['events_submitted'], 1)

    def _run_keycloak_task(self):
        with patch('thunderbird_accounts.telemetry.tasks.KeycloakClient') as mock_kc_class:
            for run in range(RUNS):
                cache.delete(settings.KEYCLOAK_SEEN_EVENTS_CACHE_KEY)
                response = MagicMock()
                response.json.return_value = [
                    {'type': 'LOGIN', 'userId': 'user-uuid', 'id': f'evt-{run}', 'time': 9999999999999}
                ]
                mock_kc_class.return_value.request.return_value = response
                result = poll_keycloak_events()
                self.assertEqual(result['events_submitted'], 1)

    def _assert_single_client_flushed_not_shut_down(self):
        self.mock_posthog_class.assert_called_once()
        client = telemetry_module._get_client()
        self.assertEqual(client.capture.call_count, RUNS)
        self.assertEqual(client.flush.call_count, RUNS)
        client.shutdown.assert_not_called()
        self.mock_cache_clear.assert_not_called()

    def test_stalwart_task_reuses_one_client(self):
        self._run_stalwart_task()
        self._assert_single_client_flushed_not_shut_down()

    def test_keycloak_task_reuses_one_client(self):
        self._run_keycloak_task()
        self._assert_single_client_flushed_not_shut_down()

    def test_worker_process_shutdown_shuts_down_client_once(self):
        self._run_stalwart_task()
        client = telemetry_module._get_client()

        worker_process_shutdown.send(sender=None, pid=1, exitcode=0)

        client.shutdown.assert_called_once()
        self.mock_cache_clear.assert_called_once()

    def test_worker_process_shutdown_without_client_creates_none(self):
        worker_process_shutdown.send(sender=None, pid=1, exitcode=0)

        self.mock_posthog_class.assert_not_called()
