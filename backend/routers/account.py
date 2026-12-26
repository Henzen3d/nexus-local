from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel

from backend.auth import get_current_user
from backend.database import get_db

router = APIRouter(prefix="/api/me", tags=["me"])


class OwnProviderKey(BaseModel):
    api_key: str
    account_id: str | None = None


@router.get("")
async def get_my_account(current_user: dict = Depends(get_current_user)):
    return {
        "id": current_user["id"],
        "username": current_user["username"],
        "role": current_user.get("role", "user"),
    }


@router.put("/providers/{provider_id}/key")
async def set_own_provider_key(
    provider_id: str,
    body: OwnProviderKey,
    current_user: dict = Depends(get_current_user),
):
    key = body.api_key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="Chave vazia.")
    acc_id = body.account_id.strip() if body.account_id and body.account_id.strip() else None
    db = await get_db()
    try:
        async with db.execute(
            "SELECT id, owner_user_id FROM providers WHERE id = ?",
            (provider_id,),
        ) as cur:
            prov_row = await cur.fetchone()
            if not prov_row or (prov_row[1] and prov_row[1] != current_user["id"]):
                raise HTTPException(status_code=404, detail="Provedor não encontrado.")
        await db.execute(
            """INSERT INTO user_api_keys (user_id, provider_id, api_key, account_id)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, provider_id) DO UPDATE SET
                   api_key = excluded.api_key,
                   account_id = COALESCE(excluded.account_id, user_api_keys.account_id)""",
            (current_user["id"], provider_id, key, acc_id),
        )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()
