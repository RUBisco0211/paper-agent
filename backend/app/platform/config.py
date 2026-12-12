from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: 已知的占位符/示例密钥：出现在生产配置里意味着令牌可被伪造
PLACEHOLDER_JWT_SECRET = "replace-with-openssl-rand-hex-32"
KNOWN_WEAK_JWT_SECRETS = frozenset(
    {
        PLACEHOLDER_JWT_SECRET,
        "change-me",
        "change-me-please-set-a-real-secret",
        "secret",
        "jwt-secret",
    },
)
#: HS256 的密钥长度下限（32 字节 = 256 bit）
MIN_JWT_SECRET_CHARS = 32


class Settings(BaseSettings):
    """Instance-level configuration.

    Everything here is fixed by the deployer through environment variables.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator(
        "embedding_max_input_chars",
        "embedding_max_batch_items",
        "embedding_max_batch_chars",
        mode="before",
    )
    @classmethod
    def _blank_means_unset(cls, value: object) -> object:
        """`.env` 里留空表示「用模型档案默认值」，不是 0 也不是错误。"""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    app_name: str = "Paper Agent API"
    app_version: str = "0.1.0"
    api_prefix: str = "/v1"
    environment: str = "development"

    # Database
    database_url: str = (
        "postgresql+psycopg://paper_agent:paper_agent_dev@127.0.0.1:5432/paper_agent"
    )
    test_database_url: str | None = None
    database_echo: bool = False

    # Logging
    log_level: str = "INFO"
    log_json: bool = False

    # Browser clients allowed to call the API with credentials.
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # Object storage (PDF, MinerU artifacts, session entry logs)
    storage_root: Path = Path(".var/storage")
    #: local | s3；s3 指任何 S3 兼容服务（RustFS / Garage / 云对象存储）
    storage_backend: str = "local"
    s3_endpoint_url: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = "paper-agent"
    s3_region: str = "us-east-1"
    #: 自建服务通常只支持 path-style（bucket 放在路径里）
    s3_addressing_style: str = "path"

    # Upload limits
    max_pdf_bytes: int = 50 * 1024 * 1024
    max_pdf_pages: int = 300

    # Authentication
    #: 必须在部署环境里换成随机值，例如 `openssl rand -hex 32`。
    #: 占位符与弱值会让令牌可被伪造，启动时会检查（见 app/main.py）。
    jwt_secret_key: str = PLACEHOLDER_JWT_SECRET
    jwt_algorithm: str = "HS256"
    agent_internal_key: str = ""
    business_api_url: str = "http://127.0.0.1:8000"
    agent_service_url: str = "http://127.0.0.1:8001"
    schedule_default_timezone: str = "Asia/Shanghai"
    credential_master_key: SecretStr = SecretStr("")
    credential_base_urls: dict[str, str] = {}
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 7
    refresh_cookie_name: str = "paper_agent_refresh"
    refresh_cookie_secure: bool = False
    refresh_cookie_domain: str | None = None

    # Email authentication and independent PostgreSQL outbox delivery.
    # Local host processes use the Compose Redis. The container-internal
    # address stays redis:6379 for server deployments.
    redis_url: str = "redis://127.0.0.1:6379/0"
    email_verification_ttl_seconds: int = 600
    email_resend_cooldown_seconds: int = 60
    email_verification_max_attempts: int = 5
    public_app_url: str = "http://localhost:5173"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from_email: str = ""
    smtp_from_name: str = "Paper Agent"
    smtp_use_ssl: bool = True
    smtp_starttls: bool = False
    smtp_timeout_seconds: float = 20.0
    mail_poll_seconds: float = 1.0
    mail_max_attempts: int = 5
    mail_body_max_bytes: int = 80_000

    # Instance-level providers
    mineru_api_url: str | None = None
    mineru_api_key: str | None = None
    mineru_timeout_seconds: float = 600.0

    # 入库流水线的并发与重试。
    #
    # 领取粒度是「一个阶段」：跨论文并行，同一论文的解析 → 切块 → 向量化
    # 仍按产物依赖串行。每个数字背后是不同来源的限制，改之前先看注释。
    #
    #: 下载。外部站点没有公开的速率标准，8 是按反爬耐受度估的经验值。
    #: 注意 arXiv 官方要求每 3 秒一次且单连接，当前未单独约束。
    download_concurrency: int = 8
    #: 解析。MinerU 单账号允许 10+ 个并发任务，这里留两成余量。
    parse_concurrency: int = 8
    #: 切块。纯本机计算，0 表示按 os.cpu_count() 自动取。
    chunk_concurrency: int = 0
    #: 向量化。受供应商 TPM 约束（bge-m3 约 500k/分钟），令牌桶再压一道。
    embed_concurrency: int = 2
    #: 某个阶段连续失败几次后判死，以及指数退避的基数与上限。
    stage_max_attempts: int = 3
    stage_retry_base_seconds: float = 60.0
    stage_retry_max_seconds: float = 300.0
    embedding_api_url: str | None = None
    embedding_api_key: str | None = None
    # 统一使用 bge-m3：1024 维、多语言、8192 token 上下文。
    # 维度必须与 alembic 迁移里 chunks.embedding 的维度一致。
    embedding_adapter: str = "openai_compatible"
    embedding_model: str = "BAAI/bge-m3"
    embedding_dimensions: int = 1024
    # 留空则用模型档案里的默认值（见 embedding/profiles.py）
    embedding_max_input_chars: int | None = None
    embedding_max_batch_items: int | None = None
    embedding_max_batch_chars: int | None = None
    embedding_query_prefix: str | None = None
    embedding_document_prefix: str | None = None
    # 单请求读超时（秒）。共享的 outbound 默认 20 秒是给元数据查询的，
    # CPU 推理批量远不止这个时间。
    embedding_timeout_seconds: float = Field(default=120.0, gt=0)
    # 429 与 5xx 退避重试：一次限流不应让整篇论文的向量化阶段失败
    embedding_max_retries: int = Field(default=3, ge=0)
    #: 供应商按分钟计的额度；0 表示不限（本地 TEI 等自建服务）。
    #: 默认值取硅基流动 bge-m3 的公开额度：2000 RPM / 500k TPM。
    embedding_rpm: float = Field(default=2000.0, ge=0)
    embedding_tpm: float = Field(default=500_000.0, ge=0)
    embedding_retry_backoff_seconds: float = Field(default=1.0, ge=0)
    crossref_api_url: str = "https://api.crossref.org"
    openalex_api_key: SecretStr = SecretStr("")
    semantic_scholar_api_key: SecretStr = SecretStr("")
    discovery_openalex_rpm: int = Field(default=180, ge=1)
    discovery_semantic_scholar_rpm: int = Field(default=60, ge=1)
    discovery_crossref_rpm: int = Field(default=120, ge=1)
    discovery_timeout_seconds: float = Field(default=4.0, gt=0)
    discovery_deadline_seconds: float = Field(default=7.0, gt=0)
    arxiv_api_url: str = "https://export.arxiv.org/api/query"
    arxiv_pdf_url: str = "https://arxiv.org/pdf"
    zotero_recognizer_url: str | None = None
    outbound_timeout_seconds: float = 20.0
    web_search_base_url: str = "https://api.tavily.com"
    web_search_timeout_seconds: float = 30.0

    # Provider/model choices come from AgentScope model cards. Users may select
    # from this allow-list and supply a key, but cannot enter arbitrary names or URLs.
    llm_providers: list[str] = [
        "openai",
        "anthropic",
        "dashscope",
        "deepseek",
        "moonshot",
        "xai",
    ]

    # Retrieval
    keyword_top_n: int = 20
    vector_top_n: int = 20
    rrf_k: int = 60
    max_evidence_chunks: int = 12
    max_evidence_per_paper: int = 4
    evidence_max_chars: int = 2500
    # Optional cross-encoder pass between RRF fusion and budgeting. Default off:
    # it adds one provider call per search and must be shown to help first.
    rerank_enabled: bool = False
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    # Empty falls back to embedding_api_url: both are one provider.
    rerank_api_url: str | None = None
    # Candidates sent to the reranker; the rest keep their fused order.
    rerank_top_n: int = 20
    # Interactive search path: fail over to fused order instead of waiting long.
    rerank_timeout_seconds: float = Field(default=5.0, gt=0)
    # A whole PDF page read by the agent; pages are never split further.
    # Measured parsed pages run 4.2k chars at the median and 9.1k at the peak,
    # so the budget covers a dense page instead of dropping its tail.
    paper_page_max_chars: int = 12000
    # One picture handed to a multimodal model; larger files are refused.
    paper_image_max_bytes: int = 5 * 1024 * 1024

    # Chunking
    chunk_token_num: int = 512
    chunk_max_chars: int = 4000

    @property
    def jwt_secret_problem(self) -> str | None:
        """返回密钥的问题码；None 表示可用。"""
        secret = self.jwt_secret_key or ""
        if not secret or secret in KNOWN_WEAK_JWT_SECRETS:
            return "placeholder"
        if len(secret) < MIN_JWT_SECRET_CHARS:
            return "too_short"
        if len(set(secret)) < 8:
            return "low_entropy"
        return None

    @property
    def resolved_test_database_url(self) -> str:
        """Database used by integration tests.

        Falls back to the configured database with a `_test` suffix so tests
        never touch development data.
        """
        if self.test_database_url:
            return self.test_database_url
        head, _, _tail = self.database_url.rpartition("/")
        return f"{head}/paper_agent_test"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
