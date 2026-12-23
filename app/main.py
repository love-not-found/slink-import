import asyncio
import hmac
import logging
import os
import sys
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, TimestampSigner
from pydantic import BaseModel, Field

from .config import ConfigError, Instance, Settings, load_settings
from .importer import (
    ImportOptions,
    SlinkClient,
    format_failed_links,
    parse_collection,
    parse_links,
)
from .accounts import DEFAULT_ACCOUNT, AccountStore
from .jobs import AccountStates, JobManager
from .saved_collections import CollectionStore

STATIC = Path(__file__).parent / "static"
COOKIE = "slink_import_session"
SESSION_DAYS = 30


class LoginBody(BaseModel):
    password: str


class JobBody(BaseModel):
    links: str
    public: bool = False
    account: str = DEFAULT_ACCOUNT
    collection: str = ""
    description: str = Field("", max_length=255)
    workers: int | None = None
    force: bool = False


class RetryBody(BaseModel):
    workers: int | None = None


class CollectionBody(BaseModel):
    name: str
    link: str
    account: str = DEFAULT_ACCOUNT


class AccountBody(BaseModel):
    name: str
    key: str


def check_writable(data_dir: Path) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        raise ConfigError(
            f"{data_dir} is not writable by uid {os.getuid()}: {e.strerror}. "
            "Set PUID/PGID to the owner of the data directory."
        ) from e


class InstanceContext:
    """Everything that belongs to one Slink instance; nothing is shared between instances."""

    def __init__(self, instance: Instance, settings: Settings):
        if instance.default_collection:
            parse_collection(instance.default_collection)
        check_writable(instance.data_dir)
        self.instance = instance
        self.accounts = AccountStore(instance.data_dir / "accounts.json", instance.api_key)
        self.states = AccountStates(instance.data_dir)
        self.jobs = JobManager(
            self.accounts,
            self.states,
            lambda key: SlinkClient(instance.url, key, settings.max_image_bytes),
            instance.data_dir / "jobs.json",
        )
        self.collections = CollectionStore(instance.data_dir / "collections.json")
        # Per-host salt: a login on one instance is never valid on another
        self.signer = TimestampSigner(settings.session_secret, salt=f"slink-import-login:{instance.host}")


def create_app(settings: Settings) -> FastAPI:
    contexts = {host: InstanceContext(i, settings) for host, i in settings.instances.items()}

    def get_ctx(request: Request) -> InstanceContext:
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
        ctx = contexts.get(host)
        if ctx is None:
            raise HTTPException(404, "unknown host")
        return ctx

    Ctx = Annotated[InstanceContext, Depends(get_ctx)]

    def logged_in(request: Request, ctx: InstanceContext) -> bool:
        token = request.cookies.get(COOKIE, "")
        try:
            ctx.signer.unsign(token, max_age=SESSION_DAYS * 86400)
            return True
        except BadSignature:
            return False

    def require_login(request: Request, ctx: Ctx) -> None:
        if not logged_in(request, ctx):
            raise HTTPException(401, "login required")

    def clamp_workers(value: int | None) -> int:
        return max(1, min(value or settings.workers, settings.max_workers))

    def require_account(ctx: InstanceContext, account_id: str) -> dict:
        account = ctx.accounts.get(account_id)
        if account is None:
            raise HTTPException(422, "account not found; add one under Manage accounts")
        return account

    def options_from(body: JobBody) -> ImportOptions:
        collection_ids: tuple[str, ...] = ()
        if body.collection.strip():
            try:
                collection_ids = (parse_collection(body.collection),)
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
        return ImportOptions(body.public, body.description, collection_ids)

    base = settings.base_path
    router = APIRouter(prefix=base)
    api = APIRouter(prefix=f"{base}/api", dependencies=[Depends(require_login)])

    @router.get("/", include_in_schema=False)
    def index(request: Request, ctx: Ctx):
        if not logged_in(request, ctx):
            return RedirectResponse(f"{base}/login", status_code=303)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @router.get("/login", include_in_schema=False)
    def login_page(ctx: Ctx):
        return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    @router.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    @router.post("/auth/login")
    async def login(body: LoginBody, request: Request, response: Response, ctx: Ctx):
        if not hmac.compare_digest(body.password.encode(), settings.ui_password.encode()):
            await asyncio.sleep(1)  # slow down password guessing
            raise HTTPException(401, "wrong password")
        response.set_cookie(
            COOKIE,
            ctx.signer.sign("ok").decode(),
            max_age=SESSION_DAYS * 86400,
            path=base or "/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return {"ok": True}

    @router.post("/auth/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE, path=base or "/")
        return {"ok": True}

    @api.get("/config")
    def config(ctx: Ctx):
        return {
            "slinkUrl": ctx.instance.url,
            "defaultPublic": settings.default_public,
            "defaultCollection": ctx.instance.default_collection,
            "workers": settings.workers,
            "maxWorkers": settings.max_workers,
        }

    @api.get("/accounts")
    def list_accounts(ctx: Ctx):
        return ctx.accounts.list()

    @api.post("/accounts", status_code=201)
    def add_account(body: AccountBody, ctx: Ctx):
        try:
            return ctx.accounts.add(body.name, body.key)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    @api.delete("/accounts/{account_id}", status_code=204)
    def delete_account(account_id: str, ctx: Ctx):
        try:
            removed = ctx.accounts.delete(account_id)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        if not removed:
            raise HTTPException(404, "account not found")
        ctx.collections.delete_for_account(account_id)
        ctx.states.remove(account_id)

    @api.get("/collections")
    def list_collections(ctx: Ctx):
        return ctx.collections.list()

    @api.post("/collections", status_code=201)
    def save_collection(body: CollectionBody, ctx: Ctx):
        require_account(ctx, body.account)
        try:
            return ctx.collections.save(body.name, body.link, body.account)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    @api.delete("/collections/{collection_id}", status_code=204)
    def delete_collection(collection_id: str, ctx: Ctx):
        if not ctx.collections.delete(collection_id):
            raise HTTPException(404, "collection not found")

    @api.post("/jobs", status_code=201)
    def create_job(body: JobBody, ctx: Ctx):
        links = parse_links(body.links)
        if not links:
            raise HTTPException(422, "no links given")
        account = require_account(ctx, body.account)
        options = options_from(body)
        return ctx.jobs.create(links, options, clamp_workers(body.workers), body.force, account)

    @api.get("/jobs")
    def list_jobs(ctx: Ctx):
        return ctx.jobs.list()

    @api.get("/jobs/{job_id}")
    def get_job(job_id: str, ctx: Ctx):
        job = ctx.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job

    @api.post("/jobs/{job_id}/retry", status_code=201)
    def retry_job(job_id: str, body: RetryBody, ctx: Ctx):
        job = ctx.jobs.get(job_id)
        failures = ctx.jobs.failures(job_id)
        if job is None or failures is None:
            raise HTTPException(404, "job not found")
        if not failures:
            raise HTTPException(422, "this job has no failed links")
        o = job["options"]
        options = ImportOptions(o["public"], o["description"], tuple(o["collectionIds"]))
        workers = clamp_workers(body.workers or job["workers"])
        account = require_account(ctx, job["account"]["id"])
        return ctx.jobs.create(list(failures), options, workers, False, account)

    @api.get("/jobs/{job_id}/failed-links.txt")
    def failed_links(job_id: str, ctx: Ctx):
        failures = ctx.jobs.failures(job_id)
        if failures is None:
            raise HTTPException(404, "job not found")
        return PlainTextResponse(
            format_failed_links(failures),
            headers={"Content-Disposition": 'attachment; filename="failed-links.txt"'},
        )

    app = FastAPI(title="Slink link importer", docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    app.include_router(api)
    app.mount(f"{base}/static", StaticFiles(directory=STATIC), name="static")

    if base:
        @app.get(base, include_in_schema=False)
        def add_slash():
            return RedirectResponse(f"{base}/", status_code=308)

    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    try:
        settings = load_settings()
        app = create_app(settings)
    except (ConfigError, ValueError) as e:
        print(f"config error: {e}", file=sys.stderr)
        sys.exit(2)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=settings.port,
        log_level="warning",
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
