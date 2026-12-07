"""思考截获层（票 09 决策 1/4 + PR3 确认项 B/C）：自定义 ChatOpenAI 子类。

langchain-openai 只对官方 OpenAI 规范负责，第三方扩展字段 `reasoning_content`
不提取不保留（T03 调研事实 F6/F7）——本子类把它截进 `additional_kwargs`：

1. 流式：覆写 `_convert_chunk_to_generation_chunk`，从原始分片 dict 的
   `choices[0].delta.reasoning_content` 取出思考，挂到产出分片的
   `additional_kwargs["reasoning_content"]`（每片一段增量；AIMessageChunk 合并时
   同名字符串拼接，整段思考靠同一条 function_call 参数累积的机制拼成）；
2. 非流式（确认项 B）：`_agenerate` 改走流式聚合——消息转换是模块级函数覆写不到，
   流式分片可截。代价是「关流式」的档位实际在用流式接口（探针已确认聚合后的
   usage_metadata / id 与非流式一致，见 tests/unit/test_reasoning_capture.py）；
3. 结构化输出：覆写 `_get_generation_chunk_from_completion`（response_format 分支
   走 get_final_completion 收尾，从 completion.choices[0].message.reasoning_content 取）；
4. 回传（票 09 决策 4 / 官方 F13）：覆写 `_get_request_payload`，历史里带思考的
   assistant 消息加上 `reasoning_content`；其余载荷逐字段不动（S1.6）。

双版本核对（S1.8）：1.6.1 与 1.6.6 的覆写点签名一致、均不读 reasoning_content；
1.6.6 的 `ChatOpenAI` 自带一层 `_get_request_payload` 覆写（L3821），本类的覆写
位于其子类、MRO 上遮蔽两版，super() 调用自动落到各版本的实现。
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI

REASONING_KEY = "reasoning_content"


def reasoning_of(message: BaseMessage) -> str:
    """从 LangChain 消息里取截获的思考文本（无则空串）。

    思考只存 additional_kwargs；langchain-core 1.6.5 会把它呈现为 reasoning 内容块
    （content_blocks 的派生属性），text_of 只取文本块，正文流不会被污染（T03 结论 6）。
    """
    value = (getattr(message, "additional_kwargs", None) or {}).get(REASONING_KEY)
    return value if isinstance(value, str) else ""


class ReasoningChatOpenAI(ChatOpenAI):
    """把智谱的 `reasoning_content` 截进 additional_kwargs 并按需回传的 ChatOpenAI 子类。"""

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        result = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        reasoning = self._reasoning_from_chunk(chunk)
        if result is not None and reasoning:
            result.message.additional_kwargs[REASONING_KEY] = reasoning
        return result

    def _get_generation_chunk_from_completion(
        self,
        completion: Any,
    ) -> ChatGenerationChunk:
        result = super()._get_generation_chunk_from_completion(completion)
        reasoning = self._reasoning_from_completion(completion)
        if reasoning:
            result.message.additional_kwargs[REASONING_KEY] = reasoning
        return result

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        """非流式路径改走流式聚合（确认项 B）：消息转换是模块级函数，覆写不到。

        聚合后的 ChatResult 对齐基类 `_create_chat_result` 的口径：
        - `llm_output["model_name"]` 保留（UsageCollector 的非流式回退链路，PR1 确认项）；
        - 消息 response_metadata 补 `model_name`（与 langchain-core astream 聚合行为
          一致，保证流式装配消息的 model 取值口径不变）。
        """
        generation: ChatGenerationChunk | None = None
        async for chunk in self._astream(
            messages, stop=stop, run_manager=run_manager, **kwargs
        ):
            generation = chunk if generation is None else generation + chunk
        if generation is None:
            # openai 流至少有一片；防御性退回基类非流式（丢失思考但不炸）
            return await super()._agenerate(
                messages, stop=stop, run_manager=run_manager, **kwargs
            )
        message = generation.message
        model_name = (generation.generation_info or {}).get("model_name") or self.model_name
        message.response_metadata = {
            **(getattr(message, "response_metadata", None) or {}),
            "model_name": model_name,
        }
        return ChatResult(
            generations=[
                ChatGeneration(message=message, generation_info=generation.generation_info)
            ],
            llm_output={"model_name": model_name, "model_provider": "openai"},
        )

    def _get_request_payload(
        self,
        input_: Any,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        # 票 09 决策 4（官方 F13「交错思考 + 工具必须显式保留」）：历史里带思考的
        # assistant 消息回传 reasoning_content。payload messages 与输入消息 1:1
        # （_convert_message_to_dict 逐条转换），按下标对齐。
        payload_messages: Any = payload.get("messages")
        if not isinstance(payload_messages, list):
            return payload
        messages: list[BaseMessage] = self._convert_input(input_).to_messages()
        if len(messages) != len(payload_messages):
            return payload
        for source, converted in zip(messages, payload_messages, strict=False):
            if not isinstance(source, AIMessage):
                continue
            reasoning = reasoning_of(source)
            if reasoning and isinstance(converted, dict):
                converted[REASONING_KEY] = reasoning
        return payload

    # ---------------------------------------------------------------- 提取
    @staticmethod
    def _reasoning_from_chunk(chunk: dict[str, Any]) -> str:
        """原始分片 dict → choices[0].delta.reasoning_content（无则空串）。"""
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
        if not choices:
            return ""
        delta = choices[0].get("delta") or {}
        value = delta.get(REASONING_KEY)
        return value if isinstance(value, str) else ""

    @staticmethod
    def _reasoning_from_completion(completion: Any) -> str:
        """openai Completion 对象 → choices[0].message.reasoning_content（无则空串）。"""
        choices = getattr(completion, "choices", None) or ()
        if not choices:
            return ""
        message = getattr(choices[0], "message", None)
        value = getattr(message, REASONING_KEY, None)
        return value if isinstance(value, str) else ""


__all__ = ["REASONING_KEY", "ReasoningChatOpenAI", "reasoning_of"]
