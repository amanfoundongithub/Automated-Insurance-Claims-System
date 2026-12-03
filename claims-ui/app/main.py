import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
FORWARDED_REQUEST_HEADERS = ("content-type", "idempotency-key", "x-correlation-id")
FORWARDED_RESPONSE_HEADERS = ("content-type", "x-correlation-id")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(timeout=settings.proxy_timeout_seconds)
    logger.info("Claims UI started; backends=%s", settings.backends())
    try:
        yield
    finally:
        await app.state.http.aclose()


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "UP", "service": settings.app_name}


@app.get("/api/status")
async def backend_status(request: Request):
    """Reports the health of every backend service so the UI can show it."""
    result = {}
    for name, base_url in settings.backends().items():
        try:
            response = await request.app.state.http.get(
                f"{base_url}{settings.health_path(name)}", timeout=3
            )
            body = response.json()
            result[name] = body.get("status", "UNKNOWN") if response.status_code == 200 else "DOWN"
        except (httpx.HTTPError, ValueError):
            result[name] = "DOWN"
    logger.info("Backend status: %s", result)
    return result


@app.api_route("/api/{service}/{path:path}", methods=["GET", "POST"])
async def proxy(service: str, path: str, request: Request):
    base_url = settings.backends().get(service)
    if base_url is None:
        logger.warning("Rejected proxy request for unknown service=%s", service)
        return JSONResponse({"error": f"Unknown service: {service}"}, status_code=404)

    target = f"{base_url}/api/v1/{path}"
    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() in FORWARDED_REQUEST_HEADERS
    }
    body = await request.body()
    logger.info("Proxy %s /api/%s/%s -> %s", request.method, service, path, target)
    try:
        upstream = await request.app.state.http.request(
            request.method,
            target,
            params=request.query_params,
            content=body or None,
            headers=headers,
        )
    except httpx.HTTPError as error:
        logger.error("Upstream %s unreachable at %s: %s", service, target, error)
        return JSONResponse(
            {"error": f"{service} is unreachable", "detail": str(error)}, status_code=502
        )

    logger.info("Upstream %s responded with HTTP %s for %s", service, upstream.status_code, target)
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers={
            name: value
            for name, value in upstream.headers.items()
            if name.lower() in FORWARDED_RESPONSE_HEADERS
        },
    )


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
