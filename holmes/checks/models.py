"""Data models for Holmes health checks."""

from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    model_validator,
)


class CheckMode(str, Enum):
    """Mode for running checks."""

    ALERT = "alert"
    MONITOR = "monitor"


class CheckStatus(str, Enum):
    """Status of a check execution."""

    PASS = "pass"
    FAIL = "fail"
    NO_DATA = "no_data"
    ERROR = "error"


class DestinationConfig(BaseModel):
    """Configuration for alert destinations."""

    webhook_url: Optional[str] = None
    webhook_method: Optional[str] = None
    webhook_headers: Optional[Dict[str, Any]] = None
    channel: Optional[str] = None
    integration_key: Optional[str] = None


class CheckSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["prometheus", "loki", "http"]
    url: AnyHttpUrl
    headers_from_env: Dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    error_code_map: Dict[str, str] = Field(default_factory=dict)
    request_id_header: str = Field(default="X-Request-ID", min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_url(self) -> "CheckSource":
        if self.url.username is not None or self.url.password is not None:
            raise ValueError("Configure authentication in headers_from_env instead of URL credentials")
        if self.url.fragment or (self.type != "http" and self.url.query):
            raise ValueError("A metrics source requires a base URL, and source URLs cannot contain fragments")
        return self


class ThresholdRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["threshold"]
    source: str
    expression: str = Field(min_length=1, max_length=4096)
    operator: Literal["gt", "gte", "lt", "lte", "eq", "ne"]
    threshold: FiniteFloat
    required_query: Optional[str] = Field(default=None, min_length=1, max_length=4096)


class HttpRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["http"]
    source: str
    expected_statuses: List[Annotated[int, Field(ge=100, le=599)]] = Field(
        default_factory=lambda: [200], min_length=1, max_length=20
    )
    expected_json: Dict[str, JsonValue] = Field(default_factory=dict)
    detect_application_errors: bool = False
    max_latency_ms: Optional[Annotated[int, Field(gt=0)]] = None


CheckRule = Annotated[ThresholdRule | HttpRule, Field(discriminator="type")]


class Check(BaseModel):
    """Individual check configuration."""

    name: str
    query: str
    description: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    mode: CheckMode = CheckMode.MONITOR
    destinations: List[str] = Field(default_factory=list)
    timeout: int = 30
    schedule: Optional[str] = None  # cron format for future implementation
    rule: Optional[CheckRule] = None
    investigate_on_failure: bool = False


class ChecksConfig(BaseModel):
    """Configuration for health checks."""

    version: int = 1
    defaults: Dict[str, Any] = Field(default_factory=dict)
    destinations: Dict[str, DestinationConfig] = Field(default_factory=dict)
    checks: List[Check] = Field(default_factory=list)
    sources: Dict[str, CheckSource] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_rules(self) -> "ChecksConfig":
        names_seen = set()
        for check in self.checks:
            if check.rule is None:
                continue
            if check.name in names_seen:
                raise ValueError(f"Rule-based check names must be unique: {check.name!r}")
            names_seen.add(check.name)
            source = self.sources.get(check.rule.source)
            if source is None:
                raise ValueError(f"Check {check.name!r} references unknown source {check.rule.source!r}")
            if (source.type == "http") != (check.rule.type == "http"):
                raise ValueError(f"Check {check.name!r} has a rule incompatible with source type {source.type!r}")
        return self


class CheckResponse(BaseModel):
    """Structured response from LLM for health checks."""

    passed: bool = Field(
        description="Whether the check passed (true) or failed (false). IMPORTANT: If you cannot evaluate the check due to missing resources, unavailable metrics, or any error that prevents verification, you MUST return false (failed)."
    )
    rationale: str = Field(
        description="Brief explanation of why the check passed or failed. If unable to evaluate, explain what prevented the check from being performed."
    )


@dataclass
class CheckResult:
    """Result of a single check execution."""

    check_name: str
    status: CheckStatus
    message: str
    query: str = ""
    duration: float = 0.0
    error: Optional[str] = None
    rationale: Optional[str] = None
    evidence: Optional[Dict[str, Any]] = None
    investigation: Optional[str] = None
    investigation_error: Optional[str] = None
    error_code: Optional[str] = None
