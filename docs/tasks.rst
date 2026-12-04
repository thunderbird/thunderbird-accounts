Tasks
--------

We use Celery (https://docs.celeryq.dev/en/stable/) to run bits of code (known as tasks) in the background.

Creating a task
===============

A task is a simple function usually located in an app's ``tasks.py`` file. It's usually prefixed with a ``@shared_task(bind=True)`` decorator which provides the task with a ``.delay`` function call.

An example of this would be:

.. code-block:: python

  # Demonstration purposes only
  import smtplib
  from email.message import EmailMessage

  # Import the shared_task decorator from celery
  from celery import shared_task

  # Apply the decorator so you can call the task with .delay
  # bind=True gives the task a self parameter.
  # See: https://docs.celeryq.dev/en/stable/userguide/tasks.html#bound-tasks for more information.
  @shared_task(bind=True)
  def send_user_an_email(self, user_email: str):

      # Demonstration purposes only
      msg = EmailMessage()
      msg.set_content('This is the email body!')
      msg['Subject'] = 'Hello World'
      msg['From'] = 'no-reply@example.org'
      msg['To'] = user_email

      s = smtplib.SMTP('localhost')
      s.send_message(msg)
      s.quit()

      return

This task takes in a user email and sends them a 'Hello World' email sometime in the future.
The timing of when this is sent out depends on what queue a task is in, how full that queue is,
and if a worker is scheduled to work on that queue.

Consider having new tasks automatically retry failed operations by having it inherit from one of
these base classes:

 - **DatabaseTask**: Typically for database access that we expect to complete within five minutes.
   Retries on OperationalError.

 - **PatientExternalServiceTask**: For connections with third parties where we can tolerate more
   downtime or flakiness on their end. Automatically retries on ``OperationalError`` and ``RetryableExternalServiceError``.

Queues
======

Tasks run on the default ``celery`` queue unless ``CELERY_TASK_ROUTES`` in ``settings.py`` sends
them elsewhere:

 - ``critical``: Paddle webhook processing (``paddle_transaction_event``,
   ``paddle_subscription_event``, ``paddle_product_event``), the activation steps it triggers
   (``create_stalwart_account``, ``grant_mail_access_role``), ``dev_only_paddle_fake_webhook`` and
   ``report_queue_depths``. Routing is by task name, so admin bulk actions that enqueue
   ``create_stalwart_account`` also land here.
 - ``low``: telemetry (``process_stalwart_events``, ``poll_keycloak_events``).

A worker started without ``--queues`` consumes all three queues and takes turns between them.
A backlog on one queue then delays a task on another by about one running task per hop, not by
the whole backlog. For reserved capacity, run a deployment per queue with
``CELERY_WORKER_QUEUES`` set to that queue, and remove the queue from the other deployments'
``CELERY_WORKER_QUEUES`` so their busy processes stop reserving its tasks. Exactly one worker
deployment runs beat; set ``TBA_CELERY_BEAT=no`` on the others (see ``scripts/entry.sh``).

Settings, all read from the environment:

 - ``CELERY_TASK_ROUTING``: ``false`` stops routing new tasks to ``critical`` and ``low``. Retries
   of tasks already on those queues stay there. Only ``true`` (any case) turns routing on; it is
   the default.
 - ``CELERY_WORKER_QUEUES``: comma-separated queues a worker consumes, read by the ``celery``
   command itself. Unset consumes all of them.
 - ``CELERY_WORKER_CONCURRENCY``: worker processes. Unset uses the node's CPU count, so set it
   explicitly in deployments.
 - ``CELERY_WORKER_PREFETCH_MULTIPLIER``: messages each process reserves ahead. Defaults to ``1``.
 - ``CELERY_QUEUE_DEPTH_REPORT_SECONDS``: interval of the queue depth report. Defaults to ``60``.
 - ``TBA_CELERY_BEAT``: ``no`` starts the worker without the embedded beat scheduler. Any other
   value, or unset, runs beat.

Rolling out and back
--------------------

Workers from before these queues existed only consume ``celery``. Roll out the worker deployment
before, or together with, the web deployment, or tasks routed by new web pods wait until a new
worker is up.

To roll back to such an image:

1. Set ``CELERY_TASK_ROUTING=false`` on the web and worker deployments and wait for both rollouts.
2. Wait until ``critical`` and ``low`` report depth 0 and ``celery inspect scheduled`` and
   ``celery inspect reserved`` list no tasks from them. Retries hold their message until their ETA,
   so depth 0 alone is not enough.
3. Roll back the image. Afterwards, move anything left on ``critical`` or ``low`` to ``celery``
   (for example with ``LMOVE`` in the broker's Redis DB).

Queue monitoring
----------------

Tasks published by this version log
``[celery-queue-wait] task=<name> queue=<queue> wait_seconds=<float>`` when they start. The wait
is measured from publish time, or from the ETA for retries and countdowns. ``report_queue_depths``
runs on ``critical`` every 60 s and logs ``[celery-queue-depth] queue=<queue> depth=<int>`` for each
queue. The depth counts waiting messages only, not those a worker has reserved or is holding for a
future ETA.

These lines are meant for log-based alerting:

 - Alert on ``wait_seconds`` for ``queue=critical``; the depth report itself produces one such line
   a minute, so it doubles as a heartbeat.
 - Alert on missing depth lines, treating no data as alerting. They stop when no worker picks up
   the report within 60 s (it expires), when beat is down, or when the broker is down. One stuck
   worker among several does not stop them. After an unclean loss of the pod holding the beat lock
   (``CELERY_REDBEAT_LOCK_TIMEOUT``, 330 s), reports pause for up to that long, so keep the window
   longer than that.
 - An expired report logs ``Discarding revoked task: thunderbird_accounts.celery.tasks.report_queue_depths``.

Using a task
===============

In order to call a task you simply import and use it like so:

.. code-block:: python

  # Import the tasks module and not the individual task
  from thunderbird_accounts.client import tasks

  def some_function():
    # Run this code in the backend
    user_email = 'melissa@example.org'
    tasks.my_task.delay(user_email)

It's important to import the tasks module and not the individual function, otherwise it will be harder to mock / patch in tests.

Testing a task
==============

While unit testing is pretty simple, you may run into a situation where you need to do a request call against a view that eventually calls a task. In order to prevent the task from being queued or fired you can patch it. This gives us the additional benefit of making sure it gets called when we want it to.

.. code-block:: python

    def test_some_function():
      # You can use ``with`` or decorate the function / class with @patch(...).
      # If you use the decorator you will need to adjust the function definition to
      # ``def test_some_function(email_task_mock)``.
      with patch('thunderbird_accounts.client.tasks.send_user_an_email', Mock()) as email_task_mock:
          # Your remote request to the endpoint which contains some_function()
          response = self.client.post('http://testserver/some-function')

          # Ensure the task itself wasn't called
          email_task_mock.assert_not_called()
          # Ensure the task's delay function was called
          email_task_mock.delay.assert_called_once()

