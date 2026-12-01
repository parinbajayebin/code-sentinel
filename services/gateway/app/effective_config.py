from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from cs_contracts import (
    ALL_AGENTS,
    AgentKind,
    AgentMode,
    AgentModeSource,
    AgentSetting,
    RepositoryConfig,
    RepositoryConfigUpdate,
    ReviewDefaults,
    ReviewDefaultsUpdate,
    ThresholdSource,
)

PLATFORM_DEFAULT_CONFIDENCE_THRESHOLD = 0.8
PLATFORM_AGENT_MODES: dict[AgentKind, AgentMode] = {
    AgentKind.SECURITY: AgentMode.BLOCK,
    AgentKind.STYLE: AgentMode.COMMENT,
    AgentKind.PERFORMANCE: AgentMode.COMMENT,
    AgentKind.LOGIC: AgentMode.COMMENT,
    AgentKind.DOCUMENTATION: AgentMode.COMMENT,
}
DEFAULT_AGENT_TIMEOUT_MS = 20_000


@dataclass
class RepositorySettingsInput:
    confidence_threshold_override: float | None = None
    agent_timeout_ms: int = DEFAULT_AGENT_TIMEOUT_MS
    auto_fix_style: bool = True
    post_inline_comments: bool = True
    review_branches: list[str] = field(default_factory=list)


@dataclass
class OrganizationDefaultsInput:
    threshold: float | None = None
    modes: dict[AgentKind, AgentMode] = field(default_factory=dict)


@dataclass
class RepositoryConfigInputs:
    repository_id: UUID
    organization_id: UUID
    full_name: str
    default_branch: str
    review_enabled: bool
    use_org_defaults: bool
    settings: RepositorySettingsInput | None
    repository_modes: dict[AgentKind, AgentMode]
    organization: OrganizationDefaultsInput
    updated_at: datetime | None = None
    updated_by: str | None = None


@dataclass(frozen=True)
class EffectiveRepositoryConfig:
    agent_modes: dict[AgentKind, AgentMode]
    enabled_agents: list[AgentKind]
    blocking_agents: list[AgentKind]
    review_branches: list[str]
    confidence_threshold: float
    threshold_source: ThresholdSource
    agent_timeout_ms: int
    auto_fix_style: bool
    post_inline_comments: bool


def resolve_agent_settings(
    *,
    use_org_defaults: bool,
    repository_modes: dict[AgentKind, AgentMode],
    organization: OrganizationDefaultsInput,
) -> list[AgentSetting]:
    own = organization.modes if use_org_defaults else repository_modes
    source = AgentModeSource.ORGANIZATION_DEFAULT if use_org_defaults else AgentModeSource.REPOSITORY
    out: list[AgentSetting] = []
    for agent in ALL_AGENTS:
        mode = own.get(agent)
        if mode is not None:
            out.append(AgentSetting(agent=agent, mode=mode, source=source))
        else:
            out.append(
                AgentSetting(
                    agent=agent,
                    mode=PLATFORM_AGENT_MODES[agent],
                    source=AgentModeSource.PLATFORM_DEFAULT,
                )
            )
    return out


def resolve_effective_config(inputs: RepositoryConfigInputs) -> EffectiveRepositoryConfig:
    settings_list = resolve_agent_settings(
        use_org_defaults=inputs.use_org_defaults,
        repository_modes=inputs.repository_modes,
        organization=inputs.organization,
    )
    modes = {s.agent: AgentMode(s.mode) for s in settings_list}
    enabled = [s.agent for s in settings_list if AgentMode(s.mode) != AgentMode.OFF]
    blocking = [s.agent for s in settings_list if AgentMode(s.mode) == AgentMode.BLOCK]
    patterns = list(inputs.settings.review_branches) if inputs.settings else []
    branches = patterns if patterns else [inputs.default_branch]

    override = inputs.settings.confidence_threshold_override if inputs.settings else None
    if override is not None:
        threshold, t_source = override, ThresholdSource.REPOSITORY_OVERRIDE
    elif inputs.organization.threshold is not None:
        threshold, t_source = inputs.organization.threshold, ThresholdSource.ORGANIZATION_DEFAULT
    else:
        threshold, t_source = PLATFORM_DEFAULT_CONFIDENCE_THRESHOLD, ThresholdSource.PLATFORM_DEFAULT

    return EffectiveRepositoryConfig(
        agent_modes=modes,
        enabled_agents=enabled,
        blocking_agents=blocking,
        review_branches=branches,
        confidence_threshold=threshold,
        threshold_source=t_source,
        agent_timeout_ms=inputs.settings.agent_timeout_ms if inputs.settings else DEFAULT_AGENT_TIMEOUT_MS,
        auto_fix_style=inputs.settings.auto_fix_style if inputs.settings else True,
        post_inline_comments=inputs.settings.post_inline_comments if inputs.settings else True,
    )


def to_repository_config(inputs: RepositoryConfigInputs) -> RepositoryConfig:
    eff = resolve_effective_config(inputs)
    return RepositoryConfig(
        repository_id=inputs.repository_id,
        full_name=inputs.full_name,
        default_branch=inputs.default_branch,
        review_enabled=inputs.review_enabled,
        use_org_defaults=inputs.use_org_defaults,
        agents=resolve_agent_settings(
            use_org_defaults=inputs.use_org_defaults,
            repository_modes=inputs.repository_modes,
            organization=inputs.organization,
        ),
        review_branches=list(inputs.settings.review_branches) if inputs.settings else [],
        effective_review_branches=eff.review_branches,
        confidence_threshold_override=inputs.settings.confidence_threshold_override
        if inputs.settings
        else None,
        effective_confidence_threshold=eff.confidence_threshold,
        threshold_source=eff.threshold_source,
        agent_timeout_ms=eff.agent_timeout_ms,
        auto_fix_style=eff.auto_fix_style,
        post_inline_comments=eff.post_inline_comments,
        updated_at=inputs.updated_at,
        updated_by=inputs.updated_by,
    )


def to_review_defaults(organization_id: UUID, organization: OrganizationDefaultsInput) -> ReviewDefaults:
    return ReviewDefaults(
        organization_id=organization_id,
        agents=resolve_agent_settings(
            use_org_defaults=True,
            repository_modes={},
            organization=organization,
        ),
        confidence_threshold=(
            organization.threshold
            if organization.threshold is not None
            else PLATFORM_DEFAULT_CONFIDENCE_THRESHOLD
        ),
    )


def apply_repository_config_update(
    inputs: RepositoryConfigInputs, upd: RepositoryConfigUpdate
) -> RepositoryConfigInputs:
    modes = dict(inputs.repository_modes)
    for item in upd.agents or []:
        modes[AgentKind(item.agent)] = AgentMode(item.mode)
    base = inputs.settings or RepositorySettingsInput()
    fields_set = upd.model_fields_set
    next_settings = RepositorySettingsInput(
        confidence_threshold_override=(
            upd.confidence_threshold_override
            if "confidence_threshold_override" in fields_set
            else base.confidence_threshold_override
        ),
        agent_timeout_ms=upd.agent_timeout_ms if upd.agent_timeout_ms is not None else base.agent_timeout_ms,
        auto_fix_style=upd.auto_fix_style if upd.auto_fix_style is not None else base.auto_fix_style,
        post_inline_comments=(
            upd.post_inline_comments if upd.post_inline_comments is not None else base.post_inline_comments
        ),
        review_branches=list(upd.review_branches)
        if upd.review_branches is not None
        else list(base.review_branches),
    )
    return RepositoryConfigInputs(
        repository_id=inputs.repository_id,
        organization_id=inputs.organization_id,
        full_name=inputs.full_name,
        default_branch=inputs.default_branch,
        review_enabled=upd.review_enabled if upd.review_enabled is not None else inputs.review_enabled,
        use_org_defaults=upd.use_org_defaults
        if upd.use_org_defaults is not None
        else inputs.use_org_defaults,
        settings=next_settings,
        repository_modes=modes,
        organization=inputs.organization,
        updated_at=inputs.updated_at,
        updated_by=inputs.updated_by,
    )


def apply_review_defaults_update(
    organization: OrganizationDefaultsInput, upd: ReviewDefaultsUpdate
) -> OrganizationDefaultsInput:
    modes = dict(organization.modes)
    for item in upd.agents or []:
        modes[AgentKind(item.agent)] = AgentMode(item.mode)
    return OrganizationDefaultsInput(
        threshold=upd.confidence_threshold
        if upd.confidence_threshold is not None
        else organization.threshold,
        modes=modes,
    )
