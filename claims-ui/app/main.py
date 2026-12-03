import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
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


async def probe_backend(client: httpx.AsyncClient, name: str, base_url: str) -> dict:
    """Checks one backend's health endpoint and reports state, latency and any failure detail."""
    started = time.perf_counter()
    state, detail, components = "DOWN", None, {}
    try:
        response = await client.get(f"{base_url}{settings.health_path(name)}", timeout=3)
        body = response.json()
        if not isinstance(body, dict):
            detail = "Unexpected health response"
        elif response.status_code == 200:
            state = body.get("status", "UNKNOWN")
        else:
            detail = f"HTTP {response.status_code}"
        if isinstance(body, dict) and isinstance(body.get("components"), dict):
            components = {
                component: value.get("status", "UNKNOWN")
                for component, value in body["components"].items()
                if isinstance(value, dict)
            }
    except httpx.TimeoutException:
        detail = "Timed out after 3s"
    except httpx.HTTPError as error:
        detail = f"Unreachable ({type(error).__name__})"
    except ValueError:
        detail = "Invalid health response"
    return {
        "status": state,
        "latencyMs": round((time.perf_counter() - started) * 1000),
        "detail": detail,
        "components": components,
    }


async def probe_all(request: Request) -> dict[str, dict]:
    backends = settings.backends()
    probes = await asyncio.gather(
        *(probe_backend(request.app.state.http, name, url) for name, url in backends.items())
    )
    return dict(zip(backends, probes, strict=True))


@app.get("/api/status")
async def backend_status(request: Request):
    """Reports the health of every backend service so the UI can show it."""
    result = {name: probe["status"] for name, probe in (await probe_all(request)).items()}
    logger.info("Backend status: %s", result)
    return result


@app.get("/api/status/details")
async def backend_status_details(request: Request):
    """Per-service health with latency, failure reason and dependency components."""
    return {
        "checkedAt": datetime.now(timezone.utc).isoformat(),
        "services": await probe_all(request),
    }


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
