"""服务间共享的请求/响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


# ---------------- 清单注册表 ----------------

class ManifestSubmit(BaseModel):
    version: str = Field(..., pattern=r"^[A-Za-z0-9._-]{1,64}$", description="清单版本号")
    image_digests: list[str] = Field(..., min_length=1, description="待下线镜像摘要清单")
    activate: bool = Field(True, description="提交后是否立即置为当前版本")


class ManifestInfo(BaseModel):
    version: str
    image_digests: list[str]
    digest_count: int


class CurrentVersion(BaseModel):
    current_version: str


# ---------------- 预约生效时段 ----------------

class ReservationSubmit(BaseModel):
    version: str = Field(..., pattern=r"^[A-Za-z0-9._-]{1,64}", description="要预约生效的清单版本")
    start_at: datetime = Field(..., description="生效起点（UTC，含起点），必须带时区")
    end_at: datetime = Field(..., description="生效终点（UTC，不含终点），必须带时区")
    reason: Optional[str] = Field(None, max_length=500, description="备注，如夜间批次名称")

    @model_validator(mode="after")
    def _validate_window(self):
        if self.start_at.tzinfo is None or self.end_at.tzinfo is None:
            raise ValueError("start_at / end_at 必须带时区（请使用 UTC，如 2026-12-06T22:00:00Z）")
        if self.end_at <= self.start_at:
            raise ValueError("生效时段必须满足 start_at < end_at（半开区间 [start_at, end_at)）")
        return self


class ReservationInfo(BaseModel):
    reservation_id: str
    version: str
    start_at: datetime
    end_at: datetime
    registered_at: datetime
    sequence: int = Field(0, description="登记序号，严格递增，决定同刻登记的最后登记优先")
    reason: Optional[str] = None
    cancelled: bool = False
    cancelled_at: Optional[datetime] = None
    state: Literal["scheduled", "active", "expired", "cancelled"]


class ScheduleStatus(BaseModel):
    """当前生效版本与下一次实际换版视图。"""
    now: datetime
    regular_version: str = Field(..., description="常规激活版本（原激活入口维护）")
    effective_version: str = Field(..., description="当前真正生效的版本（预约优先于常规版）")
    effective_source: Literal["regular", "reservation"]
    active_reservation_id: Optional[str] = None
    next_switch_at: Optional[datetime] = Field(
        None, description="下一次实际换版时间（UTC）；同版交接已跳过，没有则为 null"
    )
    next_switch_version: Optional[str] = None


# ---------------- 日志分片 ----------------

class BloomBuildRequest(BaseModel):
    version: str
    image_digests: list[str]
    error_rate: float = 0.01
    simulate_failure: bool = False


class BloomState(BaseModel):
    state: Literal["not_ready", "building", "ready", "failed"]
    version: Optional[str] = None
    error: Optional[str] = None
    num_bits: Optional[int] = None
    num_hashes: Optional[int] = None
    item_count: Optional[int] = None
    persistent_path: Optional[str] = None


class ShardQueryRequest(BaseModel):
    version: str
    image_digests: list[str]
    use_bloom: bool = True


class LogRow(BaseModel):
    timestamp: str
    client_ip: str
    image_digest: str
    image_ref: str
    status: str
    bytes_sent: int


class ShardQueryResponse(BaseModel):
    shard_id: str
    version: str
    mode: Literal["bloom", "full"]
    bloom_state: Literal["not_ready", "building", "ready", "failed"]
    rows_scanned: int
    rows_returned: int
    bloom_candidates: int
    rows: list[LogRow]


# ---------------- 协调端 ----------------

class CoordinatedQueryRequest(BaseModel):
    version: Optional[str] = Field(
        None,
        description="固定清单版本；缺省时在查询开始时锁定注册表当前版本",
    )


class ShardResult(BaseModel):
    shard_id: str
    mode: Literal["bloom", "full"]
    bloom_state: str
    rows_scanned: int
    rows_returned: int
    bloom_candidates: int
    rows: list[LogRow]
    error: Optional[str] = None


class CoordinatedQueryResponse(BaseModel):
    query_id: str
    version: str
    digest_count: int
    image_digests: list[str]
    status: Literal["completed", "partial", "failed"]
    total_rows_returned: int
    total_rows_scanned: int
    shards: list[ShardResult]
    matched_rows: list[dict]
    notes: list[str] = []
    # 版本溯源：仅未显式指定版本时由注册表填充，表明该版本来自常规激活还是预约
    effective_source: Optional[Literal["regular", "reservation"]] = None
    active_reservation_id: Optional[str] = None


class ShardHealth(BaseModel):
    shard_id: str
    base_url: str
    reachable: bool
    rows_loaded: Optional[int] = None
    detail: Optional[str] = None
