"""Optional messaging instrumentation using application-owned providers."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import perf_counter_ns, time_ns

from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_SYSTEMS = {
    "PostgresDriver": "postgresql",
    "RedisDriver": "redis",
    "MySQLDriver": "mysql",
    "RabbitMQDriver": "rabbitmq",
    "SQSDriver": "aws.sqs",
}
_PROCESS_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10)
_QUEUE_BUCKETS = (0.005, 0.025, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 900, 3600)


class MessagingTelemetry:
    def __init__(self) -> None:
        self._tracer = trace.get_tracer("asynctasq")
        self._propagator = TraceContextTextMapPropagator()
        meter = metrics.get_meter("asynctasq")
        self._duration = meter.create_histogram(
            "messaging.process.duration",
            unit="s",
            explicit_bucket_boundaries_advisory=_PROCESS_BUCKETS,
        )
        self._wait = meter.create_histogram(
            "asynctasq.queue.wait.duration",
            unit="s",
            explicit_bucket_boundaries_advisory=_QUEUE_BUCKETS,
        )
        self._oldest = meter.create_histogram(
            "asynctasq.queue.oldest_ready.age",
            unit="s",
            explicit_bucket_boundaries_advisory=_QUEUE_BUCKETS,
        )
        self._retries = meter.create_counter("asynctasq.job.retries", unit="{job}")
        self._lease_losses = meter.create_counter("asynctasq.job.lease_losses", unit="{claim}")

    @staticmethod
    def _attributes(driver: object, operation: str) -> dict[str, str]:
        system = next(
            (_SYSTEMS[cls.__name__] for cls in type(driver).__mro__ if cls.__name__ in _SYSTEMS),
            "other",
        )
        return {
            "messaging.system.name": system,
            "messaging.operation.name": operation,
            "messaging.operation.type": operation,
        }

    @contextmanager
    def send(self, driver: object) -> Iterator[str | None]:
        with self._tracer.start_as_current_span(
            "send",
            kind=trace.SpanKind.PRODUCER,
            attributes=self._attributes(driver, "send"),
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            carrier: dict[str, str] = {}
            self._propagator.inject(carrier)
            try:
                yield carrier.get("traceparent")
            except Exception:
                span.set_attribute("error.type", "submission_error")
                span.set_status(trace.StatusCode.ERROR)
                raise

    @contextmanager
    def process(
        self, driver: object, traceparent: str | None, ready_wait: float | None
    ) -> Iterator[None]:
        parent = Context()
        links: list[trace.Link] = []
        if traceparent is not None:
            remote = self._propagator.extract({"traceparent": traceparent}, context=parent)
            origin = trace.get_current_span(remote).get_span_context()
            if origin.is_valid:
                links.append(trace.Link(origin))

        attributes = self._attributes(driver, "process")
        start_time = time_ns()
        started = perf_counter_ns()
        with self._tracer.start_as_current_span(
            "process",
            context=parent,
            links=links,
            kind=trace.SpanKind.CONSUMER,
            attributes=attributes,
            start_time=start_time,
            record_exception=False,
            set_status_on_exception=False,
            end_on_exit=False,
        ) as span:
            try:
                if ready_wait is not None:
                    self._wait.record(max(0, ready_wait), attributes)
                yield
            except Exception as error:
                code = "execution_timeout" if isinstance(error, TimeoutError) else "execution_error"
                attributes["error.type"] = code
                span.set_attribute("error.type", code)
                span.set_status(trace.StatusCode.ERROR)
                raise
            finally:
                elapsed = perf_counter_ns() - started
                span.end(end_time=start_time + elapsed)
                self._duration.record(elapsed / 1_000_000_000, attributes)

    def retried(self, driver: object) -> None:
        self._retries.add(1, self._attributes(driver, "process"))

    def lease_lost(self, driver: object) -> None:
        self._lease_losses.add(1, self._attributes(driver, "process"))

    def oldest_ready(self, driver: object, age: float) -> None:
        self._oldest.record(max(0, age), self._attributes(driver, "receive"))
