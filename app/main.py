from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response

from app.api.catalog import router as catalog_router
from app.api.collaboration import router as collaboration_router
from app.api.delivery import router as delivery_router
from app.api.monitor import router as monitor_router
from app.api.process import router as process_router
from app.api.scan import router as scan_router
from app.api.sync import router as sync_router
from app.api.system import router as system_router
from app.api.workspace import router as workspace_router
from app.core.errors import AppError
from app.core.resources import resource_path
from app.core.version import APP_VERSION


def error_response(*, code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


def create_app() -> FastAPI:
    app = FastAPI(title="资质整理平台", version=APP_VERSION)
    app.state.instance_id = uuid4().hex

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return error_response(
            code="VALIDATION_ERROR",
            message="请求参数不正确。",
            status_code=422,
        )

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            code=exc.code,
            message=exc.message,
            status_code=exc.status_code,
        )

    @app.get("/", include_in_schema=False)
    def root() -> FileResponse:
        return FileResponse(
            resource_path("app/web/index.html"),
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/phase2", include_in_schema=False)
    def phase2() -> FileResponse:
        return FileResponse(
            resource_path("app/web/phase2.html"),
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/phase3", include_in_schema=False)
    def phase3() -> FileResponse:
        return FileResponse(
            resource_path("app/web/phase3.html"),
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/phase4-production.js", include_in_schema=False)
    def phase4_production_script() -> FileResponse:
        return FileResponse(
            resource_path("app/web/phase4-production.js"),
            media_type="application/javascript",
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/phase4-production.css", include_in_schema=False)
    def phase4_production_styles() -> FileResponse:
        return FileResponse(
            resource_path("app/web/phase4-production.css"),
            media_type="text/css",
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/phase2-production.js", include_in_schema=False)
    def phase2_production_script() -> FileResponse:
        return FileResponse(
            resource_path("app/web/phase2-production.js"),
            media_type="application/javascript",
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/检测电子章.png", include_in_schema=False)
    def demo_seal_image() -> FileResponse:
        return FileResponse(
            resource_path("app/web/检测电子章.png"),
            media_type="image/png",
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/favicon.ico", include_in_schema=False, status_code=204)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "application": "qualification-platform",
            "version": APP_VERSION,
            "instance_id": app.state.instance_id,
        }

    app.include_router(system_router, prefix="/api/system", tags=["system"])
    app.include_router(workspace_router, prefix="/api/workspace", tags=["workspace"])
    app.include_router(scan_router, prefix="/api/scan", tags=["scan"])
    app.include_router(process_router, prefix="/api/process", tags=["process"])
    app.include_router(sync_router, prefix="/api/sync", tags=["sync"])
    app.include_router(
        collaboration_router, prefix="/api/collaboration", tags=["collaboration"]
    )
    app.include_router(catalog_router, prefix="/api/catalog", tags=["catalog"])
    app.include_router(delivery_router, prefix="/api/delivery", tags=["delivery"])
    app.include_router(monitor_router, prefix="/api/monitor", tags=["monitor"])
    return app


app = create_app()
