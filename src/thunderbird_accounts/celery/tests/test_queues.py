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
    paddle_product_event,
    paddle_subscription_event,
    paddle_transaction_event,
)
from thunderbird_accounts.telemetry.tasks import poll_keycloak_events, process_stalwart_events

BILLING_TASKS = [
    paddle_transaction_event,
    paddle_subscription_event,
    create_stalwart_account,
    grant_mail_access_role,
    report_queue_depths,
]


def route_queue(task_name: str) -> str:
    return app.amqp.router.route({}, task_name)['queue'].name


class TaskRoutingTestCase(SimpleTestCase):
    def test_billing_tasks_route_to_billing_queue(self):
        for task in BILLING_TASKS:
            with self.subTest(task=task.name):
                self.assertEqual(route_queue(task.name), settings.CELERY_BILLING_QUEUE)

    def test_other_tasks_stay_on_default_queue(self):
        for task in [process_stalwart_events, poll_keycloak_events, paddle_product_event]:
            with self.subTest(task=task.name):
                self.assertEqual(route_queue(task.name), settings.CELERY_TASK_DEFAULT_QUEUE)

    def test_routed_tasks_are_registered(self):
        app.loader.import_default_modules()
        for task_name in settings.CELERY_TASK_ROUTES:
            with self.subTest(task=task_name):
                self.assertIn(task_name, app.tasks)

    def test_worker_without_queue_option_consumes_both_queues(self):
        self.assertEqual(
            sorted(app.amqp.queues.consume_from),
            sorted([settings.CELERY_TASK_DEFAULT_QUEUE, settings.CELERY_BILLING_QUEUE]),
        )

    def test_queues_use_their_own_direct_exchange_and_routing_key(self):
        for name in [settings.CELERY_TASK_DEFAULT_QUEUE, settings.CELERY_BILLING_QUEUE]:
            with self.subTest(queue=name):
                queue = app.amqp.queues[name]
                self.assertEqual(queue.exchange.name, name)
                self.assertEqual(queue.exchange.type, 'direct')
                self.assertEqual(queue.routing_key, name)

    def test_prefetch_multiplier_matches_setting(self):
        self.assertEqual(app.conf.worker_prefetch_multiplier, settings.CELERY_WORKER_PREFETCH_MULTIPLIER)

    def test_depth_report_is_scheduled_and_expires(self):
        entry = settings.CELERY_BEAT_SCHEDULE['report-queue-depths']
        self.assertEqual(entry['task'], report_queue_depths.name)
        self.assertEqual(entry['options']['expires'], settings.CELERY_QUEUE_DEPTH_REPORT_SECONDS)


class CeleryEnvSettingsTestCase(SimpleTestCase):
    def load_settings(self, **env):
        code = (
            'import json\n'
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
        self.assertEqual(self.load_settings(CELERY_ROUTE_BILLING_TASKS='false')['routes'], {})

    def test_routing_is_on_by_default(self):
        env = {k: v for k, v in os.environ.items() if k != 'CELERY_ROUTE_BILLING_TASKS'}
        with patch.dict(os.environ, env, clear=True):
            routes = self.load_settings()['routes']
        self.assertEqual(sorted(routes), sorted(task.name for task in BILLING_TASKS))

    def test_worker_tunables_from_env(self):
        loaded = self.load_settings(CELERY_WORKER_PREFETCH_MULTIPLIER='4', CELERY_WORKER_CONCURRENCY='3')
        self.assertEqual(loaded['prefetch'], 4)
        self.assertEqual(loaded['concurrency'], 3)

    def test_empty_concurrency_uses_celery_default(self):
        self.assertIsNone(self.load_settings(CELERY_WORKER_CONCURRENCY='')['concurrency'])


class QueueWaitLoggingTestCase(SimpleTestCase):
    def make_task(self, **request):
        request.setdefault('delivery_info', {'routing_key': settings.CELERY_BILLING_QUEUE})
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
        self.assertTrue(
            line.endswith(
                f'[celery-queue-wait] task=some.task queue={settings.CELERY_BILLING_QUEUE} wait_seconds=30.500'
            )
        )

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
        self.assertEqual(get_queue_depth(channel, 'billing'), 7)
        channel.queue_declare.assert_called_once_with(queue='billing', passive=True)

    def test_missing_queue_is_empty(self):
        channel = MagicMock()
        channel.queue_declare.side_effect = ChannelError('NOT_FOUND')
        self.assertEqual(get_queue_depth(channel, 'billing'), 0)

    def test_report_logs_each_configured_queue(self):
        default_queue, billing_queue = settings.CELERY_TASK_DEFAULT_QUEUE, settings.CELERY_BILLING_QUEUE
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.default_channel.queue_declare.side_effect = lambda queue, passive: SimpleNamespace(
            message_count={default_queue: 12, billing_queue: 3}[queue]
        )
        with patch.object(app, 'connection_for_read', return_value=connection):
            with self.assertLogs('thunderbird_accounts.celery.tasks', level='INFO') as logs:
                result = report_queue_depths.run()

        self.assertEqual(result, {default_queue: 12, billing_queue: 3})
        self.assertIn(
            f'INFO:thunderbird_accounts.celery.tasks:[celery-queue-depth] queue={default_queue} depth=12', logs.output
        )
        self.assertIn(
            f'INFO:thunderbird_accounts.celery.tasks:[celery-queue-depth] queue={billing_queue} depth=3', logs.output
        )
