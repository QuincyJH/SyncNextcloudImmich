import os
import secrets

from fastapi import APIRouter, Body, Depends, Header, HTTPException, status

from app.services import config_service

router = APIRouter()


def require_config_token(x_config_token: str | None = Header(default=None)):
    """
    Gate every config endpoint behind a shared secret supplied in the
    `X-Config-Token` header. The token is read from CONFIG_API_TOKEN.

    If CONFIG_API_TOKEN is unset the API is disabled (503) rather than left
    open — these endpoints can read/write Immich credentials, so failing closed
    is the safe default.
    """
    expected = os.environ.get("CONFIG_API_TOKEN")
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Config API is disabled. Set CONFIG_API_TOKEN to enable it.",
        )
    if not x_config_token or not secrets.compare_digest(x_config_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Config-Token header.",
        )


@router.get("/mapping", dependencies=[Depends(require_config_token)])
def get_mapping():
    return config_service.read_mapping()


@router.put("/mapping", dependencies=[Depends(require_config_token)])
def put_mapping(data: dict = Body(...)):
    try:
        config_service.write_mapping(data)
    except config_service.ConfigValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    return {"status": "saved", "file": "mapping.json"}


@router.get("/mapping-files", dependencies=[Depends(require_config_token)])
def list_mapping_files():
    return config_service.list_mapping_files()


@router.get("/mapping-file", dependencies=[Depends(require_config_token)])
def get_mapping_file(name: str):
    try:
        return config_service.read_mapping_file(name)
    except config_service.ConfigValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))


@router.put("/mapping-file", dependencies=[Depends(require_config_token)])
def put_mapping_file(name: str, data: dict = Body(...)):
    try:
        config_service.write_mapping_file(name, data)
    except config_service.ConfigValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    return {"status": "saved", "file": name}


# Mapping sets with per-tag metadata (ids + created/updated dates), used by
# the /ui editor. The /mapping and /mapping-file routes above are the plain
# nested-JSON import/export view of the same data.

@router.get("/mapping-tags", dependencies=[Depends(require_config_token)])
def get_mapping_tags(name: str):
    try:
        return config_service.read_mapping_set(name)
    except config_service.ConfigValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))


@router.put("/mapping-tags", dependencies=[Depends(require_config_token)])
def put_mapping_tags(name: str, tags: list = Body(..., embed=True)):
    try:
        return config_service.write_mapping_set(name, tags)
    except config_service.ConfigValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))


@router.get("/user-config", dependencies=[Depends(require_config_token)])
def get_user_config():
    return config_service.read_user_config()


@router.put("/user-config", dependencies=[Depends(require_config_token)])
def put_user_config(data: list = Body(...)):
    try:
        config_service.write_user_config(data)
    except config_service.ConfigValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    return {"status": "saved", "file": "user_config.json"}
