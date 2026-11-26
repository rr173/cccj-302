"""Pydantic request schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RawChoice = Literal["allow", "stop", "inherit"]


class PublicationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    choices: dict[str, RawChoice] | None = None


class NewPublicationPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    choices: dict[str, RawChoice] | None = None


class RegionChoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_choice: RawChoice


class GroupDefaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: bool


class OldSaveRequest(BaseModel):
    # The old client posts the complete form plus its opaque credential.
    model_config = ConfigDict(extra="forbid")

    credential: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=200)
    regions: dict[str, bool]
