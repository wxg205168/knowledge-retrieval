from __future__ import annotations

from typing import List, Optional
from commons import logs
from commons.confs import Configer
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage
from .llm_client import get_chat_openai


class SummarizationService:
    """
    LLM-based summarization with a maximum length constraint.
    - Target: summary length ≤ max_len characters.
    - Uses LangChain ChatOpenAI with config from llm-model.
    - Falls back to heuristic summarization on failure.
    """

    def __init__(self, max_len: int = 120, conf: Optional[Configer] = None) -> None:
        if max_len <= 0:
            raise ValueError("Invalid max_len")
        self.max_len = max_len
        self.conf = conf or Configer()
        self._llm = self._build_llm()
        logs.info(f"摘要服务初始化：最大长度={self.max_len}")

    def _build_llm(self) -> Optional[ChatOpenAI]:
        """
        Resolve LLM via shared client builder for reuse:
        - Reads $.llm-model.Qwen3-A3-30B.* (base_url, api_key, model_name, temperature, top_p)
        """
        try:
            llm = get_chat_openai(self.conf)
            if not llm:
                logs.warn("LLM 配置不完整或构建失败，使用启发式摘要")
            return llm
        except Exception as e:
            logs.error(f"构建 LLM 失败：{str(e)}", e)
            return None

    def summarize_texts(self, texts: List[str], max_len: Optional[int] = None, max_workers: int = 4) -> List[Optional[str]]:
        """
        Return a list of summaries (or None on failure). Non-blocking: failure does not raise.
        Optional max_len overrides the instance max length for this call.
        max_workers controls the thread pool size (default=4, capped to [1,32]).

        Summaries are generated in parallel using a thread pool. Heuristic fallback
        runs without special synchronization.
        """
        logs.info(f"开始摘要生成，输入条数={len(texts or [])} 指定最大长度={max_len if max_len else self.max_len} max_workers={max_workers}")
        eff_max = int(max_len) if max_len else int(self.max_len)
        texts_list = texts or []
        out: List[Optional[str]] = [None] * len(texts_list)

        if not texts_list:
            logs.info("摘要生成完成，输入为空，返回空列表")
            return out

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _worker(idx: int, t: str):
            try:
                s: Optional[str] = None
                if self._llm:
                    s = self._summarize_one_llm(t or "", eff_max)
                if not s:
                    s = self._heuristic_summary(t or "", eff_max)
                s = self._enforce_length(s, eff_max)
            except Exception as e:
                logs.error(f"摘要生成发生错误：{str(e)}", e)
                s = self._enforce_length(self._heuristic_summary(t or "", eff_max), eff_max)
            return idx, s

        workers = min(32, max(1, max_workers))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(_worker, i, t) for i, t in enumerate(texts_list)]
            for fut in as_completed(futures):
                idx, s = fut.result()
                out[idx] = s

        logs.info(f"摘要生成完成，输出条数={len(out)}")
        return out

    def summarize_texts_batched(self, texts: List[str], max_len: Optional[int] = None, batch_size: int = 5) -> List[Optional[str]]:
        """
        Batch multiple texts into a single LLM prompt per batch, reducing HTTP calls.
        Falls back to per-text heuristic on LLM failure.
        """
        logs.info(f"开始批量摘要生成，输入条数={len(texts or [])} 批大小={batch_size}")
        eff_max = int(max_len) if max_len else int(self.max_len)
        texts_list = texts or []
        out: List[Optional[str]] = [None] * len(texts_list)

        if not texts_list:
            return out

        prompt_max = max(1, eff_max - 20)

        for batch_start in range(0, len(texts_list), batch_size):
            batch = texts_list[batch_start : batch_start + batch_size]
            batch_indices = list(range(batch_start, min(batch_start + batch_size, len(texts_list))))

            if self._llm:
                try:
                    summaries = self._summarize_batch_llm(batch, prompt_max)
                    for i, s in zip(batch_indices, summaries):
                        out[i] = self._enforce_length(s or self._heuristic_summary(texts_list[i] or "", eff_max), eff_max)
                    continue
                except Exception as e:
                    logs.error(f"批量摘要 LLM 调用失败，回退到逐条：{str(e)}", e)

            # Fallback: per-text heuristic
            for i in batch_indices:
                out[i] = self._enforce_length(self._heuristic_summary(texts_list[i] or "", eff_max), eff_max)

        logs.info(f"批量摘要生成完成，输出条数={len(out)}")
        return out

    def _summarize_batch_llm(self, texts: List[str], max_chars: int) -> List[Optional[str]]:
        """Send multiple texts in one prompt; expect a JSON array of summaries back."""
        numbered = "\n".join(f"[{i+1}] {t}" for i, t in enumerate(texts))
        system_prompt = (
            "你是专业的技术文档编辑。请为下列每段文本分别生成归纳总结。\n"
            f"- 每条摘要长度不超过{max_chars}字（硬性上限）；\n"
            "- 保留关键信息与主题；不要引入不存在的事实；\n"
            "- 输出格式：严格返回一个 JSON 数组，元素为字符串，顺序与输入一致。\n"
            "  例如 [\"摘要1\",\"摘要2\",\"摘要3\"]，不得包含其他内容。"
        )
        user_prompt = f"请为以下内容分别生成摘要：\n\n{numbered}"
        resp = self._llm.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)])
        content = getattr(resp, "content", None)
        if not isinstance(content, str) or not content.strip():
            return [None] * len(texts)
        import json
        try:
            parsed = json.loads(content.strip())
            if isinstance(parsed, list) and len(parsed) == len(texts):
                return [str(s).strip() if s else None for s in parsed]
        except Exception:
            pass
        return [None] * len(texts)

    def _summarize_one_llm(self, text: str, max_len: Optional[int] = None) -> Optional[str]:
        if not text or not self._llm:
            return None
        eff_max = int(max_len) if max_len else int(self.max_len)
        # 少生成 10 个字, 以免被截断
        prompt_max = max(1, eff_max - 20)
        system_prompt = (
            "你是专业的技术文档编辑。请为输入文本生成归纳总结：\n"
            f"- 长度不超过{prompt_max}字（硬性上限）；\n"
            "- 保留关键信息与主题；不要引入不存在的事实；\n"
            "- 使用简洁、可读的句子。"
        )
        user_prompt = f"请为以下内容生成摘要：\n\n{text}"
        try:
            resp = self._llm.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)])
            content = getattr(resp, "content", None)
            return content.strip() if isinstance(content, str) and content.strip() else None
        except Exception as e:
            logs.error(f"LLM 摘要调用失败：{str(e)}", e)
            return None

    # ---- Heuristic fallback + length enforcement

    def _heuristic_summary(self, text: str, max_len: Optional[int] = None) -> Optional[str]:
        if not text:
            return None
        import re
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return None
        eff_max = int(max_len) if max_len else int(self.max_len)
        # Only enforce maximum length
        if len(cleaned) <= eff_max:
            return cleaned
        cut = cleaned[: eff_max]
        m = re.search(r".*[。！？.!?;；:：)]", cut)
        if m:
            return m.group(0)
        return cut.rstrip() + "…"

    def _enforce_length(self, summary: Optional[str], max_len: Optional[int] = None) -> Optional[str]:
        if not summary:
            return summary
        s = " ".join(summary.strip().split())
        eff_max = int(max_len) if max_len else int(self.max_len)
        if len(s) > eff_max:
            return s[: eff_max].rstrip() + "…"
        return s