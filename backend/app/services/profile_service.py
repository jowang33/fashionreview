"""沿用 POI 统计，画像写入 Chroma；提供资源中心后台任务。"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from app.core.logging import get_logger
from app.db import repository as repo
from app.db.session import connection_scope
from app.services.profile_builder import build_profile
from app.services.rag import profiles

logger = get_logger(__name__)

_profile_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="profile")
_profile_jobs: dict[str, dict[str, Any]] = {}


def rebuild_profile(street_id: int) -> dict[str, Any] | None:
    """短事务读取原料，事务外统计和生成名称向量。"""
    with profiles.mutation_lock:
        with connection_scope() as conn:
            street = repo.get_street_by_id(conn, street_id)
            pois = repo.list_pois_by_street(conn, street_id)
        if not street or not pois:
            profiles.delete_profile(street_id)
            return None
        payload = {
            **build_profile(pois), "street_id": street_id,
            "update_time": datetime.now().isoformat(timespec="seconds"),
        }
        return profiles.put_profile(street, payload)


def ensure_profiles() -> None:
    """按需补齐有 POI 的地点，让别名查询也能发现资料。"""
    with connection_scope() as conn:
        streets = repo.list_resource_streets(conn)
    ready = profiles.profile_states()
    for street in streets:
        street_id = street["street_id"]
        if street_id in ready or not street["poi_total"]:
            continue
        try:
            with profiles.mutation_lock:
                if profiles.get_profile(street_id) is None:
                    rebuild_profile(street_id)
        except Exception as exc:
            logger.warning("RAG 画像生成失败，继续处理其他地点")
            logger.debug(
                "RAG 画像生成异常 street_id=%s：%s",
                street_id, exc,
                exc_info=True,
            )


def start_rebuild_profile_job(street_id: int) -> str:
    """异步触发画像生成，立即返回 job_id。资源中心页面轮询状态。"""
    job_id = uuid.uuid4().hex
    _profile_jobs[job_id] = {
        "job_id": job_id, "street_id": street_id,
        "status": "running", "error": None,
    }
    _profile_executor.submit(_run_rebuild_job, job_id, street_id)
    return job_id


def get_profile_job(job_id: str) -> dict[str, Any] | None:
    """查询画像生成任务状态。"""
    return _profile_jobs.get(job_id)


def _run_rebuild_job(job_id: str, street_id: int) -> None:
    try:
        prof = rebuild_profile(street_id)
        if prof is None:
            _profile_jobs[job_id].update({
                "status": "failed", "error": "该街区暂无 POI 事实数据",
            })
        else:
            _profile_jobs[job_id].update({"status": "completed", "error": None})
    except Exception as exc:  # noqa: BLE001
        _profile_jobs[job_id].update({"status": "failed", "error": str(exc)})
