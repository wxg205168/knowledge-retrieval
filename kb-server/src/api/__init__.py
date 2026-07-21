"""
KB API 命名空间与通用返回模型（slim）。

合并自：
- agent-platform-plugin-server/src/api/__init__.py（agent_ns=/plugin）
- dce-agent-server/src/api/__init__.py（v1_ns=/api/v1）

移除了 mongoengine（APILogDocument/Embedded*）、agent_platform_sdk、coze、llm、supports.agentic_ai 等
KB 不依赖的接线与 API 日志钩子；只保留检索 + 入库 + 管理路由所需的命名空间与 result_specification。
"""
from flask import Response
from flask_babel import gettext as _
from flask_restx import fields

from commons.flask_objs import get_app, ServerApi

swagger_enabled: bool = "swagger-enabled" in get_app().config and get_app().config.get("swagger-enabled")
api = ServerApi(
    get_app(),
    version="1.0",
    title="KKB Server API",
    description="独立知识库服务 API（向量库 Milvus + ES 关键字检索 + 入库管理）",
    doc="/swagger" if swagger_enabled else False,
)

# 检索接口（沿用 plugin-server 的 /plugin 前缀，兼容现有调用方）
agent_ns = api.namespace("plugin", description="检索相关接口")
# 入库 / 管理 / 查询接口（沿用 dce-agent-server 的 /api/v1 前缀）
v1_ns = api.namespace("api/v1", description="知识库管理与入库接口", endpoint="a")

result_specification = api.model(
    "ResultSpecification",
    {
        "request_id": fields.String(readonly=False, description=_('Request ID,the same as the "request_id" in the request'), default=""),
        "status": fields.Integer(readonly=True, description=_("Status: 1/200: success, otherwise failure (error code)"), default=0),
        "message": fields.String(readonly=False, description=_("Error message,return empty string on success"), default=""),
        "data": fields.Raw(readonly=True, description=_("Return data in json format. What exactly is returned depends on the interface definition."), default={}),
    },
    description="",
)

app = get_app()


@app.route("/favicon.ico")
def favicon():
    return Response(status=204)


@app.errorhandler(Exception)
def handle_generic_error(error):
    return {"message": str(error)}, 500