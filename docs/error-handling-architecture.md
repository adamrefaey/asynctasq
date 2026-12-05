# Retries and failures

AsyncTasQ tracks attempts in the task message. The worker decodes the message, increments the attempt count, and invokes the task through `TaskExecutor`. On success it acknowledges the delivery. A worker can see a task again after a crash, a failed acknowledgment, or an expired visibility lease. Make side effects safe to repeat.

## Retry policy

A failure is eligible for retry while the current attempt is below `max_attempts` and the task's `should_retry(exception)` returns true. The default hook allows retries. A retry policy that raises is treated as a terminal failure and logged.

The worker uses exponential backoff by default. Set `TaskDefaultsConfig.retry_strategy` to `fixed` for a constant delay. For a 15-second base delay and four total attempts, exponential retry delays are 15, 30, and 60 seconds. Exponential delays cap at 24 hours. SQS retries cap at 900 seconds.

During retry, the worker enqueues a replacement with the same task ID and updated attempt count, then acknowledges the current delivery. If enqueueing fails, it attempts to return the current delivery to the broker. A crash between these operations can leave two deliveries. Use an application-level idempotency key for actions such as writes, notifications, and payments.

Use a synchronous `should_retry()` method for a class task when you can distinguish transient errors from permanent ones. Custom `failed()` hooks are async and run on the worker loop, including for sync or process tasks. [Runnable class example](examples/class-based-tasks.md)

## Terminal failure

Once a task runs out of attempts or the retry policy rejects the error, the worker calls `failed(exception)` and settles the delivery as failed. When events are enabled, it also emits `task_failed`. If the failure hook raises, the worker logs the error and proceeds with settlement. Keep the hook short and set timeouts for any extra I/O.

The worker rejects invalid messages before execution, including unknown task references and failed signature checks. For other deserialization errors, such as an ORM query failure, it asks the driver to requeue the delivery before incrementing the task attempt. To apply task retry policy to a database lookup, pass an ID and query it inside the task.

PostgreSQL and MySQL keep terminal failures in their dead-letter tables. Redis increments a failure counter. RabbitMQ acknowledges and SQS deletes the terminal delivery. For durable failure history on all backends, record it in your application. [Driver behavior](queue-drivers.md) · [Monitoring](monitoring.md)

## Execution timeout and redelivery

At the per-task `timeout`, the worker requests cancellation. Async code can take longer to unwind. Work already running in a thread or subprocess can continue and overlap a retry. Set timeouts inside network and database clients as well.

The broker visibility lease is a separate deadline. Set it longer than the execution window plus settlement time for Redis, PostgreSQL, MySQL, and SQS. RabbitMQ recovers unacknowledged deliveries when the consumer channel or connection closes. [Visibility timeout](task-definitions.md#visibility-timeout)
