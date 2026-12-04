import datetime
import logging
import time

from celery.signals import before_task_publish, task_prerun

logger = logging.getLogger(__name__)

ENQUEUED_AT_HEADER = 'tba_enqueued_at'


@before_task_publish.connect
def stamp_enqueued_at(headers=None, **kwargs):
    if headers is not None:
        headers[ENQUEUED_AT_HEADER] = time.time()


def _wait_seconds(request, now: float) -> float | None:
    enqueued_at = request.get(ENQUEUED_AT_HEADER)
    if enqueued_at is None:
        return None

    try:
        ready_at = float(enqueued_at)
    except (TypeError, ValueError):
        return None
    eta = request.get('eta')
    if eta:
        try:
            ready_at = max(ready_at, datetime.datetime.fromisoformat(eta).timestamp())
        except (TypeError, ValueError):
            pass

    return max(0.0, now - ready_at)


@task_prerun.connect
def log_queue_wait(task=None, **kwargs):
    if task is None or task.request.called_directly:
        return

    wait = _wait_seconds(task.request, time.time())
    if wait is None:
        return

    queue = (task.request.delivery_info or {}).get('routing_key')
    logger.info(f'[celery-queue-wait] task={task.name} queue={queue} wait_seconds={wait:.3f}')
