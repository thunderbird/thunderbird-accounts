import datetime
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from celery.app.task import Context
from django.conf import settings
from django.test import SimpleTestCase
from kombu.exceptions import ChannelError

from thunderbird_accounts.celery import app
from thunderbird_accounts.celery.queues import ENQUEUED_AT_HEADER, log_queue_wait, stamp_enqueued_at
from thunderbird_accounts.celery.tasks import get_queue_depth, report_queue_depths

BILLING_TASKS = [
    'thunderbird_accounts.subscription.tasks.paddle_transaction_event',
    'thunderbird_accounts.subscription.tasks.paddle_subscription_event',
    'thunderbird_accounts.mail.tasks.create_stalwart_account',
    'thunderbird_accounts.mail.tasks.grant_mail_access_role',
    'thunderbird_accounts.celery.tasks.report_queue_depths',
]


def route_queue(task_name: str) -> str:
    return app.amqp.router.route({}, task_name)['queue'].name


class TaskRoutingTestCase(SimpleTestCase):
    def test_billing_tasks_route_to_billing_queue(self):
        for task_name in BILLING_TASKS:
            with self.subTest(task=task_name):
                self.assertEqual(route_queue(task_name), settings.CELERY_BILLING_QUEUE)

    def test_other_tasks_stay_on_default_queue(self):
        for task_name in [
            'thunderbird_accounts.telemetry.tasks.process_stalwart_events',
            'thunderbird_accounts.telemetry.tasks.poll_keycloak_events',
            'thunderbird_accounts.subscription.tasks.paddle_product_event',
        ]:
            with self.subTest(task=task_name):
                self.assertEqual(route_queue(task_name), 'celery')

    def test_worker_without_queue_option_consumes_both_queues(self):
        self.assertEqual(sorted(app.amqp.queues.consume_from), sorted(['celery', settings.CELERY_BILLING_QUEUE]))

    def test_default_queue_matches_celery_default_binding(self):
        """Messages published before routing existed sit on exchange/routing key "celery"."""
        queue = app.amqp.queues['celery']
        self.assertEqual(queue.exchange.name, 'celery')
        self.assertEqual(queue.routing_key, 'celery')

    def test_prefetch_multiplier_defaults_to_one(self):
        self.assertEqual(app.conf.worker_prefetch_multiplier, 1)

    def test_depth_report_is_scheduled_and_expires(self):
        entry = settings.CELERY_BEAT_SCHEDULE['report-queue-depths']
        self.assertEqual(entry['task'], report_queue_depths.name)
        self.assertEqual(entry['options']['expires'], settings.CELERY_QUEUE_DEPTH_REPORT_SECONDS)


class QueueWaitLoggingTestCase(SimpleTestCase):
    def make_task(self, **request):
        request.setdefault('delivery_info', {'routing_key': 'billing'})
        request.setdefault('called_directly', False)
        return SimpleNamespace(name='some.task', request=Context(request))

    def test_publish_stamps_enqueue_time(self):
        headers = {}
        stamp_enqueued_at(headers=headers)
        self.assertAlmostEqual(headers[ENQUEUED_AT_HEADER], time.time(), delta=5)

    def test_publish_without_headers_is_ignored(self):
        stamp_enqueued_at(headers=None)

    def test_logs_wait_and_queue(self):
        task = self.make_task(**{ENQUEUED_AT_HEADER: time.time() - 30})
        with self.assertLogs('thunderbird_accounts.celery.queues', level='INFO') as logs:
            log_queue_wait(task=task)

        self.assertEqual(len(logs.output), 1)
        self.assertRegex(
            logs.output[0], r'\[celery-queue-wait\] task=some\.task queue=billing wait_seconds=3\d\.\d{3}$'
        )

    def test_eta_is_not_counted_as_wait(self):
        """A retry countdown is intended delay; wait is measured from the eta."""
        now = time.time()
        eta = datetime.datetime.fromtimestamp(now - 2, tz=datetime.timezone.utc).isoformat()
        task = self.make_task(**{ENQUEUED_AT_HEADER: now - 600, 'eta': eta})
        with self.assertLogs('thunderbird_accounts.celery.queues', level='INFO') as logs:
            log_queue_wait(task=task)

        wait = float(logs.output[0].rsplit('wait_seconds=', 1)[1])
        self.assertLess(wait, 60)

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
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.default_channel.queue_declare.side_effect = lambda queue, passive: SimpleNamespace(
            message_count={'celery': 12, 'billing': 3}[queue]
        )
        with patch.object(app, 'connection_for_read', return_value=connection):
            with self.assertLogs('thunderbird_accounts.celery.tasks', level='INFO') as logs:
                result = report_queue_depths.run()

        self.assertEqual(result, {'celery': 12, settings.CELERY_BILLING_QUEUE: 3})
        self.assertIn('INFO:thunderbird_accounts.celery.tasks:[celery-queue-depth] queue=celery depth=12', logs.output)
        self.assertIn('INFO:thunderbird_accounts.celery.tasks:[celery-queue-depth] queue=billing depth=3', logs.output)
