from __future__ import annotations
from typing import Optional, Callable, Union
from commons import logs
from commons.confs import Configer
from commons.redis_builder import RedisProducer, __BaseRedisBuilder
import json
import re
import time
import datetime
import os
import threading

# 线程本地存储，用于存储 session_id
_thread_local = threading.local()

# 全局 RedisProducer 实例（单例，复用）
_global_producer: Optional[RedisProducer] = None

class __TmpStrRedisBuilder(__BaseRedisBuilder):
    pass

def _get_or_create_producer() -> Optional[RedisProducer]:
    """获取或创建全局 RedisProducer 实例（单例）"""
    global _global_producer
    if _global_producer is None:
        try:
            conf = Configer()
            redis_config = conf.config.get('redis-llmlog') or conf.config.get('redis', {})
            if redis_config:
                redis_builder = __TmpStrRedisBuilder(redis_config)
                _global_producer = RedisProducer(
                    redis_instance=redis_builder.instance,
                    expire_sec=redis_config.get('expire_sec', 7*24*60*60),
                    message_max_length=redis_config.get('message_max_length', None)
                )
                logs.info("自动初始化 RedisProducer 成功")
        except Exception as e:
            logs.warn(f"自动初始化 RedisProducer 失败：{e}")
            _global_producer = None
    return _global_producer

def set_llm_io_redis_context(agentic_session_id: str):
    """
    设置当前线程的 LLM IO Redis 发布上下文
    - agentic_session_id: 会话ID，作为 Redis topic
    
    注意：RedisProducer 会自动从配置初始化并复用
    """
    _thread_local.agentic_session_id = agentic_session_id
    # 触发 producer 初始化
    _get_or_create_producer()

def clear_llm_io_redis_context():
    """清除当前线程的 LLM IO Redis 发布上下文"""
    producer, agentic_session_id = get_llm_io_redis_context()
    if producer is not None and agentic_session_id:
        try:
            run_id = f"{agentic_session_id}"
            
            message_data = {
                "run_id": run_id,
                "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "agent_name": "业务规则",
                "token": " ",
                "end": "1",  # 1 表示已结束
            }
            producer.publish_message(topic=agentic_session_id, message_data=message_data)
        except Exception as e:
            logs.warn(f"发布 LLM IO 到 Redis 失败 (topic={agentic_session_id})：{e}")

    _thread_local.agentic_session_id = None

def get_llm_io_redis_context():
    """获取当前线程的 LLM IO Redis 发布上下文"""
    return _get_or_create_producer(), getattr(_thread_local, 'agentic_session_id', None)

try:
    from langchain_openai import ChatOpenAI
except Exception as e:
    raise


def log_llm_io(tag: str, resp=None, messages=None, log_path: str = "/tmp/memfs/log/llm_io.log"):
    """
    简化的 LLM IO 日志方法，调用方可以只传入 resp（模型返回对象）和/或 messages（输入消息列表）。
    - tag: 任意标签（例如 "invoke_attempt_1"）
    - resp: 模型返回对象（会尝试提取 content/text 或使用 str(resp)）
    - messages: 可为消息列表（每个消息可为对象或 dict），将拼接其 content 字段作为 user_prompt
    
    注意：如果需要发布到 Redis，请先调用 set_llm_io_redis_context() 设置上下文
    """
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    user_prompt = ""
    response_text = ""

    try:
        # 从 messages 中提取 user_prompt（兼容 dict、有 content 属性的对象、ChatPromptValue 类型）
        if messages:
            # 兼容 ChatPromptValue 类型（有 to_messages() 方法）
            if hasattr(messages, "to_messages") and callable(getattr(messages, "to_messages")):
                message_list = messages.to_messages()
                message_list = [message_list[0], message_list[-1]]
                user_prompt = "\n---------------\n".join(
                    (m.get("content") if isinstance(m, dict) else getattr(m, "content", str(m)))
                    for m in message_list
                )
            elif isinstance(messages, (list, tuple)):
                user_prompt = "\n".join(
                    (m.get("content") if isinstance(m, dict) else getattr(m, "content", str(m)))
                    for m in messages
                )
            else:
                user_prompt = str(messages)

        # 从 resp 中提取 response_text
        if resp is not None:
            response_text = getattr(resp, "content", None) or getattr(resp, "text", None) or str(resp)
    except Exception:
        # 忽略日志提取中的任何错误
        pass

    parts = [
        # include process and thread identifiers for easier tracing
        f"[{ts}] {tag} pid={os.getpid()} tid={threading.get_ident()} thread={threading.current_thread().name}\n",
        (user_prompt or ""),
        "\n\n",
        "### RESPONSE\n",
        (response_text or ""),
        "\n\n=============\n\n",
    ]

    # ensure directory exists
    d = os.path.dirname(log_path)
    if d and not os.path.exists(d):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass

    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.writelines(parts)
    except Exception as e:
        logs.warn(f"写入 LLM 日志文件失败 ({log_path})：{e}")

    # 发布到 Redis (如果已设置上下文)
    producer, agentic_session_id = get_llm_io_redis_context()
    if producer is not None and agentic_session_id:
        try:
            # 构建 run_id
            run_id = f"{agentic_session_id}"
            
            # 合并用户请求和模型响应到一条消息
            token_parts = []
            if user_prompt:
                token_parts.append(f"### PROMPT ###\n{user_prompt[:10000]}")
            if response_text:
                token_parts.append(f"### RESPONSE ###\n{response_text[:10000]}")
            
            if token_parts:
                combined_token = "\n\n".join(token_parts) + "\n\n"
                message_data = {
                    "run_id": run_id,
                    "timestamp": ts,
                    "agent_name": "业务规则",
                    "token": combined_token,
                    "end": "0",  # 1 表示已结束
                }
                producer.publish_message(topic=agentic_session_id, message_data=message_data)
        except Exception as e:
            logs.warn(f"发布 LLM IO 到 Redis 失败 (topic={agentic_session_id})：{e}")


class ChatOpenAIEx(ChatOpenAI):
    """ChatOpenAI 子类，在 invoke() 时自动记录输入输出日志。"""

    def invoke(self, *args, **kwargs):
        """
        调用父类的 invoke() 并记录日志。
        """
        resp = super().invoke(*args, **kwargs)
        msgs = args[0] if args else None
        log_llm_io("invoke", resp=resp, messages=msgs)
        return resp

    def multi_round_chat(
        self,
        system_prompt: Union[str, Callable[[], str]],
        user_prompt_generator: Callable[[int, Optional[str], dict], Optional[str]],
        result_integrator: Callable[[list, dict], list],
        stop_condition: Optional[Callable[[int, str, dict], bool]] = None,
        max_rounds: int = 100,
    ):
        """
        多轮对话方法，持续交互直到 user_prompt_generator 返回 None。
        
        参数：
        - system_prompt: 系统提示词，可以是字符串或返回字符串的 callable
        - user_prompt_generator: 用户提示词生成器 callable，接收参数：
            - round_num (int): 当前轮次（从 1 开始）
            - previous_response (str|None): 上一轮的模型响应内容
            - context (dict): 上下文字典，可在轮次间传递信息（由方法初始化为空字典，回调可修改）
          返回：用户提示词字符串，或 None 表示停止对话
        - stop_condition: 停止条件 callable（可选），接收参数：
            - round_num (int): 当前轮次
            - response_content (str): 当前响应内容
            - context (dict): 上下文字典（可能被回调修改过）
          返回：True 表示停止对话，False 表示继续
        - result_integrator: 结果整合器 callable，接收参数：
            - responses (list): 所有轮次的响应列表，每个元素为 (round_num, user_prompt, response_content)
            - context (dict): 对话过程中的上下文信息（可能被回调修改过）
          返回：整合后的最终结果
        - max_rounds: 最大对话轮次（安全限制），默认 100
        
        返回：整合后的最终结果（由 result_integrator 返回）
        """
        from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
        from langchain_core.runnables import RunnableWithMessageHistory
        from langchain_core.chat_history import InMemoryChatMessageHistory
        
        sys_prompt = system_prompt() if callable(system_prompt) else system_prompt
        
        # 初始化上下文和响应列表
        context = {}
        responses = []
        previous_response = None
        round_num = 0
        
        chat_history = InMemoryChatMessageHistory()
        
        MAX_HISTORY_COUNT = 9
        COMPRESSED_HISTORY_COUNT = 6
        MAX_TOKENS_RATIO = 0.7

        def get_session_history(session_id: str):
            """获取会话历史，支持压缩"""
            messages = chat_history.messages
            if not messages:
                return chat_history

            max_tokens = self.max_tokens or 20000 
            max_history_tokens = int(max_tokens * MAX_TOKENS_RATIO)

            def estimate_tokens(msgs):
                total = 0
                for m in msgs:
                    text = m.content
                    cn_chars = len(re.findall(r'[\u4e00-\u9fff]', text))
                    en_chars = len(re.findall(r'[a-zA-Z]', text))
                    nums = len(re.findall(r'\d', text))
                    other = len(text) - cn_chars - en_chars - nums
                    total += cn_chars // 2 + en_chars // 4 + nums // 3 + other // 4
                return total

            def compress_to_count(target_count: int):
                nonlocal messages
                messages = messages[-target_count:]
                chat_history.messages = messages

            if len(messages) > MAX_HISTORY_COUNT:
                compress_to_count(COMPRESSED_HISTORY_COUNT)

            total_tokens = estimate_tokens(messages)
            if total_tokens > max_history_tokens:
                compress_to_count(COMPRESSED_HISTORY_COUNT)
                while estimate_tokens(messages) > max_history_tokens and len(messages) > 1:
                    messages = messages[-len(messages) + 1:]
                    chat_history.messages = messages

            return chat_history
        
        prompt = ChatPromptTemplate.from_messages([
            ("system", sys_prompt),
            MessagesPlaceholder("history"),
            ("human", "{input}"),
        ])
        
        chain = prompt | self
        chain_with_history = RunnableWithMessageHistory(
            chain,
            get_session_history,
            input_messages_key="input",
            history_messages_key="history",
        )
        
        cfg = {"configurable": {"session_id": "default"}}
        while True:
            round_num += 1
            if round_num > max_rounds:
                logs.warn(f"达到最大轮次限制 {max_rounds}，停止对话")
                break
            
            user_prompt = user_prompt_generator(round_num, previous_response, context)
            
            if user_prompt is None:
                logs.info(f"用户提示词生成器返回 None，在第 {round_num - 1} 轮后停止对话")
                break
            
            try:
                ai_response = chain_with_history.invoke(
                    {"input": user_prompt},
                    config=cfg
                )
                response_content = getattr(ai_response, "content", str(ai_response))
                
                responses.append((round_num, user_prompt, response_content))
                previous_response = response_content
                
                logs.info(f"多轮对话第 {round_num} 轮完成")
                
                if stop_condition and callable(stop_condition):
                    if stop_condition(round_num, response_content, context):
                        logs.info(f"满足停止条件，在第 {round_num} 轮停止对话")
                        break
                        
            except Exception as e:
                logs.error(f"多轮对话第 {round_num} 轮调用模型失败：{e}")
                raise
        
        try:
            final_result = result_integrator(responses, context)
            logs.info(f"多轮对话完成，共 {len(responses)} 轮")
            return final_result
        except Exception as e:
            logs.error(f"结果整合失败：{e}")
            raise


class ChatOpenAIWithJsonRetry(ChatOpenAI):
    """ChatOpenAI 子类，在响应无法解析为 JSON 时重试 invoke()。"""

    def invoke(self, *args, json_parse_retries: int = 3, json_parse_retry_delay: int = 1, **kwargs):
        """
        调用父类的 invoke() 并确保返回内容可解析为 JSON。
        在不能解析时会重试，最多重试 `json_parse_retries` 次（默认 3 次），
        每次重试间隔 `json_parse_retry_delay` 秒（默认 1 秒）。

        注意：成功时返回解析后的 JSON。
        """
        max_retries = json_parse_retries
        retry_delay = json_parse_retry_delay

        parsed = None
        for attempt in range(1, max_retries + 1):
            resp = super().invoke(*args, **kwargs)
 
            msgs = args[0] if args else None
            log_llm_io(f"invoke_attempt_{attempt}", resp=resp, messages=msgs)
 
            # 尝试从响应中提取文本以验证是否可解析为 JSON
            try:
                text = getattr(resp, "content", str(resp))
                parsed = parse_json_from_text(text)
                if parsed is not None:
                    # 成功：返回原始父类响应（与 docstring 保持一致）
                    return parsed 
                else:
                    logs.warn(f"Attempt {attempt} did not yield parseable JSON.")
            except Exception as e:
                logs.warn(f"Attempt {attempt} failed to parse JSON: {e}")
 
            # 只有在还会继续重试时才等待
            if attempt < max_retries:
                time.sleep(retry_delay)
 
        logs.error(f"未能在 {max_retries} 次尝试内获得可解析为 JSON 的响应")
        return None


def _resolve_model_config(conf, model_config_key: str):
    """
    解析模型配置段为 (base_url, api_key, model_name, temperature, top_p)。
    顶层标量 model_key 仍走 find_first_value(键名无点,安全);
    嵌套模型段改用纯 dict 索引 conf["llm-model"][model_key],键名含 ./- 等任意字符都安全
    (老 jsonpath.py 按点分割路径、不支持 bracket 转义,裸 f-string 插值键名会断路径)。
    返回 None 表示配置缺失/段不存在。
    """
    model_key = conf.find_first_value(f"$.{model_config_key}")
    if not model_key:
        model_key = conf.find_first_value("$.llm-model-text-default")
        if not model_key:
            logs.error(f"配置键 $.{model_config_key} 未找到或为空，且 $.llm-model-text-default 也未配置")
            return None
    seg = (conf.get("llm-model") or {}).get(model_key)
    if not isinstance(seg, dict):
        return None
    base_url = seg.get("base_url")
    # P1-K:api_key 支持环境变量外置,优先级: env LLM_API_KEY > env {model_key upper}_API_KEY > 配置段 api_key。
    # 避免把真实密钥写进随源码/镜像分发的 config-dev.json;配置里留空或占位即可。
    env_api_key = (os.environ.get("LLM_API_KEY") or os.environ.get(f"{model_key.upper()}_API_KEY") or "").strip()
    api_key = env_api_key or seg.get("api_key")
    model_name = seg.get("model_name") or "default"
    # 用 `is not None` 兜底,避免 `0 or 0.2` 把合法的 temperature=0/top_p=0 吃成默认值
    t = seg.get("temperature")
    temperature = float(t if t is not None else 0.2)
    p = seg.get("top_p")
    top_p = float(p if p is not None else 0.9)
    return base_url, api_key, model_name, temperature, top_p


def get_chat_openai(conf: Configer = None, model_config_key: str = "coze.coze_model_name", request_timeout: int = 600, max_completion_tokens: int = 20000) -> Optional["ChatOpenAIEx"]:
    """
    使用配置构建 LangChain 的 ChatOpenAI，配置路径如下：
      llm-model.{model_key}.base_url / .api_key / .model_name / .temperature / .top_p
    （用纯 dict 索引读取,不依赖 jsonpath,键名可含 ./- 等任意字符）
    若 base_url 缺失则返回 None（本地无鉴权端点允许 api_key 为空）。
    """
    try:
        if not conf:
            conf = Configer()
        resolved = _resolve_model_config(conf, model_config_key)
        if resolved is None:
            logs.warn(f"LLM 配置不完整（$.{model_config_key} 指向的模型段缺失），跳过构建 ChatOpenAIEx")
            return None
        base_url, api_key, model_name, temperature, top_p = resolved
        if not base_url:
            logs.warn(f"LLM 配置不完整（base_url 缺失），跳过构建 ChatOpenAIEx")
            return None

        llm = ChatOpenAIEx(
            model=model_name,
            base_url=base_url,
            api_key=api_key,
            temperature=temperature,
            top_p=top_p,
            request_timeout=request_timeout,
            max_completion_tokens=max_completion_tokens,
        )
        return llm
    except Exception as e:
        logs.error(f"构建 ChatOpenAIEx 失败：{str(e)}", e)
        return None

def get_chat_openai_with_json_retry(
    conf: Configer = None,
    model_config_key: str = "coze.coze_model_name",
    request_timeout: int = 600,
    max_completion_tokens: int = 20000,
) -> Optional["ChatOpenAIWithJsonRetry"]:
    """
    使用与 get_chat_openai 相同的配置路径构建 ChatOpenAIWithJsonRetry。
    返回的实例为 ChatOpenAIWithJsonRetry；调用 invoke() 时可传入
    json_parse_retries 和 json_parse_retry_delay 来调整重试策略。
    """
    try:
        if not conf:
            conf = Configer()
        resolved = _resolve_model_config(conf, model_config_key)
        if resolved is None:
            logs.warn(f"LLM 配置不完整（$.{model_config_key} 指向的模型段缺失），跳过构建 ChatOpenAIWithJsonRetry")
            return None
        base_url, api_key, model_name, temperature, top_p = resolved
        if not base_url:
            logs.warn(f"LLM 配置不完整（base_url 缺失），跳过构建 ChatOpenAIWithJsonRetry")
            return None

        llm = ChatOpenAIWithJsonRetry(
            model=model_name,
            base_url=base_url,
            api_key=api_key,
            temperature=temperature,
            top_p=top_p,
            request_timeout=request_timeout,
            max_completion_tokens=max_completion_tokens,
        )
        return llm
    except Exception as e:
        logs.error(f"构建 ChatOpenAIWithJsonRetry 失败：{str(e)}", e)
        return None


def fix_json_string(json_str: str,
                    replace_control_chars: bool = True,
                    control_char_replacement: str = " ",
                    preserve_legal_escapes: bool = True) -> str:
    """
    修复 JSON 字符串中的常见转义问题和语法错误

    参数说明：
    - json_str: 原始待修复的 JSON 字符串
    - replace_control_chars: 是否替换 ASCII 控制字符（0x00-0x1F），默认 True
    - control_char_replacement: 控制字符的替换值，默认空格（可改为 "" 移除）
    - preserve_legal_escapes: 是否保留 JSON 合法转义（如 \\n、\\t、\\uXXXX），默认 True

    返回值：修复后的 JSON 字符串
    """
    if not isinstance(json_str, str):
        return json_str

    fixed = json_str


    # 转义字符串内的未转义双引号
    # 处理形如 ["xxx"yyy"zzz"] 的情况，将字符串内部的 " 转义为 \"
    def escape_quotes_in_json_strings(text):
        """转义 JSON 字符串值内部的双引号"""
        result = []
        in_string = False
        i = 0
        
        while i < len(text):
            char = text[i]
            
            # 检查是否是转义字符
            if char == '\\' and i + 1 < len(text):
                result.append(char)
                result.append(text[i + 1])
                i += 2
                continue
            
            # 处理双引号
            if char == '"':
                if not in_string:
                    # 开始一个字符串
                    in_string = True
                    result.append(char)
                else:
                    # 检查这是否是字符串的结束引号
                    # 如果后面紧跟着 : , ] } 或空白后跟这些字符，则这是结束引号
                    # 否则需要转义
                    j = i + 1
                    while j < len(text) and text[j] in ' \t\n\r':
                        j += 1
                    
                    if j >= len(text) or text[j] in ':,]}':
                        # 这是结束引号
                        in_string = False
                        result.append(char)
                    else:
                        # 这是字符串内部的引号，需要转义
                        result.append('\\')
                        result.append(char)
            else:
                result.append(char)
            
            i += 1
        
        return ''.join(result)
    
    fixed = escape_quotes_in_json_strings(fixed)

    # 1. 处理 ASCII 控制字符（JSON 非法，优先处理）
    if replace_control_chars:
        # 匹配所有 0x00-0x1F 的控制字符（不含 JSON 合法转义对应的原始字符）
        if preserve_legal_escapes:
            # 保留 JSON 合法转义（\b\f\n\r\t\"\\\/\uXXXX），只替换其他控制字符
            # 先捕获合法转义并临时替换，避免误处理，最后恢复
            legal_escapes = []
            escape_pattern = r'(\\(?:b|f|n|r|t|"|\\|/|u[0-9a-fA-F]{4}))'

            def capture_escape(match):
                legal_escapes.append(match.group(1))
                return f"__LEGAL_ESCAPE_{len(legal_escapes)-1}__"

            # 捕获所有合法转义
            fixed = re.sub(escape_pattern, capture_escape, fixed)
            # 替换剩余的控制字符
            fixed = re.sub(r'[\x00-\x1F]', control_char_replacement, fixed)
            # 恢复合法转义
            for i, escape in enumerate(legal_escapes):
                fixed = fixed.replace(f"__LEGAL_ESCAPE_{i}__", escape)
        else:
            # 不保留任何控制字符（包括合法转义对应的原始字符）
            fixed = re.sub(r'[\x00-\x1F]', control_char_replacement, fixed)

    # 3. 修复未转义的反斜杠（\）—— 转为 JSON 合法的 \\
    # 匹配 "未被转义的反斜杠"（前面不是 \，且后面不是 JSON 合法转义字符）
    fixed = re.sub(r'(?<!\\)\\(?!(b|f|n|r|t|"|\\|/|u[0-9a-fA-F]{4}))', r'\\\\', fixed)

    # 4. 修复多余的逗号（如数组/对象末尾的逗号）
    # 场景：[1,2,3,] → [1,2,3] 或 {"a":1,} → {"a":1}
    fixed = re.sub(r',\s*]', ']', fixed)
    fixed = re.sub(r',\s*}', '}', fixed)

    return fixed

def parse_json_from_text(text: str):
    """
    根据以下逻辑从任意文本中解析 JSON：
    - 移除 <think>...</think> 块
    - 清理 markdown 代码块
    - 提取最后出现的简单 {...} 或 [...] 子串并尝试解析
    """
    if text is None:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    
    # 先尝试使用更精确的向后遍历方法
    result = extract_last_json_from_text(text)
    if result is not None:
        return result
    
    # 如果向后遍历失败，使用正则匹配方法作为fallback
    # 优先提取最后出现的 JSON 数组或对象子串（简单匹配）
    m = re.findall(r"((?:\[.*?\])|(?:\{.*?\}))", text, flags=re.S)
    if m:
        try:
            return json.loads(fix_json_string(m[-1]))
        except Exception:
            logs.exception(f"从子串解析 JSON 失败：m[-1]={m[-1]}, text_preview={text[:500]}")
    return None


def extract_last_json_from_text(text: str):
    """
    从文本末尾向前遍历，找出最后一个完整的 JSON 对象或数组。
    
    该方法通过从文本末尾向前查找 } 或 ]，然后向前匹配对应的开始符号 { 或 [，
    并验证括号是否平衡，以提取出完整的 JSON 结构。
    
    参数:
        text: 待解析的文本字符串
    
    返回:
        解析成功返回 Python 对象（dict 或 list），失败返回 None
    """
    if text is None or not isinstance(text, str):
        return None
    
    # 移除 <think>...</think> 块
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    
    if not text:
        return None
    
    # 从文本末尾向前查找
    for i in range(len(text) - 1, -1, -1):
        char = text[i]
        
        # 找到可能的 JSON 结束符
        if char in ('}', ']'):
            start_char = '{' if char == '}' else '['
            end_char = char
            
            # 向前查找匹配的开始符号，并确保括号平衡
            depth = 1
            j = i - 1
            in_string = False
            string_quote = None  # 记录当前字符串使用的引号类型（'"' 或 "'"）
            
            while j >= 0 and depth > 0:
                current = text[j]
                
                # 处理字符串内部（忽略字符串内的括号）
                # 支持双引号和单引号，但需要匹配
                if current in ('"', "'"):
                    # 检查这个引号前面有多少个反斜杠
                    # 从后往前遍历，所以要向前（索引更小的方向）数反斜杠
                    backslash_count = 0
                    k = j - 1
                    while k >= 0 and text[k] == '\\':
                        backslash_count += 1
                        k -= 1
                    
                    # 如果反斜杠数量是偶数（包括0），则这个引号不是被转义的
                    # 奇数个反斜杠意味着这个引号被转义了
                    if backslash_count % 2 == 0:
                        # 这是一个真正的引号
                        if in_string:
                            # 如果已经在字符串内，检查是否是匹配的引号
                            if current == string_quote:
                                # 匹配的引号，退出字符串
                                in_string = False
                                string_quote = None
                            # 否则是另一种引号，忽略（在字符串内部）
                        else:
                            # 不在字符串内，进入字符串
                            in_string = True
                            string_quote = current
                    # 如果是被转义的引号，不改变字符串状态
                
                elif not in_string:
                    # 不在字符串内部时，才处理括号
                    if current == end_char:
                        depth += 1
                    elif current == start_char:
                        depth -= 1
                
                j -= 1
            
            # 找到匹配的开始位置
            if depth == 0:
                json_str = text[j + 1:i + 1]
                try:
                    # 尝试解析 JSON
                    return json.loads(fix_json_string(json_str))
                except Exception as e:
                    # 解析失败，继续向前查找
                    logs.error(f"尝试解析 JSON 失败（位置 {j+1}:{i+1}）: {e}")
                    continue
    
    # 未找到有效的 JSON
    return None
    