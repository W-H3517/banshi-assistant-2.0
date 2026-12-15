import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values

from .parsing.pages import MAX_PAGES

ROOT = Path(__file__).resolve().parents[1]
PROXY_SCHEMES = ("socks5h://", "socks5://", "http://", "https://")


def positive(name, text, default):
    """可选的正整数配置；留空用默认值。"""
    if not text:
        return default
    if not text.isdigit() or int(text) < 1:
        raise ValueError(f"{name} 必须为正整数或留空")
    return int(text)


def parse_options(values=None):
    """解析提速相关配置（PARSE_WORKERS、PARSE_THREADS、EMBED_THREADS）；重建索引也用，不读聊天密钥。"""
    values = dotenv_values(ROOT / ".env", encoding="utf-8-sig") if values is None else values

    def value(name):
        return os.getenv(name, values.get(name) or "").strip()

    return {"parse_workers": positive("PARSE_WORKERS", value("PARSE_WORKERS"), 1),
            "parse_threads": positive("PARSE_THREADS", value("PARSE_THREADS"), None),
            "embed_threads": positive("EMBED_THREADS", value("EMBED_THREADS"), 2)}


@dataclass
class Settings:
    data_dir: Path = ROOT / "data/app"
    api_key: str = field(default="", repr=False)
    model: str = "deepseek-flash"
    log_mode: Literal["simple", "detailed"] = "simple"
    model_cache_dir: Path = ROOT / "data/models"
    provider: Literal["deepseek", "openai", "ollama", "vllm"] = "deepseek"
    openai_api: Literal["responses", "chat_completions"] = "responses"
    reasoning_effort: str | None = None
    ollama_base_url: str = "http://localhost:11434/v1"
    vllm_base_url: str = "https://10.8.58.66:8000/v1"
    vllm_ca_cert: Path | None = None
    vllm_proxy: str | None = None  # 仅模型请求使用的代理，None 表示直连
    vllm_reasoning_effort: str | None = None  # None 表示不发送，使用服务端默认值
    opening_search: bool = False  # 每轮先用用户原话检索一次；暂停中，OPENING_SEARCH=on 开启
    upload_max_pages: int = 100  # 上传 PDF 的页数上限，UPLOAD_MAX_PAGES 设置，不超过解析硬上限 200
    parse_workers: int = 1  # 同时解析的进程数，PARSE_WORKERS 设置；1 为在本进程一次解析一份、逐页识别
    parse_threads: int | None = None  # 每个 OCR/版面/表格模型的线程数，PARSE_THREADS 设置；None 为原有设置
    embed_threads: int = 2  # 嵌入模型线程数，EMBED_THREADS 设置；检索时算查询向量也用它

    @property
    def conversation_model(self):
        if self.provider == "deepseek":
            return self.model
        if self.provider == "ollama":
            return f"ollama:{self.model}"
        if self.provider == "vllm":
            return f"vllm:{self.model}"
        return f"openai:{self.openai_api}:{self.model}"

    @property
    def image_input(self):
        """能否随提问附带图片：院内 vLLM（Qwen4）和 OpenAI 支持；DeepSeek、Ollama 暂不开放。"""
        return self.provider in ("vllm", "openai")

    @property
    def keeps_thinking(self):
        """思考内容是否写进对话历史并在后续请求中回传：只有院内 vLLM（Qwen4 preserve_thinking）需要。"""
        return self.provider == "vllm"

    @property
    def model_ready(self):
        """本机 Ollama 不需要密钥；云端供应商和院内 vLLM 须已配置密钥。"""
        return self.provider == "ollama" or bool(self.api_key)

    @classmethod
    def load(cls):
        values = dotenv_values(ROOT / ".env", encoding="utf-8-sig")
        log_mode = os.environ.get("BANSHI_LOG_MODE", "simple")
        if log_mode not in ("simple", "detailed"):
            raise ValueError("BANSHI_LOG_MODE 必须为 simple 或 detailed")
        def value(name, default=""):
            return os.getenv(name, values.get(name) or default).strip()

        opening = value("OPENING_SEARCH", "off").lower()
        if opening not in ("on", "off"):
            raise ValueError("OPENING_SEARCH 必须为 on 或 off")
        opening_search = opening == "on"
        max_pages = value("UPLOAD_MAX_PAGES", "100")
        if not max_pages.isdigit() or not 1 <= int(max_pages) <= MAX_PAGES:
            raise ValueError(f"UPLOAD_MAX_PAGES 必须为 1 至 {MAX_PAGES} 的整数")
        common = {"log_mode": log_mode, "opening_search": opening_search, "upload_max_pages": int(max_pages),
                  **parse_options(values)}
        provider = value("MODEL_PROVIDER", "deepseek")
        if provider not in ("deepseek", "openai", "ollama", "vllm"):
            raise ValueError("MODEL_PROVIDER 必须为 deepseek、openai、ollama 或 vllm")
        if provider == "ollama":
            return cls(model=value("OLLAMA_MODEL", "qwen3.5:9b-q8_0"), provider=provider, **common,
                       ollama_base_url=value("OLLAMA_BASE_URL", "http://localhost:11434/v1"))
        if provider == "vllm":
            vllm_effort = value("VLLM_REASONING_EFFORT").lower() or None
            if vllm_effort not in (None, "off", "low", "high", "xhigh"):
                raise ValueError("VLLM_REASONING_EFFORT 必须为 off、low、high、xhigh 或留空")
            ca_cert = value("VLLM_CA_CERT")
            proxy = value("VLLM_PROXY") or None
            if proxy and not proxy.startswith(PROXY_SCHEMES):
                raise ValueError("VLLM_PROXY 须以 socks5h://、socks5://、http:// 或 https:// 开头，或留空直连")
            return cls(api_key=value("VLLM_API_KEY"), model=value("VLLM_MODEL", "qwen"), provider=provider,
                       vllm_base_url=value("VLLM_BASE_URL", "https://10.8.58.66:8000/v1"),
                       vllm_ca_cert=ROOT / ca_cert if ca_cert else None,
                       vllm_proxy=proxy, vllm_reasoning_effort=vllm_effort, **common)
        model = value("OPENAI_MODEL") if provider == "openai" else value("DEEPSEEK_MODEL", "deepseek-flash")
        if not model:
            raise ValueError("请设置OPENAI_MODEL为本次要测试且账号可用的模型")
        openai_api = value("OPENAI_API", "responses")
        effort = value("OPENAI_REASONING_EFFORT") or None
        if provider == "openai":
            if openai_api not in ("responses", "chat_completions"):
                raise ValueError("OPENAI_API 必须为 responses 或 chat_completions")
            if effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh", "max"):
                raise ValueError("OPENAI_REASONING_EFFORT 不是有效的推理级别")
        return cls(
            api_key=value("OPENAI_API_KEY" if provider == "openai" else "DEEPSEEK_API_KEY"),
            model=model, provider=provider, openai_api=openai_api, reasoning_effort=effort,
            **common,
        )
