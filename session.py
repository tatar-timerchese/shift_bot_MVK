import os
from collections.abc import AsyncGenerator

from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL не найден в .env")

# Меняем префикс на postgresql+asyncpg://, чтобы SQLAlchemy использовала асинхронный драйвер
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

# 1. Создаём асинхронный движок (echo=False отключает спам сырым SQL в консоль; для отладки можно ставить True)
engine = create_async_engine(DATABASE_URL, echo=False)

# 2. Создаём фабрику сессий.
# expire_on_commit=False обязателен для асинхронной SQLAlchemy: он не даёт объектам «протухать» после commit()
async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# 3. Зависимость (Dependency) для FastAPI: выдаёт сессию на время одного HTTP-запроса и сама закрывает её
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        yield session
