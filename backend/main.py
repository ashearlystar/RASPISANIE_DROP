import hmac
import hashlib
import os
import base64
from datetime import datetime, timedelta
from typing import List, Optional, Dict, Any
import vk_api
from vk_api.longpoll import VkLongPoll, VkEventType
import random
import copy
from sqlalchemy.orm.attributes import flag_modified

from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from pydantic import BaseModel
from jose import JWTError, jwt
from fastapi import Response
from fastapi import BackgroundTasks

# Импорт наших модулей
from database import engine, get_db
import models
# Хранилище обработанных VK-событий (защита от дублей при ретраях)
PROCESSED_VK_EVENTS = set()

DEATH_MESSAGES = [
    "💀 Телифон этого не забудет.",
    "💀 Твой телифон умер. Надеюсь, тебе стыдно.",
    "💀 Ты финансово неграмотный человек, ты знаешь об этом?",
    "💀 Заботься о телифоне.",
    "💀 Телифон умер. Телифокоины сгорели. Поздравляю.",
    "💀 Твой телифон мёртв. Он передаёт тебе привет с того света.",
    "💀 Неужели так сложно покормить телифон?",
    "💀 Телифон умер. Ты даже не заметил. Ты безчувственный человек.",
    "💀 Он верил в тебя. А ты его не покормил.",
    "💀 Покорми телифон НЕМЕДЛЕННО.",
]

from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

APP_TZ = ZoneInfo("Asia/Yekaterinburg")

def get_today() -> date:
    return datetime.now(APP_TZ).date()

AD_COOLDOWN_SEC = 19
AD_REWARD = 100

TAP_COOLDOWN_SEC = 0.15
TAP_REWARD = 1

def is_telifon_dead(telifon_state):
    """True, если телифон не кормили 2+ дня."""
    last = telifon_state.get("last_fed") or telifon_state.get("last") or ""
    if not last:
        last = telifon_state.get("born") or ""
    if not last:
        return False
    try:
        last_date = date.fromisoformat(last)
        return (get_today() - last_date).days >= 2
    except Exception:
        return False

# Для Telegram
#from teleapp_auth import get_secret_key, parse_webapp_data, validate_webapp_data

models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="RASPISANIE DROP API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
    "https://ashearlystar.github.io",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- НАСТРОЙКИ АВТОРИЗАЦИИ ---
SECRET_KEY = os.getenv("SECRET_KEY", "super_secret_key")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7 # Токен живет 7 дней

security = HTTPBearer(auto_error=False)

# Инициализация TG Auth
#telegram_secret = get_secret_key(os.getenv("TELEGRAM_BOT_TOKEN", "dummy_token"))

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

async def get_current_user_id(credentials: HTTPAuthorizationCredentials = Depends(security), db: Session = Depends(get_db)):
    if not credentials:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: int = payload.get("user_id")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Неверный токен")
    except JWTError:
        raise HTTPException(status_code=401, detail="Неверный токен")
    return user_id

def send_vk_message(vk_session, user_id, message):
    """Отправляет сообщение пользователю ВКонтакте."""
    try:
        vk = vk_session.get_api()
        vk.messages.send(
            user_id=user_id,
            message=message,
            random_id=random.randint(1, 2**31 - 1)
        )
        return True
    except Exception as e:
        print(f"❌ VK error for {user_id}: {e}")
        return False

# --- СХЕМЫ ДАННЫХ ---
class ItemSchema(BaseModel):
    g: str
    d: int
    r: str
    p: int
    x: Optional[bool] = False

class SaveStateSchema(BaseModel):
    avatar: Optional[str] = None
    coins: int
    tele: Dict[str, Any]
    rounds: Dict[str, Any]
    collectionDropped: Dict[str, Any]
    history: List[Dict[str, Any]]
    inventory: Optional[List[ItemSchema]] = None
    group: Optional[str] = None

# --- ЭНДПОИНТЫ АВТОРИЗАЦИИ ---

import hmac
import hashlib
import urllib.parse
import httpx

@app.post("/api/auth/vk")
async def auth_vk(request: Request, db: Session = Depends(get_db)):
    """Авторизация через VK Bridge (для VK Mini Apps)."""
    vk_secret = os.getenv("VK_SECRET_TOKEN")
    if not vk_secret:
        raise HTTPException(status_code=500, detail="VK_SECRET_TOKEN не настроен на сервере")
        
    body = await request.json()
    params = body.get("params")
    user_info = body.get("user_info")
    
    if not params:
        raise HTTPException(status_code=400, detail="Нет данных от VK")
        
    # Извлекаем подпись и удаляем её из словаря
    received_sign = params.pop("sign", None)
    if not received_sign:
        raise HTTPException(status_code=400, detail="Нет подписи VK")
        
    # Сортируем ключи
    sorted_keys = sorted(params.keys())
    
    # Собираем строку вида vk_app_id=123&vk_user_id=456
    query_string = "&".join(f"{k}={params[k]}" for k in sorted_keys)
    
    # Считаем HMAC-SHA256 в Base64 URL-safe (как требует VK)
    import base64
    secret_key_bytes = vk_secret.encode('utf-8')
    hmac_digest = hmac.new(secret_key_bytes, query_string.encode('utf-8'), hashlib.sha256).digest()
    computed_sign = base64.urlsafe_b64encode(hmac_digest).decode('utf-8').rstrip('=')
    
    # Сравниваем подписи
    if computed_sign != received_sign:
        print(f"❌ VK SIGN MISMATCH! Computed: {computed_sign}, Received: {received_sign}")
        raise HTTPException(status_code=401, detail="Неверная подпись VK")
        
    vk_id = str(params.get("vk_user_id"))
    
    # Берём имя из user_info, если он прислан
    name = f"VK_{vk_id}"
    if user_info:
        first_name = user_info.get("first_name", "")
        last_name = user_info.get("last_name", "")
        full_name = f"{first_name} {last_name}".strip()
        if full_name:
            name = full_name

    # Ищем или создаем пользователя
    user = db.query(models.User).filter(models.User.vk_id == vk_id).first()
    if not user:
        user = models.User(vk_id=vk_id, name=name)
        db.add(user)
        db.commit()
        db.refresh(user)
    else:
        if user.name.startswith("VK_") or user.name.startswith("id_"):
            user.name = name
            db.commit()
        
    token = create_access_token({"user_id": user.id})
    return {"access_token": token, "token_type": "bearer"}

@app.post("/api/auth/vk-oauth")
async def auth_vk_oauth(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    access_token_vk = body.get("access_token")
    vk_id = str(body.get("user_id")) if body.get("user_id") is not None else ""
    code = body.get("code")
    redirect_uri = body.get("redirect_uri")
    device_id = body.get("device_id")
    code_verifier = body.get("code_verifier")

    vk_app_id = os.getenv("VK_APP_ID")  # Твой ID 54956873

    if (not access_token_vk or not vk_id) and code:
        if not vk_app_id or not redirect_uri:
            raise HTTPException(status_code=400, detail="Не настроен VK_APP_ID или отсутствует redirect_uri")

        token_payload = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": str(vk_app_id),
            "redirect_uri": redirect_uri,
        }
        if device_id:
            token_payload["device_id"] = str(device_id)
        if code_verifier:
            token_payload["code_verifier"] = str(code_verifier)

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                auth_resp = await client.post("https://id.vk.com/oauth2/auth", data=token_payload)
                auth_data = auth_resp.json()
        except Exception as e:
            print(f"❌ VK code exchange error: {e}")
            raise HTTPException(status_code=502, detail="Ошибка запроса к VK ID при обмене кода")

        if auth_resp.status_code != 200 or auth_data.get("error") or not auth_data.get("access_token"):
            print(f"❌ VK token exchange failed: {auth_data}")
            raise HTTPException(
                status_code=401,
                detail=auth_data.get("error_description") or "Не удалось обменять код авторизации VK"
            )

        access_token_vk = auth_data.get("access_token")
        if not vk_id and auth_data.get("user_id") is not None:
            vk_id = str(auth_data.get("user_id"))

    if not access_token_vk or not vk_id:
        raise HTTPException(status_code=400, detail="Нет токена или ID от VK")

    name = f"VK_{vk_id}"

    # Запрашиваем имя через API VK ID
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            user_resp = await client.post(
                "https://id.vk.com/oauth2/user_info",
                data={
                    "client_id": vk_app_id,
                    "access_token": access_token_vk
                }
            )
            user_data = user_resp.json()
            print(f"Ответ от VK ID: {user_data}")

            if "user" in user_data:
                u = user_data["user"]
                full_name = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
                if full_name:
                    name = full_name
    except Exception as e:
        print(f"Не удалось получить имя VK: {e}")

    # Ищем или создаем пользователя
    user = db.query(models.User).filter(models.User.vk_id == vk_id).first()
    if not user:
        user = models.User(vk_id=vk_id, name=name)
        db.add(user)
        db.commit()
        db.refresh(user)
    else:
        if user.name.startswith("VK_") or user.name.startswith("id_"):
            user.name = name
            db.commit()

    token = create_access_token({"user_id": user.id})
    return {"access_token": token, "token_type": "bearer"}

import hashlib
import hmac

# Вспомогательная функция для проверки подписи от Telegram Login Widget
def validate_telegram_login_widget(data: dict, bot_token: str) -> bool:
    received_hash = data.get("hash")
    if not received_hash or not bot_token:
        return False
        
    # Убираем hash из данных для проверки
    check_data = {k: v for k, v in data.items() if k != "hash"}
    # Сортируем по ключам и собираем строку
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(check_data.items()))
    
    # Секретный ключ = SHA256 от токена бота
    secret_key = hashlib.sha256(bot_token.encode()).digest()
    # Вычисляем HMAC-SHA256
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    
    return computed_hash == received_hash

@app.post("/api/auth/telegram")
async def auth_telegram(request: Request, db: Session = Depends(get_db)):
    auth_data = await request.json()
    user_data = auth_data.get("user_data")
    
    if not user_data:
        raise HTTPException(status_code=400, detail="Нет данных пользователя")
        
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    
    # Проверяем подпись
    if not validate_telegram_login_widget(user_data, bot_token):
        raise HTTPException(status_code=401, detail="Неверная подпись Telegram")
        
    tg_id = str(user_data.get("id"))
    tg_name = user_data.get("first_name", "TelegramUser")
    
    # Ищем или создаем пользователя
    user = db.query(models.User).filter(models.User.telegram_id == tg_id).first()
    if not user:
        user = models.User(telegram_id=tg_id, name=tg_name)
        db.add(user)
        db.commit()
        db.refresh(user)
        
    token = create_access_token({"user_id": user.id})
    return {"access_token": token, "token_type": "bearer"}

from datetime import datetime, timezone

class GuestAuthSchema(BaseModel):
    guest_id: str

@app.post("/api/auth/guest")
def auth_guest(payload: GuestAuthSchema, db: Session = Depends(get_db)):
    gid = (payload.guest_id or "").strip()
    if len(gid) < 16 or len(gid) > 64:
        raise HTTPException(status_code=400, detail="Некорректный guest_id")

    user = db.query(models.User).filter(models.User.guest_id == gid).first()
    if not user:
        user = models.User(
            guest_id=gid,
            name="Гость",
            coins=100,
            telifon_state={
                "coins": 0,
                "last": "",
                "born": get_today().isoformat(),
                "skin": "default",
                "skins": ["default"],
                "name": "",
                "tg_notifications": False,
                "vk_notifications": False,
            },
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    token = create_access_token({"user_id": user.id})
    return {"access_token": token, "token_type": "bearer"}

# --- ЗАЩИЩЕННЫЕ ЭНДПОИНТЫ ИГРЫ ---

@app.get("/api/users/me/state")
def get_my_state(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    inventory = db.query(models.InventoryItem).filter(models.InventoryItem.user_id == user_id).all()
    
    return {
        "name": user.name,
        "avatar": user.avatar,
        "coins": user.coins,
        "tele": user.telifon_state,
        "rounds": user.rounds_state,
        "collectionDropped": user.collection_dropped,
        "group": user.group_name,
        "history": user.history_state or [],
        "inventory": [{"g": i.group_name, "d": i.day_index, "r": i.rarity, "p": i.part, "x": bool(i.is_locked)} for i in inventory]
    }

SERVER_TELE_KEYS = (
    "coins",
    "skins",
    "skin",
    "last",
    "born",
    "last_ad_claim_ts",
    "last_tap_ts",
)

def _is_valid_round_obj(obj: Any, expected_dept: str, expected_day: int) -> bool:
    if not isinstance(obj, dict):
        return False
    allowed_groups = set(DEPARTMENTS[expected_dept]["groups"])
    lst = obj.get("list")
    rar = obj.get("rar")
    dropped = obj.get("dropped")
    if not isinstance(lst, list) or not lst or not all(isinstance(g, str) and g in allowed_groups for g in lst):
        return False
    if not isinstance(rar, dict) or not all(
        isinstance(k, str) and k in allowed_groups and v in RARITY_INDEX for k, v in rar.items()
    ):
        return False
    if dropped is not None and (
        not isinstance(dropped, list) or not all(isinstance(g, str) and g in allowed_groups for g in dropped)
    ):
        return False
    if obj.get("deptId") not in (None, expected_dept):
        return False
    if obj.get("day") not in (None, expected_day):
        return False
    return True


@app.put("/api/users/me/save")
def save_my_state(
    state: SaveStateSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    prev_tele = dict(user.telifon_state or {})
    merged_tele = dict(state.tele or {})
    merged_tele.pop("last_fed", None)

    for key in SERVER_TELE_KEYS:
        if key in prev_tele:
            merged_tele[key] = prev_tele[key]

    for flag in ("tg_notifications", "vk_notifications"):
        if flag not in merged_tele and flag in prev_tele:
            merged_tele[flag] = prev_tele[flag]

    user.telifon_state = merged_tele
    flag_modified(user, "telifon_state")

    server_rounds = copy.deepcopy(user.rounds_state or {})
    client_rounds = state.rounds or {}
    if isinstance(client_rounds, dict):
        for r_key, r_val in client_rounds.items():
            if r_key in server_rounds or not isinstance(r_key, str) or ":" not in r_key:
                continue
            parts = r_key.split(":")
            if len(parts) != 2:
                continue
            dept_part, day_part = parts
            if dept_part not in DEPARTMENTS:
                continue
            try:
                day_idx = int(day_part)
            except (TypeError, ValueError):
                continue
            if not (0 <= day_idx <= 5):
                continue
            if _is_valid_round_obj(r_val, dept_part, day_idx):
                server_rounds[r_key] = {
                    "list": list(r_val["list"]),
                    "rar": dict(r_val["rar"]),
                    "dropped": list(r_val.get("dropped") or []),
                    "deptId": dept_part,
                    "day": day_idx,
                }
            else:
                server_rounds[r_key] = _new_round(day_idx, dept_part, user.group_name)
    user.rounds_state = server_rounds
    flag_modified(user, "rounds_state")

    # collectionDropped из PUT /api/users/me/save не принимаем — меняется только в /api/actions/open-collection
    user.collection_dropped = copy.deepcopy(user.collection_dropped or {})
    flag_modified(user, "collection_dropped")

    if state.group in GROUPS or state.group is None:
        user.group_name = state.group
    if state.avatar in ALLOWED_AVATARS:
        user.avatar = state.avatar
    if isinstance(state.history, list):
        user.history_state = state.history[:50]
        flag_modified(user, "history_state")

    db.commit()
    return {"status": "success"}

from jose import jwt
import httpx

@app.post("/api/auth/telegram-oidc")
async def auth_telegram_oidc(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    code = body.get("code")
    redirect_uri = body.get("redirect_uri")
    
    if not code or not redirect_uri:
        raise HTTPException(status_code=400, detail="Missing code or redirect_uri")
        
    client_id = os.getenv("TELEGRAM_CLIENT_ID")
    client_secret = os.getenv("TELEGRAM_CLIENT_SECRET")
    
    # 1. Обмениваем код на ID Token
    async with httpx.AsyncClient() as client:
        token_resp = await client.post(
            "https://oauth.telegram.org/token",
            auth=(client_id, client_secret),  # <-- ДОБАВЛЕНА BASIC AUTH
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                # client_secret больше не нужен в теле, но можно оставить — Telegram его проигнорирует
                "redirect_uri": redirect_uri
            }
        )
        token_data = token_resp.json()
        
    if "id_token" not in token_data:
        raise HTTPException(status_code=401, detail="Ошибка обмена кода Telegram")
        
    # 2. Валидируем ID Token (JWT) по публичным ключам Telegram
    # В реальном проекте ключи кэшируются, для простоты берём каждый раз
    async with httpx.AsyncClient() as client:
        jwks_resp = await client.get("https://oauth.telegram.org/.well-known/jwks.json")
        jwks = jwks_resp.json()
        
    try:
        payload = jwt.decode(
            token_data["id_token"],
            jwks,
            algorithms=["RS256"],
            audience=client_id,
            issuer="https://oauth.telegram.org"
        )
    except Exception as e:
        print(f"❌ Telegram JWT Error: {e}")
        raise HTTPException(status_code=401, detail="Неверный ID Token Telegram")
        
    print(f"🔍 TG JWT PAYLOAD: {payload}")
    tg_id = str(payload.get("id"))
    name = payload.get("given_name") or payload.get("name") or f"TG_{tg_id}"
    print(f"🔍 TG ID: {tg_id}, name: {name}")
    
    # 3. Создаём/обновляем пользователя (аналогично VK)
    user = db.query(models.User).filter(models.User.telegram_id == tg_id).first()
    if not user:
        user = models.User(telegram_id=tg_id, name=name)
        db.add(user)
        db.commit()
        db.refresh(user)
    else:
        if user.name.startswith("TG_") or user.name.startswith("VK_"):
            user.name = name
            db.commit()
            
    token = create_access_token({"user_id": user.id})
    return {"access_token": token, "token_type": "bearer"}

from datetime import date

# Секрет для защиты (чтобы никто не мог спамить пользователям)
CRON_SECRET = os.getenv("CRON_SECRET", "")

@app.get("/api/cron/telifon-reminder")
async def telifon_reminder_cron(secret: str = "", db: Session = Depends(get_db)):
    if CRON_SECRET and secret != CRON_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    vk_token = os.getenv("VK_COMMUNITY_TOKEN")

    if not bot_token and not vk_token:
        return {"status": "skip", "reason": "No tokens configured"}

    today = get_today().isoformat()
    users = db.query(models.User).all()
    url = "https://ashearlystar.github.io/RASPISANIE_DROP/"

    sent_tg = 0
    sent_vk = 0
    errors = 0
    dead_count = 0

    vk_session = None
    if vk_token:
        try:
            vk_session = vk_api.VkApi(token=vk_token)
            print("✅ VK API session initialized")
        except Exception as e:
            print(f"⚠️ Failed to init VK API: {e}")

    async with httpx.AsyncClient(timeout=10) as client:
        for user in users:
            telifon = user.telifon_state or {}
            print(f"🔍 USER {user.name} | tg_id={user.telegram_id} | telifon_state={telifon}")

            # Проверяем "последний раз кормили" (поддерживаем оба варианта имени поля)
            last_fed = telifon.get("last_fed") or telifon.get("last") or ""
            if last_fed == today:
                continue  # Уже покормлен сегодня — пропускаем

            is_dead = is_telifon_dead(telifon)

            if is_dead:
                dead_count += 1
                base_msg = random.choice(DEATH_MESSAGES)
                message_text = f"{base_msg}\n\nВерни его к жизни за 2000 шышиш.\n\n👉 {url}"
                message_html = f"{base_msg}\n\nВерни его к жизни за <b>2000 шышиш</b>.\n\n👉 <a href='{url}'>Открыть игру</a>"
            else:
                message_text = f"🍔 {user.name}, твой телифон голоден!\n\nПокорми его полным расписанием, пока он не умер.\n\n👉 {url}"
                message_html = f"🍔 <b>{user.name}</b>, твой телифон голоден!\n\nПокорми его полным расписанием, пока он не умер.\n\n👉 <a href='{url}'>Открыть игру</a>"

            # Telegram
            
            if bot_token and user.telegram_id and telifon.get("tg_notifications", False):
                try:
                    r = await client.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json={
                            "chat_id": int(user.telegram_id),
                            "text": message_html,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True
                        }
                    )
                    if r.status_code == 200 and r.json().get("ok"):
                        sent_tg += 1
                    else:
                        errors += 1
                        print(f"TG error for {user.telegram_id}: {r.text}")
                except Exception as e:
                    errors += 1
                    print(f"TG exception for {user.telegram_id}: {e}")

            # VK
            if vk_session and user.vk_id and telifon.get("vk_notifications", False):
                try:
                    vk_session.get_api().messages.send(
                        user_id=int(user.vk_id),
                        message=message_text,
                        random_id=random.randint(1, 2**31 - 1)
                    )
                    sent_vk += 1
                except Exception:
                    pass

    print(f"🍔 Напоминания: TG={sent_tg}, VK={sent_vk}, мёртвых телифонов={dead_count}, errors={errors}, total={len(users)}")
    return {"status": "ok", "sent_tg": sent_tg, "sent_vk": sent_vk, "dead": dead_count, "errors": errors, "total": len(users)}

@app.get("/api/cron/schedule-reminder")
async def schedule_reminder_cron(secret: str = "", db: Session = Depends(get_db)):
    if CRON_SECRET and secret != CRON_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    vk_token = os.getenv("VK_COMMUNITY_TOKEN")

    if not bot_token and not vk_token:
        return {"status": "skip", "reason": "No tokens configured"}

    users = db.query(models.User).all()

    vk_session = None
    if vk_token:
        try:
            vk_session = vk_api.VkApi(token=vk_token)
        except Exception as e:
            print(f"⚠️ Failed to init VK API: {e}")

    sent_tg = 0
    sent_vk = 0
    total_need_reminder = 0

    async with httpx.AsyncClient(timeout=10) as client:
        for user in users:
            if not user.group_name:
                continue

            telifon = user.telifon_state or {}

            has_full_schedule = db.query(models.InventoryItem).filter(
                models.InventoryItem.user_id == user.id,
                models.InventoryItem.group_name == user.group_name,
                models.InventoryItem.part == 3
            ).first()

            if has_full_schedule:
                continue

            total_need_reminder += 1

            message_text = f"📅 {user.name}, ты еще не собрал полное расписание для группы {user.group_name}!\n\nЗайди в игру, чтобы выбить его в кейсах.\n\n👉 https://ashearlystar.github.io/RASPISANIE_DROP/"
            message_html = f"📅 <b>{user.name}</b>, ты еще не собрал полное расписание для группы <b>{user.group_name}</b>!\n\nЗайди в игру, чтобы выбить его в кейсах.\n\n👉 <a href='https://ashearlystar.github.io/RASPISANIE_DROP/'>Открыть игру</a>"

            # Telegram
            if bot_token and user.telegram_id and telifon.get("tg_notifications", False):
                try:
                    r = await client.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json={
                            "chat_id": int(user.telegram_id),
                            "text": message_html,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True
                        }
                    )
                    if r.status_code == 200 and r.json().get("ok"):
                        sent_tg += 1
                except Exception as e:
                    print(f"TG exception for {user.telegram_id}: {e}")

            # VK
            if vk_session and user.vk_id and telifon.get("vk_notifications", False):
                try:
                    vk_session.get_api().messages.send(
                        user_id=int(user.vk_id),
                        message=message_text,
                        random_id=random.randint(1, 2**31 - 1)
                    )
                    sent_vk += 1
                except Exception:
                    pass

    print(f"📅 Напоминания о расписании: TG={sent_tg}, VK={sent_vk}, нужно напомнить={total_need_reminder}")
    return {"status": "ok", "sent_tg": sent_tg, "sent_vk": sent_vk, "needed": total_need_reminder}

def send_tg_async(chat_id, text, keyboard=None):
    try:
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
        params = {"chat_id": chat_id, "text": text}
        if keyboard:
            params["reply_markup"] = keyboard
        httpx.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=params)
    except Exception as e:
        print(f"TG send error: {e}")

TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")


@app.post("/api/webhook/telegram")
async def telegram_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    if TELEGRAM_WEBHOOK_SECRET:
        received_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(received_secret, TELEGRAM_WEBHOOK_SECRET):
            raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        return {"ok": True}

    if "message" in body:
        chat_id = body["message"]["chat"]["id"]
        text = body["message"].get("text", "")
        tg_id = str(body["message"]["from"]["id"])

        if text.startswith("/start"):
            user = db.query(models.User).filter(models.User.telegram_id == tg_id).first()
            state = dict(user.telifon_state) if user and user.telifon_state else {}
            is_subscribed = state.get("tg_notifications", False)

            if is_subscribed:
                button = {"text": "🔕 Отписаться от уведомлений", "callback_data": "unsub"}
            else:
                button = {"text": "🔔 Подписаться на уведомления", "callback_data": "sub"}

            keyboard = {"inline_keyboard": [[button]]}
            background_tasks.add_task(
                send_tg_async, chat_id,
                "Привет! Здесь ты можешь управлять уведомлениями о расписании и телифоне.",
                keyboard
            )

    elif "callback_query" in body:
        callback = body["callback_query"]
        chat_id = callback["message"]["chat"]["id"]
        data = callback["data"]
        tg_id = str(callback["from"]["id"])

        user = db.query(models.User).filter(models.User.telegram_id == tg_id).first()
        if not user:
            no_acc_msg = "⚠️ Аккаунт не найден. Сначала зарегистрируйся или войди в игру через Telegram, а затем вернись сюда для настройки уведомлений."
            try:
                httpx.post(f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery", json={
                    "callback_query_id": callback["id"],
                    "text": "Сначала нужно зарегистрироваться в игре!",
                    "show_alert": True
                })
            except Exception as e:
                print(f"TG answer error: {e}")

            background_tasks.add_task(send_tg_async, chat_id, no_acc_msg)
            return {"ok": True}

        state = dict(user.telifon_state) if user.telifon_state else {}

        if data == "sub":
            state["tg_notifications"] = True
            msg = "✅ Вы успешно подписались на уведомления в Telegram!"
            button = {"text": "🔕 Отписаться от уведомлений", "callback_data": "unsub"}
        elif data == "unsub":
            state["tg_notifications"] = False
            msg = "🔕 Вы отписались от уведомлений в Telegram."
            button = {"text": "🔔 Подписаться на уведомления", "callback_data": "sub"}
        else:
            msg = "Неизвестная команда"
            button = {"text": "🔔 Подписаться на уведомления", "callback_data": "sub"}

        user.telifon_state = state
        flag_modified(user, "telifon_state")
        db.commit()

        # Всплывающее уведомление (alert)
        try:
            httpx.post(f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery", json={
                "callback_query_id": callback["id"],
                "text": msg,
                "show_alert": True
            })
        except Exception as e:
            print(f"TG answer error: {e}")

        # Новое сообщение с обновлённой кнопкой
        keyboard = {"inline_keyboard": [[button]]}
        background_tasks.add_task(
            send_tg_async, chat_id,
            msg,
            keyboard
        )

    return {"ok": True}

import json

def make_vk_keyboard(is_subscribed: bool):
    if is_subscribed:
        label = "🔕 Отписаться"
        cmd = "vk_unsub"
        color = "negative"
    else:
        label = "🔔 Подписаться"
        cmd = "vk_sub"
        color = "positive"

    return {
        "inline": True,
        "buttons": [
            [{
                "action": {
                    "type": "text",
                    "label": label,
                    "payload": json.dumps({"cmd": cmd})
                },
                "color": color
            }]
        ]
    }

import asyncio
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import Depends, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

def _vk_ok() -> Response:
    return Response(content="ok", media_type="text/plain")

MAX_VK_EVENT_AGE_SEC = 45


def _claim_vk_event(db: Session, dedup_key: str) -> bool:
    """Возвращает True, если событие ещё не обрабатывалось и успешно закреплено в БД."""
    if random.randint(1, 50) == 1:
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
            db.query(models.VkProcessedEvent).filter(
                models.VkProcessedEvent.created_at < cutoff
            ).delete()
            db.commit()
        except Exception as e:
            db.rollback()
            print(f"⚠️ VK cleanup error: {e}")

    try:
        db.add(models.VkProcessedEvent(dedup_key=dedup_key))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False
    except Exception as e:
        db.rollback()
        print(f"⚠️ VK dedup DB error for {dedup_key}: {e}")
        return False


async def send_vk_async(user_id: int, message: str, keyboard: dict | None = None) -> None:
    token = os.getenv("VK_COMMUNITY_TOKEN")
    if not token:
        print(f"❌ VK send error for {user_id}: VK_COMMUNITY_TOKEN is not set")
        return

    payload = {
        "user_id": user_id,
        "message": message,
        "random_id": random.randint(1, 2**31 - 1),
        "access_token": token,
        "v": "5.199",
    }
    if keyboard:
        payload["keyboard"] = json.dumps(keyboard, ensure_ascii=False)

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post("https://api.vk.com/method/messages.send", data=payload)
            data = resp.json()
            if "error" in data:
                print(f"❌ VK API error for {user_id}: {data['error']}")
    except Exception as e:
        print(f"❌ VK send error for {user_id}: {e}")


@app.post("/api/webhook/vk")
async def vk_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    try:
        body = await request.json()
    except Exception as e:
        print(f"⚠️ VK invalid JSON payload: {e}")
        return _vk_ok()

    if not isinstance(body, dict):
        return _vk_ok()

    event_type = body.get("type")
    if event_type == "confirmation":
        return Response(
            content=os.getenv("VK_CONFIRMATION_CODE", ""),
            media_type="text/plain",
        )

    if event_type != "message_new":
        return _vk_ok()

    obj = body.get("object", {}).get("message", {})
    user_id = obj.get("from_id")
    msg_id = obj.get("id")
    msg_date = obj.get("date")
    text = (obj.get("text") or "").strip()

    if not user_id:
        return _vk_ok()

    # Отсекаем запоздалые доставки из очереди и ретраи после перезапуска
    if isinstance(msg_date, (int, float)) and (time.time() - msg_date) > MAX_VK_EVENT_AGE_SEC:
        print(f"🕰 Пропускаю устаревшее VK событие (age={time.time() - msg_date:.0f}s) от {user_id}")
        return _vk_ok()

    # Дедупликация в БД (переживает рестарты и работу нескольких воркеров)
    dedup_key = body.get("event_id") or f"msg:{user_id}:{msg_id}"
    if not _claim_vk_event(db, dedup_key):
        print(f"⏭ Пропускаю дубль VK события {dedup_key}")
        return _vk_ok()

    raw_payload = obj.get("payload")
    cmd = None
    vk_command = None
    if raw_payload:
        try:
            parsed = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            if isinstance(parsed, dict):
                cmd = parsed.get("cmd")
                vk_command = parsed.get("command")
        except Exception:
            pass

    user = db.query(models.User).filter(models.User.vk_id == str(user_id)).first()
    state = dict(user.telifon_state) if user and user.telifon_state else {}
    is_subscribed = bool(state.get("vk_notifications", False))
    text_lower = text.lower()

    try:
        if vk_command == "start" or text_lower.startswith("/start") or text_lower == "начать":
            hello_text = (
                "Привет! Здесь ты можешь управлять уведомлениями."
                if user
                else "Привет! Чтобы управлять уведомлениями, сначала зарегистрируйся или войди в игру через VK."
            )
            asyncio.create_task(
                send_vk_async(
                    user_id,
                    hello_text,
                    make_vk_keyboard(is_subscribed),
                )
            )

        elif cmd in ("vk_sub", "vk_unsub") and not user:
            asyncio.create_task(
                send_vk_async(
                    user_id,
                    "⚠️ Аккаунт не найден. Сначала зарегистрируйся или войди в игру через VK, а затем настрой уведомления.",
                    make_vk_keyboard(False),
                )
            )

        elif cmd == "vk_sub":
            if not is_subscribed:
                state["vk_notifications"] = True
                user.telifon_state = state
                flag_modified(user, "telifon_state")
                db.commit()
                asyncio.create_task(
                    send_vk_async(
                        user_id,
                        "✅ Вы успешно подписались на уведомления в ВК!",
                        make_vk_keyboard(True),
                    )
                )
            else:
                asyncio.create_task(
                    send_vk_async(
                        user_id,
                        "🔔 Уведомления в ВК уже включены.",
                        make_vk_keyboard(True),
                    )
                )

        elif cmd == "vk_unsub":
            if is_subscribed:
                state["vk_notifications"] = False
                user.telifon_state = state
                flag_modified(user, "telifon_state")
                db.commit()
                asyncio.create_task(
                    send_vk_async(
                        user_id,
                        "🔕 Вы отписались от уведомлений в ВК.",
                        make_vk_keyboard(False),
                    )
                )
            else:
                asyncio.create_task(
                    send_vk_async(
                        user_id,
                        "🔕 Уведомления в ВК уже отключены.",
                        make_vk_keyboard(False),
                    )
                )
    except Exception as e:
        db.rollback()
        print(f"❌ VK webhook error for user {user_id}: {e}")

    return _vk_ok()

@app.get("/api/ping")
def ping():
    return {"status": "ok"}



@app.post("/api/actions/ad-claim")
def claim_ad_reward(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    tele = dict(user.telifon_state or {})
    now_ts = datetime.now(timezone.utc).timestamp()
    last_claim_ts = float(tele.get("last_ad_claim_ts") or 0)

    elapsed = now_ts - last_claim_ts
    if elapsed < AD_COOLDOWN_SEC:
        wait_sec = int(AD_COOLDOWN_SEC - elapsed) + 1
        raise HTTPException(status_code=429, detail=f"Подождите ещё {wait_sec} сек.")

    user.coins = (user.coins or 0) + AD_REWARD
    tele["last_ad_claim_ts"] = now_ts
    user.telifon_state = tele
    flag_modified(user, "telifon_state")
    db.commit()

    return {"status": "ok", "coins": user.coins, "reward": AD_REWARD}



@app.post("/api/actions/tap")
def tap_telifon(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    tele = dict(user.telifon_state or {})
    now_ts = datetime.now(timezone.utc).timestamp()
    last_tap_ts = float(tele.get("last_tap_ts") or 0)

    if (now_ts - last_tap_ts) < TAP_COOLDOWN_SEC:
        raise HTTPException(status_code=429, detail="Слишком частые тапы")

    user.coins = (user.coins or 0) + TAP_REWARD
    tele["last_tap_ts"] = now_ts
    user.telifon_state = tele
    flag_modified(user, "telifon_state")
    db.commit()

    return {"status": "ok", "coins": user.coins, "reward": TAP_REWARD}

import json
from pathlib import Path

CASE_PRICE = 10
LOCK_CHANCE = 0.15
DEFAULT_N = 5
DAYS_CODES = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ"]

ALLOWED_AVATARS = {
    "assets/av1.svg",
    "assets/av2.svg",
    "assets/av3.svg",
    "assets/av4.svg",
    "assets/av5.svg",
    "assets/av6.svg",
}

GROUPS = [
    "601-31", "601-41", "601-51", "601-61", "602-31", "602-41", "602-51", "602-61",
    "603-31", "603-41", "603-51", "603-52", "603-61", "603-62", "604-31", "604-41",
    "604-51", "604-61", "605-31", "605-41", "605-51", "605-61", "606-31", "606-32",
    "606-41", "606-42", "606-51", "606-52", "606-61", "606-62", "607-31", "607-32",
    "607-41", "607-42", "607-51", "607-52", "607-61", "607-62", "608-31", "608-32",
    "608-41", "608-51", "608-61", "608-62", "609-31", "609-32", "609-41", "609-42",
    "609-51", "609-52", "609-61", "609-62", "610-61"
]

DEPARTMENTS = {
    "pi-uts": {"name": "ПИ + УТС", "groups": [g for g in GROUPS if g.startswith("609-") or g.startswith("605-")]},
    "tit-eie": {"name": "ТиТ + ЭиЭ", "groups": [g for g in GROUPS if g.startswith("603-") or g.startswith("610-")]},
    "itiss-isit": {"name": "ИТиСС + ИСиТ", "groups": [g for g in GROUPS if g.startswith("604-") or g.startswith("607-")]},
    "ivt-pmii": {"name": "ИиВТ + ПМиИ", "groups": [g for g in GROUPS if g.startswith("601-") or g.startswith("606-")]},
    "physics-build": {"name": "Физика + Строительство", "groups": [g for g in GROUPS if g.startswith("602-") or g.startswith("608-")]},
}

FIX_WEIGHTS = {"rare": 0.13, "mythic": 0.08, "legendary": 0.03}
DATA_DIR = Path(__file__).resolve().parent / "data"
_SCH_CACHE: Dict[str, Optional[dict]] = {}

def _load_group_schedule(group: str) -> Optional[dict]:
    if group in _SCH_CACHE:
        return _SCH_CACHE[group]
    path = DATA_DIR / f"{group}.json"
    if not path.exists():
        _SCH_CACHE[group] = None
        return None
    try:
        _SCH_CACHE[group] = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        _SCH_CACHE[group] = None
    return _SCH_CACHE[group]

def _slot_count(group: str, day_idx: int) -> int:
    sch = _load_group_schedule(group)
    day_code = DAYS_CODES[day_idx]
    raw = (sch or {}).get("days", {}).get(day_code)
    if not isinstance(raw, list):
        return DEFAULT_N
    nums = {
        x.get("num") for x in raw
        if isinstance(x, dict) and str(x.get("subject") or "").strip() and x.get("num") is not None
    }
    return len(nums) if nums else DEFAULT_N

def _sizes(n: int) -> List[int]:
    if n <= 1:
        return [n]
    if n == 2:
        return [1, 1]
    if n == 3:
        return [1, 1, 1]
    if n == 4:
        return [2, 2]
    s = n // 3
    return [s, n - 2 * s, s]

def _need_parts(group: str, day_idx: int) -> List[int]:
    k = len(_sizes(_slot_count(group, day_idx)))
    if k == 1:
        return [3]
    if k == 2:
        return [0, 2]
    return [0, 1, 2]

def _new_round(day_idx: int, dept_id: str, user_group: Optional[str]) -> dict:
    dept = DEPARTMENTS.get(dept_id) or DEPARTMENTS["pi-uts"]
    lst = list(dept["groups"])
    rar = {g: "common" for g in lst}
    candidates = sorted(
        [g for g in lst if len(_sizes(_slot_count(g, day_idx))) == 3],
        key=lambda g: _slot_count(g, day_idx),
        reverse=True,
    )
    if len(candidates) >= 1:
        rar[candidates[0]] = "mythic"
    if len(candidates) >= 2:
        rar[candidates[1]] = "rare"
    legendary = user_group if user_group in lst else (candidates[2] if len(candidates) >= 3 else (candidates[0] if candidates else lst[0]))
    if legendary:
        rar[legendary] = "legendary"
    return {"list": lst, "rar": rar, "dropped": [], "deptId": dept_id, "day": day_idx}

def _pick_winner(round_obj: dict) -> str:
    pool = [g for g in round_obj["list"] if g not in round_obj["dropped"]]
    if not pool:
        return round_obj["list"][0]
    weights: Dict[str, float] = {}
    fixed = 0.0
    for g in pool:
        f = FIX_WEIGHTS.get(round_obj["rar"].get(g))
        if f:
            weights[g] = f
            fixed += f
    commons = [g for g in pool if round_obj["rar"].get(g) == "common"]
    if commons:
        each = max(0.0, 1.0 - fixed) / len(commons)
        for g in commons:
            weights[g] = each
    else:
        total = sum(weights.get(g, 0.0) for g in pool) or len(pool)
        for g in pool:
            weights[g] = (weights.get(g, 1.0) / total)

    r_val = random.random()
    acc = 0.0
    for g in pool:
        acc += weights.get(g, 0.0)
        if r_val < acc:
            return g
    return pool[-1]

class OpenCaseSchema(BaseModel):
    day_index: int
    dept_id: str = "pi-uts"

@app.post("/api/actions/open-case")
def open_case_action(
    payload: OpenCaseSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    if not (0 <= payload.day_index <= 5):
        raise HTTPException(status_code=400, detail="Некорректный день недели")
    dept_id = payload.dept_id if payload.dept_id in DEPARTMENTS else "pi-uts"

    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if (user.coins or 0) < CASE_PRICE:
        raise HTTPException(status_code=400, detail="Не хватает шышиш")

    rounds_map = copy.deepcopy(user.rounds_state or {})
    round_key = f"{dept_id}:{payload.day_index}"
    cur_round = rounds_map.get(round_key)

    if (
        not isinstance(cur_round, dict)
        or not isinstance(cur_round.get("list"), list)
        or not cur_round.get("list")
        or not isinstance(cur_round.get("rar"), dict)
    ):
        cur_round = _new_round(payload.day_index, dept_id, user.group_name)

    dropped = [g for g in (cur_round.get("dropped") or []) if g in cur_round["list"]]
    pool = [g for g in cur_round["list"] if g not in dropped]

    # Если пул пуст (например, выбили вообще всех), сбрасываем раунд перед выбором
    if not pool:
        cur_round = _new_round(payload.day_index, dept_id, user.group_name)
        dropped = []
        pool = list(cur_round["list"])

    cur_round["dropped"] = dropped
    winner = _pick_winner(cur_round)
    rarity = cur_round["rar"].get(winner, "common")
    parts_pool = _need_parts(winner, payload.day_index)
    part = random.choice(parts_pool)
    is_locked = random.random() < LOCK_CHANCE

    # 1. Выпавшее расписание выходит из возможного дропа текущего раунда
    if winner not in dropped:
        dropped.append(winner)
    cur_round["dropped"] = dropped

    # 2. Если выбиты ВСЕ расписания редкости "common" — сбрасываем кейс (все снова в дропе)
    reset_note = ""
    common_groups = [g for g in cur_round["list"] if cur_round["rar"].get(g) == "common"]
    all_commons_dropped = bool(common_groups) and all(g in dropped for g in common_groups)
    if all_commons_dropped:
        cur_round = _new_round(payload.day_index, dept_id, user.group_name)
        reset_note = "Все Common выпали — кейс обновлён"

    rounds_map[round_key] = cur_round
    user.rounds_state = rounds_map
    flag_modified(user, "rounds_state")
    user.coins = (user.coins or 0) - CASE_PRICE

    new_item = models.InventoryItem(
        user_id=user.id,
        group_name=winner,
        day_index=payload.day_index,
        rarity=rarity,
        part=part,
        is_locked=1 if is_locked else 0,
    )
    db.add(new_item)

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    item_dict = {
        "g": winner,
        "d": payload.day_index,
        "r": rarity,
        "p": part,
        **({"x": True} if is_locked else {}),
    }
    hist = list(user.history_state or [])
    hist.insert(0, {**item_dict, "t": now_ms})
    user.history_state = hist[:50]
    flag_modified(user, "history_state")

    db.commit()

    return {
        "status": "ok",
        "coins": user.coins,
        "item": item_dict,
        "rounds": rounds_map,
        "history": user.history_state,
        "resetNote": reset_note,
    }

FEED_REWARDS = {"common": 1, "rare": 2, "mythic": 6, "legendary": 10}
SKIN_SELL_PRICE = 40
REVIVE_COST = 2000

COLLECTION_CASES: Dict[str, Dict[str, Any]] = {
    "halloween-2026": {
        "price": 7,
        "rewards": [
            {"id": "h26-1", "chance": 79},
            {"id": "h26-2", "chance": 15},
            {"id": "h26-3", "chance": 5},
            {"id": "h26-4", "chance": 1},
        ],
    },
    "new-year-2026": {
        "price": 7,
        "rewards": [
            {"id": "ny26-1", "chance": 15},
            {"id": "ny26-2", "chance": 80},
            {"id": "ny26-3", "chance": 5},
        ],
    },
    "jobs": {
        "price": 3,
        "rewards": [
            {"id": "jobs-1", "chance": 40},
            {"id": "jobs-2", "chance": 39},
            {"id": "jobs-3", "chance": 5},
            {"id": "jobs-4", "chance": 15},
            {"id": "jobs-5", "chance": 1},
        ],
    },
    "valentines": {
        "price": 3,
        "rewards": [
            {"id": "val-1", "chance": 15},
            {"id": "val-2", "chance": 15},
            {"id": "val-3", "chance": 32},
            {"id": "val-4", "chance": 15},
            {"id": "val-5", "chance": 10},
            {"id": "val-6", "chance": 10},
            {"id": "val-7", "chance": 1},
            {"id": "val-8", "chance": 1},
            {"id": "val-9", "chance": 1},
        ],
    },
    "cosplay": {
        "price": 3,
        "rewards": [
            {"id": "cos-1", "chance": 5},
            {"id": "cos-2", "chance": 1},
            {"id": "cos-3", "chance": 5},
            {"id": "cos-4", "chance": 5},
            {"id": "cos-5", "chance": 1},
            {"id": "cos-6", "chance": 5},
            {"id": "cos-7", "chance": 15},
            {"id": "cos-8", "chance": 52},
            {"id": "cos-9", "chance": 5},
            {"id": "cos-10", "chance": 1},
            {"id": "cos-11", "chance": 5},
        ],
    },
    "repaint": {
        "price": 1,
        "rewards": [
            {"id": "rep-1", "chance": 5},
            {"id": "rep-2", "chance": 15},
            {"id": "rep-3", "chance": 1},
            {"id": "rep-4", "chance": 15},
            {"id": "rep-5", "chance": 64},
        ],
    },
    "devs": {
        "price": 3,
        "rewards": [
            {"id": "dev-2", "chance": 49},
            {"id": "dev-1", "chance": 50},
            {"id": "dev-3", "chance": 1},
        ],
    },
}

for _c in COLLECTION_CASES.values():
    for _r in _c["rewards"]:
        _ch = float(_r.get("chance") or 0)
        if _ch >= 30:
            _r["rarity"] = "common"
        elif _ch >= 15:
            _r["rarity"] = "rare"
        elif _ch >= 5:
            _r["rarity"] = "mythic"
        else:
            _r["rarity"] = "legendary"


def _normalize_tele(raw_tele: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    tele = dict(raw_tele or {})
    tele.pop("last_fed", None)
    tele["coins"] = int(tele.get("coins") or 0)
    tele["last"] = str(tele.get("last") or "")
    if not tele.get("born"):
        tele["born"] = get_today().isoformat()
    skins = tele.get("skins")
    if not isinstance(skins, list):
        skins = ["default"]
    if "default" not in skins:
        skins = ["default"] + skins
    tele["skins"] = skins
    if not tele.get("skin"):
        tele["skin"] = "default"
    tele["name"] = str(tele.get("name") or "")[:16]
    tele["tg_notifications"] = bool(tele.get("tg_notifications", False))
    tele["vk_notifications"] = bool(tele.get("vk_notifications", False))
    return tele


def _is_dead_now(tele: Dict[str, Any]) -> bool:
    ref = tele.get("last") or tele.get("born") or ""
    if not ref:
        return False
    try:
        return (get_today() - date.fromisoformat(str(ref)[:10])).days >= 2
    except Exception:
        return False


def _pick_collection_reward(case_id: str, case_obj: Dict[str, Any], dropped_map: Dict[str, Any]):
    rewards = case_obj["rewards"]
    dropped = list(dropped_map.get(case_id) or [])
    pool = [r for r in rewards if r["id"] not in dropped]
    if not pool:
        dropped = []
        pool = list(rewards)
    if not pool:
        return None, dropped, False

    fixed = 0.0
    weights: Dict[str, float] = {}
    for r in pool:
        if r["rarity"] != "common":
            w = max(0.0, float(r.get("chance") or 0))
            weights[r["id"]] = w
            fixed += w

    commons = [r for r in pool if r["rarity"] == "common"]
    if commons:
        rem = max(0.0, 100.0 - fixed)
        each = rem / len(commons)
        for r in commons:
            weights[r["id"]] = each
    else:
        total_w = sum(weights.get(r["id"], 0.0) for r in pool) or len(pool)
        for r in pool:
            weights[r["id"]] = (weights.get(r["id"], 1.0) / total_w)

    total = sum(weights.values())
    if total <= 0:
        winner = random.choice(pool)
    else:
        roll = random.random() * total
        acc = 0.0
        winner = pool[-1]
        for r in pool:
            acc += weights.get(r["id"], 0.0)
            if roll < acc:
                winner = r
                break

    next_dropped = dropped + ([winner["id"]] if winner["id"] not in dropped else [])
    all_commons = [r["id"] for r in rewards if r["rarity"] == "common"]
    was_reset = bool(all_commons) and all(cid in next_dropped for cid in all_commons)
    final_dropped = [] if was_reset else next_dropped
    return winner, final_dropped, was_reset

class FeedTelifonSchema(BaseModel):
    g: str
    d: int
    r: str
    p: int = 3
    x: Optional[bool] = False


@app.post("/api/actions/feed-telifon")
def feed_telifon_action(
    payload: FeedTelifonSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    tele = _normalize_tele(user.telifon_state)
    if _is_dead_now(tele):
        if tele["coins"] != 0:
            tele["coins"] = 0
            user.telifon_state = tele
            flag_modified(user, "telifon_state")
            db.commit()
        raise HTTPException(status_code=400, detail="Телифон умер. Сначала воскреси его")

    today_str = get_today().isoformat()
    if tele.get("last") == today_str:
        raise HTTPException(status_code=400, detail="Телифон уже сыт. Возвращайся завтра")

    if payload.p != 3 or bool(payload.x):
        raise HTTPException(status_code=400, detail="Нужно полное читаемое расписание")

    item_row = (
        db.query(models.InventoryItem)
        .filter(
            models.InventoryItem.user_id == user.id,
            models.InventoryItem.group_name == payload.g,
            models.InventoryItem.day_index == payload.d,
            models.InventoryItem.rarity == payload.r,
            models.InventoryItem.part == 3,
            models.InventoryItem.is_locked == 0,
        )
        .first()
    )
    if not item_row:
        raise HTTPException(status_code=400, detail="В инвентаре нет такого полного расписания")

    db.delete(item_row)
    reward = FEED_REWARDS.get(payload.r, 1)
    tele["coins"] = tele["coins"] + reward
    tele["last"] = today_str
    user.telifon_state = tele
    flag_modified(user, "telifon_state")
    db.commit()

    return {"status": "ok", "reward": reward, "tele": tele}


@app.post("/api/actions/revive-telifon")
def revive_telifon_action(
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    tele = _normalize_tele(user.telifon_state)
    if not _is_dead_now(tele):
        raise HTTPException(status_code=400, detail="Телифон не мёртв")

    if (user.coins or 0) < REVIVE_COST:
        raise HTTPException(status_code=400, detail=f"Нужно {REVIVE_COST} шышиш")

    user.coins = (user.coins or 0) - REVIVE_COST
    tele["coins"] = 0
    tele["last"] = ""
    tele["born"] = get_today().isoformat()
    user.telifon_state = tele
    flag_modified(user, "telifon_state")
    db.commit()

    return {"status": "ok", "coins": user.coins, "tele": tele}


class OpenCollectionSchema(BaseModel):
    case_id: str


@app.post("/api/actions/open-collection")
def open_collection_action(
    payload: OpenCollectionSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    case_obj = COLLECTION_CASES.get(payload.case_id)
    if not case_obj:
        raise HTTPException(status_code=404, detail="Коллекция не найдена")

    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    tele = _normalize_tele(user.telifon_state)
    if _is_dead_now(tele):
        tele["coins"] = 0
        user.telifon_state = tele
        flag_modified(user, "telifon_state")
        db.commit()
        raise HTTPException(status_code=400, detail="Телифон умер")

    price_val = int(case_obj["price"])
    if tele["coins"] < price_val:
        raise HTTPException(status_code=400, detail="Не хватает телифокоинов")

    dropped_map = dict(user.collection_dropped or {})
    winner, next_dropped, was_reset = _pick_collection_reward(payload.case_id, case_obj, dropped_map)
    if not winner:
        raise HTTPException(status_code=400, detail="Нет доступных скинов в коллекции")

    tele["coins"] = tele["coins"] - price_val
    skins = list(tele["skins"])
    skins.append(winner["id"])
    tele["skins"] = skins
    user.telifon_state = tele
    flag_modified(user, "telifon_state")

    if next_dropped:
        dropped_map[payload.case_id] = next_dropped
    else:
        dropped_map.pop(payload.case_id, None)
    user.collection_dropped = dropped_map

    db.commit()

    return {
        "status": "ok",
        "reward_id": winner["id"],
        "was_reset": was_reset,
        "tele": tele,
        "collectionDropped": dropped_map,
    }


class SkinActionSchema(BaseModel):
    skin_id: str
    action: str  # "use" | "unequip" | "sell"


@app.post("/api/actions/skin-action")
def skin_action_endpoint(
    payload: SkinActionSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    if payload.action not in ("use", "unequip", "sell"):
        raise HTTPException(status_code=400, detail="Некорректное действие")

    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    tele = _normalize_tele(user.telifon_state)
    skins = list(tele["skins"])

    if payload.action == "use":
        if payload.skin_id not in skins and payload.skin_id != "default":
            raise HTTPException(status_code=400, detail="Скин отсутствует в инвентаре")
        tele["skin"] = payload.skin_id
    elif payload.action == "unequip":
        tele["skin"] = "default"
    elif payload.action == "sell":
        if payload.skin_id == "default" or payload.skin_id not in skins:
            raise HTTPException(status_code=400, detail="Этот скин нельзя продать")
        skins.remove(payload.skin_id)
        tele["skins"] = skins
        if tele.get("skin") == payload.skin_id and payload.skin_id not in skins:
            tele["skin"] = "default"
        user.coins = (user.coins or 0) + SKIN_SELL_PRICE

    user.telifon_state = tele
    flag_modified(user, "telifon_state")
    db.commit()

    return {"status": "ok", "coins": user.coins, "tele": tele}

RARITY_INDEX = {"common": 0, "rare": 1, "mythic": 2, "legendary": 3}
NEXT_RARITY = {"common": "rare", "rare": "mythic"}
ITEM_BASE_PRICE = {"common": 10, "rare": 15, "mythic": 20, "legendary": 70}
FULL_K = {1: 0.1, 2: 0.5, 3: 1.0}
PIECE_K = {2: 0.2, 3: 1.0 / 3.0}
UNLOCK_COST = 10
LOCKED_PRICE = 1
CONTRACT_COUNT = 10


def _item_price(group: str, day_idx: int, rarity: str, part: int, is_locked: bool) -> int:
    if is_locked:
        return LOCKED_PRICE
    k = len(_sizes(_slot_count(group, day_idx)))
    base = ITEM_BASE_PRICE.get(rarity, 10)
    mult = FULL_K.get(k, 1.0) if part == 3 else PIECE_K.get(k, 1.0 / 3.0)
    return max(1, int(base * mult))


def _up_chance(src_rarity: str, dst_rarity: str) -> float:
    d = RARITY_INDEX.get(dst_rarity, 0) - RARITY_INDEX.get(src_rarity, 0)
    fix_t = FIX_WEIGHTS.get(dst_rarity, 0.0)
    return max(0.0, 1.0 - 0.24 - (0.25 * d if d > 0 else 0.0) - fix_t * 0.75)


def _find_inv_item(
    db: Session,
    user_id: int,
    g: str,
    d: int,
    r: str,
    p: int,
    x: bool,
):
    return (
        db.query(models.InventoryItem)
        .filter(
            models.InventoryItem.user_id == user_id,
            models.InventoryItem.group_name == g,
            models.InventoryItem.day_index == d,
            models.InventoryItem.rarity == r,
            models.InventoryItem.part == p,
            models.InventoryItem.is_locked == (1 if x else 0),
        )
        .first()
    )

class InventoryActionSchema(BaseModel):
    action: str  # "unlock" | "assemble" | "sell" | "sell_stack" | "sell_all"
    item: Optional[ItemSchema] = None


@app.post("/api/actions/inventory")
def inventory_action(
    payload: InventoryActionSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    act = payload.action
    if act not in ("unlock", "assemble", "sell", "sell_stack", "sell_all"):
        raise HTTPException(status_code=400, detail="Некорректное действие")

    if act == "sell_all":
        rows = db.query(models.InventoryItem).filter(models.InventoryItem.user_id == user.id).all()
        if not rows:
            raise HTTPException(status_code=400, detail="Инвентарь пуст")
        total = sum(
            _item_price(r.group_name, r.day_index, r.rarity, r.part, bool(r.is_locked))
            for r in rows
        )
        for r in rows:
            db.delete(r)
        user.coins = (user.coins or 0) + total
        db.commit()
        return {"status": "ok", "coins": user.coins, "earned": total}

    if not payload.item:
        raise HTTPException(status_code=400, detail="Не указан предмет")

    it = payload.item
    locked = bool(it.x)

    if act == "unlock":
        if not locked:
            raise HTTPException(status_code=400, detail="Предмет уже расшифрован")
        if (user.coins or 0) < UNLOCK_COST:
            raise HTTPException(status_code=400, detail="Не хватает шышиш для расшифровки")
        row = _find_inv_item(db, user.id, it.g, it.d, it.r, it.p, True)
        if not row:
            raise HTTPException(status_code=400, detail="Предмет не найден в инвентаре")
        user.coins = (user.coins or 0) - UNLOCK_COST
        row.is_locked = 0
        db.commit()
        unlocked_item = {"g": it.g, "d": it.d, "r": it.r, "p": it.p, "x": False}
        return {"status": "ok", "coins": user.coins, "item": unlocked_item}

    if act == "assemble":
        if locked or it.p >= 3:
            raise HTTPException(status_code=400, detail="Нельзя собрать этот предмет")
        needed = _need_parts(it.g, it.d)
        if needed == [3] or it.p not in needed:
            raise HTTPException(status_code=400, detail="Неверная часть для сборки")
        found_rows = []
        for p_code in needed:
            r_item = _find_inv_item(db, user.id, it.g, it.d, it.r, p_code, False)
            if not r_item:
                raise HTTPException(status_code=400, detail="Не хватает частей для сборки")
            found_rows.append(r_item)
        for r_item in found_rows:
            db.delete(r_item)
        db.add(
            models.InventoryItem(
                user_id=user.id,
                group_name=it.g,
                day_index=it.d,
                rarity=it.r,
                part=3,
                is_locked=0,
            )
        )
        db.commit()
        return {"status": "ok", "coins": user.coins}

    if act == "sell":
        row = _find_inv_item(db, user.id, it.g, it.d, it.r, it.p, locked)
        if not row:
            raise HTTPException(status_code=400, detail="Предмет не найден в инвентаре")
        gain = _item_price(it.g, it.d, it.r, it.p, locked)
        db.delete(row)
        user.coins = (user.coins or 0) + gain
        db.commit()
        return {"status": "ok", "coins": user.coins, "earned": gain}

    if act == "sell_stack":
        rows = (
            db.query(models.InventoryItem)
            .filter(
                models.InventoryItem.user_id == user.id,
                models.InventoryItem.group_name == it.g,
                models.InventoryItem.day_index == it.d,
                models.InventoryItem.rarity == it.r,
                models.InventoryItem.part == it.p,
                models.InventoryItem.is_locked == (1 if locked else 0),
            )
            .all()
        )
        if not rows:
            raise HTTPException(status_code=400, detail="Предметы не найдены в инвентаре")
        gain = _item_price(it.g, it.d, it.r, it.p, locked) * len(rows)
        for r_item in rows:
            db.delete(r_item)
        user.coins = (user.coins or 0) + gain
        db.commit()
        return {"status": "ok", "coins": user.coins, "earned": gain}


class UpgradeActionSchema(BaseModel):
    src: ItemSchema
    dst_group: str


@app.post("/api/actions/upgrade")
def upgrade_action(
    payload: UpgradeActionSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    src = payload.src
    if src.p != 3 or bool(src.x) or src.r == "legendary":
        raise HTTPException(status_code=400, detail="Неподходящее исходное расписание")
    if payload.dst_group not in GROUPS or not (0 <= src.d <= 5):
        raise HTTPException(status_code=400, detail="Некорректная цель апгрейда")

    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    src_row = _find_inv_item(db, user.id, src.g, src.d, src.r, 3, False)
    if not src_row:
        raise HTTPException(status_code=400, detail="Исходное расписание не найдено в инвентаре")

    dst_dept_id = next((k for k, v in DEPARTMENTS.items() if payload.dst_group in v["groups"]), "pi-uts")
    rounds_map = dict(user.rounds_state or {})
    round_key = f"{dst_dept_id}:{src.d}"
    r_obj = rounds_map.get(round_key)
    if not isinstance(r_obj, dict) or not r_obj.get("rar"):
        r_obj = _new_round(src.d, dst_dept_id, user.group_name)
        rounds_map[round_key] = r_obj
        user.rounds_state = rounds_map

    dst_rarity = r_obj["rar"].get(payload.dst_group, "common")
    if src.r == "legendary" and dst_rarity == "legendary":
        raise HTTPException(status_code=400, detail="Legendary -> Legendary нельзя")

    chance = _up_chance(src.r, dst_rarity)
    roll = random.random()
    success = roll < chance

    db.delete(src_row)
    if success:
        db.add(
            models.InventoryItem(
                user_id=user.id,
                group_name=payload.dst_group,
                day_index=src.d,
                rarity=dst_rarity,
                part=3,
                is_locked=0,
            )
        )

    db.commit()

    return {
        "status": "ok",
        "success": success,
        "roll": roll,
        "chance": chance,
        "item": {"g": payload.dst_group, "d": src.d, "r": dst_rarity, "p": 3, "x": False} if success else None,
    }


class ContractActionSchema(BaseModel):
    item: ItemSchema


@app.post("/api/actions/contract")
def contract_action(
    payload: ContractActionSchema,
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    it = payload.item
    if it.p != 3 or bool(it.x) or it.r not in NEXT_RARITY:
        raise HTTPException(status_code=400, detail="Подходят только полные читаемые Common или Rare")

    user = db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    rows = (
        db.query(models.InventoryItem)
        .filter(
            models.InventoryItem.user_id == user.id,
            models.InventoryItem.group_name == it.g,
            models.InventoryItem.day_index == it.d,
            models.InventoryItem.rarity == it.r,
            models.InventoryItem.part == 3,
            models.InventoryItem.is_locked == 0,
        )
        .limit(CONTRACT_COUNT)
        .all()
    )
    if len(rows) < CONTRACT_COUNT:
        raise HTTPException(status_code=400, detail=f"Нужно {CONTRACT_COUNT} одинаковых полных расписаний")

    for r_item in rows:
        db.delete(r_item)

    new_group = random.choice(GROUPS)
    new_day = random.randrange(len(DAYS_CODES))
    new_rarity = NEXT_RARITY[it.r]

    db.add(
        models.InventoryItem(
            user_id=user.id,
            group_name=new_group,
            day_index=new_day,
            rarity=new_rarity,
            part=3,
            is_locked=0,
        )
    )
    db.commit()

    return {
        "status": "ok",
        "item": {"g": new_group, "d": new_day, "r": new_rarity, "p": 3, "x": False},
    }