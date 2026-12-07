"""Idempotent local-file delivery for operator-reviewed supervisor reports."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from tradingagents.supervisor.store import SupervisorStore

_EVENT_REF = re.compile(r"^[0-9a-f]{32}$")
_DESTINATION_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_REPORT_BYTES = 16_384
_UNREADABLE = object()


@dataclass(frozen=True)
class DeliveryReceipt:
    event_ref: str
    destination_ref: str
    status: str
    content_digest: str | None
    path: Path | None = None


def _private_directory(path: str | Path) -> Path:
    expanded = Path(path).expanduser()
    try:
        if expanded.is_symlink():
            raise ValueError("destination_directory_invalid")
        resolved = expanded.resolve(strict=True)
        metadata = resolved.stat()
    except ValueError:
        raise
    except (OSError, RuntimeError):
        raise ValueError("destination_directory_invalid") from None
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o077:
        raise ValueError("destination_directory_not_private")
    return resolved


class LocalDelivery:
    """Write deterministic reports to named private directories; no network transport exists."""

    def __init__(self, store: SupervisorStore, destinations: Mapping[str, str | Path]):
        checked: dict[str, Path] = {}
        for name, directory in destinations.items():
            if not isinstance(name, str) or _DESTINATION_REF.fullmatch(name) is None:
                raise ValueError("destination_ref_invalid")
            checked[name] = _private_directory(directory)
        self.store = store
        self.destinations = checked

    def deliver(
        self,
        event_ref: str,
        destination_ref: str,
        report: str,
        *,
        now: datetime | None = None,
    ) -> DeliveryReceipt:
        if not isinstance(event_ref, str) or _EVENT_REF.fullmatch(event_ref) is None:
            raise ValueError("event_ref_invalid")
        if not isinstance(report, str) or "\x00" in report:
            raise ValueError("report_invalid")
        try:
            report_bytes = report.encode("utf-8")
        except UnicodeError:
            raise ValueError("report_invalid") from None
        if len(report_bytes) > _MAX_REPORT_BYTES:
            raise ValueError("report_too_large")

        if (
            not isinstance(destination_ref, str)
            or _DESTINATION_REF.fullmatch(destination_ref) is None
        ):
            return DeliveryReceipt(event_ref, "blocked", "blocked", None)
        directory = self.destinations.get(destination_ref)
        if directory is None:
            self.store.block_delivery(event_ref, destination_ref, now=now)
            return DeliveryReceipt(event_ref, destination_ref, "blocked", None)

        document = (
            json.dumps(
                {
                    "event_ref": event_ref,
                    "destination_ref": destination_ref,
                    "report": report,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
        digest = hashlib.sha256(document).hexdigest()
        target = directory / f"{event_ref}.json"
        attempt = self.store.begin_delivery(
            event_ref,
            destination_ref,
            digest,
            now=now,
        )
        status = attempt["status"]
        if status == "confirmed":
            return DeliveryReceipt(event_ref, destination_ref, "confirmed", digest, target)
        if status in {"blocked", "busy", "failed"}:
            return DeliveryReceipt(event_ref, destination_ref, status, digest, target)
        if status == "delivery_uncertain":
            existing = self._read_existing(target)
            if existing == document and self._confirm(event_ref, destination_ref, digest, now):
                return DeliveryReceipt(event_ref, destination_ref, "confirmed", digest, target)
            return DeliveryReceipt(event_ref, destination_ref, "delivery_uncertain", digest, target)
        if status != "started":
            return DeliveryReceipt(event_ref, destination_ref, "delivery_uncertain", digest, target)

        existing = self._read_existing(target)
        if existing == document:
            confirmed = self._confirm(event_ref, destination_ref, digest, now)
            final_status = "confirmed" if confirmed else "delivery_uncertain"
            return DeliveryReceipt(event_ref, destination_ref, final_status, digest, target)
        if existing is not None:
            self._finish(event_ref, destination_ref, digest, "delivery_uncertain", now)
            return DeliveryReceipt(event_ref, destination_ref, "delivery_uncertain", digest, target)

        try:
            self._publish_exclusive(directory, target, document)
        except OSError:
            existing = self._read_existing(target)
            if existing == document:
                confirmed = self._confirm(event_ref, destination_ref, digest, now)
                final_status = "confirmed" if confirmed else "delivery_uncertain"
                return DeliveryReceipt(event_ref, destination_ref, final_status, digest, target)
            final_status = "failed" if existing is None else "delivery_uncertain"
            self._finish(event_ref, destination_ref, digest, final_status, now)
            return DeliveryReceipt(event_ref, destination_ref, final_status, digest, target)

        confirmed = self._confirm(event_ref, destination_ref, digest, now)
        final_status = "confirmed" if confirmed else "delivery_uncertain"
        return DeliveryReceipt(event_ref, destination_ref, final_status, digest, target)

    @staticmethod
    def _read_existing(path: Path) -> bytes | None | object:
        descriptor: int | None = None
        try:
            if not hasattr(os, "O_NOFOLLOW"):
                return _UNREADABLE
            descriptor = os.open(
                path,
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            )
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_REPORT_BYTES + 1024:
                return _UNREADABLE
            chunks: list[bytes] = []
            remaining = _MAX_REPORT_BYTES + 1025
            while remaining:
                chunk = os.read(descriptor, min(remaining, 8192))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            content = b"".join(chunks)
            return content if len(content) <= _MAX_REPORT_BYTES + 1024 else _UNREADABLE
        except FileNotFoundError:
            return None
        except OSError:
            return _UNREADABLE
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _publish_exclusive(directory: Path, target: Path, content: bytes) -> None:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".tai-delivery-", dir=directory)
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, target, follow_symlinks=False)
            directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()

    def _confirm(
        self,
        event_ref: str,
        destination_ref: str,
        digest: str,
        now: datetime | None,
    ) -> bool:
        return self._finish(event_ref, destination_ref, digest, "confirmed", now)

    def _finish(
        self,
        event_ref: str,
        destination_ref: str,
        digest: str,
        status: str,
        now: datetime | None,
    ) -> bool:
        try:
            self.store.finish_delivery(
                event_ref,
                destination_ref,
                digest,
                status,
                now=now,
            )
        except (OSError, ValueError):
            return False
        return status == "confirmed"
