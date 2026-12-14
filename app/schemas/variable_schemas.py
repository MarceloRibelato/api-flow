from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class VariableCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    value: str = ""
    type: str = "static"
    faker_type: Optional[str] = Field(default=None, alias="fakerType")
    faker_options: Optional[dict] = Field(default=None, alias="fakerOptions")
    project_id: int
    flow_id: Optional[int] = None
    environment_id: Optional[int] = None
    suite_id: Optional[str] = None
    api_id: Optional[int] = Field(default=None, alias="apiId")
    json_path: Optional[str] = Field(default=None, alias="jsonPath")

    @field_validator("api_id", mode="before")
    @classmethod
    def coerce_api_id(cls, v):
        if v is None or v == "" or isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        s = str(v).strip()
        if s.isdigit():
            return int(s)
        return None


class VariableResponse(VariableCreate):
    id: int
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
