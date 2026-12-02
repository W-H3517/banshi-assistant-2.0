"""模型协议适配；业务工具与提示词在不同供应商之间共用。"""

from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.profiles import InlineDefsJsonSchemaTransformer
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.ollama import OllamaProvider
from pydantic_ai.providers.openai import OpenAIProvider

# 院内 vLLM 部署的 Qwen：服务名是 qwen，按 OpenAI 名称选出的默认配置不适用。
# 思考内容由 --reasoning-parser qwen3 放在 message.reasoning；工具不用 strict。
VLLM_QWEN_PROFILE = OpenAIModelProfile(
    json_schema_transformer=InlineDefsJsonSchemaTransformer, ignore_streamed_leading_whitespace=True,
    openai_chat_thinking_field="reasoning", openai_supports_strict_tool_definition=False,
)


def create_model(settings, *, http_client=None):
    if settings.provider == "deepseek":
        provider = DeepSeekProvider(api_key=settings.api_key, http_client=http_client)
        return OpenAIChatModel(settings.model, provider=provider)
    if settings.provider == "ollama":
        # 本机 Ollama 的 OpenAI 兼容接口；不需要密钥。
        provider = OllamaProvider(base_url=settings.ollama_base_url, http_client=http_client)
        return OpenAIChatModel(settings.model, provider=provider)
    if settings.provider == "vllm":
        # vLLM 的 OpenAI 兼容接口，每个请求带 Bearer 密钥。
        provider = OpenAIProvider(base_url=settings.vllm_base_url, api_key=settings.api_key, http_client=http_client)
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
        # 单次输入可达 1.4～1.9 万 token，首字要数秒，超时放宽。
        # 思考用 chat_template_kwargs 控制；服务端默认已关，这里明确关闭，不发 reasoning_effort。
        return {**common, "timeout": 180,
                "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    result = {**common, "openai_store": False}
    if settings.reasoning_effort is not None:
        result["openai_reasoning_effort"] = settings.reasoning_effort
    return result
