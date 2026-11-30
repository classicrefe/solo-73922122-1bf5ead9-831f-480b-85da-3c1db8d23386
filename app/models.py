"""Request/response schemas for the re-cut cue tracking API."""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_SHOTS = 24
MAX_RECORDINGS = 12
MAX_BATCH_OPERATIONS = 24

SAMPLE_PAYLOAD = {
    "title": "第三集 重剪版",
    "shots": [
        {"shot_no": "S01", "material_no": "M1", "src_in_ms": 0,
         "src_out_ms": 20000, "film_in_ms": 0},
        {"shot_no": "S02", "material_no": "M2", "src_in_ms": 50000,
         "src_out_ms": 80000, "film_in_ms": 20000},
        {"shot_no": "S03", "material_no": "M1", "src_in_ms": 10000,
         "src_out_ms": 30000, "film_in_ms": 60000},
    ],
    "lines": [
        {"start_ms": 23000, "end_ms": 24500, "text": "旁白 A"},
        {"start_ms": 36000, "end_ms": 37000, "text": "旁白 B"},
    ],
    "recordings": [
        {"label": "R1", "material_no": "M1", "src_start_ms": 1000, "duration_ms": 4000},
        {"label": "R2", "material_no": "M2", "src_start_ms": 55000, "duration_ms": 6000},
        {"label": "R3", "material_no": "M2", "src_start_ms": 52000, "duration_ms": 5000},
        {"label": "R4", "material_no": "M1", "src_start_ms": 16000, "duration_ms": 3000},
        {"label": "R5", "material_no": "M2", "src_start_ms": 70000, "duration_ms": 4000},
        {"label": "R6", "material_no": "M1", "src_start_ms": 11000, "duration_ms": 3000},
    ],
}


class ShotIn(BaseModel):
    """A shot in the new cut (原速: film duration == source duration)."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "shot_no": "S01",
                    "material_no": "M1",
                    "src_in_ms": 0,
                    "src_out_ms": 20000,
                    "film_in_ms": 0,
                }
            ]
        }
    )

    shot_no: str = Field(min_length=1, max_length=32, description="镜头号")
    material_no: str = Field(min_length=1, max_length=64, description="素材号")
    src_in_ms: int = Field(ge=0, description="素材源入点（毫秒）")
    src_out_ms: int = Field(gt=0, description="素材源出点（毫秒）")
    film_in_ms: int = Field(ge=0, description="新片中的起点（毫秒）")

    @model_validator(mode="after")
    def _range(self) -> "ShotIn":
        if self.src_out_ms <= self.src_in_ms:
            raise ValueError("src_out_ms 必须大于 src_in_ms")
        return self


class ShotPatch(BaseModel):
    """Partial edit of one shot; omitted fields keep their current value."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"film_in_ms": 30000}]}
    )

    shot_no: str | None = Field(default=None, min_length=1, max_length=32)
    material_no: str | None = Field(default=None, min_length=1, max_length=64)
    src_in_ms: int | None = Field(default=None, ge=0)
    src_out_ms: int | None = Field(default=None, gt=0)
    film_in_ms: int | None = Field(default=None, ge=0)


class LineIn(BaseModel):
    """A dialogue interval in film time."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"start_ms": 23000, "end_ms": 24500, "text": "旁白"}]}
    )

    start_ms: int = Field(ge=0, description="台词起点（毫秒，含）")
    end_ms: int = Field(gt=0, description="台词止点（毫秒，不含）")
    text: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _range(self) -> "LineIn":
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms 必须大于 start_ms")
        return self


class RecordingIn(BaseModel):
    """An old voice-over take: a source-time range on one material."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "label": "R1",
                    "material_no": "M1",
                    "src_start_ms": 1000,
                    "duration_ms": 4000,
                }
            ]
        }
    )

    label: str | None = Field(default=None, max_length=64)
    material_no: str = Field(min_length=1, max_length=64)
    src_start_ms: int = Field(ge=0, description="源上的开口时刻（毫秒）")
    duration_ms: int = Field(gt=0, description="时长（毫秒）")


class TrackCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    shots: list[ShotIn] = Field(min_length=1, max_length=MAX_SHOTS)
    lines: list[LineIn] = Field(default_factory=list)
    recordings: list[RecordingIn] = Field(default_factory=list, max_length=MAX_RECORDINGS)

    model_config = ConfigDict(json_schema_extra={"example": SAMPLE_PAYLOAD})


class ConfirmIn(BaseModel):
    shot_id: int = Field(gt=0, description="要把该录音钉在哪个镜头")

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"recording_id": 1, "shot_id": 1}]}
    )


class BatchConfirmIn(BaseModel):
    """One operation in a batch: pin a recording to a shot."""

    op: Literal["confirm"] = Field(description="操作类型：确认")
    recording_id: int = Field(gt=0, description="录音 ID")
    shot_id: int = Field(gt=0, description="镜头 ID")

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"op": "confirm", "recording_id": 1, "shot_id": 1}]
        },
    )


class BatchUndoIn(BaseModel):
    """One operation in a batch: drop a recording's confirmation."""

    op: Literal["undo"] = Field(description="操作类型：撤销")
    recording_id: int = Field(gt=0, description="录音 ID")

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"op": "undo", "recording_id": 1}]},
    )


BatchOperation = Annotated[
    Union[BatchConfirmIn, BatchUndoIn], Field(discriminator="op")
]


class BatchApplyIn(BaseModel):
    """Confirm and/or undo several pairings as one schedule pass.

    Operations run in list order.  Each one sees the pairings left by the ones
    before it that succeeded; a rejected operation is recorded and the batch
    carries on from the pairings it had just before that operation.
    """

    operations: list[BatchOperation] = Field(
        min_length=1,
        max_length=MAX_BATCH_OPERATIONS,
        description=f"按顺序执行的操作，最多 {MAX_BATCH_OPERATIONS} 笔",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "operations": [
                        {"op": "undo", "recording_id": 1},
                        {"op": "confirm", "recording_id": 1, "shot_id": 1},
                    ]
                }
            ]
        }
    )


class BatchOpResultOut(BaseModel):
    index: int = Field(description="操作在请求列表中的下标，从 0 开始")
    op: Literal["confirm", "undo"]
    recording_id: int
    shot_id: int | None = Field(
        default=None, description="确认操作的镜头 ID；撤销为 null"
    )
    ok: bool
    reason: str | None = Field(
        default=None, description="被拒原因；成功为 null"
    )
    confirmed_shot_id: int | None = Field(
        default=None,
        description="处理该笔之前的确认值（被拒时即保留的搭配）；撤销前为已确认镜头",
    )


class BatchApplyOut(BaseModel):
    track_id: int
    applied_count: int = Field(description="成功落库的操作笔数")
    rejected_count: int
    results: list[BatchOpResultOut]
    plan: PlanOut = Field(description="整批提交后重新出单的排轨结果")


class ShotOut(BaseModel):
    id: int
    shot_no: str
    material_no: str
    src_in_ms: int
    src_out_ms: int
    film_in_ms: int
    film_out_ms: int
    seq: int
    active: bool


class LineOut(BaseModel):
    id: int
    start_ms: int
    end_ms: int
    text: str


class RecordingOut(BaseModel):
    id: int
    label: str
    material_no: str
    src_start_ms: int
    src_end_ms: int
    duration_ms: int
    seq: int
    confirmed_shot_id: int | None


class PlacementOut(BaseModel):
    recording_id: int
    label: str
    shot_id: int
    shot_no: str
    film_start_ms: int
    film_end_ms: int
    src_start_ms: int
    src_end_ms: int
    confirmed: bool


class UnplacedOut(BaseModel):
    recording_id: int
    label: str
    reason: Literal[
        "no_matching_shot",
        "blocked_by_dialogue",
        "blocked_by_confirmed",
        "no_free_slot",
    ]
    detail: str


class ConflictOut(BaseModel):
    type: Literal[
        "shot_missing",
        "material_mismatch",
        "out_of_shot_range",
        "dialogue_overlap",
        "confirmed_overlap",
    ]
    recording_ids: list[int]
    shot_id: int | None = None
    message: str


class PlanOut(BaseModel):
    track_id: int
    status: Literal["ready", "paused"]
    shot_count: int
    recording_count: int
    placed_count: int
    confirmed_count: int
    placed_total_ms: int
    placements: list[PlacementOut]
    unplaced: list[UnplacedOut]
    conflicts: list[ConflictOut]


class TrackSummary(BaseModel):
    id: int
    title: str
    created_at: str


class TrackDetail(BaseModel):
    id: int
    title: str
    created_at: str
    shots: list[ShotOut]
    lines: list[LineOut]
    recordings: list[RecordingOut]
    plan: PlanOut
