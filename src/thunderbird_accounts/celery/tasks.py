import logging

from celery import shared_task
from kombu.exceptions import ChannelError

logger = logging.getLogger(__name__)


def get_queue_depth(channel, queue_name: str) -> int:
    try:
        return channel.queue_declare(queue=queue_name, passive=True).message_count
    except ChannelError:
        return 0


@shared_task(bind=True)
def report_queue_depths(self):
    depths = {}
    with self.app.connection_for_read() as connection:
        channel = connection.default_channel
        for queue_name in [queue.name for queue in self.app.conf.task_queues]:
            depths[queue_name] = get_queue_depth(channel, queue_name)
            logger.info(f'[celery-queue-depth] queue={queue_name} depth={depths[queue_name]}')
    return depths
