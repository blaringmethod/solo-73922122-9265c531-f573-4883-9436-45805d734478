"""FastAPI surface for lid/body kit pairing."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path as ApiPath, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator

from .packing import PackingStore
from .packing_api import router as packing_router
from .store import Store

DEFAULT_DB_PATH = os.environ.get("DB_PATH", "data/pairs.db")


class CandidatePair(BaseModel):
    lid_id: str = Field(min_length=1, max_length=200)
    body_id: str = Field(min_length=1, max_length=200)


class CreateBatchRequest(BaseModel):
    pairs: list[CandidatePair] = Field(
        min_length=1,
        description="盖身对候选，已按尺寸筛好。",
    )
    size_class: str | None = Field(
        default=None,
        max_length=100,
        description="可选：这批候选所属的尺寸档，仅作记录。",
    )


class ReportRequest(BaseModel):
    lid_id: str = Field(min_length=1, max_length=200)
    body_id: str = Field(min_length=1, max_length=200)
    result: str = Field(description="'pass' 或 'fail'")

    @field_validator("result")
    @classmethod
    def _result_value(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"pass", "fail"}:
            raise ValueError("result must be 'pass' or 'fail'")
        return value


def get_store(request: Request) -> Store:
    return request.app.state.store


StoreDep = Annotated[Store, Depends(get_store)]


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = Store(path)
        # Packing tables live in the same SQLite file; the packing workflow
        # can therefore read platform deliveries produced by the pairing flow.
        app.state.packing = PackingStore(path)
        try:
            yield
        finally:
            app.state.packing.close()
            app.state.store.close()

    app = FastAPI(
        title="瓷器盖身配套与装箱核对服务",
        description=(
            "两套衔接的能力：\n\n"
            "1. **盖身配套**：建批（候选对）→ 自动开试合单 → 逐对报通过/失败 → 领单 "
            "→ 收齐后按实测重新配 → 交付平台交付单。\n"
            "2. **装箱核对 `/packing`**：按交付单号登记交付清单（原配件对）→ 按箱提交实扫盖号/器身号 "
            "（敞口箱整份重扫、版本递增、同件去重、跨箱撞号照实登记）→ 查箱核对缺件/别箱位置/重复件 "
            "→ 带版本封箱；版本一致、箱内至少一套、件件与原配件同箱且别箱无扫描记录才放行。"
            "已封箱拒绝重扫，已封件拒绝录入别箱，封箱后可查实装清单。\n\n"
            "根路径 `/` 跳转到 `/docs`（Swagger UI）。"
        ),
        version="1.1.0",
        lifespan=lifespan,
        openapi_tags=[
            {"name": "装箱核对 packing", "description": "交付清单登记、按箱扫描版本、核对报告与带版本封箱"},
            {"name": "batches", "description": "盖身候选批（配套工作流）"},
            {"name": "trial orders", "description": "试合单与实测上报、领单推进"},
            {"name": "ops", "description": "运维健康检查"},
        ],
    )

    app.include_router(packing_router)

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["ops"])
    def health() -> dict:
        return {"status": "ok"}

    @app.post("/batches", status_code=201, tags=["batches"])
    def create_batch(body: CreateBatchRequest, store: StoreDep) -> dict:
        return store.create_batch([(p.lid_id, p.body_id) for p in body.pairs])

    @app.get("/batches", tags=["batches"])
    def list_batches(store: StoreDep) -> list[dict]:
        return store.list_batches()

    @app.get("/batches/{batch_id}", tags=["batches"])
    def get_batch(
        store: StoreDep,
        batch_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        try:
            return store.get_batch(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/trial-orders/{order_id}", tags=["trial orders"])
    def get_order(
        store: StoreDep,
        order_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        try:
            return store.get_order(order_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/trial-orders/{order_id}/report", tags=["trial orders"])
    def report(
        store: StoreDep,
        body: ReportRequest,
        order_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """报一对的实测结果。

        同一张单、同一对再次上报时返回第一次入账的结果（`duplicate: true`），
        不会覆盖首次结论。单上所有对都收齐后，单据状态变成 `complete`。
        """
        try:
            return store.report(order_id, body.lid_id, body.body_id, body.result)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/trial-orders/{order_id}/claim", tags=["trial orders"])
    def claim(
        store: StoreDep,
        order_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """领单。

        单还没收齐：发回原单（`outcome: resume_order`）。收齐：按实测重新配，
        要么交付（`outcome: delivered`），要么再开一张试合单（`outcome: new_trial_order`）。
        已处理过的单重复领取不会推进流程（`outcome: already_claimed`）。
        """
        try:
            return store.claim(order_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return app


app = create_app()
