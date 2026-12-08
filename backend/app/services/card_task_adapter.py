"""Storage boundary for cards and background jobs.

The local adapter keeps the current SQLite demo implementation. The Sber adapter
is only a placeholder until the target service and credentials are available.
"""

from __future__ import annotations

import os
from typing import Any, Protocol, runtime_checkable


class AdapterNotConfiguredError(RuntimeError):
    """Raised when an operation is requested from an unconfigured adapter."""


@runtime_checkable
class CardTaskAdapter(Protocol):
    """Contract for card and task storage operations used by the application.

    Card payloads and task payloads retain the existing API shape. Mutating
    operations that create background work return the created records and an
    idempotency flag where applicable.
    """

    name: str
    status: str
    status_message: str

    def cards(self) -> list[dict[str, Any]]: ...
    def card(self, card_id: str) -> dict[str, Any]: ...
    def create_card(self, name: str, city: str, website: str) -> dict[str, Any]: ...
    def delete_card(self, card_id: str, actor: str = "") -> None: ...
    def start_card_intake(self, name: str, city: str, website: str, request_key: str,
                          source_options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool]: ...
    def job(self, job_id: str) -> dict[str, Any]: ...
    def new_job(self, card_id: str, request_key: str, task_type: str,
                identity: dict[str, Any]) -> tuple[dict[str, Any], bool]: ...
    def update_job(self, job_id: str, **changes: Any) -> dict[str, Any]: ...
    def card_job(self, card_id: str) -> dict[str, Any] | None: ...


class LocalCardTaskAdapter:
    """Adapter that preserves the existing SQLite-backed demo repository."""

    name = "local"
    status = "configured"
    status_message = "Локальная SQLite реализация подключена для демо."

    def __init__(self, repository: Any):
        self._repository = repository

    def cards(self) -> list[dict[str, Any]]:
        return self._repository.cards()

    def card(self, card_id: str) -> dict[str, Any]:
        return self._repository.card(card_id)

    def create_card(self, name: str, city: str, website: str) -> dict[str, Any]:
        return self._repository.create_card(name, city, website)

    def delete_card(self, card_id: str, actor: str = "") -> None:
        return self._repository.delete_card(card_id, actor=actor)

    def start_card_intake(self, name: str, city: str, website: str, request_key: str,
                          source_options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool]:
        return self._repository.start_card_intake(name, city, website, request_key, source_options)

    def job(self, job_id: str) -> dict[str, Any]:
        return self._repository.job(job_id)

    def new_job(self, card_id: str, request_key: str, task_type: str,
                identity: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return self._repository.new_job(card_id, request_key, task_type, identity)

    def update_job(self, job_id: str, **changes: Any) -> dict[str, Any]:
        return self._repository.update_job(job_id, **changes)

    def card_job(self, card_id: str) -> dict[str, Any] | None:
        return self._repository.card_job(card_id)

    def __getattr__(self, name: str) -> Any:
        # The repository also owns research, chat, and materials operations;
        # forwarding keeps those existing demo workflows working unchanged.
        return getattr(self._repository, name)


class UnconfiguredSberCardTaskAdapter:
    """Future Sber integration placeholder. It deliberately performs no I/O."""

    name = "sber"
    status = "not_configured"
    status_message = "Адаптер Сбера не настроен."

    @staticmethod
    def _not_configured(*args: Any, **kwargs: Any) -> Any:
        raise AdapterNotConfiguredError("card_task_adapter_not_configured")

    def cards(self) -> list[dict[str, Any]]:
        return self._not_configured()

    def card(self, card_id: str) -> dict[str, Any]:
        return self._not_configured()

    def create_card(self, name: str, city: str, website: str) -> dict[str, Any]:
        return self._not_configured()

    def delete_card(self, card_id: str, actor: str = "") -> None:
        return self._not_configured()

    def start_card_intake(self, name: str, city: str, website: str, request_key: str,
                          source_options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool]:
        return self._not_configured()

    def job(self, job_id: str) -> dict[str, Any]:
        return self._not_configured()

    def new_job(self, card_id: str, request_key: str, task_type: str,
                identity: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return self._not_configured()

    def update_job(self, job_id: str, **changes: Any) -> dict[str, Any]:
        return self._not_configured()

    def card_job(self, card_id: str) -> dict[str, Any] | None:
        return self._not_configured()

    def __getattr__(self, operation: str) -> Any:
        if operation.startswith("_"):
            raise AttributeError(operation)

        def not_configured(*args: Any, **kwargs: Any) -> Any:
            raise AdapterNotConfiguredError("card_task_adapter_not_configured")

        return not_configured


def adapter_status(adapter: CardTaskAdapter) -> dict[str, str]:
    return {
        "adapter": adapter.name,
        "status": adapter.status,
        "message": adapter.status_message,
    }


def configured_adapter_name() -> str:
    return os.environ.get("VUZ_CARD_TASK_ADAPTER", "local").strip().lower() or "local"
