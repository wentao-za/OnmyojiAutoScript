# This Python file uses the following encoding: utf-8
"""实例截图服务：给 OASX「截图」按钮提供按实例截取原生分辨率画面的能力。

能力面（前缀统一 /script，与 script_router 同前缀、不同文件）：
- ``POST   /script/{name}/screenshot``            立即截一张，存 ``log/screenshot/<时间戳>_<name>.png``
- ``GET    /script/{name}/screenshots``           列出该实例的截图（文件名实例名后缀匹配，新→旧）
- ``GET    /script/{name}/screenshots/{file}``    读取单张截图（image/png）
- ``DELETE /script/{name}/screenshots``           清理 N 天前的截图（按文件名日期，不按 mtime）
- ``GET    /script/{name}/screenshot-permission`` 当前是否允许截图（ws 连接/状态变化的兜底查询）

设计要点：
1. 采集在独立 spawn 进程内完成，复用 ``tool_capture_worker.run_annotator_capture_worker``，
   **不碰运行中脚本进程的 Device**：桌面客户端走 BitBlt 只读，模拟器会抢截图通道，
   因此模拟器实例运行中直接拒绝（守卫在 ``evaluate_permission``）。
2. 每个实例保留一个热态采集会话（空闲 180s 回收）：首张 2-5s，之后 ~0.3s。
3. 截图扁平存放、靠实例名区分。命名以时间戳开头（``20261202_111653_111_oas3.png``），
   这样资源管理器按文件名排序就等于按时间排序（用户 2026-12-02 要求；2026-11-28 的原始
   要求是实例名在前）。时间戳占了前缀，实例名只能落在后缀，故边界匹配锚定
   ``_<实例名>.png`` 结尾——靠 ``.png`` 收尾天然不会出现 oas1 吃掉 oas10。
4. 只认新命名（用户 2026-12-02 明确不要向后兼容）：旧的 ``<实例名>_<时间戳>.png``
   既不列出、也不下载、也不参与清理。
5. 一律保存原图、不缩放，供 annotator 调素材时按原像素取 ROI。
"""

import multiprocessing
import re
import threading
import time
import uuid
from pathlib import Path
from queue import Empty
from typing import Any

import cv2
import numpy as np
from fastapi import APIRouter, HTTPException, Path as ApiPath, Query
from fastapi.responses import FileResponse

from module.config.utils import desktop_mode_enabled
from module.logger import logger
from module.server.api_logger import ApiLoggingRoute
from module.server.main_manager import mm
from module.server.tool_capture_worker import run_annotator_capture_worker

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCREENSHOT_ROOT = (PROJECT_ROOT / "log" / "screenshot").resolve()

FRAME_RATE = 2
IDLE_STOP_SECONDS = 180.0
FIRST_FRAME_TIMEOUT_SECONDS = 20.0
CAPTURE_TIMEOUT_SECONDS = 8.0
SWEEP_INTERVAL_SECONDS = 10.0
CLEANUP_MAX_DAYS = 3650
LIST_MAX_LIMIT = 500

_CAPTURE_CONTEXT = multiprocessing.get_context("spawn")
_TS_FORMAT = "%Y%m%d_%H%M%S"


class ScreenshotError(Exception):
    """带业务码与 HTTP 状态码的截图错误。"""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _raise_screenshot_error(e: ScreenshotError) -> None:
    raise HTTPException(
        status_code=e.status_code,
        detail={"code": e.code, "message": e.message},
    )


_TS_STAMP_LEN = 8 + 1 + 6 + 1 + 3  # YYYYmmdd_HHMMSS_fff 共 19 字符


def _name_pattern(config_name: str) -> re.Pattern[str]:
    """实例名边界匹配：YYYYmmdd_HHMMSS_fff_<实例名>.png。"""
    return re.compile(r"^\d{8}_\d{6}_\d{3}_" + re.escape(config_name) + r"\.png$")


def _parse_file_time(file_name: str, config_name: str) -> float | None:
    """从文件名解析时间戳（前缀的 YYYYmmdd_HHMMSS_fff）。"""
    if not _name_pattern(config_name).match(file_name):
        return None
    stamp = file_name[:_TS_STAMP_LEN]
    parts = stamp.split("_")
    if len(parts) != 3:
        return None
    try:
        base = time.strptime(f"{parts[0]}_{parts[1]}", _TS_FORMAT)
        ms = int(parts[2])
    except (ValueError, IndexError):
        return None
    return time.mktime(base) + ms / 1000.0


def _process_alive(config_name: str) -> bool:
    """脚本进程是否仍在跑（含收尾期）。"""
    process = mm.script_process.get(config_name)
    if process is None:
        return False
    raw = getattr(process, "_process", None)
    try:
        return bool(raw is not None and raw.is_alive())
    except Exception:
        return False


def evaluate_permission(config_name: str) -> tuple[bool, str]:
    """是否允许对该实例截图，返回 (允许, 拒绝原因)。

    桌面客户端模式：允许（第二个 Device 对客户区做只读 BitBlt，不影响运行中的实例）。
    模拟器模式：实例运行中拒绝——会与脚本进程抢截图通道（scrcpy 单会话 / droidcast 重装 apk /
    nemu_ipc）；实例停止则允许（临时采集进程无竞争）。
    """
    try:
        config = mm.config_cache(config_name)
    except Exception as e:  # 配置名不存在 / 配置损坏
        # 细节只进日志，不透给 UI（pydantic 的错误串太长）
        logger.warning(f"[screenshot] config unavailable, config={config_name}, error={e}")
        return False, "实例配置不可用，无法判断截图权限"
    try:
        if desktop_mode_enabled(config):
            return True, ""
    except Exception as e:
        return False, f"读取实例模式失败: {e}"
    if _process_alive(config_name):
        return False, "实例运行中，模拟器截图会与运行中的截图通道抢占，请先停止运行后再截图"
    return True, ""


class _CaptureSession:
    """单个实例的热态采集会话（独立进程 + 命令/响应队列）。"""

    def __init__(self, config_name: str) -> None:
        self.config_name = config_name
        self.lock = threading.Lock()
        self._process = None
        self._state_queue = None
        self._frame_queue = None
        self._command_queue = None
        self._response_queue = None
        self._state = "stopped"
        self._error = ""
        self.last_used = 0.0

    # ---------- 进程生命周期 ----------

    def _start(self) -> None:
        self._state_queue = _CAPTURE_CONTEXT.Queue()
        self._frame_queue = _CAPTURE_CONTEXT.Queue(maxsize=1)
        self._command_queue = _CAPTURE_CONTEXT.Queue()
        self._response_queue = _CAPTURE_CONTEXT.Queue()
        self._process = _CAPTURE_CONTEXT.Process(
            target=run_annotator_capture_worker,
            args=(
                f"screenshot-{self.config_name}",
                self.config_name,
                FRAME_RATE,
                self._state_queue,
                self._frame_queue,
                self._command_queue,
                self._response_queue,
            ),
            name=f"screenshot-{self.config_name}",
            daemon=True,
        )
        self._process.start()
        self._state = "starting"
        self._error = ""
        logger.info(f"[screenshot] capture session start, config={self.config_name}")

    def _drain_state(self) -> None:
        if self._state_queue is None:
            return
        while True:
            try:
                payload = self._state_queue.get_nowait()
            except Empty:
                break
            except Exception:
                break
            if not isinstance(payload, dict):
                continue
            state = str(payload.get("state", "")).strip()
            if state:
                self._state = state
            self._error = str(payload.get("error", "")).strip()

    def _drain_frames(self) -> None:
        # 截图走 capture_now 现取，不依赖缓存帧；这里只为清空队列防止积压。
        if self._frame_queue is None:
            return
        while True:
            try:
                self._frame_queue.get_nowait()
            except Empty:
                break
            except Exception:
                break

    def _alive(self) -> bool:
        try:
            return bool(self._process is not None and self._process.is_alive())
        except Exception:
            return False

    def ensure_ready(self) -> None:
        """确保采集进程已建好 Device（state==running）。"""
        if self._alive() and self._state in ("running", "starting"):
            # 已在热态或启动中，等 running；若是 starting 继续等
            pass
        if not self._alive():
            self._start()

        deadline = time.time() + FIRST_FRAME_TIMEOUT_SECONDS
        while time.time() < deadline:
            self._drain_state()
            self._drain_frames()
            if self._state == "running":
                return
            if self._state == "error":
                message = self._error or "画面不可用"
                self.stop(reason="error")
                raise ScreenshotError("device_unavailable", message, 409)
            if not self._alive():
                self.stop(reason="exited")
                raise ScreenshotError("device_unavailable", "采集进程已退出，未取到画面", 409)
            time.sleep(0.1)
        self.stop(reason="timeout")
        raise ScreenshotError("device_unavailable", "等待画面超时（模拟器/客户端可能未响应）", 504)

    def stop(self, reason: str = "idle") -> None:
        process = self._process
        self._process = None
        if process is not None:
            try:
                if self._command_queue is not None:
                    self._command_queue.put_nowait({"type": "stop"})
            except Exception:
                pass
            try:
                process.join(timeout=1.5)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=0.5)
            except Exception:
                pass
        self._state = "stopped"
        logger.info(f"[screenshot] capture session stop, config={self.config_name}, reason={reason}")

    # ---------- 截图 ----------

    def capture(self, target: Path) -> None:
        """向采集进程下发 capture_now，由它当场 device.screenshot() 写盘。"""
        if self._command_queue is None or self._response_queue is None:
            raise ScreenshotError("device_unavailable", "采集进程未就绪", 409)
        request_id = uuid.uuid4().hex
        try:
            self._command_queue.put_nowait(
                {
                    "type": "capture_now",
                    "request_id": request_id,
                    "output_file": str(target),
                }
            )
        except Exception as e:
            raise ScreenshotError("capture_failed", f"提交截图请求失败: {e}", 500) from e

        deadline = time.time() + CAPTURE_TIMEOUT_SECONDS
        while time.time() < deadline:
            try:
                response = self._response_queue.get(timeout=0.1)
            except Empty:
                self._drain_state()
                if self._state == "error":
                    message = self._error or "画面不可用"
                    self.stop(reason="error")
                    raise ScreenshotError("device_unavailable", message, 409)
                if not self._alive():
                    self.stop(reason="exited")
                    raise ScreenshotError("capture_failed", "采集进程已退出，截图失败", 500)
                continue
            except Exception as e:
                raise ScreenshotError("capture_failed", f"读取截图结果失败: {e}", 500) from e
            if not isinstance(response, dict) or response.get("request_id") != request_id:
                continue
            if response.get("ok"):
                return
            raise ScreenshotError(
                str(response.get("code") or "capture_failed"),
                str(response.get("message") or "截图失败"),
                500,
            )
        raise ScreenshotError("capture_failed", "截图超时", 504)


class ScreenshotService:
    """按实例管理采集会话，并提供列表/读取/清理。"""

    def __init__(self) -> None:
        self._sessions: dict[str, _CaptureSession] = {}
        self._sessions_lock = threading.RLock()
        self._sweeper: threading.Thread | None = None

    # ---------- 会话 ----------

    def _ensure_sweeper(self) -> None:
        if self._sweeper is not None and self._sweeper.is_alive():
            return
        self._sweeper = threading.Thread(
            target=self._sweep_loop, name="screenshot-sweeper", daemon=True
        )
        self._sweeper.start()

    def _sweep_loop(self) -> None:
        while True:
            time.sleep(SWEEP_INTERVAL_SECONDS)
            now = time.time()
            with self._sessions_lock:
                for name, session in list(self._sessions.items()):
                    if session.lock.locked():
                        continue
                    if now - session.last_used < IDLE_STOP_SECONDS:
                        continue
                    if not session.lock.acquire(blocking=False):
                        continue
                    try:
                        session.stop(reason="idle")
                        self._sessions.pop(name, None)
                    finally:
                        session.lock.release()

    def _session(self, config_name: str) -> _CaptureSession:
        with self._sessions_lock:
            session = self._sessions.get(config_name)
            if session is None:
                session = _CaptureSession(config_name)
                self._sessions[config_name] = session
        return session

    # ---------- 业务 ----------

    def permission(self, config_name: str) -> dict[str, Any]:
        allowed, reason = evaluate_permission(config_name)
        return {"screenshot_allowed": allowed, "screenshot_reason": reason}

    def capture(self, config_name: str) -> dict[str, Any]:
        allowed, reason = evaluate_permission(config_name)
        if not allowed:
            code = "instance_running" if _process_alive(config_name) else "device_unavailable"
            raise ScreenshotError(code, reason, 409)

        self._ensure_sweeper()
        session = self._session(config_name)
        started_at = time.time()
        with session.lock:
            session.ensure_ready()
            target = SCREENSHOT_ROOT / self._build_file_name(config_name)
            target.parent.mkdir(parents=True, exist_ok=True)
            session.capture(target)
            session.last_used = time.time()

        size = target.stat().st_size
        width, height = self._image_size(target)
        elapsed_ms = int((time.time() - started_at) * 1000)
        logger.info(
            f"[screenshot] captured, config={config_name}, file={target.name}, "
            f"size={size}, {width}x{height}, elapsed={elapsed_ms}ms"
        )
        return {
            "code": "ok",
            "name": target.name,
            "path": self._relative_path(target),
            "abs_path": str(target),
            "size": size,
            "width": width,
            "height": height,
            "elapsed_ms": elapsed_ms,
        }

    def list_files(self, config_name: str, limit: int = 200) -> dict[str, Any]:
        SCREENSHOT_ROOT.mkdir(parents=True, exist_ok=True)
        pattern = _name_pattern(config_name)
        items: list[dict[str, Any]] = []
        for entry in SCREENSHOT_ROOT.iterdir():
            if not entry.is_file() or not pattern.match(entry.name):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            created = _parse_file_time(entry.name, config_name) or stat.st_mtime
            items.append(
                {
                    "name": entry.name,
                    "size": stat.st_size,
                    "created_at": created,
                    "mtime": stat.st_mtime,
                }
            )
        items.sort(key=lambda item: item["created_at"], reverse=True)
        return {
            "code": "ok",
            "root": "log/screenshot",
            "root_abs": str(SCREENSHOT_ROOT),
            "total": len(items),
            "items": items[: max(1, min(limit, LIST_MAX_LIMIT))],
        }

    def resolve_file(self, config_name: str, file_name: str) -> Path:
        if not _name_pattern(config_name).match(file_name):
            raise ScreenshotError("invalid_file", "文件名不匹配当前实例的截图命名规则", 400)
        target = (SCREENSHOT_ROOT / file_name).resolve()
        if target.parent != SCREENSHOT_ROOT:
            raise ScreenshotError("invalid_file", "非法的截图路径", 400)
        if not target.is_file():
            raise ScreenshotError("not_found", "截图不存在", 404)
        return target

    def cleanup(self, config_name: str, older_than_days: int = 30) -> dict[str, Any]:
        days = int(older_than_days)
        if days < 1 or days > CLEANUP_MAX_DAYS:
            raise ScreenshotError("invalid_days", f"保留天数需在 1-{CLEANUP_MAX_DAYS} 之间", 400)
        SCREENSHOT_ROOT.mkdir(parents=True, exist_ok=True)
        pattern = _name_pattern(config_name)
        cutoff = time.time() - days * 86400
        removed = 0
        freed = 0
        failed = 0
        for entry in SCREENSHOT_ROOT.iterdir():
            if not entry.is_file() or not pattern.match(entry.name):
                continue
            created = _parse_file_time(entry.name, config_name)
            if created is None or created >= cutoff:
                continue
            try:
                size = entry.stat().st_size
                entry.unlink()
                removed += 1
                freed += size
            except OSError as e:
                failed += 1
                logger.warning(f"[screenshot] cleanup failed, file={entry.name}, error={e}")
        logger.info(
            f"[screenshot] cleanup done, config={config_name}, older_than_days={days}, "
            f"removed={removed}, failed={failed}, freed={freed}"
        )
        return {
            "code": "ok",
            "older_than_days": days,
            "removed": removed,
            "failed": failed,
            "freed_bytes": freed,
        }

    # ---------- 工具 ----------

    @staticmethod
    def _build_file_name(config_name: str) -> str:
        now = time.time()
        local = time.localtime(now)
        ms = int(now * 1000) % 1000
        return f"{time.strftime(_TS_FORMAT, local)}_{ms:03d}_{config_name}.png"

    @staticmethod
    def _relative_path(target: Path) -> str:
        try:
            return target.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            return target.as_posix()

    @staticmethod
    def _image_size(target: Path) -> tuple[int, int]:
        try:
            # imdecode 而非 imread：非 ASCII 路径下同样可用
            data = np.fromfile(str(target), dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
            if image is not None:
                return int(image.shape[1]), int(image.shape[0])
        except Exception:
            pass
        return 0, 0


screenshot_service = ScreenshotService()

screenshot_app = APIRouter(
    prefix="/script",
    tags=["screenshot"],
    route_class=ApiLoggingRoute,
)


@screenshot_app.get("/{script_name}/screenshot-permission")
async def get_screenshot_permission(script_name: str):
    """当前实例是否允许截图（ws 未连接时的兜底查询）。"""
    return {"code": "ok", **screenshot_service.permission(script_name)}


@screenshot_app.post("/{script_name}/screenshot")
async def capture_screenshot(script_name: str):
    """截一张原生分辨率画面并落盘。"""
    try:
        result = screenshot_service.capture(script_name)
    except ScreenshotError as e:
        _raise_screenshot_error(e)
    return result


@screenshot_app.get("/{script_name}/screenshots")
async def list_screenshots(
    script_name: str,
    limit: int = Query(default=200, ge=1, le=LIST_MAX_LIMIT, description="最多返回条数"),
):
    """列出该实例的截图，新→旧。"""
    try:
        return screenshot_service.list_files(script_name, limit=limit)
    except ScreenshotError as e:
        _raise_screenshot_error(e)


@screenshot_app.get("/{script_name}/screenshots/{file_name}")
async def get_screenshot_file(
    script_name: str,
    file_name: str = ApiPath(description="截图文件名，需匹配 YYYYmmdd_HHMMSS_fff_<实例名>.png"),
):
    """读取单张截图。"""
    try:
        target = screenshot_service.resolve_file(script_name, file_name)
    except ScreenshotError as e:
        _raise_screenshot_error(e)
    return FileResponse(str(target), media_type="image/png")


@screenshot_app.delete("/{script_name}/screenshots")
async def cleanup_screenshots(
    script_name: str,
    older_than_days: int = Query(default=30, ge=1, le=CLEANUP_MAX_DAYS, description="清理多少天前的截图"),
):
    """按文件名日期清理 N 天前的截图。"""
    try:
        return screenshot_service.cleanup(script_name, older_than_days=older_than_days)
    except ScreenshotError as e:
        _raise_screenshot_error(e)
