from fastapi import FastAPI

from .auth import router as auth_router
from .ai import router as ai_router
from .cooking import router as cooking_router
from .credentials import router as credentials_router
from .tier import router as tier_router
from .comparison import router as comparison_router
from .assessment_aggregate import router as assessment_aggregate_router
from .combi_meal import router as combi_meal_router
from .combi_quality_aggregate import router as combi_quality_aggregate_router
from .combi_ai import router as combi_ai_router
from .withdrawal_api import router as withdrawal_router

def create_app() -> FastAPI:
    app = FastAPI(title="Foodtech Business API")
    app.include_router(auth_router)
    app.include_router(ai_router)
    app.include_router(cooking_router)
    app.include_router(credentials_router)
    app.include_router(tier_router)
    app.include_router(comparison_router)
    app.include_router(assessment_aggregate_router)
    app.include_router(combi_meal_router)
    app.include_router(combi_quality_aggregate_router)
    app.include_router(combi_ai_router)
    app.include_router(withdrawal_router)
    return app


app = create_app()

