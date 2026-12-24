from typing import Any

from pydantic import BaseModel, Field


class DeliveryData(BaseModel):
    require_subscription: bool
    recipients: list[int]
    local_topic: bool = False
    excluded_users: tuple[int, ...] = Field(default_factory=tuple)


class DeliveryDTO(BaseModel):
    type: str
    channel: str
    payload: dict[str, Any]
    delivery: DeliveryData
    ts: str
    expires_at: str | None = None
