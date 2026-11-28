# This Python file uses the following encoding: utf-8
"""OCR 模型规格的全局解析入口。

模型规格属于「这台机器上的 OCR 服务」，不随账号变化：

- 唯一真源：``config/deploy.yaml`` 的 ``Ocr.OcrModel``；
- 服务端据此预热，并且只保留一档模型常驻；
- 客户端据此对齐自己的请求超时，不另立默认值。

任何调用方都不要自己写死 ``medium`` / ``small``，统一走 :func:`get_ocr_model_size`。
"""
from typing import Optional

from module.logger import logger

SUPPORTED_MODEL_SIZES: tuple[str, ...] = ("medium", "small")
DEFAULT_MODEL_SIZE = "medium"
MODEL_SIZE_LABELS = {"medium": "标准", "small": "精简"}
MODEL_SIZE_SOURCE = "config/deploy.yaml Ocr.OcrModel"


def normalize_model_size(
    value: Optional[str],
    *,
    fallback: Optional[str] = None,
    source: str = "",
) -> str:
    """把配置值或入参归一成受支持的规格。

    空值（``None`` / 空串）直接回落，不告警——老配置里没有这个键属于正常情况；
    非空但不合法才告警，因为那说明有人填错了。
    """
    text = str(value).strip().lower() if value is not None else ""
    if text in SUPPORTED_MODEL_SIZES:
        return text
    target = fallback or DEFAULT_MODEL_SIZE
    if text:
        logger.warning(
            f"OCR 模型规格取值非法: {value!r}（来源 {source or '调用方'}），按 {target} 处理"
        )
    return target


def get_ocr_model_size() -> str:
    """读取全局配置里的模型规格，读不到时回落 medium。"""
    try:
        from module.server.setting import State

        return normalize_model_size(
            getattr(State.deploy_config, "OcrModel", None),
            source=MODEL_SIZE_SOURCE,
        )
    except Exception as exc:
        logger.warning(
            f"读取 {MODEL_SIZE_SOURCE} 失败，按 {DEFAULT_MODEL_SIZE} 处理: {exc}"
        )
        return DEFAULT_MODEL_SIZE


def model_size_label(model_size: str) -> str:
    """给日志用的人类可读名称，未知值原样返回。"""
    return MODEL_SIZE_LABELS.get(model_size, model_size)


def other_model_size(model_size: str) -> str:
    """返回另一个受支持的规格，用于加载失败时回退。"""
    for candidate in SUPPORTED_MODEL_SIZES:
        if candidate != model_size:
            return candidate
    return DEFAULT_MODEL_SIZE
