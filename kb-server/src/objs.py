"""
KB 通用返回对象 Result 与 uuid_key 再导出。

从 dce-agent-server/src/objs/__init__.py 抽取的精简子集：仅保留 KB API 使用的
Result（含 succ/succ1/fail/to_succ_resp/to_succ_resp1/to_fail_resp/to_dict 等）、
is_reasonable_http_error 与 uuid_key 再导出，去掉 mongoengine/celery/agent_platform_sdk 等
KB 不依赖的接线。
"""
import json
import uuid
from typing import Union, List, Dict, Tuple, Any

from commons import logs
from commons.objects import uuid_key  # 再导出，供 `from objs import uuid_key`
from flask_babel import gettext as _

_RESULT_SUCC = 1
_RESULT_SUCC1 = 200
_RESULT_FAIL = -1
_HTTP_OK = 200
_HTTP_FAIL = 500


class Result:
    """
    Agent返回对象格式
    """

    def __init__(self, request_id: str = "", status: int = 0, message: str = "", data: Union[List, object] = None):
        self._request_id: str = request_id
        self._status: int = status
        self._message: str = message
        self._data: Union[List, object] = data

    @property
    def result_id(self) -> str:
        return self._request_id

    @staticmethod
    def is_succ(ret: 'Result') -> bool:
        return ret.status == _RESULT_SUCC

    def set_result_id(self, value: str) -> 'Result':
        self._request_id = value
        return self

    @property
    def status(self) -> int:
        return self._status

    def set_status(self, value: int) -> 'Result':
        self._status = value
        return self

    @property
    def message(self) -> str:
        return self._message

    def set_message(self, value: str) -> 'Result':
        self._message = value
        return self

    @property
    def data(self) -> Union[object, List, Dict]:
        return self._data

    def set_data(self, value: Union[object, List, Dict]) -> 'Result':
        self._data = value
        return self

    @staticmethod
    def succ(request_id: str) -> 'Result':
        global _RESULT_SUCC
        result: Result = Result(request_id)
        result._status = _RESULT_SUCC
        return result

    @staticmethod
    def fail(request_id: Union[str, None], code: int = 0, str_or_exception: Union[Exception, str] = None,
             data: Union[List, object] = None) -> 'Result':
        e: Exception
        if isinstance(str_or_exception, BaseException):
            e = str_or_exception
        else:
            e = Exception(str(str_or_exception) if str_or_exception else _("Unknown error"))
        result: Result = Result(request_id)
        result._status = code
        result._message = str(e)
        result._data = data
        if e:
            logs.error(str(e), e)
        return result

    def to_succ_resp(self) -> Tuple[Dict, int]:
        global _HTTP_OK
        return self.to_dict(), _HTTP_OK

    def to_fail_resp(self, fail_code: int = None) -> Tuple[Dict, int]:
        return self.to_dict(), fail_code if is_reasonable_http_error(fail_code) else (
            self._status if is_reasonable_http_error(self._status) else _HTTP_FAIL)

    @staticmethod
    def succ1(request_id: str) -> 'Result':
        global _RESULT_SUCC1
        result: Result = Result(request_id)
        result._status = _RESULT_SUCC1
        return result

    def to_succ_resp1(self) -> Tuple[Dict, int]:
        global _RESULT_SUCC1
        return self.to_dict(), _RESULT_SUCC1

    def to_dict(self) -> Dict[str, Union[str, Any]]:
        return {
            "request_id": self._request_id,
            "status": self._status,
            "message": self._message,
            "data": self._data
        }

    @classmethod
    def from_dict(cls, data: dict):
        """
        从字典创建 Result 对象的类方法，以便于 JSON 反序列化。
        """
        result = cls(request_id=data.get("request_id", ""))
        result.set_result_id(data.get("request_id", "")).set_status(data.get("status", 0)). \
            set_message(data.get("message", "")).set_data(data.get("data"))
        return result

    def __repr__(self) -> str:
        return f"Result(request_id={self.result_id}, status={self.status}, message={self.message}, data={json.dumps(self.data, ensure_ascii=False)})"

    def to_str(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


def is_reasonable_http_error(status_code):
    """
    判断 HTTP 状态码是否适合用于 API 错误响应
    """
    reasonable_codes = {
        400, 401, 403, 404, 405, 406, 409, 422, 429,
        500, 501, 503
    }
    return status_code in reasonable_codes