import logging

from celery import shared_task
from kombu.exceptions import ChannelError

logger = logging.getLogger(__name__)


def get_queue_depth(channel, queue_name: str) -> int:
    try:
        return channel.queue_declare(queue=queue_name, passive=True).message_count
    except ChannelError:
        # The Redis transport reports an empty queue (no list key) as missing.
        return 0


@shared_task(bind=True)
def report_queue_depths(self):
    """Log the number of waiting messages on each Celery queue (format in celery/queues.py)."""
    depths = {}
    with self.app.connection_for_read() as connection:
        channel = connection.default_channel
        for queue_name in [queue.name for queue in self.app.conf.task_queues]:
            depths[queue_name] = get_queue_depth(channel, queue_name)
            logger.info(f'[celery-queue-depth] queue={queue_name} depth={depths[queue_name]}')
    return depths
