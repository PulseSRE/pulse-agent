"""Startup configuration with Pydantic v2 Settings."""

from __future__ import annotations

import logging
import os

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("pulse_agent")


# --- Nested sub-models ---


# The model Pulse runs, and the one its live eval gates test: they must stay
# the same, or the gates check a model users never get. Moved from
# claude-sonnet-5 on 2026-11-30 for cost. Haiku met the baselines measured
# on Sonnet, so they were kept (TESTING.md "Live model credentials").
DEFAULT_MODEL = "claude-haiku-5-5"


class AgentConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    model: str = DEFAULT_MODEL
    max_tokens: int = 16000
    harness: bool = True
    memory: bool = True
    prompt_experiment: str = ""
    dev_user: str = ""
    tool_timeout: int = 30
    # Per-turn ceilings for the agent loop (0 = off). The loop always enforced
    # its iteration cap; these make the token and wall-clock limits reachable.
    loop_max_input_tokens: int = 0
    loop_max_seconds: float = 0.0
    cb_threshold: int = 3
    cb_timeout: float = 60.0
    token_forwarding: bool = True
    # Silences (sre_agent/silences.py): the most firing alerts one may hide, and
    # the largest share of them once it hides at least silence_fraction_min_alerts.
    silence_max_hidden_alerts: int = 10
    silence_max_hidden_fraction: float = 0.25
    silence_fraction_min_alerts: int = 3
    # Harness-level deny policy (sre_agent/policy.py): rules that hold
    # regardless of which model is configured or what a chat approver clicks.
    protected_namespaces: str = "production,openshift-*,kube-system"
    allow_node_ops: bool = False
    # Grammar-constrained (strict) inputs for write tools. Off until verified
    # against the configured provider: an API that rejects a strict schema
    # fails every turn that offers a write tool.
    strict_write_tools: bool = False
    # Render service (pulse-ui render/) the view designer uses to see a draft
    # dashboard before saving it. Empty disables preview_dashboard.
    render_url: str = ""
    render_token: str = ""


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    url: str = ""
    pool_min: int = 2
    pool_max: int = 20


class MonitorConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    scan_interval: int = 60
    crashloop_threshold: int = 3
    max_daily_investigations: int = 20
    investigations_max_per_scan: int = 2
    # A proactive investigation is one uninterrupted Claude call that triages
    # AND diagnoses a finding (tool calls + reasoning). Plan-based investigations
    # break that same work into phases and give the *shortest* single phase
    # (triage alone, in every sre_agent/plan_templates/*.yaml) 120s — this path
    # does triage and diagnosis in one shot, so it needs at least that much.
    investigation_timeout: int = 120
    investigation_cooldown: int = 300
    autofix_enabled: bool = True
    # How long a proposed fix waits for a human before it is abandoned. This was
    # hardcoded to 120s, which is a fine window for someone already looking at a
    # confirmation dialog and a poor one for a background monitor that proposes
    # fixes unprompted: 281 of the first 368 actions on the dev cluster ended as
    # "Rejected by user or approval timed out" without anyone rejecting anything.
    approval_timeout: int = 900
    security_followup: bool = False
    noise_threshold: float = 0.7
    max_trust_level: int = 2
    # Route auto-fix execution through the durable IncidentWorkflow instead of
    # running it inline. Off by default: this changes what the monitor does on
    # a live cluster, and it requires PULSE_AGENT_TEMPORAL_HOST — with neither
    # set, or Temporal unreachable, the inline path runs exactly as before.
    durable_autofix: bool = False
    investigation_categories: str = "crashloop,workloads,nodes,alerts,cert_expiry,scheduling,oom,image_pull,operators,daemonsets,hpa,stuck,hot_loop,control_plane"
    max_concurrent_investigations: int = 3
    # Investigations people ask for (POST /inbox/{id}/investigate) have their
    # own daily allowance, so clicks cannot spend the budget the monitor keeps
    # for critical findings, and a per-person share of it.
    max_daily_requested_investigations: int = 20
    max_daily_requested_investigations_per_user: int = 10
    # How long a "verified" verdict is held answerable for. A fix whose finding
    # returns with the same correlation key inside this window is downgraded to
    # verified_then_recurred — the verdict was true on the scan that issued it
    # and wrong about the condition. 0 disables recurrence detection.
    recurrence_window: int = 1800
    # Per-target circuit breaker for auto-fix (monitor/fix_breaker.py). After
    # this many fixes on the same resource and category inside the window did
    # not make the condition go away, auto-fix stops for that target and one
    # inbox item asks a person. Independent of fix_learning's statistics.
    fix_breaker_max_attempts: int = 3
    fix_breaker_window: int = 86400
    # The lowest auto-fix confidence that may act without asking at trust 3+.
    # Below it the fix is proposed for approval instead of executed.
    autofix_min_confidence: float = 0.6


class RoutingConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    multi_skill: bool = True
    multi_skill_threshold: float = 0.15
    multi_skill_max: int = 2
    chain_hints: bool = True
    chain_min_probability: float = 0.6
    chain_min_frequency: int = 3
    temporal_cache_ttl: int = 60


class ServerConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    host: str = "0.0.0.0"
    port: int = 8080
    socket: str = ""
    ws_token: str = ""
    webhook_url: str = ""
    webhook_secret: str = ""
    max_conversation_messages: int = 50
    max_agent_sessions: int = 20
    max_monitor_clients: int = 50
    user_skills_dir: str = "/tmp/pulse_agent/skills"
    user_plans_dir: str = "/tmp/pulse_agent/plan_templates"
    user_evals_dir: str = "/tmp/pulse_agent/evals"
    log_format: str = "json"
    log_level: str = "INFO"
    trusted_registries: str = (
        "registry.redhat.io,registry.access.redhat.com,quay.io,image-registry.openshift-image-registry.svc"
    )
    # Comma-separated usernames permitted to mutate skills. Skills are the
    # system prompt, so this is the most powerful thing the API exposes.
    # Empty means "any authenticated user", which is the pre-existing
    # behaviour — narrowing it by default would lock existing deployments out
    # of their own skill editor on upgrade. Set it in production.
    admin_users: str = ""


class PrometheusConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    thanos_url: str = ""
    acm_thanos_url: str = ""
    acm_thanos_enabled: bool | None = None
    insecure: bool = False
    # Alertmanager v2 API for silences (sre_agent/alertmanager.py); empty
    # means alertmanager-main in openshift-monitoring.
    alertmanager_url: str = ""


class TemporalConfig(BaseModel):
    """Durable plan execution via Temporal (sre_agent/temporal/).

    Disabled unless ``host`` is set — the in-process plan engine remains the
    default and the only path the monitor uses. An empty host means no worker
    starts and the run endpoints answer 503 with the reason.
    """

    model_config = ConfigDict(frozen=True)
    host: str = ""  # e.g. "temporal-frontend.temporal.svc:7233"; empty disables
    namespace: str = "default"
    task_queue: str = "pulse-plans"
    # How long an approval_required phase waits for a human before it degrades
    # to needs_escalation — the same outcome the in-process engine records
    # immediately. Durability is what makes a long wait affordable at all.
    approval_timeout: int = 86400


class SlackConfig(BaseModel):
    """Pulse in Slack (docs/SLACK.md). Chat is off unless ``enabled``.

    Credentials are ``SecretStr`` so a settings dump or a log of this model
    never prints them.
    """

    model_config = ConfigDict(frozen=True)
    enabled: bool = False
    bot_token: SecretStr = SecretStr("")
    app_token: SecretStr = SecretStr("")
    # Channel IDs that may be answered (on a mention). Empty: direct messages only.
    allowed_channels: str = ""
    # Incoming webhook for monitor notifications; independent of ``enabled``.
    webhook_url: SecretStr = SecretStr("")
    pulse_url: str = ""
    auth_url: str = ""
    auth_port: int = 8081
    auth_mode: str = "oauth"  # "oauth" (built-in OAuth server) or "oidc" (external OIDC)
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    oidc_issuer: str = ""
    token_key: SecretStr = SecretStr("")
    # CA bundle for the login endpoints (the OAuth server's Route or the
    # identity provider), when the system trust store does not cover them.
    ca_bundle: str = ""

    def allowed_channel_ids(self) -> frozenset[str]:
        return frozenset(c.strip() for c in self.allowed_channels.split(",") if c.strip())


# --- Main settings class ---


class PulseAgentSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PULSE_AGENT_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    # Nested sub-models (new canonical access path)
    agent: AgentConfig = AgentConfig()
    database: DatabaseConfig = DatabaseConfig()
    monitor: MonitorConfig = MonitorConfig()
    routing: RoutingConfig = RoutingConfig()
    server: ServerConfig = ServerConfig()
    prometheus: PrometheusConfig = PrometheusConfig()
    temporal: TemporalConfig = TemporalConfig()
    slack: SlackConfig = SlackConfig()

    # --- Flat fields (env-var backed, synced to nested in model_post_init) ---

    # Agent
    model: str = DEFAULT_MODEL
    max_tokens: int = 16000
    harness: bool = True
    memory: bool = True
    prompt_experiment: str = ""
    dev_user: str = ""
    cb_threshold: int = 3
    cb_timeout: float = 60.0
    loop_max_input_tokens: int = 0
    loop_max_seconds: float = 0.0
    tool_timeout: int = 30
    token_forwarding: bool = True
    # Silences (sre_agent/silences.py): the most firing alerts one may hide, and
    # the largest share of them once it hides at least silence_fraction_min_alerts.
    silence_max_hidden_alerts: int = 10
    silence_max_hidden_fraction: float = 0.25
    silence_fraction_min_alerts: int = 3
    protected_namespaces: str = "production,openshift-*,kube-system"
    allow_node_ops: bool = False
    strict_write_tools: bool = False
    render_url: str = ""
    render_token: str = ""

    # Database
    database_url: str = ""
    db_pool_min: int = 2
    db_pool_max: int = 20

    # Monitor
    scan_interval: int = 60
    crashloop_threshold: int = 3
    max_daily_investigations: int = 20
    investigations_max_per_scan: int = 2
    investigation_timeout: int = 120
    investigation_cooldown: int = 300
    autofix_enabled: bool = True
    # Flat twin of MonitorConfig.approval_timeout. Without this field AND the
    # entry in model_post_init below, PULSE_AGENT_APPROVAL_TIMEOUT is silently
    # ignored — the nested default always wins, which is exactly what happened
    # when the knob first shipped.
    approval_timeout: int = 900
    security_followup: bool = False
    noise_threshold: float = 0.7
    # The operator has always injected PULSE_AGENT_TRUST_LEVEL (from the CR's
    # spec.agent.trustLevel) while this field only answered to
    # PULSE_AGENT_MAX_TRUST_LEVEL — so the CR knob was silently ignored on
    # every deployment and only the default of 2 ever applied. Both names are
    # accepted now; MAX_TRUST_LEVEL wins when both are set.
    max_trust_level: int = Field(
        default=2,
        validation_alias=AliasChoices("PULSE_AGENT_MAX_TRUST_LEVEL", "PULSE_AGENT_TRUST_LEVEL"),
    )
    durable_autofix: bool = False
    investigation_categories: str = "crashloop,workloads,nodes,alerts,cert_expiry,scheduling,oom,image_pull,operators,daemonsets,hpa,stuck,hot_loop,control_plane"
    max_concurrent_investigations: int = 3
    max_daily_requested_investigations: int = 20
    max_daily_requested_investigations_per_user: int = 10
    recurrence_window: int = 1800
    fix_breaker_max_attempts: int = Field(default=3, ge=1)
    fix_breaker_window: int = Field(default=86400, ge=60)
    autofix_min_confidence: float = Field(default=0.6, ge=0.0, le=1.0)

    # Routing
    multi_skill: bool = True
    multi_skill_threshold: float = 0.15
    multi_skill_max: int = 2
    chain_hints: bool = True
    chain_min_probability: float = 0.6
    chain_min_frequency: int = 3
    temporal_cache_ttl: int = 60

    # Server
    host: str = "0.0.0.0"
    port: int = 8080
    socket: str = ""
    ws_token: str = ""
    webhook_url: str = ""
    webhook_secret: str = ""
    max_conversation_messages: int = 50
    max_agent_sessions: int = 20
    max_monitor_clients: int = 50
    admin_users: str = ""
    user_skills_dir: str = "/tmp/pulse_agent/skills"
    user_plans_dir: str = "/tmp/pulse_agent/plan_templates"
    user_evals_dir: str = "/tmp/pulse_agent/evals"
    log_format: str = "json"
    log_level: str = "INFO"
    trusted_registries: str = (
        "registry.redhat.io,registry.access.redhat.com,quay.io,image-registry.openshift-image-registry.svc"
    )

    # Slack (docs/SLACK.md)
    slack_enabled: bool = False
    slack_bot_token: SecretStr = SecretStr("")
    slack_app_token: SecretStr = SecretStr("")
    slack_allowed_channels: str = ""
    slack_webhook_url: SecretStr = SecretStr("")
    slack_pulse_url: str = ""
    slack_auth_url: str = ""
    slack_auth_port: int = 8081
    slack_auth_mode: str = "oauth"
    slack_client_id: str = ""
    slack_client_secret: SecretStr = SecretStr("")
    slack_oidc_issuer: str = ""
    slack_token_key: SecretStr = SecretStr("")
    slack_ca_bundle: str = ""

    # Cost budget
    cost_budget_usd: float = 0.0
    cost_budget_warning_pct: int = 80

    # Prometheus
    thanos_url: str = ""
    acm_thanos_url: str = ""
    acm_thanos_enabled: bool | None = None
    prometheus_insecure: bool = False
    alertmanager_url: str = ""

    # Temporal
    temporal_host: str = ""
    temporal_namespace: str = "default"
    temporal_task_queue: str = "pulse-plans"
    temporal_approval_timeout: int = 86400

    def model_post_init(self, __context: object) -> None:
        """Sync flat env-parsed fields into nested sub-models."""
        self.agent = AgentConfig(
            model=self.model,
            max_tokens=self.max_tokens,
            harness=self.harness,
            memory=self.memory,
            prompt_experiment=self.prompt_experiment,
            dev_user=self.dev_user,
            tool_timeout=self.tool_timeout,
            loop_max_input_tokens=self.loop_max_input_tokens,
            loop_max_seconds=self.loop_max_seconds,
            cb_threshold=self.cb_threshold,
            cb_timeout=self.cb_timeout,
            token_forwarding=self.token_forwarding,
            silence_max_hidden_alerts=self.silence_max_hidden_alerts,
            silence_max_hidden_fraction=self.silence_max_hidden_fraction,
            silence_fraction_min_alerts=self.silence_fraction_min_alerts,
            protected_namespaces=self.protected_namespaces,
            allow_node_ops=self.allow_node_ops,
            strict_write_tools=self.strict_write_tools,
            render_url=self.render_url,
            render_token=self.render_token,
        )
        self.database = DatabaseConfig(
            url=self.database_url,
            pool_min=self.db_pool_min,
            pool_max=self.db_pool_max,
        )
        self.monitor = MonitorConfig(
            scan_interval=self.scan_interval,
            crashloop_threshold=self.crashloop_threshold,
            max_daily_investigations=self.max_daily_investigations,
            investigations_max_per_scan=self.investigations_max_per_scan,
            investigation_timeout=self.investigation_timeout,
            investigation_cooldown=self.investigation_cooldown,
            autofix_enabled=self.autofix_enabled,
            approval_timeout=self.approval_timeout,
            security_followup=self.security_followup,
            noise_threshold=self.noise_threshold,
            max_trust_level=self.max_trust_level,
            durable_autofix=self.durable_autofix,
            investigation_categories=self.investigation_categories,
            max_concurrent_investigations=self.max_concurrent_investigations,
            max_daily_requested_investigations=self.max_daily_requested_investigations,
            max_daily_requested_investigations_per_user=self.max_daily_requested_investigations_per_user,
            recurrence_window=self.recurrence_window,
            fix_breaker_max_attempts=self.fix_breaker_max_attempts,
            fix_breaker_window=self.fix_breaker_window,
            autofix_min_confidence=self.autofix_min_confidence,
        )
        self.routing = RoutingConfig(
            multi_skill=self.multi_skill,
            multi_skill_threshold=self.multi_skill_threshold,
            multi_skill_max=self.multi_skill_max,
            chain_hints=self.chain_hints,
            chain_min_probability=self.chain_min_probability,
            chain_min_frequency=self.chain_min_frequency,
            temporal_cache_ttl=self.temporal_cache_ttl,
        )
        self.server = ServerConfig(
            host=self.host,
            port=self.port,
            socket=self.socket,
            ws_token=self.ws_token,
            webhook_url=self.webhook_url,
            webhook_secret=self.webhook_secret,
            max_conversation_messages=self.max_conversation_messages,
            max_agent_sessions=self.max_agent_sessions,
            max_monitor_clients=self.max_monitor_clients,
            user_skills_dir=self.user_skills_dir,
            user_plans_dir=self.user_plans_dir,
            user_evals_dir=self.user_evals_dir,
            log_format=self.log_format,
            log_level=self.log_level,
            trusted_registries=self.trusted_registries,
            admin_users=self.admin_users,
        )
        self.prometheus = PrometheusConfig(
            thanos_url=self.thanos_url,
            acm_thanos_url=self.acm_thanos_url,
            acm_thanos_enabled=self.acm_thanos_enabled,
            insecure=self.prometheus_insecure,
            alertmanager_url=self.alertmanager_url,
        )
        self.temporal = TemporalConfig(
            host=self.temporal_host,
            namespace=self.temporal_namespace,
            task_queue=self.temporal_task_queue,
            approval_timeout=self.temporal_approval_timeout,
        )
        self.slack = SlackConfig(
            enabled=self.slack_enabled,
            bot_token=self.slack_bot_token,
            app_token=self.slack_app_token,
            allowed_channels=self.slack_allowed_channels,
            webhook_url=self.slack_webhook_url,
            pulse_url=self.slack_pulse_url,
            auth_url=self.slack_auth_url,
            auth_port=self.slack_auth_port,
            auth_mode=self.slack_auth_mode,
            client_id=self.slack_client_id,
            client_secret=self.slack_client_secret,
            oidc_issuer=self.slack_oidc_issuer,
            token_key=self.slack_token_key,
            ca_bundle=self.slack_ca_bundle,
        )

    def get_trusted_registries(self) -> list[str]:
        return [s.strip() for s in self.trusted_registries.split(",") if s.strip()]

    def get_protected_namespaces(self) -> list[str]:
        return [s.strip() for s in self.protected_namespaces.split(",") if s.strip()]

    @field_validator("model")
    @classmethod
    def model_must_be_claude(cls, v: str) -> str:
        if not v.startswith("claude"):
            raise ValueError(f"Model '{v}' doesn't look like a Claude model")
        return v

    @field_validator("cb_timeout")
    @classmethod
    def cb_timeout_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("cb_timeout must be > 0")
        return v

    @field_validator("slack_auth_mode")
    @classmethod
    def slack_auth_mode_known(cls, v: str) -> str:
        if v not in ("oauth", "oidc"):
            raise ValueError("slack_auth_mode must be 'oauth' or 'oidc'")
        return v

    @field_validator("tool_timeout")
    @classmethod
    def tool_timeout_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("tool_timeout must be > 0")
        return v


# Singleton
_settings: PulseAgentSettings | None = None


def get_settings() -> PulseAgentSettings:
    global _settings
    if _settings is None:
        _settings = PulseAgentSettings()
    return _settings


def _reset_settings() -> None:
    """Reset the singleton — for testing only."""
    global _settings
    _settings = None


def validate_config() -> None:
    """Validate config on startup. Raises SystemExit on error."""
    try:
        _reset_settings()
        get_settings()

        # Check AI backend (these are Claude SDK env vars, not PULSE_AGENT_ prefixed)
        has_key = bool(os.getenv("ANTHROPIC_API_KEY"))
        has_vertex = bool(os.getenv("ANTHROPIC_VERTEX_PROJECT_ID"))
        if not has_key and not has_vertex:
            logger.critical("Config error: Must set ANTHROPIC_API_KEY or ANTHROPIC_VERTEX_PROJECT_ID")
            raise SystemExit(1)

    except SystemExit:
        raise
    except Exception as e:
        logger.critical("Config error: %s", e)
        raise SystemExit(1)


def configured_model() -> str:
    """The model Pulse is configured to run (`PULSE_AGENT_MODEL`), else the default.

    For the small side calls (tool prediction, skill routing, synthesis), which
    hard-coded a model id and so ignored the setting.
    """
    try:
        return get_settings().agent.model or DEFAULT_MODEL
    except Exception:
        return DEFAULT_MODEL
