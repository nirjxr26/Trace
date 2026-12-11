"""Record kind registry shared by bundle producers and readers."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from trace_core.bundles.errors import BundleFormatError
from trace_core.bundles.selection import BundleQuery


@dataclass(frozen=True)
class RecordSpec:
    kind: str
    version: int
    parse: Callable[[dict[str, Any]], Any]


Producer = Callable[[Session, BundleQuery], Iterable[dict[str, Any]]]

REGISTRY: dict[str, RecordSpec] = {}
PRODUCERS: dict[str, Producer] = {}


def register_record(spec: RecordSpec) -> RecordSpec:
    if spec.kind in REGISTRY:
        raise BundleFormatError(f"Record kind already registered: {spec.kind}")
    REGISTRY[spec.kind] = spec
    return spec


def get_record(kind: str) -> RecordSpec | None:
    return REGISTRY.get(kind)


def register_producer(kind: str, producer: Producer) -> Producer:
    if kind in PRODUCERS:
        raise BundleFormatError(f"Producer already registered for record kind: {kind}")
    PRODUCERS[kind] = producer
    return producer


def producer_for(kind: str) -> Producer | None:
    return PRODUCERS.get(kind)
