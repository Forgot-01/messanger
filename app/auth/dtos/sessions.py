from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator


class SessionDTO(BaseModel):
    id: UUID
    user_id: int
    ip_address: str
    user_agent: str

    last_activity: datetime
    last_ip_address: str
    revoked_at: datetime | None

    model_config = ConfigDict(from_attributes=True)

    @field_validator("ip_address", "last_ip_address", mode="before")
    @classmethod
    def convert_ip_to_str(cls, value):
        return str(value)
