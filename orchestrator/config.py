"""ScholarDefense Pipeline 环境配置管理模块。

所有密钥与外部服务地址均从 .env 读取，严禁硬编码；
所有目录路径均统一通过 pathlib.Path 解析，保障 Windows 跨平台兼容。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import sys

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# PyInstaller 打包运行（sys.frozen=True）时，以 exe 所在同级目录作为项目根目录，
# 确保 .env / frontend / templates / assets_cache / sample_paper.pdf 均与 exe 同级读写。
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """全局运行配置（从环境变量及项目根目录 .env 自动加载）。"""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 运行模式与容灾
    demo_mode: bool = Field(default=True, alias="DEMO_MODE")
    cache_dir: str = Field(default="assets_cache", alias="CACHE_DIR")
    long_call_timeout_seconds: int = Field(
        default=600,
        ge=600,
        alias="LONG_CALL_TIMEOUT_SECONDS",
        description="长耗时调用（如 Docling 首次解析长 PDF）超时时间不得低于 600 秒",
    )

    # 自研服务端口（固定映射）
    orchestrator_host: str = Field(default="127.0.0.1", alias="ORCHESTRATOR_HOST")
    orchestrator_port: int = Field(default=8000, alias="ORCHESTRATOR_PORT")
    presenton_mcp_host: str = Field(default="127.0.0.1", alias="PRESENTON_MCP_HOST")
    presenton_mcp_port: int = Field(default=8001, alias="PRESENTON_MCP_PORT")

    # 外部上游服务地址（固定本地端口映射）
    docling_service_url: str = Field(
        default="http://127.0.0.1:5002", alias="DOCLING_SERVICE_URL"
    )
    open_notebook_api_url: str = Field(
        default="http://127.0.0.1:5055", alias="OPEN_NOTEBOOK_API_URL"
    )
    open_notebook_ui_url: str = Field(
        default="http://127.0.0.1:8502", alias="OPEN_NOTEBOOK_UI_URL"
    )
    presenton_api_url: str = Field(
        default="http://127.0.0.1:5001", alias="PRESENTON_API_URL"
    )

    # 主 LLM 配置（支持 DeepSeek / Gemini / OpenAI 兼容接口）
    llm_preset: str = Field(default="deepseek_v4_1_flash", alias="LLM_PRESET")
    llm_display_name: str = Field(default="DeepSeek-V4.1-Flash-1214", alias="LLM_DISPLAY_NAME")
    llm_provider: str = Field(default="deepseek", alias="LLM_PROVIDER")
    llm_base_url: str = Field(
        default="https://api.deepseek.com", alias="LLM_BASE_URL"
    )
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model: str = Field(default="deepseek-flash", alias="LLM_MODEL")

    # 断网兜底 Ollama 配置
    ollama_base_url: str = Field(
        default="http://127.0.0.1:11434/v1", alias="OLLAMA_BASE_URL"
    )
    ollama_model: str = Field(default="qwen3:8b", alias="OLLAMA_MODEL")
    llm_fallback_enabled: bool = Field(default=True, alias="LLM_FALLBACK_ENABLED")
    llm_max_schema_retries: int = Field(
        default=2, ge=0, le=2, alias="LLM_MAX_SCHEMA_RETRIES"
    )

    @field_validator("long_call_timeout_seconds")
    @classmethod
    def enforce_min_timeout(cls, value: int) -> int:
        if value < 600:
            raise ValueError("LONG_CALL_TIMEOUT_SECONDS 不得低于 600 秒")
        return value

    @property
    def project_root(self) -> Path:
        return PROJECT_ROOT

    @property
    def cache_root_path(self) -> Path:
        raw = Path(self.cache_dir)
        return raw if raw.is_absolute() else (PROJECT_ROOT / raw)

    @property
    def templates_dir_path(self) -> Path:
        return PROJECT_ROOT / "templates"

    @property
    def frontend_dir_path(self) -> Path:
        return PROJECT_ROOT / "frontend"

    @property
    def presenton_mcp_sse_url(self) -> str:
        return f"http://{self.presenton_mcp_host}:{self.presenton_mcp_port}/sse"

    @property
    def is_llm_configured(self) -> bool:
        if self.llm_provider.lower() == "ollama" or ":11434" in self.llm_base_url:
            return bool(self.llm_model.strip())
        key = self.llm_api_key.strip()
        return bool(key) and key != "your_api_key_here"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取缓存后的全局配置实例。"""
    return Settings()
