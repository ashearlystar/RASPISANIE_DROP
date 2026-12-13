from sqlalchemy import Column, Integer, String, JSON, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base

class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    vk_id = Column(String, unique=True, index=True, nullable=True)       # Для VK
    telegram_id = Column(String, unique=True, index=True, nullable=True) # Для TG
    guest_id = Column(String, unique=True, index=True, nullable=True)    # Для Гостя
    
    # Данные профиля
    name = Column(String, default="Студент")
    avatar = Column(String, default="assets/av1.svg")
    group_name = Column(String, nullable=True) 
    
    # Баланс
    coins = Column(Integer, default=100)       # Шышиши
    tele_coins = Column(Integer, default=0)    # Телифокоины
    
    # Состояние Телифона
    telifon_state = Column(JSON, default=lambda: {
        "name": "", 
        "last_fed": "", 
        "status": "hungry", 
        "equipped_skin": "default", 
        "skins": ["default"]
    })
    
    # Состояние кейсов и дропов
    rounds_state = Column(JSON, default=dict)
    collection_dropped = Column(JSON, default=dict)
    history_state = Column(JSON, default=list)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # Связи
    inventory = relationship("InventoryItem", back_populates="owner")
    history = relationship("HistoryLog", back_populates="owner")

class InventoryItem(Base):
    __tablename__ = "inventory"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    group_name = Column(String)       # Например, "609-52"
    day_index = Column(Integer)       # 0-5 (ПН-СБ)
    rarity = Column(String)           # common, rare, mythic, legendary
    part = Column(Integer)            # 0-3 (часть расписания)
    is_locked = Column(Integer, default=0) # 1 если зашифровано, 0 если нет
    
    owner = relationship("User", back_populates="inventory")

class HistoryLog(Base):
    __tablename__ = "history_log"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    group_name = Column(String)
    day_index = Column(Integer)
    rarity = Column(String)
    part = Column(Integer)
    timestamp = Column(DateTime(timezone=True), server_default=func.now())

    owner = relationship("User", back_populates="history")

from sqlalchemy import Column, Integer, String, DateTime, func

class VkProcessedEvent(Base):
    __tablename__ = "vk_processed_events"

    id = Column(Integer, primary_key=True, index=True)
    dedup_key = Column(String(128), unique=True, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)