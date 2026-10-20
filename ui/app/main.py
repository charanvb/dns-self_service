# FastAPI app entry point — wires together all route modules (auth/pages/zones/
# requests/approvals/admin) plus static files. Run via `uvicorn ui.app.main:app`.
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from shared.observability import configure_cloud_logging

from ui.app.middleware import MaxBodySizeMiddleware
from ui.app.routes.admin import router as admin_router
from ui.app.routes.approvals import router as approvals_router
from ui.app.routes.auth import router as auth_router
from ui.app.routes.pages import router as pages_router
from ui.app.routes.record_approvers import router as record_approvers_router
from ui.app.routes.requests import router as requests_router
from ui.app.routes.zones import router as zones_router

configure_cloud_logging()

app = FastAPI(title="DNS Self-Service Automation Platform")

app.add_middleware(MaxBodySizeMiddleware)
app.mount("/static", StaticFiles(directory="ui/app/static"), name="static")
app.include_router(auth_router)
app.include_router(pages_router)
app.include_router(zones_router)
app.include_router(requests_router)
app.include_router(approvals_router)
app.include_router(record_approvers_router)
app.include_router(admin_router)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
