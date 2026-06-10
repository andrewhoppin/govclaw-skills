"""Shared dataclasses for the GovClaw link-rot detector (Spec 003 refactor)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class DatasetInfo:
    dataset_id: str
    name: str
    description: str
    landing_url: str
    last_updated: str
    update_cadence: str
    resource_type: str = ""  # portal-native type (Socrata: dataset/map/href/...)
    urls: list[str] = field(default_factory=list)
    # D-004: URLs that are structurally not applicable for this dataset type.
    # Recorded as not_applicable findings WITHOUT a network request.
    na_urls: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)


@dataclass
class Finding:
    dataset_id: str
    dataset_name: str
    url: str
    result: str  # ok | redirected | broken | suspect | not_applicable
    http_status: int | None
    redirect_chain: list[str]
    final_url: str | None
    response_ms: int
    severity: str  # high | medium | low | none
    detail: str
    content_type: str | None = None


@dataclass
class RunTelemetry:
    run_id: str
    portal: str
    portal_type: str
    started_at: str
    finished_at: str | None = None
    datasets_checked: int = 0
    urls_checked: int = 0
    bytes_transferred: int = 0
    llm_tokens: int = 0
    est_cost_usd: float = 0.0
    wall_clock_s: float = 0.0
