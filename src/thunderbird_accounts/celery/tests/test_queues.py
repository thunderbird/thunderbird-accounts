import datetime
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from celery.app.task import Context
from celery.signals import before_task_publish, task_prerun
from django.conf import settings
from django.test import SimpleTestCase
from kombu.exceptions import ChannelError

from thunderbird_accounts.celery import app
from thunderbird_accounts.celery.queues import ENQUEUED_AT_HEADER, log_queue_wait, stamp_enqueued_at
from thunderbird_accounts.celery.tasks import get_queue_depth, report_queue_depths
from thunderbird_accounts.mail.tasks import create_stalwart_account, grant_mail_access_role
from thunderbird_accounts.subscription.tasks import (
    dev_only_paddle_fake_webhook,
    paddle_product_event,
    paddle_subscription_event,
    paddle_transaction_event,
    update_thundermail_quota,
)
from thunderbird_accounts.authentication.tasks import purge_incomplete_signups
from thunderbird_accounts.telemetry.tasks import poll_keycloak_events, process_stalwart_events

CRITICAL_TASKS = [
    paddle_transaction_event,
    paddle_subscription_event,
    paddle_product_event,
    dev_only_paddle_fake_webhook,
    create_stalwart_account,
    grant_mail_access_role,
    report_queue_depths,
]
LOW_TASKS = [process_stalwart_events, poll_keycloak_events]


ALL_QUEUES = ['celery', 'critical', 'low']


def route_queue(task_name: str) -> str:
    return app.amqp.router.route({}, task_name)['queue'].name


class TaskRoutingTestCase(SimpleTestCase):
    def test_critical_tasks_route_to_critical_queue(self):
        for task in CRITICAL_TASKS:
            with self.subTest(task=task.name):
                self.assertEqual(route_queue(task.name), 'critical')

    def test_telemetry_tasks_route_to_low_queue(self):
        for task in LOW_TASKS:
            with self.subTest(task=task.name):
                self.assertEqual(route_queue(task.name), 'low')

    def test_other_tasks_stay_on_default_queue(self):
        for task in [update_thundermail_quota, purge_incomplete_signups]:
            with self.subTest(task=task.name):
                self.assertEqual(route_queue(task.name), 'celery')

    def test_routed_tasks_are_registered(self):
        app.loader.import_default_modules()
        for task_name in settings.CELERY_TASK_ROUTES:
            with self.subTest(task=task_name):
                self.assertIn(task_name, app.tasks)

    def test_worker_without_queue_option_consumes_all_queues(self):
        self.assertEqual(sorted(app.amqp.queues.consume_from), sorted(ALL_QUEUES))

    def test_declared_queues_use_their_own_direct_exchange_and_routing_key(self):
        self.assertEqual([queue.name for queue in settings.CELERY_TASK_QUEUES], ALL_QUEUES)
        for queue in settings.CELERY_TASK_QUEUES:
            with self.subTest(queue=queue.name):
                self.assertEqual(queue.exchange.name, queue.name)
                self.assertEqual(queue.exchange.type, 'direct')
                self.assertEqual(queue.routing_key, queue.name)

    def test_depth_report_does_not_store_results(self):
        self.assertTrue(report_queue_depths.ignore_result)

    def test_prefetch_multiplier_matches_setting(self):
        self.assertEqual(app.conf.worker_prefetch_multiplier, settings.CELERY_WORKER_PREFETCH_MULTIPLIER)

    def test_depth_report_is_scheduled_and_expires(self):
        entry = settings.CELERY_BEAT_SCHEDULE['report-queue-depths']
        self.assertEqual(entry['task'], report_queue_depths.name)
        self.assertEqual(entry['options']['expires'], settings.CELERY_QUEUE_DEPTH_REPORT_SECONDS)


class CeleryEnvSettingsTestCase(SimpleTestCase):
    def load_settings(self, **env):
        code = (
            'import json, sys\n'
            'sys.argv.append("test")\n'
            'from thunderbird_accounts import settings as s\n'
            'print(json.dumps({"routes": s.CELERY_TASK_ROUTES, "prefetch": s.CELERY_WORKER_PREFETCH_MULTIPLIER,'
            ' "concurrency": s.CELERY_WORKER_CONCURRENCY}))'
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            check=True,
        )
        import json

        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_routing_can_be_switched_off(self):
        self.assertEqual(self.load_settings(CELERY_TASK_ROUTING='false')['routes'], {})

    def test_routing_is_on_by_default(self):
        with patch.dict(os.environ):
            os.environ.pop('CELERY_TASK_ROUTING', None)
            routes = self.load_settings()['routes']
        self.assertEqual(
            routes,
            {
                **{task.name: {'queue': 'critical'} for task in CRITICAL_TASKS},
                **{task.name: {'queue': 'low'} for task in LOW_TASKS},
            },
        )

    def test_worker_tunables_from_env(self):
        loaded = self.load_settings(CELERY_WORKER_PREFETCH_MULTIPLIER='4', CELERY_WORKER_CONCURRENCY='3')
        self.assertEqual(loaded['prefetch'], 4)
        self.assertEqual(loaded['concurrency'], 3)

    def test_prefetch_multiplier_defaults_to_one(self):
        with patch.dict(os.environ):
            os.environ.pop('CELERY_WORKER_PREFETCH_MULTIPLIER', None)
            self.assertEqual(self.load_settings()['prefetch'], 1)

    def test_prefetch_multiplier_is_at_least_one(self):
        self.assertEqual(self.load_settings(CELERY_WORKER_PREFETCH_MULTIPLIER='0')['prefetch'], 1)

    def test_empty_concurrency_uses_celery_default(self):
        self.assertIsNone(self.load_settings(CELERY_WORKER_CONCURRENCY='')['concurrency'])


class CeleryAppWiringTestCase(SimpleTestCase):
    def test_app_import_connects_signals_and_registers_depth_task(self):
        code = (
            'import os, sys\n'
            'sys.argv.append("test")\n'
            'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "thunderbird_accounts.settings")\n'
            'import django\n'
            'django.setup()\n'
            'from celery.signals import before_task_publish, task_prerun\n'
            'from thunderbird_accounts.celery import app\n'
            'app.loader.import_default_modules()\n'
            'names = lambda signal: sorted(r().__name__ for _, r in signal.receivers if r() is not None)\n'
            'registered = "thunderbird_accounts.celery.tasks.report_queue_depths" in app.tasks\n'
            'print(names(before_task_publish), names(task_prerun), registered)'
        )
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True)
        last_line = result.stdout.strip().splitlines()[-1]
        self.assertIn('stamp_enqueued_at', last_line)
        self.assertIn('log_queue_wait', last_line)
        self.assertTrue(last_line.endswith('True'))


class QueueWaitLoggingTestCase(SimpleTestCase):
    def make_task(self, **request):
        request.setdefault('delivery_info', {'routing_key': 'critical'})
        request.setdefault('called_directly', False)
        return SimpleNamespace(name='some.task', request=Context(request))

    def logged_wait(self, task, now):
        with patch('thunderbird_accounts.celery.queues.time.time', return_value=now):
            with self.assertLogs('thunderbird_accounts.celery.queues', level='INFO') as logs:
                log_queue_wait(task=task)
        self.assertEqual(len(logs.output), 1)
        return logs.output[0]

    def test_handlers_are_connected(self):
        self.assertIn(stamp_enqueued_at, [receiver() for _, receiver in before_task_publish.receivers])
        self.assertIn(log_queue_wait, [receiver() for _, receiver in task_prerun.receivers])

    def test_publish_stamps_enqueue_time(self):
        headers = {}
        with patch('thunderbird_accounts.celery.queues.time.time', return_value=1000.0):
            stamp_enqueued_at(headers=headers)
        self.assertEqual(headers[ENQUEUED_AT_HEADER], 1000.0)

    def test_publish_without_headers_is_ignored(self):
        stamp_enqueued_at(headers=None)

    def test_logs_wait_and_queue(self):
        line = self.logged_wait(self.make_task(**{ENQUEUED_AT_HEADER: 1000.0}), now=1030.5)
        self.assertTrue(line.endswith('[celery-queue-wait] task=some.task queue=critical wait_seconds=30.500'))

    def test_wait_is_measured_from_a_past_eta(self):
        eta = datetime.datetime.fromtimestamp(1598.0, tz=datetime.timezone.utc).isoformat()
        line = self.logged_wait(self.make_task(**{ENQUEUED_AT_HEADER: 1000.0, 'eta': eta}), now=1600.0)
        self.assertTrue(line.endswith('wait_seconds=2.000'))

    def test_wait_is_never_negative(self):
        line = self.logged_wait(self.make_task(**{ENQUEUED_AT_HEADER: 1010.0}), now=1000.0)
        self.assertTrue(line.endswith('wait_seconds=0.000'))

    def test_unparseable_eta_falls_back_to_enqueue_time(self):
        line = self.logged_wait(self.make_task(**{ENQUEUED_AT_HEADER: 1000.0, 'eta': 'soon'}), now=1005.0)
        self.assertTrue(line.endswith('wait_seconds=5.000'))

    def test_malformed_header_is_not_logged(self):
        with self.assertNoLogs('thunderbird_accounts.celery.queues', level='INFO'):
            log_queue_wait(task=self.make_task(**{ENQUEUED_AT_HEADER: 'abc'}))

    def test_message_without_header_is_not_logged(self):
        with self.assertNoLogs('thunderbird_accounts.celery.queues', level='INFO'):
            log_queue_wait(task=self.make_task())

    def test_direct_call_is_not_logged(self):
        task = self.make_task(**{ENQUEUED_AT_HEADER: time.time()})
        task.request.called_directly = True
        with self.assertNoLogs('thunderbird_accounts.celery.queues', level='INFO'):
            log_queue_wait(task=task)


class QueueDepthTestCase(SimpleTestCase):
    def test_depth_from_queue_declare(self):
        channel = MagicMock()
        channel.queue_declare.return_value = SimpleNamespace(message_count=7)
        self.assertEqual(get_queue_depth(channel, 'critical'), 7)
        channel.queue_declare.assert_called_once_with(queue='critical', passive=True)

    def test_missing_queue_is_empty(self):
        channel = MagicMock()
        channel.queue_declare.side_effect = ChannelError('NOT_FOUND')
        self.assertEqual(get_queue_depth(channel, 'critical'), 0)

    def test_report_logs_each_configured_queue(self):
        depths = dict(zip(ALL_QUEUES, [12, 3, 40]))
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.default_channel.queue_declare.side_effect = lambda queue, passive: SimpleNamespace(
            message_count=depths[queue]
        )
        with patch.object(app, 'connection_for_read', return_value=connection):
            with self.assertLogs('thunderbird_accounts.celery.tasks', level='INFO') as logs:
                result = report_queue_depths.run()

        self.assertEqual(result, depths)
        for queue_name, depth in depths.items():
            self.assertIn(
                f'INFO:thunderbird_accounts.celery.tasks:[celery-queue-depth] queue={queue_name} depth={depth}',
                logs.output,
            )
