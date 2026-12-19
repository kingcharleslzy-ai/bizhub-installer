"""Application configuration — reads from environment variables."""

from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from backend.modules.trade_core.public import BUSINESS_TIMEZONE
from backend.kernel.runtime.site_config import get_site_config

# Defaults below that are paths inside the deployment are relative; they are
# joined to ``deploy_root`` (or ``frontend_root``) when that is set, so the
# directories are named once, in the site configuration.
_DEPLOY_ROOT_PATH_FIELDS = (
    "business_agent_model_request_auth_pool_status_path",
    "wecom_archive_callback_wake_path",
    "clawbot_credentials_path",
    "clawbot_push_state_path",
    "ai_patrol_push_state_path",
    "runtime_cache_root",
    "worktool_bridge_token_file",
    "wecom_supervisor_archive_qa_state_path",
    "live_media_manifest_path",
    "live_media_cache_root",
    "live_media_coscmd_path",
    "deploy_maintenance_lock_path",
    "duty_board_socket_path",
    "cloud_duty_status_path",
)
_FRONTEND_ROOT_PATH_FIELDS: tuple[str, ...] = ()


class _SiteConfigSource(PydanticBaseSettingsSource):
    """common_site_config.json overridden by the profile's site_config.json."""

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        profile = self.current_state.get("BIZHUB_RUNTIME_PROFILE_ID", self.current_state.get("runtime_profile_id", ""))
        values = get_site_config(profile)
        # Keys are field names; validation reads each field by its alias.
        result: dict[str, Any] = {}
        for name, value in values.items():
            field = self.settings_cls.model_fields.get(name)
            if field is not None:
                alias = field.validation_alias
                result[alias if isinstance(alias, str) else name] = value
        return result


def _default_cliproxy_bin() -> str:
    candidate = Path.home() / "cliproxyapi" / "current" / "cli-proxy-api.exe"
    return str(candidate)


def _normalize_bool_env(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        lowered = stripped.lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        return stripped
    return value


class Settings(BaseSettings):
    # An unconfigured process must never silently become a live process.  Live
    # deployments opt in with APP_MODE=live and are validated below.
    app_mode: str = "development"
    @property
    def generic_runtime(self) -> bool:
        return not self.runtime_profile_id or self.runtime_profile_id.split("-")[0] == "generic"

    runtime_profile_id: str = Field(default="", validation_alias="BIZHUB_RUNTIME_PROFILE_ID")
    # Where this deployment lives (site configuration; see backend/kernel/runtime/site_config.py).
    deploy_root: str = Field(default="", validation_alias="BIZHUB_DEPLOY_ROOT")
    frontend_root: str = Field(default="", validation_alias="BIZHUB_FRONTEND_ROOT")
    public_site_url: str = Field(default="", validation_alias="BIZHUB_PUBLIC_SITE_URL")
    # How people see the live target (site config live_target_label); the machine itself is only the SSH role.
    live_target_label: str = Field(default="", validation_alias="BIZHUB_LIVE_TARGET_LABEL")
    app_title: str = Field(default="BizHub 运营数据整合底座", validation_alias="BIZHUB_APP_TITLE")
    app_description: str = Field(default="运营数据整合平台", validation_alias="BIZHUB_APP_DESCRIPTION")
    business_year_scope: int | None = Field(default=None, validation_alias="BIZHUB_BUSINESS_YEAR_SCOPE")
    business_timezone: Literal["Asia/Shanghai"] = Field(default=BUSINESS_TIMEZONE, validation_alias="BIZHUB_BUSINESS_TIMEZONE")
    # 冷页面持久快照（总览/消息摘要/工作队列）超过这个秒数还没被后台刷新就标 stale。
    dashboard_snapshot_stale_seconds: int = Field(default=600, validation_alias="BIZHUB_DASHBOARD_SNAPSHOT_STALE_SECONDS")
    # 后台快照循环检查按表写入标记的间隔（读的表变了才重算；只读一张小表）。
    dashboard_snapshot_poll_seconds: int = Field(default=3, validation_alias="BIZHUB_DASHBOARD_SNAPSHOT_POLL_SECONDS")
    # 值班台一件事办了这么多小时还开着（没问你、没交开发），待办清单就把它列进“异常”。
    duty_board_stuck_hours: float = Field(default=2, validation_alias="BIZHUB_DUTY_BOARD_STUCK_HOURS")

    # AI
    agent_team_readers: list[dict[str, str]] = Field(default_factory=list)
    # 副本回放排队的根目录（scripts/replay_queue.py 的 --root）：系统问题巡检看排队卡住；这台机器上没有就不看。
    replay_queue_root: str = "/home/ubuntu/bizhub-replay"
    deepseek_api_key: str = Field(default="", validation_alias="DEEPSEEK_API_KEY")
    deepseek_base_url: str = ""
    dashscope_api_key: str = Field(default="", validation_alias="DASHSCOPE_API_KEY")
    dashscope_base_url: str = ""
    tavily_search_url: str = Field(default="", validation_alias="TAVILY_SEARCH_URL")
    tavily_extract_url: str = Field(default="", validation_alias="TAVILY_EXTRACT_URL")
    open_meteo_forecast_url: str = Field(default="", validation_alias="OPEN_METEO_FORECAST_URL")
    # 型号只记这一处：读单三群、邮件、采购发票、总监、值班台都按角色读，
    # 换代只改 agent_model 的默认值；线上不再逐个 Agent 覆盖。
    agent_model: str = Field(default="gpt-6.2-sol", validation_alias="BIZHUB_AGENT_MODEL")
    # 看图（CLIProxy 盲读/回退）；不填跟主模型。
    agent_visual_model: str | None = Field(default=None, validation_alias="BIZHUB_AGENT_VISUAL_MODEL")
    business_agent_wechat_visual_provider: str = Field(
        default="cliproxy",
        validation_alias="BIZHUB_BUSINESS_AGENT_WECHAT_VISUAL_PROVIDER",
    )
    business_agent_wechat_visual_model: str = Field(
        default="k3.1-pro",
        validation_alias="BIZHUB_BUSINESS_AGENT_WECHAT_VISUAL_MODEL",
    )
    business_agent_wechat_visual_fallback_enabled: bool = Field(
        default=True,
        validation_alias=(
            "BIZHUB_BUSINESS_AGENT_WECHAT_VISUAL_FALLBACK_ENABLED"
        ),
    )
    kimi_code_api_key: str = Field(
        default="",
        validation_alias="KIMI_CODE_API_KEY",
    )
    kimi_code_base_url: str = Field(
        default="",
        validation_alias="KIMI_CODE_BASE_URL",
    )
    business_agent_semantic_reasoning_effort: str = Field(
        default="medium",
        validation_alias="BIZHUB_BUSINESS_AGENT_SEMANTIC_REASONING_EFFORT",
    )
    business_agent_semantic_request_timeout_seconds: int = Field(
        default=360,
        validation_alias="BIZHUB_BUSINESS_AGENT_SEMANTIC_REQUEST_TIMEOUT_SECONDS",
    )
    business_agent_semantic_transport_max_attempts: int = Field(
        default=1,
        validation_alias="BIZHUB_BUSINESS_AGENT_SEMANTIC_TRANSPORT_MAX_ATTEMPTS",
    )
    growth_image_agent_backend: str = "cliproxyapi"
    growth_image_agent_image_detail: str = "high"
    growth_image_agent_cliproxy_base_url: str = ""
    growth_image_agent_cliproxy_api_key: str = Field(default="", validation_alias="GROWTH_IMAGE_AGENT_CLIPROXY_API_KEY")
    growth_image_agent_timeout_seconds: int = 600
    growth_image_agent_consumer_interval_seconds: int = 30
    growth_image_agent_queue_quiet_seconds: int = 180
    processing_chain_agent_backend: str = "cliproxyapi"
    processing_chain_agent_image_detail: str = "high"
    processing_chain_agent_cliproxy_base_url: str = ""
    processing_chain_agent_cliproxy_api_key: str = Field(default="", validation_alias="PROCESSING_CHAIN_AGENT_CLIPROXY_API_KEY")
    processing_chain_agent_timeout_seconds: int = 600
    processing_chain_agent_consumer_interval_seconds: int = 30
    processing_chain_agent_queue_quiet_seconds: int = 180
    supervisor_agent_reasoning_effort: str = "high"
    supervisor_final_answer_provider: str = Field(
        default="cliproxyapi",
        validation_alias="BIZHUB_SUPERVISOR_FINAL_ANSWER_PROVIDER",
    )
    supervisor_tool_planner_provider: str = Field(
        default="cliproxyapi",
        validation_alias="BIZHUB_SUPERVISOR_TOOL_PLANNER_PROVIDER",
    )
    supervisor_deepseek_model: str = Field(
        default="deepseek-v4-flash",
        validation_alias="BIZHUB_SUPERVISOR_DEEPSEEK_MODEL",
    )
    supervisor_deepseek_reasoning_effort: str = Field(
        default="low",
        validation_alias="BIZHUB_SUPERVISOR_DEEPSEEK_REASONING_EFFORT",
    )
    supervisor_deepseek_fallback_enabled: bool = Field(
        default=True,
        validation_alias="BIZHUB_SUPERVISOR_DEEPSEEK_FALLBACK_ENABLED",
    )
    # 按量付费模型做备用时每天花费上限（美元），所有者 12-08 原话“每天 5 美元 是我的原话”；单价按 OpenAI 官方 GPT-6.2 Sol 标价
    # （每百万字输入 2 美元、输出 10 美元），官方调价时改这里的环境变量，不改代码。
    agent_per_use_fallback_daily_cap_usd: float = Field(
        default=5.0, ge=0, validation_alias="BIZHUB_AGENT_PER_USE_FALLBACK_DAILY_CAP_USD")
    # 上面 5 美元里划给本机值班台的份额：值班台是 Mac 上的 Codex，直连 OpenAI、花费正式机记不到，所以它在本机单独记、
    # 到份额就停（backend/modules/platform/agent_runtime/duty_desk_codex.py）；正式机这边只用剩下的。为什么：所有者 12-08“所有用 gpt 模型的地方
    # 都可以用备用 key 作为后备”，又定了每天 5 美元，分份额不用另开报账口子也守住总数。
    agent_per_use_duty_desk_share_usd: float = Field(
        default=1.0, ge=0, validation_alias="BIZHUB_AGENT_PER_USE_DUTY_DESK_SHARE_USD")
    agent_per_use_input_usd_per_million: float = Field(
        default=2.0, ge=0, validation_alias="BIZHUB_AGENT_PER_USE_INPUT_USD_PER_MILLION")
    agent_per_use_output_usd_per_million: float = Field(
        default=10.0, ge=0, validation_alias="BIZHUB_AGENT_PER_USE_OUTPUT_USD_PER_MILLION")
    supervisor_cliproxy_bin: str = _default_cliproxy_bin()
    supervisor_cliproxy_base_url: str = ""
    supervisor_cliproxy_api_key: str = Field(default="", validation_alias="SUPERVISOR_CLIPROXY_API_KEY")
    supervisor_cliproxy_connect_timeout_seconds: int = 5
    supervisor_cliproxy_release_url: str = ""
    director_dock_enabled: bool = Field(default=False, validation_alias="BIZHUB_DIRECTOR_DOCK_ENABLED")
    director_intent_timeout_seconds: float = Field(default=12.0, gt=0, le=30, validation_alias="BIZHUB_DIRECTOR_INTENT_TIMEOUT_SECONDS")
    director_voice_enabled: bool = Field(default=False, validation_alias="BIZHUB_DIRECTOR_VOICE_ENABLED")
    volcengine_asr_api_key: str = Field(default="", validation_alias="VOLCENGINE_ASR_API_KEY", repr=False)
    volcengine_asr_resource_id: str = Field(default="volc.seedasr.sauc.duration", validation_alias="VOLCENGINE_ASR_RESOURCE_ID")
    volcengine_asr_url: str = Field(default="wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async", validation_alias="VOLCENGINE_ASR_URL")
    volcengine_asr_enable_nonstream: bool = Field(default=True, validation_alias="VOLCENGINE_ASR_ENABLE_NONSTREAM")
    director_voice_max_seconds: int = 30
    director_voice_final_timeout_seconds: float = 5.0
    dashboard_director_brief_enabled: bool = Field(default=True, validation_alias="BIZHUB_DASHBOARD_DIRECTOR_BRIEF_ENABLED")
    dashboard_director_brief_interval_seconds: int = Field(default=1800, validation_alias="BIZHUB_DASHBOARD_DIRECTOR_BRIEF_INTERVAL_SECONDS")
    dashboard_director_brief_refresh_interval_seconds: int = Field(default=120, validation_alias="BIZHUB_DASHBOARD_DIRECTOR_BRIEF_REFRESH_INTERVAL_SECONDS")
    dashboard_director_brief_timeout_seconds: int = Field(default=240, validation_alias="BIZHUB_DASHBOARD_DIRECTOR_BRIEF_TIMEOUT_SECONDS")
    # 简报；默认按设备间主备路由（有 DeepSeek 钥匙时默认 deepseek-v4-flash，备选主模型）。
    dashboard_director_brief_model: str | None = Field(default=None, validation_alias="BIZHUB_DASHBOARD_DIRECTOR_BRIEF_MODEL")
    dashboard_director_brief_reasoning_effort: str = Field(default="low", validation_alias="BIZHUB_DASHBOARD_DIRECTOR_BRIEF_REASONING_EFFORT")
    trade_ledger_agent_backend: str = "cliproxyapi"
    trade_ledger_agent_reasoning_effort: str = "high"
    trade_ledger_agent_image_detail: str = "high"
    trade_ledger_agent_cliproxy_base_url: str = ""
    trade_ledger_agent_cliproxy_api_key: str = Field(default="", validation_alias="TRADE_LEDGER_AGENT_CLIPROXY_API_KEY")
    trade_ledger_agent_timeout_seconds: int = 600
    trade_ledger_agent_consumer_interval_seconds: int = 30
    trade_ledger_agent_queue_quiet_seconds: int = 600
    group_agent_backoff_base_seconds: int = Field(default=60, validation_alias="BIZHUB_GROUP_AGENT_BACKOFF_BASE_SECONDS")
    group_agent_backoff_max_seconds: int = Field(default=900, validation_alias="BIZHUB_GROUP_AGENT_BACKOFF_MAX_SECONDS")
    group_agent_backoff_jitter_ratio: float = Field(
        default=1.0,
        validation_alias="BIZHUB_GROUP_AGENT_BACKOFF_JITTER_RATIO",
    )
    group_agent_heavy_lane_lock_path: str = Field(
        default="runtime/sol-heavy.lock",
        validation_alias="BIZHUB_GROUP_AGENT_HEAVY_LANE_LOCK_PATH",
    )
    business_agent_model_request_lock_path: str = Field(
        default="runtime/model-request.lock",
        validation_alias="BIZHUB_BUSINESS_AGENT_MODEL_REQUEST_LOCK_PATH",
    )
    business_agent_model_request_capacity: int = Field(
        default=3,
        ge=1,
        le=8,
        validation_alias="BIZHUB_BUSINESS_AGENT_MODEL_REQUEST_CAPACITY",
    )
    business_agent_kimi_request_capacity: int = Field(
        default=1,
        ge=1,
        le=8,
        validation_alias="BIZHUB_BUSINESS_AGENT_KIMI_REQUEST_CAPACITY",
    )
    business_agent_model_request_auth_pool_status_path: str = Field(
        default=(
            "state/us-cliproxy-auth-pool.json"
        ),
        validation_alias="BIZHUB_US_CLIPROXY_AUTH_POOL_STATUS_PATH",
    )
    group_agent_heavy_lane_poll_seconds: float = Field(
        default=0.5,
        validation_alias="BIZHUB_GROUP_AGENT_HEAVY_LANE_POLL_SECONDS",
    )
    group_agent_circuit_open_failures: int = Field(default=5, validation_alias="BIZHUB_GROUP_AGENT_CIRCUIT_OPEN_FAILURES")
    group_agent_model_alert_after_seconds: int = Field(
        default=1800,
        validation_alias="BIZHUB_GROUP_AGENT_MODEL_ALERT_AFTER_SECONDS",
    )

    wechat_groups: str = ""

    # Ops attention — the route alert/report links fall back to, and the
    # Resident AI scope derived from its leaf segment (a "/a/<leaf>" route
    # yields "<leaf>").  Deployments set this in .env; the neutral base
    # default is the site root with an empty scope.
    ops_attention_route: str = Field(default="/", validation_alias="BIZHUB_OPS_ATTENTION_ROUTE")

    # WeCom archive callback verification. Values are configured on Tencent Cloud only.
    wecom_archive_callback_token: str = Field(default="", validation_alias="WECOM_ARCHIVE_CALLBACK_TOKEN")
    wecom_archive_encoding_aes_key: str = Field(default="", validation_alias="WECOM_ARCHIVE_ENCODING_AES_KEY")
    wecom_archive_corp_id: str = Field(default="", validation_alias="WECOM_ARCHIVE_CORP_ID")
    wecom_archive_secret: str = Field(default="", validation_alias="WECOM_ARCHIVE_SECRET")
    wecom_archive_private_key_path: str = Field(default="", validation_alias="WECOM_ARCHIVE_PRIVATE_KEY_PATH")
    wecom_archive_sdk_lib_path: str = Field(default="", validation_alias="WECOM_ARCHIVE_SDK_LIB_PATH")
    wecom_archive_media_root: str = Field(default="./data/wecom_archive_media", validation_alias="WECOM_ARCHIVE_MEDIA_ROOT")
    wecom_archive_callback_wake_path: str = Field(
        default="state/wecom_archive_callback_wake.json",
        validation_alias="WECOM_ARCHIVE_CALLBACK_WAKE_PATH",
    )
    wecom_supervisor_bot_enabled: bool = Field(default=False, validation_alias="WECOM_SUPERVISOR_BOT_ENABLED")
    wecom_supervisor_bot_id: str = Field(default="", validation_alias="WECOM_SUPERVISOR_BOT_ID")
    wecom_supervisor_bot_secret: str = Field(default="", validation_alias="WECOM_SUPERVISOR_BOT_SECRET")
    wecom_supervisor_bot_home_chatid: str = Field(default="", validation_alias="WECOM_SUPERVISOR_BOT_HOME_CHATID")
    wecom_supervisor_bot_ws_url: str = Field(default="", validation_alias="WECOM_SUPERVISOR_BOT_WS_URL")
    wecom_supervisor_bot_reply_timeout_seconds: int = Field(default=240, validation_alias="WECOM_SUPERVISOR_BOT_REPLY_TIMEOUT_SECONDS")
    clawbot_credentials_path: str = Field(
        default="secrets/clawbot_accounts.json",
        validation_alias="CLAWBOT_CREDENTIALS_PATH",
    )
    clawbot_supervisor_recipients: str = Field(default="", validation_alias="CLAWBOT_SUPERVISOR_RECIPIENTS")
    clawbot_ilink_base_url: str = Field(default="", validation_alias="CLAWBOT_ILINK_BASE_URL")
    clawbot_ilink_cdn_base_url: str = Field(
        default="",
        validation_alias="CLAWBOT_ILINK_CDN_BASE_URL",
    )
    clawbot_ilink_bot_type: str = Field(default="3", validation_alias="CLAWBOT_ILINK_BOT_TYPE")
    clawbot_ilink_app_id: str = Field(default="bot", validation_alias="CLAWBOT_ILINK_APP_ID")
    clawbot_ilink_client_version: int = Field(default=131335, validation_alias="CLAWBOT_ILINK_CLIENT_VERSION")
    clawbot_ilink_channel_version: str = Field(default="2.1.7", validation_alias="CLAWBOT_ILINK_CHANNEL_VERSION")
    clawbot_reply_timeout_seconds: int = Field(default=240, validation_alias="CLAWBOT_SUPERVISOR_REPLY_TIMEOUT_SECONDS")
    clawbot_scheduled_briefs_enabled: bool = Field(default=False, validation_alias="CLAWBOT_SUPERVISOR_SCHEDULED_BRIEFS_ENABLED")
    clawbot_morning_brief_time: str = Field(default="08:30", validation_alias="CLAWBOT_SUPERVISOR_MORNING_BRIEF_TIME")
    clawbot_evening_brief_time: str = Field(default="18:00", validation_alias="CLAWBOT_SUPERVISOR_EVENING_BRIEF_TIME")
    clawbot_scheduled_brief_poll_seconds: int = Field(default=60, validation_alias="CLAWBOT_SUPERVISOR_BRIEF_POLL_SECONDS")
    clawbot_context_window_minutes: int = Field(default=1430, validation_alias="CLAWBOT_SUPERVISOR_CONTEXT_WINDOW_MINUTES")
    clawbot_push_state_path: str = Field(
        default="state/clawbot_supervisor_push_state.json",
        validation_alias="CLAWBOT_SUPERVISOR_PUSH_STATE_PATH",
    )
    ai_patrol_push_state_path: str = Field(
        default="state/ai_patrol_push_state.json",
        validation_alias="AI_PATROL_PUSH_STATE_PATH",
    )
    # 进程之间共用的缓存（运行快照、总监简报、冷页面快照），不是业务事实，见 kernel.runtime.shared_cache。
    runtime_cache_root: str = Field(default="state/runtime-cache", validation_alias="BIZHUB_RUNTIME_CACHE_ROOT")
    worktool_supervisor_send_enabled: bool = Field(default=False, validation_alias="WORKTOOL_SUPERVISOR_SEND_ENABLED")
    worktool_bridge_url: str = Field(default="", validation_alias="WORKTOOL_BRIDGE_URL")
    worktool_bridge_token: str = Field(default="", validation_alias="WORKTOOL_BRIDGE_TOKEN")
    worktool_bridge_token_file: str = Field(
        default="secrets/worktool_bridge_token",
        validation_alias="WORKTOOL_BRIDGE_TOKEN_FILE",
    )
    worktool_robot_id: str = Field(default="test-robot", validation_alias="WORKTOOL_ROBOT_ID")
    worktool_supervisor_recipients: str = Field(
        default="wx-a=查尔斯微信:2,wx-b=ZCL 微信:2",
        validation_alias="WORKTOOL_SUPERVISOR_RECIPIENTS",
    )
    worktool_supervisor_allowed_recipient_aliases: str = Field(
        default="wx-a,wx-b",
        validation_alias="WORKTOOL_SUPERVISOR_ALLOWED_RECIPIENT_ALIASES",
    )
    worktool_supervisor_allowed_room_types: str = Field(default="2", validation_alias="WORKTOOL_SUPERVISOR_ALLOWED_ROOM_TYPES")
    worktool_supervisor_allowed_event_types: str = Field(
        default="outbound_reply,resident_ai_attention_reply,ai_patrol_escalation,manual_daily_report,morning_brief,morning_attendance,evening_brief,runtime_alert",
        validation_alias="WORKTOOL_SUPERVISOR_ALLOWED_EVENT_TYPES",
    )
    worktool_supervisor_confirmed_wechat_titles: str = Field(
        default="查尔斯微信",
        validation_alias="WORKTOOL_SUPERVISOR_CONFIRMED_WECHAT_TITLES",
    )
    worktool_execution_timeout_seconds: int = Field(default=60, validation_alias="WORKTOOL_EXECUTION_TIMEOUT_SECONDS")
    worktool_event_poll_interval_seconds: float = Field(default=1.0, validation_alias="WORKTOOL_EVENT_POLL_INTERVAL_SECONDS")
    wecom_supervisor_archive_qa_enabled: bool = Field(default=False, validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_ENABLED")
    wecom_supervisor_archive_qa_state_path: str = Field(
        default="state/wecom_supervisor_archive_qa_state.json",
        validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_STATE_PATH",
    )
    wecom_supervisor_private_tokens: dict[str, str] = Field(default_factory=dict, validation_alias="WECOM_SUPERVISOR_PRIVATE_TOKENS", repr=False)
    wecom_supervisor_private_bindings: dict[str, str] = Field(default_factory=dict, validation_alias="WECOM_SUPERVISOR_PRIVATE_BINDINGS", repr=False)
    wecom_supervisor_archive_qa_sender_recipients: str = Field(
        default="",
        validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_SENDER_RECIPIENTS",
    )
    wecom_supervisor_archive_qa_to_user_ids: str = Field(default="", validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_TO_USER_IDS")
    wecom_supervisor_archive_qa_poll_seconds: int = Field(default=3, validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_POLL_SECONDS")
    wecom_supervisor_archive_qa_clawbot_fallback_enabled: bool = Field(
        default=True,
        validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_CLAWBOT_FALLBACK_ENABLED",
    )
    wecom_supervisor_archive_qa_wake_ingest_enabled: bool = Field(
        default=True,
        validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_WAKE_INGEST_ENABLED",
    )
    wecom_supervisor_archive_qa_wake_ingest_script: str = Field(
        default="scripts/run_wecom_archive_live_ingest.sh",
        validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_WAKE_INGEST_SCRIPT",
    )
    wecom_supervisor_archive_qa_wake_ingest_timeout_seconds: int = Field(
        default=20,
        validation_alias="WECOM_SUPERVISOR_ARCHIVE_QA_WAKE_INGEST_TIMEOUT_SECONDS",
    )
    live_media_manifest_path: str = Field(
        default="live-media-stage/p0-stage-manifest.json",
        validation_alias="BIZHUB_LIVE_MEDIA_MANIFEST_PATH",
    )
    live_media_cache_root: str = Field(
        default="data/live_media_cache",
        validation_alias="BIZHUB_LIVE_MEDIA_CACHE_ROOT",
    )
    live_media_coscmd_path: str = Field(
        default=".venv-cos/bin/coscmd",
        validation_alias="BIZHUB_LIVE_MEDIA_COSCMD_PATH",
    )

    # Security
    secret_key: str = Field(default="", validation_alias="SECRET_KEY")
    desktop_workspace_directory_config_path: str = Field(
        default="",
        validation_alias="BIZHUB_DESKTOP_WORKSPACE_DIRECTORY_CONFIG_PATH",
    )
    deploy_maintenance_lock_path: str = Field(
        default="state/deploy-maintenance.lock",
        validation_alias="BIZHUB_DEPLOY_MAINTENANCE_LOCK_PATH",
    )
    cors_allowed_origins: str = Field(
        default="",
        validation_alias="BIZHUB_CORS_ALLOWED_ORIGINS",
    )
    # 采购应付的账本（procurement_settlement/erpnext_ledger.py）：采购单、应付单、付款、挂接只记在 ERPNext。
    # 切换当天在服务端环境配置这几项。
    erpnext_base_url: str = Field(default="", validation_alias="ERPNEXT_BASE_URL")
    erpnext_site: str = Field(default="", validation_alias="ERPNEXT_SITE")
    erpnext_api_token: str = Field(default="", validation_alias="ERPNEXT_API_TOKEN", repr=False)
    # 读单员工、总监各自的 ERPNext 账号钥匙（格式同上 api_key:api_secret）；正式站缺专用钥匙时报错；开发环境的读单可复用默认钥匙。
    erpnext_reader_agent_api_token: str = Field(default="", validation_alias="ERPNEXT_READER_AGENT_API_TOKEN", repr=False)
    erpnext_director_agent_api_token: str = Field(default="", validation_alias="ERPNEXT_DIRECTOR_AGENT_API_TOKEN", repr=False)
    erpnext_ingress_api_token: str = Field(default="", validation_alias="ERPNEXT_INGRESS_API_TOKEN", repr=False)
    erpnext_ingress_user: str = Field(default="", validation_alias="ERPNEXT_INGRESS_USER")
    erpnext_duty_task_api_token: str = Field(default="", validation_alias="ERPNEXT_DUTY_TASK_API_TOKEN", repr=False)
    # 通用收件渠道（三方合议 6.2）：每个渠道单独开关，默认关。
    # 名单栏用逗号分隔；会话名单留空时只收单聊（群消息须点名会话），见 channel_intake.py。
    imap_intake_accounts: str = Field(default="", validation_alias="BIZHUB_IMAP_INTAKE_ACCOUNTS")
    imap_intake_since: str = Field(default="", validation_alias="BIZHUB_IMAP_INTAKE_SINCE")
    wecom_intake_enabled: bool = Field(default=False, validation_alias="WECOM_INTAKE_ENABLED")
    wecom_intake_chats: str = Field(default="", validation_alias="WECOM_INTAKE_CHATS")
    feishu_intake_enabled: bool = Field(default=False, validation_alias="FEISHU_INTAKE_ENABLED")
    feishu_app_id: str = Field(default="", validation_alias="FEISHU_APP_ID")
    feishu_app_secret: str = Field(default="", validation_alias="FEISHU_APP_SECRET", repr=False)
    feishu_tenant_key: str = Field(default="", validation_alias="FEISHU_TENANT_KEY")
    feishu_intake_chats: str = Field(default="", validation_alias="FEISHU_INTAKE_CHATS")
    dingtalk_intake_enabled: bool = Field(default=False, validation_alias="DINGTALK_INTAKE_ENABLED")
    dingtalk_client_id: str = Field(default="", validation_alias="DINGTALK_CLIENT_ID")
    dingtalk_client_secret: str = Field(default="", validation_alias="DINGTALK_CLIENT_SECRET", repr=False)
    dingtalk_corp_id: str = Field(default="", validation_alias="DINGTALK_CORP_ID")
    dingtalk_intake_conversations: str = Field(default="", validation_alias="DINGTALK_INTAKE_CONVERSATIONS")
    erpnext_duty_task_user: str = Field(default="", validation_alias="ERPNEXT_DUTY_TASK_USER")
    erpnext_readonly_db_url: str = Field(default="", validation_alias="ERPNEXT_READONLY_DB_URL", repr=False)
    erpnext_company: str = Field(default="", validation_alias="ERPNEXT_COMPANY")
    erpnext_expense_account: str = Field(default="", validation_alias="ERPNEXT_EXPENSE_ACCOUNT")
    erpnext_bank_account: str = Field(default="", validation_alias="ERPNEXT_BANK_ACCOUNT")
    # 写账时记 ERPNext 原生待办（ToDo）派给哪个账号：所有者在 ERPNext 里的账号。没配就记待办不派人。
    erpnext_reminder_user: str = Field(default="", validation_alias="ERPNEXT_REMINDER_USER")
    # 值班任务记成 ERPNext 待办时按角色派人：值班台角色只配给值班台账号，所有者角色只配给所有者账号。
    erpnext_duty_desk_role: str = Field(default="BizHub 值班台", validation_alias="ERPNEXT_DUTY_DESK_ROLE")
    erpnext_owner_role: str = Field(default="BizHub 所有者", validation_alias="ERPNEXT_OWNER_ROLE")
    # 员工手动录入开不开（事项 #220）。不配时跟档案走：通用版开、企业档案关。为什么：所有者 12-13 拍板“通用版做员工手动
    # 录入，企业正式站默认不开，日后想开再开”；想开就在站点环境写 BIZHUB_MANUAL_ENTRY_ENABLED=1，不改代码。
    manual_entry_override: bool | None = Field(default=None, validation_alias="BIZHUB_MANUAL_ENTRY_ENABLED")
    # 手机扫码办事直提（第四期 4.1，所有者 12-18 拍板题 3A）：只管移库、报工、质检三件，本人在账本有提交权时大字核对后
    # 实名直提；没提交权照旧存草稿交仓管或主管。购销订单和收付款四种不管开不开都只存草稿。默认关：通用版由企业配置
    # ``scanDirectSubmit``（公开仓 bizhub-bos PR #183 约定的键）打开，这里的站点环境 BIZHUB_SCAN_DIRECT_SUBMIT 写了就以它为准；
    # 现有站点两样都不设，就是关。
    scan_direct_submit_override: bool | None = Field(default=None, validation_alias="BIZHUB_SCAN_DIRECT_SUBMIT")
    # 录单员的订单入账前，草稿上不许带税表（收入不拆税、价目表存最终成交价的企业开；所有者 11-22 定的企业口径）。
    manual_entry_strip_taxes: bool = Field(default=False, validation_alias="BIZHUB_MANUAL_ENTRY_STRIP_TAXES")

    @property
    def manual_entry_enabled(self) -> bool:
        return self.generic_runtime if self.manual_entry_override is None else bool(self.manual_entry_override)

    # 设置页“团队成员”能不能新建成员、改岗位（事项 #241）。不配时跟档案走：通用版能、企业档案不能。为什么：所有者 12-13
    # 拍板“企业正式站默认藏起新建成员和改岗位，只留改登录名、重置密码和停用；日后要给员工开号说一声随时打开”；
    # 要开就在站点环境写 BIZHUB_TEAM_SELF_SERVICE_ENABLED=1，不改代码。
    team_self_service_override: bool | None = Field(default=None, validation_alias="BIZHUB_TEAM_SELF_SERVICE_ENABLED")

    @property
    def team_self_service_enabled(self) -> bool:
        return self.generic_runtime if self.team_self_service_override is None else bool(self.team_self_service_override)

    # 银行转账类收付款满这么多天仍无银行流水、清账日期或真实银行回单号，自动转“关注”（0 表示关闭；
    # 通用默认 90 天，起算日按企业站点配置；所有者 2026-12-10 拍板，见 owner-decisions 第四节）。
    bank_payment_proof_attention_days: int = Field(
        default=90, ge=0, validation_alias="BIZHUB_BANK_PAYMENT_PROOF_ATTENTION_DAYS",
    )
    bank_payment_proof_attention_start_date: str = Field(
        default="", validation_alias="BIZHUB_BANK_PAYMENT_PROOF_ATTENTION_START_DATE",
    )
    duty_board_socket_path: str = Field(
        default="runtime/duty-board.sock",
        validation_alias="BIZHUB_DUTY_BOARD_SOCKET_PATH",
    )
    # 云端双轨值班台（#4223）：默认关闭防与既有本机定时值班抢单；按需启用 agno_api 或 acp_cli 轨。
    cloud_duty_desk_enabled: bool = Field(
        default=False,
        validation_alias="BIZHUB_CLOUD_DUTY_DESK_ENABLED",
    )
    duty_desk_track: Literal["agno_api", "acp_cli"] = Field(
        default="agno_api",
        validation_alias="BIZHUB_DUTY_DESK_TRACK",
    )
    cloud_duty_interval_seconds: int = Field(
        default=120,
        ge=15,
        le=3600,
        validation_alias="BIZHUB_CLOUD_DUTY_INTERVAL_SECONDS",
    )
    cloud_duty_idle_patrol_seconds: int = Field(
        default=1800,
        ge=300,
        le=86400,
        validation_alias="BIZHUB_CLOUD_DUTY_IDLE_PATROL_SECONDS",
    )
    cloud_duty_workspace_dir: str = Field(
        default="/tmp/bizhub-cloud-duty-sandbox",
        validation_alias="BIZHUB_CLOUD_DUTY_WORKSPACE_DIR",
    )
    cloud_duty_status_path: str = Field(
        default="state/cloud_duty_worker_status.json",
        validation_alias="BIZHUB_CLOUD_DUTY_STATUS_PATH",
    )
    cloud_duty_timeout_seconds: int = Field(
        default=600,
        ge=30,
        le=1800,
        validation_alias="BIZHUB_CLOUD_DUTY_TIMEOUT_SECONDS",
    )
    cloud_duty_acp_command: str = Field(
        default="codex-acp",
        validation_alias="BIZHUB_CLOUD_DUTY_ACP_COMMAND",
    )
    cloud_duty_acp_args: str = Field(
        default="",
        validation_alias="BIZHUB_CLOUD_DUTY_ACP_ARGS",
    )
    cloud_duty_acp_timeout_seconds: int = Field(
        default=600,
        ge=30,
        le=1800,
        validation_alias="BIZHUB_CLOUD_DUTY_ACP_TIMEOUT_SECONDS",
    )
    cloud_duty_level2_auto_fix_enabled: bool = Field(
        default=False,
        validation_alias="BIZHUB_CLOUD_DUTY_LEVEL2_AUTO_FIX_ENABLED",
    )
    # Server
    run_background_loops: bool = Field(default=True, validation_alias="BIZHUB_RUN_BACKGROUND_LOOPS")

    startup_hook_shutdown_timeout_seconds: float = Field(
        default=10.0, gt=0, validation_alias="BIZHUB_STARTUP_HOOK_SHUTDOWN_TIMEOUT_SECONDS"
    )

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore", "hide_input_in_errors": True}

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Environment over site configuration over code, as in Frappe.
        return init_settings, env_settings, dotenv_settings, _SiteConfigSource(settings_cls), file_secret_settings

    @model_validator(mode="after")
    def _place_paths_under_deployment_roots(self) -> "Settings":
        for roots, names in ((self.deploy_root, _DEPLOY_ROOT_PATH_FIELDS), (self.frontend_root, _FRONTEND_ROOT_PATH_FIELDS)):
            root = str(roots or "").strip()
            if not root:
                continue
            for name in names:
                value = str(getattr(self, name) or "")
                if value and not Path(value).is_absolute():
                    object.__setattr__(self, name, str(Path(root) / value))
        return self

    def deploy_path(self, *parts: str) -> Path:
        """A path inside this deployment's root (relative to the working directory when unset)."""

        return Path(self.deploy_root or ".").joinpath(*parts)

    @field_validator(
        "run_background_loops",
        "supervisor_deepseek_fallback_enabled",
        "cloud_duty_desk_enabled",
        "cloud_duty_level2_auto_fix_enabled",
        mode="before",
    )
    @classmethod
    def _parse_run_background_loops(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator(
        "supervisor_final_answer_provider",
        "supervisor_tool_planner_provider",
    )
    @classmethod
    def _validate_supervisor_provider(cls, value: str) -> str:
        normalized = str(value or "").strip().lower()
        aliases = {
            "terra": "cliproxyapi",
            "cliproxy": "cliproxyapi",
            "cliproxyapi": "cliproxyapi",
            "deepseek": "deepseek",
        }
        if normalized not in aliases:
            raise ValueError(
                "supervisor provider must be cliproxyapi or deepseek"
            )
        return aliases[normalized]

    @field_validator("wecom_supervisor_bot_enabled", mode="before")
    @classmethod
    def _parse_wecom_supervisor_bot_enabled(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator("wecom_intake_enabled", "feishu_intake_enabled", "dingtalk_intake_enabled", mode="before")
    @classmethod
    def _parse_channel_intake_bools(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator("dashboard_director_brief_enabled", mode="before")
    @classmethod
    def _parse_dashboard_director_brief_enabled(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator("clawbot_scheduled_briefs_enabled", mode="before")
    @classmethod
    def _parse_clawbot_scheduled_briefs_enabled(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator("worktool_supervisor_send_enabled", mode="before")
    @classmethod
    def _parse_worktool_supervisor_send_enabled(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator(
        "wecom_supervisor_archive_qa_enabled",
        "wecom_supervisor_archive_qa_clawbot_fallback_enabled",
        "wecom_supervisor_archive_qa_wake_ingest_enabled",
        mode="before",
    )
    @classmethod
    def _parse_wecom_supervisor_archive_qa_bools(cls, value: Any) -> Any:
        return _normalize_bool_env(value)

    @field_validator("secret_key", "wecom_archive_callback_token")
    @classmethod
    def _validate_auth_text_encoding(cls, value: str) -> str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("authentication configuration must be valid UTF-8 text") from None
        return value

    @model_validator(mode="after")
    def _validate_live_auth_configuration(self) -> "Settings":
        mode = str(self.app_mode or "").strip().lower()
        if mode == "development" and not self.erpnext_reader_agent_api_token.strip():
            self.erpnext_reader_agent_api_token = self.erpnext_api_token
        if mode != "live":
            return self

        missing: list[str] = []
        secret = str(self.secret_key or "").strip()
        placeholder_markers = ("replace-with", "change-me", "placeholder", "example-")
        if (
            not secret
            or secret == "dev-only-insecure-secret-key"
            or len(secret) < 32
            or any(marker in secret.casefold() for marker in placeholder_markers)
        ):
            missing.append("SECRET_KEY (random, at least 32 characters)")
        if missing:
            joined = ", ".join(missing)
            raise ValueError(f"APP_MODE=live requires secure authentication settings: {joined}")

        return self

    @property
    def resolved_agent_visual_model(self) -> str:
        return (self.agent_visual_model or "").strip() or self.agent_model

    @property
    def group_list(self) -> list[str]:
        return [g.strip() for g in self.wechat_groups.split(",") if g.strip()]

    @property
    def ops_attention_scope(self) -> str:
        """The Resident AI scope: the ops attention route's leaf segment."""
        return self.ops_attention_route.strip().strip("/").rsplit("/", 1)[-1]

    @property
    def clawbot_recipient_list(self) -> list[str]:
        return [item.strip() for item in self.clawbot_supervisor_recipients.split(",") if item.strip()]

    @property
    def worktool_supervisor_allowed_recipient_alias_list(self) -> list[str]:
        return [item.strip() for item in self.worktool_supervisor_allowed_recipient_aliases.split(",") if item.strip()]

    @property
    def worktool_supervisor_allowed_room_type_list(self) -> list[int]:
        values: list[int] = []
        for item in self.worktool_supervisor_allowed_room_types.split(","):
            text = item.strip()
            if not text:
                continue
            try:
                values.append(int(text))
            except ValueError:
                continue
        return values

    @property
    def worktool_supervisor_allowed_event_type_list(self) -> list[str]:
        return [item.strip() for item in self.worktool_supervisor_allowed_event_types.split(",") if item.strip()]

    @property
    def worktool_supervisor_confirmed_wechat_title_list(self) -> list[str]:
        return [item.strip() for item in self.worktool_supervisor_confirmed_wechat_titles.split(",") if item.strip()]

    @property
    def wecom_supervisor_archive_qa_to_user_id_list(self) -> list[str]:
        return [item.strip() for item in self.wecom_supervisor_archive_qa_to_user_ids.split(",") if item.strip()]

    @property
    def cors_allowed_origin_list(self) -> list[str]:
        return [item.strip().rstrip("/") for item in self.cors_allowed_origins.split(",") if item.strip()]

    @property
    def effective_business_year_scope(self) -> int:
        return int(self.business_year_scope or date.today().year)


settings = Settings()
