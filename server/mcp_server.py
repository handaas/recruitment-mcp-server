"""HandaaS 招聘大数据 MCP 服务。"""

import json
from typing import Annotated, Any
from pydantic import Field
import os
import sys
from hashlib import md5
from typing import Any, Literal
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
import threading
import time
from requests.adapters import HTTPAdapter


load_dotenv()

mcp = FastMCP(
    "企业用人需求洞察",
    instructions=(
        "面向企业简称解析、职位检索、雇主招聘画像、人才需求、薪酬和招聘趋势分析。"
        "同一 Product ID 可由不同场景工具复用，但单次调用只访问一个上游接口。"
    ),
    dependencies=["python-dotenv", "requests"],
)

GATEWAY_BASE_URL = "https://console.handaas.com/api/v1/integrator/call_api"
DEFAULT_TIMEOUT_SECONDS = 30.0

PRODUCT_IDS = {
    "enterprise_search": "675cea1f0e009a9ea37edaa1",
    "recruitment_details": "66b338e274bf098447db7f09",
    "recruitment_statistics": "66b338e274bf098447db7f1b",
    "social_security": "66a25a5fc9953b6f556f310c",
    "business_scale": "67189489ae286373219cdd32",
}

KeywordType = Literal["name", "nameId", "regNumber", "socialCreditCode"]
READ_ONLY_TOOL = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
SENSITIVE_RECRUITMENT_SOURCE_FIELDS = frozenset(
    {
        "recruitingSource",
        "recruitingSources",
        "recruitmentSource",
        "recruitmentSources",
    }
)


def _request_timeout() -> float:
    """读取请求超时配置，非法值回退为默认值。"""
    raw_value = os.environ.get("HANDAAS_REQUEST_TIMEOUT", "")
    try:
        value = float(raw_value) if raw_value else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _credential(name: str) -> str | None:
    """读取并清理认证配置。"""
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("your_"):
        return None
    return value


def _build_signature(call_params: dict[str, str], secret_key: str) -> str:
    """按 HandaaS Integrator Gateway 规则生成 MD5 签名。"""
    plain_text = "".join(str(call_params[key]) for key in sorted(call_params))
    return md5(f"{plain_text}{secret_key}".encode("utf-8")).hexdigest()


def _compact_params(params: dict[str, Any]) -> dict[str, Any]:
    """移除未提供的可选参数。"""
    return {key: value for key, value in params.items() if value is not None}


def _pagination_error(page_index: int, page_size: int) -> dict[str, Any] | None:
    """校验 HandaaS 分页公共约束。"""
    if page_index < 1:
        return {"error": "pageIndex 必须大于等于 1", "parameter": "pageIndex"}
    if page_size < 1 or page_size > 50:
        return {
            "error": "pageSize 必须在 1 到 50 之间",
            "parameter": "pageSize",
        }
    return None


def _list_limit_error(list_limit: int) -> dict[str, Any] | None:
    """校验画像类列表字段的返回上限。"""
    if list_limit < 1 or list_limit > 200:
        return {
            "error": "listLimit 必须在 1 到 200 之间",
            "parameter": "listLimit",
        }
    return None


def _limit_list_fields(result: Any, list_limit: int) -> Any:
    """限制超长画像列表，并显式记录被截断字段。"""
    if not isinstance(result, dict) or "error" in result:
        return result
    normalized = dict(result)
    truncated_fields: dict[str, dict[str, int]] = {}
    for key, value in result.items():
        if isinstance(value, list) and len(value) > list_limit:
            normalized[key] = value[:list_limit]
            truncated_fields[key] = {
                "total": len(value),
                "returned": list_limit,
            }
    if truncated_fields:
        normalized["truncatedFields"] = truncated_fields
    return normalized


def _remove_sensitive_recruitment_source_fields(value: Any) -> Any:
    """递归移除不应由 MCP 暴露的敏感字段。"""
    if isinstance(value, dict):
        return {
            key: _remove_sensitive_recruitment_source_fields(child)
            for key, child in value.items()
            if key not in SENSITIVE_RECRUITMENT_SOURCE_FIELDS
        }
    if isinstance(value, list):
        return [
            _remove_sensitive_recruitment_source_fields(child)
            for child in value
        ]
    return value


DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict[str, Any]) -> Any:
    """
    调用 HandaaS Integrator Gateway，并返回响应中的 data。

    不向调用方泄露密钥、签名、网关响应正文或底层网络异常详情。
    """
    integrator_id = _credential("INTEGRATOR_ID")
    secret_id = _credential("SECRET_ID")
    secret_key = _credential("SECRET_KEY")

    if not integrator_id:
        return {"error": "INTEGRATOR_ID 未配置"}
    if not secret_id:
        return {"error": "SECRET_ID 未配置"}
    if not secret_key:
        return {"error": "SECRET_KEY 未配置"}
    if not product_id:
        return {"error": "Product ID 不能为空"}

    call_params = {
        "product_id": product_id,
        "secret_id": secret_id,
        "params": json.dumps(
            _compact_params(params),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }
    call_params["signature"] = _build_signature(call_params, secret_key)
    url = f"{GATEWAY_BASE_URL}/{quote(integrator_id, safe='')}"

    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(
            url,
            data=call_params,
            timeout=_request_timeout(),
        )
    except requests.RequestException:
        return {"error": "HandaaS 网关请求失败，请稍后重试"}

    if response.status_code != 200:
        return {
            "error": "HandaaS 网关返回非成功状态",
            "statusCode": response.status_code,
        }

    try:
        payload = response.json()
    except (ValueError, requests.exceptions.JSONDecodeError):
        return {"error": "HandaaS 网关返回了无法解析的响应"}

    if not isinstance(payload, dict):
        return {"error": "HandaaS 网关返回格式异常"}
    if "data" in payload:
        return payload["data"]

    message = payload.get("msgCN") or payload.get("message") or "HandaaS 网关未返回 data"
    error = {"error": message}
    if payload.get("code") is not None:
        error["code"] = payload["code"]
    return error


def _recruitment_details(
    match_keyword: str,
    keyword_type: KeywordType,
    page_index: int,
    page_size: int,
) -> Any:
    """复用招聘明细 API。"""
    if error := _pagination_error(page_index, page_size):
        return error
    return _remove_sensitive_recruitment_source_fields(
        call_api(
            PRODUCT_IDS["recruitment_details"],
            {
                "matchKeyword": match_keyword,
                "keywordType": keyword_type,
                "pageIndex": page_index,
                "pageSize": page_size,
            },
        )
    )


def _recruitment_statistics(
    match_keyword: str,
    keyword_type: KeywordType,
) -> Any:
    """复用招聘统计 API。"""
    return _remove_sensitive_recruitment_source_fields(
        call_api(
            PRODUCT_IDS["recruitment_statistics"],
            {"matchKeyword": match_keyword, "keywordType": keyword_type},
        )
    )


@mcp.tool(title="关键词查询企业", annotations=READ_ONLY_TOOL)
def recruitment_enterprise_search(
    matchKeyword: str,
    pageIndex: int = 1,
    pageSize: int = 10,
) -> dict[str, Any]:
    """
    按企业简称、品牌、产品或其他关键词查询候选企业。

    用户只提供简称时先调用本工具，再将候选企业的全称、企业 ID
    或统一社会信用代码传给招聘职位、画像、薪酬或趋势 Tool。

    返回:
    - total: 候选企业总数。
    - resultList: 企业名称、企业 ID、统一社会信用代码及基础信息。
    """
    if error := _pagination_error(pageIndex, pageSize):
        return error
    return call_api(
        PRODUCT_IDS["enterprise_search"],
        {
            "matchKeyword": matchKeyword,
            "pageIndex": pageIndex,
            "pageSize": pageSize,
        },
    )


@mcp.tool(title="招聘职位检索", annotations=READ_ONLY_TOOL)
def recruitment_job_search(
    matchKeyword: str,
    keywordType: KeywordType = "name",
    pageIndex: int = 1,
    pageSize: int = 50,
) -> dict[str, Any]:
    """
    查询指定企业的招聘职位明细。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - keywordType: matchKeyword 的主体类型。
    - pageIndex: 页码，从 1 开始。
    - pageSize: 每页数量，最大 50。

    返回:
    - total: 招聘总数。
    - resultList: 职位名称、城市、学历、薪酬、工作年限、渠道等职位明细。
    """
    return _recruitment_details(matchKeyword, keywordType, pageIndex, pageSize)


@mcp.tool(title="雇主招聘画像", annotations=READ_ONLY_TOOL)
def recruitment_employer_profile(
    matchKeyword: str,
    keywordType: KeywordType = "name",
    listLimit: int = 50,
) -> dict[str, Any]:
    """
    查询企业招聘画像，包括福利、招聘城市、岗位关键词和平均薪资。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - keywordType: matchKeyword 的主体类型。
    - listLimit: 城市、业务标签等列表字段最多返回多少项，默认 50，最大 200。
    """
    if error := _list_limit_error(listLimit):
        return error
    return _limit_list_fields(
        _recruitment_statistics(matchKeyword, keywordType),
        listLimit,
    )


@mcp.tool(title="招聘需求分析", annotations=READ_ONLY_TOOL)
def recruitment_demand_analysis(
    matchKeyword: str,
    view: Literal["details", "statistics"] = "statistics",
    keywordType: KeywordType = "name",
    pageIndex: int = 1,
    pageSize: int = 50,
    listLimit: int = 50,
) -> dict[str, Any]:
    """
    分析企业人才需求，可选择职位明细或招聘统计视图。

    参数:
    - matchKeyword: 企业标识。
    - view: details=岗位级需求；statistics=企业汇总需求。
    - keywordType: matchKeyword 的主体类型。
    - pageIndex/pageSize: details 视图的分页参数。
    - listLimit: statistics 视图列表字段返回上限，默认 50，最大 200。

    说明:
    - 单次调用只访问所选视图对应的一个 Product ID，避免隐式双倍调用。
    """
    if view == "details":
        return _recruitment_details(matchKeyword, keywordType, pageIndex, pageSize)
    if error := _list_limit_error(listLimit):
        return error
    return _limit_list_fields(
        _recruitment_statistics(matchKeyword, keywordType),
        listLimit,
    )


@mcp.tool(title="职位薪酬查询", annotations=READ_ONLY_TOOL)
def recruitment_salary(
    matchKeyword: str,
    keywordType: KeywordType = "name",
    pageIndex: int = 1,
    pageSize: int = 50,
) -> dict[str, Any]:
    """
    查询企业职位薪酬明细，用于岗位和人才市场薪酬比较。

    返回翻页结果 total 与 resultList；resultList 中的 workingSalary
    包含币种、最低薪酬和最高薪酬。
    """
    return _recruitment_details(matchKeyword, keywordType, pageIndex, pageSize)


@mcp.tool(title="招聘趋势概览", annotations=READ_ONLY_TOOL)
def recruitment_trend(
    matchKeyword: str,
    keywordType: KeywordType = "name",
) -> dict[str, Any]:
    """
    查询企业招聘趋势概览，而非逐月时间序列。

    仅返回当前招聘人数、近三月招聘人数与岗位数、岗位平均更新频率
    和平均薪资，避免重复返回画像类长列表。
    """
    result = _recruitment_statistics(matchKeyword, keywordType)
    if not isinstance(result, dict) or "error" in result:
        return result
    fields = (
        "recruitingCurrentCount",
        "recruitingLastThreeMonthCount",
        "recruitingLastThreeMonthNo",
        "recruitingAvgUpdate",
        "recruitingAvgWorkingSalary",
    )
    return {field: result.get(field) for field in fields}


@mcp.tool(title="企业社保信息", annotations=READ_ONLY_TOOL)
def recruitment_social_security_info(
    matchKeyword: str,
    keywordType: KeywordType = "name",
    arYear: str | None = None,
) -> dict[str, Any]:
    """
    查询企业工商年报披露的社保参保人数、缴费基数与欠缴信息。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - keywordType: matchKeyword 的主体类型。
    - arYear: 可选年报年份，默认返回最新一年披露数据。
    """
    return call_api(
        PRODUCT_IDS["social_security"],
        {
            "matchKeyword": matchKeyword,
            "keywordType": keywordType,
            "arYear": arYear,
        },
    )


@mcp.tool(title="企业经营规模", annotations=READ_ONLY_TOOL)
def recruitment_business_scale(
    matchKeyword: str,
    keywordType: KeywordType = "name",
) -> dict[str, Any]:
    """
    查询企业人员规模区间与年营业额区间。

    参数:
    - matchKeyword: 企业名称、企业 ID、注册号或统一社会信用代码。
    - keywordType: matchKeyword 的主体类型。
    """
    return call_api(
        PRODUCT_IDS["business_scale"],
        {
            "matchKeyword": matchKeyword,
            "keywordType": keywordType,
        },
    )


def main(argv: list[str] | None = None) -> int:
    """启动 MCP 服务。"""
    arguments = sys.argv[1:] if argv is None else argv
    transport = arguments[0] if arguments else "stdio"
    if transport not in {"stdio", "sse", "streamable-http"}:
        print(
            "启动方式必须是 stdio、sse 或 streamable-http",
            file=sys.stderr,
        )
        return 2
    mcp.run(transport=transport)
    return 0




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def recruitment_patent_stats(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据提供的企业信息查询企业的专利情况，包括专利状态分布、专利申请与授权趋势、以及按专利类型分布的专利数量等。此接口可用于企业内部专利管理与分析、行业竞争态势研究、以及投资者评估企业创新能力和技术储备时的数据支持。通常适用于需要了解企业在专利方面详细布局的场景，如市场分析、科技项目评估、以及法律诉讼风险评估等。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - patentDivAppLegalStat: 专利状态分布 类型：list of dict
        - patentCount: 专利数量 类型：int
        - patentDivAppLegal: 专利状态名称 类型：string
    - patentTypeAppTimeStat: 专利申请趋势 类型：list of dict
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - year: 年份 类型：string
    - patentTypePubTimeStat: 专利授权趋势 类型：list of dict
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
        - year: 年份 类型：string
    - patentTypeStat: 专利类型分布 类型：dict
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66d5b7df537c3f61d646c230', params)


@mcp.tool()
def recruitment_court_hearings(
    matchKeyword: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 10,
    keywordType: str = None,
) -> dict:
    """
    该接口用于查询与给定企业相关的开庭公告信息，提供详细的庭审和公告细节。这一功能可以帮助法律从业者、企业管理人员或风险控制部门了解特定企业的法律诉讼情况及历史记录。场景包括企业尽职调查、市场竞争分析，以及企业内部风险管理，例如当涉及到企业收购或投资决策时，需要评估目标企业的法律状态与潜在风险。


    请求参数:
    - pageIndex: 页码 类型：int - 从1开始
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据，范围 1-50
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - total: 总数 类型：int
    - address: 庭审地点 类型：string
    - caseReason: 案由 类型：string
    - date: 开庭日期 类型：string
    - publishPage: 公告版面 类型：string
    - publishDate: 公告日期 类型：string
    - publishUnit: 开庭法院 类型：string
    - caseType: 公告类型 类型：string
    - relatedCaseNumber: 案号 类型：string
    - caseId: 开庭公告id 类型：string
    - caseRelatedPerson: 当事人 类型：dict
    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error

    # 构建请求参数
    params = {
        'pageIndex': pageIndex,
        'matchKeyword': matchKeyword,
        'pageSize': pageSize,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a0e123bc2d198e864482c4', params)


@mcp.tool()
def recruitment_litigation_risk_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的法律诉讼风险情况，输出包括法院公告、立案公告、开庭公告、裁判文书、被执行人、失信被执行人和限制高消费等信息，帮助用户评估企业的法律风险状况。该接口可能用于信贷风险评估、投资决策支持、企业合规审核、大数据分析中的舆情监测等场景，在这些场合中，获取企业的法律风险信息可以支持更全面的风险评估和决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66bb1aa834d3cd3e43928163', params)

if __name__ == "__main__":
    raise SystemExit(main())
