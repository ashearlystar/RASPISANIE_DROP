import hmac
import hashlib
import os
import base64
from datetime import datetime, timedelta
from typing import List, Optional, Dict, Any
import vk_api
from vk_api.longpoll import VkLongPoll, VkEventType
import random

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
    vk_id = str(body.get("user_id"))
    
    if not access_token_vk or not vk_id:
        raise HTTPException(status_code=400, detail="Нет токена или ID от VK")
        
    name = f"VK_{vk_id}"
    
    # Запрашиваем имя через НОВЫЙ API от VK ID
    vk_app_id = os.getenv("VK_APP_ID") # Твой ID 54956873
    
    try:
        async with httpx.AsyncClient() as client:
            user_resp = await client.post(
                "https://id.vk.com/oauth2/user_info",
                data={
                    "client_id": vk_app_id,
                    "access_token": access_token_vk
                }
            )
            user_data = user_resp.json()
            print(f"Ответ от VK ID: {user_data}") # Для отладки
            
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
        # Обновляем дефолтное имя на реальное, если оно было VK_id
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
        "coins": user.coins,
        "tele": user.telifon_state,
        "rounds": user.rounds_state,
        "collectionDropped": user.collection_dropped,
        "group": user.group_name,
        "history": user.history_state or [],
        "inventory": [{"g": i.group_name, "d": i.day_index, "r": i.rarity, "p": i.part, "x": bool(i.is_locked)} for i in inventory]
    }

@app.put("/api/users/me/save")
def save_my_state(state: SaveStateSchema, user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    prev_tele = dict(user.telifon_state or {})
    merged_tele = dict(state.tele or {})
    merged_tele.pop("last_fed", None)

    # Защищаем серверные поля внутри telifon_state от подмены через save
    merged_tele["coins"] = prev_tele.get("coins", 0)
    for server_key in ("last_ad_claim_ts", "last_tap_ts"):
        if server_key in prev_tele and server_key not in merged_tele:
            merged_tele[server_key] = prev_tele[server_key]

    for flag in ("tg_notifications", "vk_notifications"):
        if flag not in merged_tele and flag in prev_tele:
            merged_tele[flag] = prev_tele[flag]

    # Важно: user.coins = state.coins убираем после переноса трат/начислений на сервер,
    # а пока защищаем от резкой накрутки (нельзя резко увеличить баланс через save)
    if state.coins <= (user.coins or 0):
        user.coins = max(0, state.coins)

    user.telifon_state = merged_tele
    user.rounds_state = state.rounds
    user.collection_dropped = state.collectionDropped
    user.group_name = state.group
    user.history_state = state.history

    if state.inventory is not None:
        db.query(models.InventoryItem).filter(models.InventoryItem.user_id == user_id).delete(synchronize_session=False)
        for item in state.inventory:
            new_item = models.InventoryItem(
                user_id=user_id, group_name=item.g, day_index=item.d,
                rarity=item.r, part=item.p, is_locked=1 if item.x else 0
            )
            db.add(new_item)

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
            if telifon.get("last_fed", "") == today or telifon.get("last", "") == today:
                continue
            telifon = user.telifon_state or {}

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


@app.post("/api/webhook/telegram")
async def telegram_webhook(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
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
        if user:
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
    if not user:
        return _vk_ok()

    state = dict(user.telifon_state) if user.telifon_state else {}
    is_subscribed = bool(state.get("vk_notifications", False))
    text_lower = text.lower()

    try:
        if vk_command == "start" or text_lower.startswith("/start") or text_lower == "начать":
            asyncio.create_task(
                send_vk_async(
                    user_id,
                    "Привет! Здесь ты можешь управлять уведомлениями.",
                    make_vk_keyboard(is_subscribed),
                )
            )

        elif cmd == "vk_sub":
            if not is_subscribed:
                state["vk_notifications"] = True
                user.telifon_state = state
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

AD_COOLDOWN_SEC = 19
AD_REWARD = 100

@app.post("/api/actions/ad-claim")
def claim_ad_reward(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).first()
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
    db.commit()

    return {"status": "ok", "coins": user.coins, "reward": AD_REWARD}

TAP_COOLDOWN_SEC = 0.30
TAP_REWARD = 1

@app.post("/api/actions/tap")
def tap_telifon(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).first()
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
    db.commit()

    return {"status": "ok", "coins": user.coins, "reward": TAP_REWARD}

import json
from pathlib import Path

CASE_PRICE = 10
LOCK_CHANCE = 0.15
DEFAULT_N = 5
DAYS_CODES = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ"]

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