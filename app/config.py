from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore')
    bot_token: SecretStr = SecretStr('')
    team_key: SecretStr = SecretStr('')
    api_base_url: str = 'https://contest.ctai.dev/v1'
    agent_model: str = 'GigaChat/GigaChat-4-37B-A3'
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
    max_tool_rounds: int = 5
    max_pdf_bytes: int = 8 * 1024 * 1024
