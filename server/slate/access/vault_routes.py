import hmac
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict

from slate.access.devices import SessionBindingError, verify_session_binding
from slate.access.routes import Owner
from slate.access.vault import Vault, VaultError
from slate.agent.agent import agent_key

logger = logging.getLogger("slate.vault.api")
router = APIRouter(tags=["vault"])
bearer = HTTPBearer(auto_error=False)


class VaultBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateVaultItem(VaultBody):
    kind: Literal["login", "secret"]
    label: str
    site: str = ""
    username: str = ""
    key_name: str = ""
    notes: str = ""
    secret: str = ""


class FillLoginRequest(VaultBody):
    username_selector: str = ""
    password_selector: str = ""
    submit: bool = False


def get_vault(request: Request) -> Vault:
    devices = request.app.state.devices
    return Vault(devices.store, clock=devices.clock)


VaultService = Annotated[Vault, Depends(get_vault)]


def require_agent(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if credentials is None or not credentials.credentials:
        raise HTTPException(401, "Send the turn scope or agent key as a bearer token")
    token = credentials.credentials
    entry = request.app.state.tasks.scope(token)
    if entry is not None:
        try:
            verify_session_binding(
                request,
                bound_device_id=entry.device_id,
                bound_session_id=entry.session_id,
            )
        except SessionBindingError as error:
            logger.warning(
                "slate.vault.api: rejected scoped request on %s (%s)",
                request.url.path,
                error.code,
            )
            raise HTTPException(403, str(error)) from error
        return token
    try:
        expected = agent_key()
    except OSError:
        expected = ""
    if expected and hmac.compare_digest(token.encode(), expected.encode()):
        return token
    logger.warning("slate.vault.api: rejected unauthorized vault agent request")
    raise HTTPException(401, "Invalid or expired turn scope")


AgentAuth = Depends(require_agent)


def vault_failed(error: VaultError) -> HTTPException:
    return HTTPException(error.status, str(error))


@router.get("/owner/vault", dependencies=[Owner])
async def list_vault(response: Response, vault: VaultService) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": await vault.list_items()}


@router.post("/owner/vault", status_code=201, dependencies=[Owner])
async def create_vault_item(
    body: CreateVaultItem, response: Response, vault: VaultService
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await vault.create(
            kind=body.kind,
            label=body.label,
            site=body.site,
            username=body.username,
            key_name=body.key_name,
            notes=body.notes,
            secret=body.secret,
        )
    except VaultError as error:
        raise vault_failed(error) from error


@router.delete("/owner/vault/{item_id}", status_code=204, dependencies=[Owner])
async def delete_vault_item(item_id: str, vault: VaultService) -> Response:
    try:
        await vault.delete(item_id)
    except VaultError as error:
        raise vault_failed(error) from error
    return Response(status_code=204)


@router.post("/owner/vault/{item_id}/verify", dependencies=[Owner])
async def verify_vault_item(
    item_id: str, response: Response, vault: VaultService
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await vault.verify(item_id)
    except VaultError as error:
        raise vault_failed(error) from error


@router.get("/vault/items", dependencies=[AgentAuth])
async def agent_list_vault(response: Response, vault: VaultService) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": await vault.list_items()}


@router.post("/vault/items/{item_id}/resolve", dependencies=[AgentAuth])
async def agent_resolve_vault(
    item_id: str, response: Response, vault: VaultService
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await vault.resolve(item_id)
    except VaultError as error:
        raise vault_failed(error) from error


@router.post("/vault/items/{item_id}/fill", dependencies=[AgentAuth])
async def agent_fill_vault_login(
    item_id: str,
    body: FillLoginRequest,
    response: Response,
    vault: VaultService,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await vault.fill_login(
            item_id,
            username_selector=body.username_selector,
            password_selector=body.password_selector,
            submit=body.submit,
        )
    except VaultError as error:
        raise vault_failed(error) from error
