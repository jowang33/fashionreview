"""日志配置：INFO 简洁，DEBUG 保留诊断上下文。"""

from __future__ import annotations

import copy
import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import signature

_task_id = ContextVar("log_task_id", default=None)
_DATEFMT = "%H:%M:%S"
_DETAIL_LOGGERS = (
    "uvicorn.access", "httpx", "httpcore", "openai", "watchfiles",
)


@contextmanager
def task_context(task_id: int | None):
    """作用域结束后恢复编号，避免线程复用时串号。"""
    token = _task_id.set(task_id)
    try:
        yield
    finally:
        _task_id.reset(token)


def task_logging(func):
    """入口与评分线程各自绑定参数中的任务编号。"""
    position = list(signature(func).parameters).index("task_id")

    @wraps(func)
    def wrapped(*args, **kwargs):
        task_id = kwargs.get(
            "task_id", args[position] if len(args) > position else None,
        )
        with task_context(task_id):
            return func(*args, **kwargs)

    return wrapped


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        task_id = getattr(record, "task_id", _task_id.get())
        record.task_label = f"[TAST {task_id}] " if task_id is not None else ""
        detailed = any(
            record.name == name or record.name.startswith(name + ".")
            for name in _DETAIL_LOGGERS
        )
        if detailed and record.levelno == logging.INFO:
            record.levelno = logging.DEBUG
            record.levelname = "DEBUG"
        return record.levelno >= logging.getLogger().getEffectiveLevel()


class _LevelFormatter(logging.Formatter):
    """DEBUG 展示堆栈，其余级别只显示简短消息。"""

    def __init__(self):
        super().__init__()
        self._info = logging.Formatter(
            "%(asctime)s %(task_label)s%(message)s", datefmt=_DATEFMT,
        )
        self._debug = logging.Formatter(
            "%(asctime)s | %(levelname)-5s | %(threadName)-12s | "
            "%(name)s | %(task_label)s%(message)s", datefmt=_DATEFMT,
        )
        self._notice = logging.Formatter(
            "%(asctime)s | %(levelname)-5s | %(task_label)s%(message)s",
            datefmt=_DATEFMT,
        )

    def format(self, record: logging.LogRecord) -> str:
        rendered = copy.copy(record)
        rendered.task_label = getattr(record, "task_label", "")
        if record.levelno == logging.DEBUG:
            return self._debug.format(rendered)
        rendered.exc_info = None
        rendered.exc_text = None
        rendered.stack_info = None
        formatter = self._info if record.levelno == logging.INFO else self._notice
        return formatter.format(rendered)


class _ConsoleHandler(logging.StreamHandler):
    """第三方异常也在 DEBUG 下补充完整堆栈。"""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        if (
            record.levelno > logging.DEBUG
            and (record.exc_info or record.stack_info)
            and logging.getLogger().isEnabledFor(logging.DEBUG)
        ):
            detail = copy.copy(record)
            detail.levelno = logging.DEBUG
            detail.levelname = "DEBUG"
            super().emit(detail)


def setup_logging(level: str = "INFO") -> None:
    """统一应用与 Uvicorn 输出，重复配置复用同一个处理器。"""
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = next(
        (h for h in root.handlers if getattr(h, "_fashionreview", False)), None,
    )
    if handler is None:
        handler = _ConsoleHandler(sys.stdout)
        handler._fashionreview = True
        handler.setFormatter(_LevelFormatter())
        handler.addFilter(_ContextFilter())
        root.addHandler(handler)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        service_logger = logging.getLogger(name)
        service_logger.handlers.clear()
        service_logger.setLevel(logging.NOTSET)
        service_logger.propagate = True


def get_logger(name: str) -> logging.Logger:
    """取一个已挂到根配置的 logger。"""
    return logging.getLogger(name)
