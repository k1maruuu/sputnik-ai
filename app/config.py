from pydantic import SecretStr, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore')
    bot_token: SecretStr = SecretStr('')
    team_key: SecretStr = SecretStr('')
    admin_password: SecretStr = SecretStr('')
    api_base_url: str = 'https://contest.ctai.dev/v1'
    agent_model: str = 'GigaChat/GigaChat-4-37B-A3'
    # Legacy environment fields: ignored by the single-model runtime.
    tutor_model: str = 'GigaChat/GigaChat-4-708B-A41'
    router_model: str = 'ai-sage/GigaChat3-10B-A1.8B'
    embedding_model: str = 'ai-sage/Giga-Embeddings-instruct-480M'
    stt_model: str = 'GigaChat/GigaASR'
    tts_model: str = 'GigaChat/SaluteSpeech'
    tts_voice: str = 'Bab-Freespeech'
    database_url: str = 'postgresql+asyncpg://zaychik:localdev_only_change@db:5432/zaychik'
    redis_url: str = 'redis://redis:6379/0'
    timezone: str = 'Asia/Yakutsk'
    default_city: str = 'Якутск'
    demo_mode: bool = False
    demo_access_code: SecretStr = SecretStr('')
    max_tool_rounds: int = Field(10, ge=1, le=20)
    max_pdf_bytes: int = Field(8 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)
    # Legacy environment compatibility only.
    router_tools_verified: bool = False
    llm_connect_timeout: int = Field(10, ge=1, le=60)
    llm_timeout: int = Field(60, ge=1, le=300)
    tutor_timeout: int = Field(120, ge=1, le=300)
    audio_timeout: int = Field(60, ge=1, le=300)
    llm_retries: int = Field(2, ge=0, le=4)
    llm_concurrency: int = Field(6, ge=1, le=32)
    quota_cache_seconds: int = Field(60, ge=1, le=600)
    quota_warn_tokens: int = Field(10000, ge=0, le=1000000000)
    quota_warn_requests: int = Field(20, ge=0, le=1000000)
    max_tool_calls: int = Field(15, ge=1, le=100)
    agent_timeout: int = Field(240, ge=10, le=600)
    chat_history_days: int = Field(90, ge=1, le=365)
    operation_retention_days: int = Field(7, ge=1, le=90)
    # Actual initial contest allocations, not inferred from the first observed balance.
    quota_total_tokens: int = Field(0, ge=0)
    quota_total_requests: int = Field(0, ge=0)
    large_model_enabled: bool = False
    # Legacy environment compatibility; no longer enables small-model tutoring.
    tutor_small_verified: bool = False
    agent_history_chars: int = Field(6000, ge=500, le=24000)
    agent_output_tokens: int = Field(1000, ge=128, le=4000)
    agent_max_llm_requests: int = Field(18, ge=3, le=60)
    agent_max_context_chars: int = Field(100000, ge=8000, le=200000)
    clarification_hours: int = Field(24, ge=1, le=168)
    approval_hours: int = Field(24, ge=1, le=168)
    destructive_confirmation_minutes: int = Field(10, ge=1, le=60)
    max_suspended_flows: int = Field(3, ge=0, le=10)
    flow_retention_days: int = Field(7, ge=1, le=90)
    flow_choices_limit: int = Field(5, ge=1, le=5)

    user_requests_per_minute: int = Field(30, ge=1, le=300)
    join_attempts_per_window: int = Field(5, ge=1, le=50)
    join_window_seconds: int = Field(600, ge=60, le=3600)
    demo_attempts_per_window: int = Field(5, ge=1, le=50)
    max_active_invites: int = Field(10, ge=1, le=100)
    demo_max_members: int = Field(2, ge=2, le=10)
    max_input_chars: int = Field(4000, ge=500, le=8000)
    max_voice_bytes: int = Field(5 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)
    deletion_confirmation_seconds: int = Field(300, ge=60, le=900)
    notification_max_attempts: int = Field(5, ge=1, le=20)
    notification_retention_days: int = Field(90, ge=8, le=365)
    task_recovery_days: int = Field(14, ge=1, le=90)
    rag_max_pages: int = Field(150, ge=1, le=500)
    rag_max_chunks: int = Field(400, ge=1, le=1000)
    rag_max_documents: int = Field(30, ge=1, le=200)
    rag_batch_size: int = Field(16, ge=1, le=64)
    rag_top_k: int = Field(4, ge=1, le=8)
    rag_min_similarity: float = Field(0.35, ge=0, le=1)
    rag_max_attempts: int = Field(3, ge=1, le=5)
    agent_concurrency: int = Field(3, ge=1, le=3)
    update_concurrency: int = Field(16, ge=1, le=64)
    shutdown_timeout: int = Field(30, ge=1, le=90)
