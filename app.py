import logging
from datetime import date
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import ConfigDict, Field, field_validator, model_validator

from iat_service.iat_app import IATApp
from iat_service.models import IATAppRouters, IATRequest, IATResponse, IATRouterArgs, IATServiceConfig
from iat_service.router import IATRouter

from metric_evidence import DATA_DIR, EvidenceError, scan_discrepancies
from run_agent import ingest_sources, reconcile


class ChatRequest(IATRequest):
    model_config = ConfigDict(populate_by_name=True, alias_generator=None)
    message: str | None = Field(default=None, min_length=1, max_length=500)
    dashboards: tuple[str, str] | None = None
    report_dates: tuple[date, date] | None = None

    @field_validator("message", mode="before")
    @classmethod
    def strip_message(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_comparison_input(self):
        if sum(value is not None for value in (self.message, self.dashboards, self.report_dates)) != 1:
            raise ValueError("Provide a question, two dashboard IDs, or two report dates.")
        if self.dashboards is not None and len(set(self.dashboards)) != 2:
            raise ValueError("Choose two different dashboards.")
        if self.report_dates is not None and self.report_dates[0] >= self.report_dates[1]:
            raise ValueError("The earlier report date must come before the later one.")
        return self


class ChatResponse(IATResponse):
    model_config = ConfigDict(populate_by_name=True, alias_generator=None)
    report: dict


class ChatRouter(IATRouter):
    async def __call__(self, request: ChatRequest) -> ChatResponse:
        try:
            if request.report_dates is not None:
                report = await reconcile("Compare the KPI rules in force on the selected dates.", dates=request.report_dates)
            elif request.dashboards is not None:
                report = await reconcile("Investigate the selected dashboard discrepancy.", pair=request.dashboards)
            else:
                report = await reconcile(request.message)
        except Exception as error:
            logging.getLogger(__name__).exception("The reconciliation workflow failed.")
            raise HTTPException(
                status_code=503,
                detail="The comparison could not finish. Check that Ollama and the configured model are available.",
            ) from error
        return ChatResponse(report=report)


class ScanRequest(IATRequest):
    pass


class ScanResponse(IATResponse):
    model_config = ConfigDict(populate_by_name=True, alias_generator=None)
    scan: dict


class ScanRouter(IATRouter):
    async def __call__(self, request: ScanRequest) -> ScanResponse:
        try:
            snapshot = await ingest_sources(DATA_DIR)
            return ScanResponse(scan=scan_discrepancies(snapshot))
        except EvidenceError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error


config = IATServiceConfig(routers={
    "chat": IATAppRouters(
        label="chat",
        router_class=ChatRouter,
        router_args=IATRouterArgs(path="/chat", methods=["POST"], response_model=ChatResponse),
    ),
    "scan": IATAppRouters(
        label="scan",
        router_class=ScanRouter,
        router_args=IATRouterArgs(path="/scan", methods=["POST"], response_model=ScanResponse),
    )
})
iat_application = IATApp(
    config=config,
    router_args=list(config.routers.values()),
    middlewares=[],
    shutdown_hooks={},
    health_checks_calls={},
)
app = iat_application.app


@app.get("/", include_in_schema=False)
async def home():
    return FileResponse(Path(__file__).with_name("index.html"))
