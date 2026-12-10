import os
from datetime import datetime, timedelta
from typing import List, Optional, Dict, Any

from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from pydantic import BaseModel
from jose import JWTError, jwt

# Импорт наших модулей
from database import engine, get_db
import models

# Для VK
from vk_miniapp_auth import VKMiniAppAuthenticator
from vk_miniapp_auth.data import VkLaunchParams

# Для Telegram
#from teleapp_auth import get_secret_key, parse_webapp_data, validate_webapp_data

models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="RASPISANIE DROP API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- НАСТРОЙКИ АВТОРИЗАЦИИ ---
SECRET_KEY = os.getenv("SECRET_KEY", "super_secret_key")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7 # Токен живет 7 дней

security = HTTPBearer(auto_error=False)

# Инициализация VK Auth (если ключи есть)
vk_authenticator = None
vk_app_id_raw = os.getenv("VK_APP_ID")
vk_secret_raw = os.getenv("VK_SECRET_TOKEN")

# Проверяем, что ID реально состоит из цифр, а не из текста-заглушки
if vk_app_id_raw and vk_app_id_raw.isdigit() and vk_secret_raw:
    try:
        vk_authenticator = VKMiniAppAuthenticator(
            app_id=int(vk_app_id_raw),
            app_secret=vk_secret_raw,
            ttl=timedelta(hours=1)
        )
        print("✅ VK Auth успешно инициализирован")
    except Exception as e:
        print(f"⚠️ Ошибка инициализации VK Auth: {e}")
else:
    print("ℹ️ VK Auth отключен (нет валидных ключей в .env)")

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
    inventory: List[ItemSchema]
    group: Optional[str] = None

# --- ЭНДПОИНТЫ АВТОРИЗАЦИИ ---

import hmac
import hashlib

@app.post("/api/auth/vk")
async def auth_vk(request: Request, db: Session = Depends(get_db)):
    vk_secret = os.getenv("VK_SECRET_TOKEN")
    if not vk_secret:
        raise HTTPException(status_code=500, detail="VK_SECRET_TOKEN не настроен на сервере")
        
    body = await request.json()
    params = body.get("params")
    
    if not params:
        raise HTTPException(status_code=400, detail="Нет данных от VK")
        
    # Извлекаем подпись и удаляем её из словаря
    received_sign = params.pop("sign", None)
    if not received_sign:
        raise HTTPException(status_code=400, detail="Нет подписи VK")
        
    # Сортируем оставшиеся ключи
    sorted_keys = sorted(params.keys())
    
    # Собираем строку вида vk_app_id=123&vk_user_id=456
    query_string = "&".join(f"{k}={params[k]}" for k in sorted_keys)
    
    # Считаем HMAC-SHA256
    secret_key_bytes = vk_secret.encode('utf-8')
    computed_sign = hmac.new(secret_key_bytes, query_string.encode('utf-8'), hashlib.sha256).hexdigest()
    
    # Сравниваем подписи
    if computed_sign != received_sign:
        print(f"❌ VK SIGN MISMATCH! Computed: {computed_sign}, Received: {received_sign}")
        raise HTTPException(status_code=401, detail="Неверная подпись VK")
        
    vk_id = str(params.get("vk_user_id"))
    
    # Ищем или создаем пользователя
    user = db.query(models.User).filter(models.User.vk_id == vk_id).first()
    if not user:
        user = models.User(vk_id=vk_id, name=f"VK_{vk_id}")
        db.add(user)
        db.commit()
        db.refresh(user)
        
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

# --- ВРЕМЕННЫЙ ТЕСТОВЫЙ ЭНДПОИНТ (ПОТОМ УДАЛИМ) ---
@app.post("/api/auth/test")
def auth_test(db: Session = Depends(get_db)):
    # Ищем или создаем пользователя "TestUser"
    user = db.query(models.User).filter(models.User.name == "TestUser").first()
    if not user:
        user = models.User(name="TestUser")
        db.add(user)
        db.commit()
        db.refresh(user)
    
    # Генерируем для него токен
    token = create_access_token({"user_id": user.id})
    return {"access_token": token, "token_type": "bearer"}
# ---------------------------------------------------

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
        "inventory": [{"g": i.group_name, "d": i.day_index, "r": i.rarity, "p": i.part, "x": bool(i.is_locked)} for i in inventory]
    }

@app.put("/api/users/me/save")
def save_my_state(state: SaveStateSchema, user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    user.coins = state.coins
    user.telifon_state = state.tele
    user.rounds_state = state.rounds
    user.collection_dropped = state.collectionDropped
    user.group_name = state.group
    
    db.query(models.InventoryItem).filter(models.InventoryItem.user_id == user_id).delete()
    for item in state.inventory:
        new_item = models.InventoryItem(
            user_id=user_id, group_name=item.g, day_index=item.d, 
            rarity=item.r, part=item.p, is_locked=1 if item.x else 0
        )
        db.add(new_item)
        
    db.commit()
    return {"status": "success"}