"""模型协议适配；业务工具与提示词在不同供应商之间共用。"""

import ssl
from functools import cache

import httpx2
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.profiles import InlineDefsJsonSchemaTransformer
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.ollama import OllamaProvider
from pydantic_ai.providers.openai import OpenAIProvider

# 院内 vLLM 部署的 Qwen：服务名是 qwen，按 OpenAI 名称选出的默认配置不适用。
# 思考内容由服务端放在 message.reasoning；工具不用 strict。
# Qwen4 默认开启 preserve_thinking：历史中每轮 assistant 消息（含带 tool_calls 的轮次）的思考内容
# 都要放在同名 reasoning 字段里回传，这里固定按字段回传，不靠自动识别。
VLLM_QWEN_PROFILE = OpenAIModelProfile(
    json_schema_transformer=InlineDefsJsonSchemaTransformer, ignore_streamed_leading_whitespace=True,
    openai_chat_thinking_field="reasoning", openai_chat_send_back_thinking_parts="field",
    openai_supports_strict_tool_definition=False,
)

# 回答是流式接收的，读超时只限制“两段数据之间”的最长等待，不限制整次回答的总时长：
# 思考内容同样逐段流式返回，思考强度 high 让回答变长，但不会拉长数据间隔。
# 最长的间隔出现在首段之前（服务端排队 + 预填充，带图片时更久），放宽到 300 秒；连接仍须 10 秒内建立。
VLLM_TIMEOUT = httpx2.Timeout(300, connect=10)
# 只在连接阶段失败（未发出请求）时重试，不重复已发出的长请求。
VLLM_CONNECT_RETRIES = 2


@cache
def vllm_http_client(ca_cert, proxy=None):
    """进程内共用的 vLLM 客户端：只为这一个客户端信任院内 CA、走代理，不改全局证书和代理设置。

    ca_cert 为空时用系统默认信任库。proxy 为空时直连；如 socks5h://127.0.0.1:10800，
    只有模型请求经该代理转发，证书校验照旧。空闲连接沿用 httpx 默认 5 秒保持，短于服务端的 75 秒。
    """
    verify = ssl.create_default_context(cafile=ca_cert) if ca_cert else True
    transport = httpx2.AsyncHTTPTransport(verify=verify, retries=VLLM_CONNECT_RETRIES, proxy=proxy)
    return httpx2.AsyncClient(transport=transport, timeout=VLLM_TIMEOUT)


def create_model(settings, *, http_client=None):
    if settings.provider == "deepseek":
        provider = DeepSeekProvider(api_key=settings.api_key, http_client=http_client)
        return OpenAIChatModel(settings.model, provider=provider)
    if settings.provider == "ollama":
        # 本机 Ollama 的 OpenAI 兼容接口；不需要密钥。
        provider = OllamaProvider(base_url=settings.ollama_base_url, http_client=http_client)
        return OpenAIChatModel(settings.model, provider=provider)
    if settings.provider == "vllm":
        # vLLM 的 OpenAI 兼容接口（HTTPS，院内 CA 签发），每个请求带 Bearer 密钥。
        client = http_client or vllm_http_client(settings.vllm_ca_cert, settings.vllm_proxy)
        provider = OpenAIProvider(base_url=settings.vllm_base_url, api_key=settings.api_key, http_client=client)
        return OpenAIChatModel(settings.model, provider=provider, profile=VLLM_QWEN_PROFILE)
    provider = OpenAIProvider(api_key=settings.api_key, base_url="https://api.openai.com/v1", http_client=http_client)
    model_type = OpenAIResponsesModel if settings.openai_api == "responses" else OpenAIChatModel
    return model_type(settings.model, provider=provider)


def model_settings(settings, user_id):
    common = {"timeout": 120, "max_retries": 0}
    if settings.provider == "deepseek":
        return {**common, "extra_body": {"user_id": user_id, "thinking": {"type": "disabled"}}}
    if settings.provider == "ollama":
        # Ollama 兼容接口用 reasoning_effort=none 关闭思考（think 字段在该接口不生效）。
        return {**common, "openai_reasoning_effort": "none"}
    if settings.provider == "vllm":
        # 超时由 vllm_http_client 的 VLLM_TIMEOUT 分阶段设定，这里不再用单一数值覆盖。
        # 思考强度默认不发送，用服务端默认值；配置了才经 chat_template_kwargs.reasoning_effort 传给模板。
        result = {"max_retries": 0}
        if settings.vllm_reasoning_effort is not None:
            result["extra_body"] = {"chat_template_kwargs": {"reasoning_effort": settings.vllm_reasoning_effort}}
        return result
    result = {**common, "openai_store": False}
    if settings.reasoning_effort is not None:
        result["openai_reasoning_effort"] = settings.reasoning_effort
    return result
