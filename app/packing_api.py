"""HTTP surface for the packing-verification API (装箱核对).

Canonical resource routes::

    POST   /packing/deliveries                                   登记交付清单
    GET    /packing/deliveries                                    交付单列表
    GET    /packing/deliveries/{delivery_no}                      交付单 + 各箱概况
    POST   /packing/deliveries/from-platform/{delivery_id}       从配套交付单导入清单
    GET    /packing/deliveries/{delivery_no}/collisions           跨箱撞号登记
    GET    /packing/deliveries/{delivery_no}/boxes                本单全部箱
    PUT    /packing/deliveries/{delivery_no}/boxes/{box_no}/scan  提交/整份重扫（替换）
    POST   /packing/deliveries/{delivery_no}/boxes/{box_no}/scan 同上（POST 别名）
    GET    /packing/deliveries/{delivery_no}/boxes/{box_no}       查箱：版本+核对报告
    POST   /packing/deliveries/{delivery_no}/boxes/{box_no}/seal  带版本封箱（入账）
    GET    /packing/deliveries/{delivery_no}/boxes/{box_no}/packing-list  已封箱实装清单

Two body-based aliases are provided for scanner integrations that prefer a
single endpoint::

    POST /packing/scan   {delivery_no, box_no, lids, bodies}
    POST /packing/seal   {delivery_no, box_no, version}
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .packing import PackingError, PackingStore

router = APIRouter(prefix="/packing", tags=["装箱核对 packing"])


def get_packing_store(request: Request) -> PackingStore:
    return request.app.state.packing


PackingDep = Annotated[PackingStore, Depends(get_packing_store)]


class ManifestPair(BaseModel):
    lid_id: str = Field(min_length=1, max_length=200, description="盖号（交付清单上的原配件盖）")
    body_id: str = Field(min_length=1, max_length=200, description="器身号（与该盖原配的器身）")


class CreateDeliveryRequest(BaseModel):
    model_config = {
        "json_schema_extra": {
            "example": {
                "delivery_no": "DEL-2026-1202-01",
                "note": "12 月首批交付清单",
                "pairs": [
                    {"lid_id": "LID-001", "body_id": "BODY-001"},
                    {"lid_id": "LID-002", "body_id": "BODY-002"},
                ],
            }
        }
    }

    delivery_no: str = Field(
        min_length=1, max_length=100, description="交付单号（业务单号，全局唯一）"
    )
    pairs: list[ManifestPair] = Field(
        min_length=1, description="交付清单：每个元素是一对原配件（盖号 + 原配器身号）"
    )
    note: str | None = Field(default=None, max_length=500, description="备注，可选")


class ScanRequest(BaseModel):
    model_config = {
        "json_schema_extra": {
            "example": {"lids": ["LID-001", "LID-002"], "bodies": ["BODY-001"]}
        }
    }

    lids: list[str] = Field(
        default_factory=list,
        description="本箱实扫的盖号；同箱重复只计一次；必须全部在交付清单上",
    )
    bodies: list[str] = Field(
        default_factory=list,
        description="本箱实扫的器身号；同箱重复只计一次；必须全部在交付清单上",
    )


class SealRequest(BaseModel):
    model_config = {"json_schema_extra": {"example": {"version": 1}}}

    version: int = Field(
        ge=0,
        description="查箱时返回的扫描版本；封箱时服务端会校验它与当前版本一致",
    )


class AliasScanRequest(ScanRequest):
    delivery_no: str = Field(min_length=1, max_length=100)
    box_no: str = Field(min_length=1, max_length=100)


class AliasSealRequest(SealRequest):
    delivery_no: str = Field(min_length=1, max_length=100)
    box_no: str = Field(min_length=1, max_length=100)


class ImportPlatformRequest(BaseModel):
    delivery_no: str | None = Field(
        default=None,
        max_length=100,
        description="装箱侧交付单号；省略时使用平台交付单 ID",
    )


def _raise_packing_error(exc: PackingError) -> None:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail.update(exc.details)
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


# ---------------------------------------------------------------- deliveries

@router.post("/deliveries", status_code=201, summary="登记交付清单（交付单号 + 盖身原配件对）")
def create_delivery(body: CreateDeliveryRequest, packing: PackingDep) -> dict:
    """登记一张交付单及其交付清单。

    清单以「原配件对」表示：每对 ``(lid_id, body_id)`` 声明哪个盖与哪个器身
    原配，封箱核对时以此判断「件件都和原配件同箱」。同一盖号/器身号在清单中
    只能出现一次。
    """
    try:
        return packing.create_delivery(
            body.delivery_no,
            [(p.lid_id, p.body_id) for p in body.pairs],
            note=body.note,
        )
    except PackingError as exc:
        _raise_packing_error(exc)


@router.get("/deliveries", summary="交付单列表")
def list_deliveries(packing: PackingDep) -> list[dict]:
    return packing.list_deliveries()


@router.get("/deliveries/{delivery_no}", summary="查交付单：清单与各箱核对概况")
def get_delivery(delivery_no: str, packing: PackingDep) -> dict:
    try:
        return packing.get_delivery(delivery_no)
    except PackingError as exc:
        _raise_packing_error(exc)


@router.post(
    "/deliveries/from-platform/{delivery_id}",
    status_code=201,
    summary="把配套流程产出的平台交付单导入为装箱交付清单",
)
def import_platform_delivery(
    delivery_id: str,
    packing: PackingDep,
    body: ImportPlatformRequest | None = None,
) -> dict:
    """复用既有「建批→试合→交付」流程的结果：平台交付单里的已交付盖身对
    直接作为装箱核对的交付清单与原配件关系。请求体可省略（使用平台交付单 ID
    作为装箱交付单号），或传 ``{"delivery_no": "自定义单号"}``。"""
    try:
        return packing.import_platform_delivery(
            delivery_id, body.delivery_no if body else None
        )
    except PackingError as exc:
        _raise_packing_error(exc)


# ---------------------------------------------------------------- collisions

@router.get(
    "/deliveries/{delivery_no}/collisions",
    summary="跨箱撞号登记：同一难道在多个箱的当前扫描",
)
def list_collisions(delivery_no: str, packing: PackingDep) -> dict:
    try:
        collisions = packing.collisions(delivery_no)
    except PackingError as exc:
        _raise_packing_error(exc)
    return {"delivery_no": delivery_no, "collision_count": len(collisions), "collisions": collisions}


# --------------------------------------------------------------------- boxes

@router.get("/deliveries/{delivery_no}/boxes", summary="列出交付单下全部箱记录")
def list_boxes(delivery_no: str, packing: PackingDep) -> list[dict]:
    try:
        return packing.list_boxes(delivery_no)
    except PackingError as exc:
        _raise_packing_error(exc)


@router.put(
    "/deliveries/{delivery_no}/boxes/{box_no}/scan",
    summary="提交本箱实扫（整份替换敞口箱记录，版本 +1）",
)
def put_scan(
    delivery_no: str, box_no: str, body: ScanRequest, packing: PackingDep
) -> dict:
    """提交本箱实扫的盖号和器身号。

    - 只收交付清单上的件号，混入别单件号时整份拒绝、不覆盖旧记录；
    - 敞口箱再次提交会**整份替换**上一份记录并生成新版本；
    - 同箱同件只计一次；
    - 若提交件已封入别箱，返回 409 并指明封箱箱号；
    - 返回体即查箱核对报告（含新版本号、缺件位置、别箱重复）。
    """
    try:
        return packing.submit_scan(delivery_no, box_no, body.lids, body.bodies)
    except PackingError as exc:
        _raise_packing_error(exc)


@router.post(
    "/deliveries/{delivery_no}/boxes/{box_no}/scan",
    summary="提交本箱实扫（POST 别名，语义同 PUT 整份替换）",
    include_in_schema=False,
)
def post_scan(
    delivery_no: str, box_no: str, body: ScanRequest, packing: PackingDep
) -> dict:
    return put_scan(delivery_no, box_no, body, packing)


@router.get(
    "/deliveries/{delivery_no}/boxes/{box_no}",
    summary="查箱：扫描版本、缺件及所在别箱、本箱别箱重复件",
)
def get_box(delivery_no: str, box_no: str, packing: PackingDep) -> dict:
    """返回当前扫描版本与核对结论：

    * ``version``：本箱当前扫描版本（封箱时必须原样带回）；
    * ``check.missing_partners``：本箱已扫件的原配件不在本箱时，列出缺什么件、
      该件在哪些别箱扫到（或尚未扫描）；
    * ``check.duplicated_items``：本箱哪些件同时在别箱有扫描记录；
    * ``check.blocking_reasons`` / ``check.sealable``：封箱阻断原因与是否可封。
    """
    try:
        return packing.get_box(delivery_no, box_no)
    except PackingError as exc:
        _raise_packing_error(exc)


@router.post(
    "/deliveries/{delivery_no}/boxes/{box_no}/seal",
    summary="带核对版本封箱（入账）；核对不过则列出原因且保留各箱记录",
)
def seal_box(
    delivery_no: str, box_no: str, body: SealRequest, packing: PackingDep
) -> dict:
    """封箱核对（入账）。必须带回查箱时的 ``version``：

    * 版本与当前版本不一致 → 409 ``version_mismatch``，请重新查箱；
    * 箱内至少有一套完整原配件；
    * 件件都与原配件同箱；
    * 本箱每件在别箱都没有扫描记录。

    任一条件不满足返回 422 ``seal_rejected``，``detail.reasons`` 给出全部原因，
    ``detail.box`` 为当前箱报告；不写入任何封箱状态，各箱记录原样保留。
    成功后箱状态变为 ``sealed``，并返回封箱快照（实装清单）。
    """
    try:
        return packing.seal_box(delivery_no, box_no, body.version)
    except PackingError as exc:
        _raise_packing_error(exc)


@router.get(
    "/deliveries/{delivery_no}/boxes/{box_no}/packing-list",
    summary="查已封箱的实装清单",
)
def get_packing_list(delivery_no: str, box_no: str, packing: PackingDep) -> dict:
    """封好的箱可查实装清单（封箱版本快照：盖号、器身号、成套配对与套数）。"""
    try:
        return packing.packing_list(delivery_no, box_no)
    except PackingError as exc:
        _raise_packing_error(exc)


# ------------------------------------------------------- body-based aliases

@router.post("/scan", summary="提交扫描（单端点别名：单号+箱号在请求体）")
def alias_scan(body: AliasScanRequest, packing: PackingDep) -> dict:
    try:
        return packing.submit_scan(body.delivery_no, body.box_no, body.lids, body.bodies)
    except PackingError as exc:
        _raise_packing_error(exc)


@router.post("/seal", summary="封箱（单端点别名：单号+箱号+版本在请求体）")
def alias_seal(body: AliasSealRequest, packing: PackingDep) -> dict:
    try:
        return packing.seal_box(body.delivery_no, body.box_no, body.version)
    except PackingError as exc:
        _raise_packing_error(exc)
