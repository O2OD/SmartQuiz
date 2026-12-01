from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.core.config import settings
from app.database.models import Base

engine = create_async_engine(
    settings.DB_URL,
    echo=False,
    pool_pre_ping=True,
    pool_size=20,
    max_overflow=10
)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)


async def init_models():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        statements = [
            "ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS play_count INTEGER DEFAULT 0;",
            "CREATE INDEX IF NOT EXISTS idx_quizzes_owner_id ON quizzes (owner_id);",
            "CREATE INDEX IF NOT EXISTS idx_results_quiz_id ON results (quiz_id);",
            "CREATE INDEX IF NOT EXISTS idx_results_user_id ON results (user_id);",
            "CREATE INDEX IF NOT EXISTS idx_results_quiz_score_time ON results (quiz_id, score DESC, time_spent ASC);",
        ]
        for stmt in statements:
            try:
                async with conn.begin_nested():
                    await conn.execute(text(stmt))
            except Exception:
                pass