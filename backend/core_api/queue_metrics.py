"""Metryki kolejki (Redis Streams) liczone w chwili scrapowania /metrics Core API.

Collector zamiast licznika aktualizowanego w kodzie: stan kolejki jest w Redisie, więc odczytujemy
go na żądanie Prometheusa (co 5 s). Przy kilku replikach Core API każda zwraca tę samą wartość -
w zapytaniach używamy max(...).

Uwaga: Prometheus woła collect() synchronicznie, dlatego osobny (synchroniczny) klient Redisa
z krótkim timeoutem - awaria Redisa nie może zawiesić /metrics.
"""

import logging
from collections.abc import Iterator

from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import REGISTRY, Collector
from redis import Redis
from redis.exceptions import RedisError, ResponseError

from shared.redis_client import CONSUMER_GROUP, DEAD_LETTER_KEY, REDIS_URL, STREAM_KEY

log = logging.getLogger(__name__)


class QueueCollector(Collector):
    def __init__(self) -> None:
        self.redis = Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=0.5,
                                    socket_connect_timeout=0.5)

    def collect(self) -> Iterator[GaugeMetricFamily]:
        try:
            with self.redis.pipeline(transaction=False) as pipe:
                pipe.xlen(STREAM_KEY)
                pipe.xlen(DEAD_LETTER_KEY)
                length, dead = pipe.execute()
            try:
                pending = self.redis.xpending(STREAM_KEY, CONSUMER_GROUP)["pending"]
                consumers = len(self.redis.xinfo_consumers(STREAM_KEY, CONSUMER_GROUP))
            except ResponseError:  # grupa jeszcze nie istnieje (brak workerów)
                pending, consumers = 0, 0
        except RedisError as error:
            log.warning("queue metrics unavailable: %r", error)
            return
        yield GaugeMetricFamily(
            "ticket_queue_length",
            "Wiadomości w strumieniu (XLEN) = czekające + w trakcie przetwarzania", value=length)
        yield GaugeMetricFamily(
            "ticket_queue_pending",
            "Wiadomości pobrane przez workery, jeszcze niepotwierdzone (PEL)", value=pending)
        yield GaugeMetricFamily(
            "ticket_queue_consumers", "Konsumenci zarejestrowani w consumer group", value=consumers)
        yield GaugeMetricFamily(
            "ticket_dead_letters", "Wiadomości w strumieniu ticket:dead", value=dead)


def register_queue_collector() -> None:
    REGISTRY.register(QueueCollector())
