from fastapi import FastAPI, Response, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, model_validator, field_validator
from typing import List, Optional, Callable, Awaitable, TypeVar
from datetime import date, datetime
import asyncpg
import asyncio
import os
import uuid
import time
from dotenv import load_dotenv
from async_lru import alru_cache
from shard_manager import ShardManager

load_dotenv()

app = FastAPI(title="Travel Planner API (Sharded)", version="2.0.0")

DB_USER = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD", "postgres")
MAPPING_PATH = os.getenv("MAPPING_PATH", "mapping.json")

shard_manager = ShardManager(
    mapping_path=MAPPING_PATH,
    db_user=DB_USER,
    db_password=DB_PASSWORD
)

T = TypeVar("T")


@app.on_event("startup")
async def startup():
    await shard_manager.init_pools()


@app.on_event("shutdown")
async def shutdown():
    await shard_manager.close_pools()


start_time = time.time()


async def execute_with_rebalance_retry(operation: Callable[[], Awaitable[T]]) -> T:
    """Якщо шард мігрував і права на старому вузлі відкликані — перечитуємо mapping.json і повторюємо."""
    try:
        return await operation()
    except (
        asyncpg.InsufficientPrivilegeError,
        asyncpg.ConnectionDoesNotExistError,
        asyncpg.InvalidCatalogNameError,
        asyncpg.ObjectNotInPrerequisiteStateError,
    ):
        await shard_manager.reload_mapping()
        return await operation()


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=400,
        content={
            "error": "Validation error",
            "details": [f"{err['loc'][-1]}: {err['msg']}" for err in exc.errors()],
            "timestamp": datetime.utcnow().isoformat() + "Z"
        }
    )


# --- LRU Кеш для читання деталей плану ---
@alru_cache(maxsize=100)
async def fetch_plan_details(plan_id: uuid.UUID):
    async def _query():
        pool = shard_manager.get_pool(plan_id)
        async with pool.acquire() as conn:
            plan = await conn.fetchrow("SELECT * FROM travel_plans WHERE id = $1", plan_id)
            if not plan:
                return None
            locations = await conn.fetch(
                "SELECT * FROM locations WHERE travel_plan_id = $1 ORDER BY visit_order ASC", plan_id
            )
            result = dict(plan)
            result['locations'] = [dict(loc) for loc in locations]
            return result

    return await execute_with_rebalance_retry(_query)


# --- Моделі даних Pydantic ---
class TravelPlanBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    budget: Optional[float] = Field(None, ge=0)
    currency: str = Field("USD", pattern="^[A-Z]{3}$")
    is_public: bool = False

    @field_validator('title')
    @classmethod
    def check_title_not_empty(cls, v):
        # Перехоплюємо рядки, які складаються лише з пробілів
        if v and not v.strip():
            raise ValueError("Title cannot be only whitespace")
        return v

    @field_validator('budget')
    @classmethod
    def check_budget_decimals(cls, v):
        # Якщо округлене до 2 знаків число не дорівнює оригіналу, отже, знаків було більше
        if v is not None and round(v, 2) != v:
            raise ValueError("Budget must have at most 2 decimal places")
        return v

    @model_validator(mode='after')
    def validate_dates(self):
        if self.end_date and not self.start_date:
            raise ValueError("Start date is required if end date is provided")
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("End date must be >= start date")
        return self

class CreateTravelPlanRequest(TravelPlanBase):
    pass

class UpdateTravelPlanRequest(TravelPlanBase):
    version: int = Field(..., ge=1)

class LocationBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    address: Optional[str] = None
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    arrival_date: Optional[datetime] = None
    departure_date: Optional[datetime] = None
    budget: Optional[float] = Field(None, ge=0)
    notes: Optional[str] = None

    @field_validator('name')
    @classmethod
    def check_name_not_empty(cls, v):
        if v and not v.strip():
            raise ValueError("Name cannot be only whitespace")
        return v

    @field_validator('budget')
    @classmethod
    def check_budget_decimals(cls, v):
        if v is not None and round(v, 2) != v:
            raise ValueError("Budget must have at most 2 decimal places")
        return v

    @model_validator(mode='after')
    def validate_dates(self):
        if self.departure_date and not self.arrival_date:
            raise ValueError("Arrival date is required if departure date is provided")
        if self.arrival_date and self.departure_date and self.departure_date < self.arrival_date:
            raise ValueError("Departure date must be >= arrival date")
        return self

class CreateLocationRequest(LocationBase):
    parent_version: int = Field(..., ge=1) # Версія плану, яку бачить клієнт

class UpdateLocationRequest(LocationBase):
    parent_version: int = Field(..., ge=1) 

class TravelPlan(TravelPlanBase):
    id: uuid.UUID
    version: int
    created_at: datetime
    updated_at: datetime

class TravelPlanSummary(TravelPlan):
    location_count: int

class Location(LocationBase):
    id: uuid.UUID
    travel_plan_id: uuid.UUID
    visit_order: int
    created_at: datetime

class TravelPlanDetails(TravelPlan):
    locations: List[Location]

class DatabaseHealth(BaseModel):
    status: str
    responseTime: float
    shardsActive: int
    shardsTotal: int


class HealthCheck(BaseModel):
    status: str
    timestamp: str
    uptime: Optional[float] = 0
    database: Optional[DatabaseHealth] = None


# --- Допоміжний пошук шарду для операцій над локацією за її id ---
async def find_plan_id_by_location(location_id: uuid.UUID) -> Optional[uuid.UUID]:
    async def _search_in_pool(pool: asyncpg.Pool) -> Optional[uuid.UUID]:
        async with pool.acquire() as conn:
            return await conn.fetchval("SELECT travel_plan_id FROM locations WHERE id = $1", location_id)

    results = await asyncio.gather(
        *(_search_in_pool(pool) for pool in shard_manager.all_pools().values()),
        return_exceptions=True
    )
    for res in results:
        if isinstance(res, uuid.UUID):
            return res
    return None


# --- Ендпоінти ---

@app.get(
    "/api/travel-plans", 
    response_model=List[TravelPlanSummary], 
    tags=["Travel Plans"],
    responses={500: {"description": "Internal server error"}}
)
async def list_travel_plans():
    query = """
        SELECT tp.*, 
               (SELECT COUNT(*) FROM locations l WHERE l.travel_plan_id = tp.id) as location_count
        FROM travel_plans tp
        ORDER BY tp.created_at DESC;
    """

    async def _fetch_shard(pool: asyncpg.Pool):
        async with pool.acquire() as conn:
            rows = await conn.fetch(query)
            return [dict(r) for r in rows]

    try:
        async def _op():
            shard_results = await asyncio.gather(
                *(_fetch_shard(pool) for pool in shard_manager.all_pools().values())
            )
            all_plans = [plan for shard_list in shard_results for plan in shard_list]
            all_plans.sort(key=lambda x: x["created_at"], reverse=True)
            return all_plans

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

@app.post(
    "/api/travel-plans", 
    status_code=201, 
    response_model=TravelPlan, 
    tags=["Travel Plans"],
    responses={
        400: {"description": "Validation error"},
        500: {"description": "Internal server error"}
    }
)
async def create_travel_plan(plan: CreateTravelPlanRequest):
    # Перевірка валідності дат
    if plan.start_date and plan.end_date and plan.end_date < plan.start_date:
        return JSONResponse(
            status_code=400,
            content={
                "error": "Validation error",
                "details": ["End date must be after start date"],
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

    # Генеруємо UUID заздалегідь для вибору шарду
    new_plan_id = uuid.uuid4()

    query = """
        INSERT INTO travel_plans (id, title, description, start_date, end_date, budget, currency, is_public)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING *;
    """
    try:
        async def _op():
            pool = shard_manager.get_pool(new_plan_id)
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    query, new_plan_id, plan.title, plan.description, plan.start_date,
                    plan.end_date, plan.budget, plan.currency, plan.is_public
                )
            return dict(row)

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

@app.get(
    "/api/travel-plans/{id}", 
    response_model=TravelPlanDetails, 
    tags=["Travel Plans"],
    responses={
        404: {"description": "Resource not found"},
        500: {"description": "Internal server error"}
    }
)
async def get_travel_plan(id: uuid.UUID):
    try:
        # Використовуємо кешовану функцію LRU
        plan_data = await fetch_plan_details(id)
        
        if not plan_data:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "Travel plan not found",
                    "timestamp": datetime.utcnow().isoformat() + "Z"
                }
            )
            
        return plan_data
        
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

@app.put(
    "/api/travel-plans/{id}", 
    response_model=TravelPlan, 
    tags=["Travel Plans"],
    responses={
        400: {"description": "Validation error"},
        404: {"description": "Resource not found"},
        409: {"description": "Optimistic locking conflict"},
        500: {"description": "Internal server error"}
    }
)
async def update_travel_plan(id: uuid.UUID, plan: UpdateTravelPlanRequest):
    # Валідація дат для 400 помилки
    if plan.start_date and plan.end_date and plan.end_date < plan.start_date:
        return JSONResponse(
            status_code=400,
            content={
                "error": "Validation error",
                "details": ["End date must be after start date"],
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

    query = """
        UPDATE travel_plans 
        SET title=$1, description=$2, start_date=$3, end_date=$4, budget=$5, currency=$6, is_public=$7, version=version+1, updated_at=NOW()
        WHERE id=$8 AND version=$9 RETURNING *;
    """
    
    try:
        async def _op():
            pool = shard_manager.get_pool(id)
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    query, plan.title, plan.description, plan.start_date,
                    plan.end_date, plan.budget, plan.currency, plan.is_public,
                    id, plan.version
                )

                if not row:
                    exists = await conn.fetchval("SELECT version FROM travel_plans WHERE id = $1", id)
                    if exists is None:
                        return JSONResponse(
                            status_code=404,
                            content={
                                "error": "Travel plan not found",
                                "timestamp": datetime.utcnow().isoformat() + "Z"
                            }
                        )
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "Conflict: Travel plan was modified by another user",
                            "current_version": exists,
                            "message": "Please refresh and try again"
                        }
                    )

            fetch_plan_details.cache_clear()
            return dict(row)

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )


@app.delete(
    "/api/travel-plans/{id}", 
    status_code=204, 
    tags=["Travel Plans"],
    responses={
        204: {"description": "Travel plan deleted successfully"},
        404: {"description": "Resource not found"},
        500: {"description": "Internal server error"}
    }
)
async def delete_travel_plan(id: uuid.UUID, version: int):
    try:
        async def _op():
            pool = shard_manager.get_pool(id)
            async with pool.acquire() as conn:
                result = await conn.execute("DELETE FROM travel_plans WHERE id = $1 AND version = $2", id, version)
                if result == "DELETE 0":
                    exists = await conn.fetchval("SELECT version FROM travel_plans WHERE id = $1", id)
                    if exists is None:
                        return JSONResponse(status_code=404, content={"error": "Travel plan not found"})
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "Conflict: Travel plan was modified by another user",
                            "current_version": exists
                        }
                    )
            fetch_plan_details.cache_clear()
            return Response(status_code=204)

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )


@app.post(
    "/api/travel-plans/{id}/locations",
    status_code=201,
    response_model=Location,
    tags=["Locations"],
    responses={
        201: {"description": "Location added successfully"},
        400: {"description": "Validation error"},
        404: {"description": "Resource not found"},
        500: {"description": "Internal server error"}
    }
)
async def add_location(id: uuid.UUID, loc: CreateLocationRequest):
    # Валідація дат для 400 помилки
    if loc.arrival_date and loc.departure_date and loc.departure_date < loc.arrival_date:
        return JSONResponse(
            status_code=400,
            content={
                "error": "Validation error",
                "details": ["Departure date must be >= arrival date"],
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

    try:
        async def _op():
            pool = shard_manager.get_pool(id)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    plan = await conn.fetchrow(
                        "UPDATE travel_plans SET version=version+1, updated_at=NOW() WHERE id=$1 AND version=$2 RETURNING version",
                        id, loc.parent_version
                    )
                    if not plan:
                        current_v = await conn.fetchval("SELECT version FROM travel_plans WHERE id = $1", id)
                        if current_v is None:
                            return JSONResponse(
                                status_code=404,
                                content={
                                    "error": "Travel plan not found",
                                    "timestamp": datetime.utcnow().isoformat() + "Z"
                                }
                            )
                        return JSONResponse(
                            status_code=409,
                            content={
                                "error": "Conflict: The travel plan was modified by another user",
                                "current_version": current_v
                            }
                        )

                    next_order = await conn.fetchval(
                        "SELECT COALESCE(MAX(visit_order), 0) + 1 FROM locations WHERE travel_plan_id = $1",
                        id
                    )
                    query = """
                        INSERT INTO locations (travel_plan_id, name, address, latitude, longitude, visit_order, arrival_date, departure_date, budget, notes)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING *;
                    """
                    row = await conn.fetchrow(
                        query, id, loc.name, loc.address, loc.latitude, loc.longitude,
                        next_order, loc.arrival_date, loc.departure_date, loc.budget, loc.notes
                    )
            fetch_plan_details.cache_clear()
            return dict(row)

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )


@app.put(
    "/api/locations/{id}", 
    response_model=Location,
    tags=["Locations"],
    responses={
        200: {"description": "Location updated successfully"},
        400: {"description": "Validation error"},
        404: {"description": "Resource not found"},
        500: {"description": "Internal server error"}
    }
)
async def update_location(id: uuid.UUID, loc: UpdateLocationRequest):
    # Валідація дат для 400 помилки
    if loc.arrival_date and loc.departure_date and loc.departure_date < loc.arrival_date:
        return JSONResponse(
            status_code=400,
            content={
                "error": "Validation error",
                "details": ["Departure date must be >= arrival date"],
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

    try:
        async def _op():
            plan_id = await find_plan_id_by_location(id)
            if not plan_id:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": "Location not found",
                        "timestamp": datetime.utcnow().isoformat() + "Z"
                    }
                )

            pool = shard_manager.get_pool(plan_id)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    plan = await conn.fetchrow(
                        "UPDATE travel_plans SET version = version + 1, updated_at = NOW() WHERE id = $1 AND version = $2 RETURNING version",
                        plan_id, loc.parent_version
                    )
                    if not plan:
                        current_v = await conn.fetchval("SELECT version FROM travel_plans WHERE id = $1", plan_id)
                        return JSONResponse(
                            status_code=409,
                            content={
                                "error": "Conflict: The travel plan was modified by another user",
                                "current_version": current_v
                            }
                        )

                    query = """
                        UPDATE locations 
                        SET name=$1, address=$2, latitude=$3, longitude=$4, arrival_date=$5, departure_date=$6, budget=$7, notes=$8
                        WHERE id=$9 RETURNING *;
                    """
                    row = await conn.fetchrow(
                        query, loc.name, loc.address, loc.latitude, loc.longitude,
                        loc.arrival_date, loc.departure_date, loc.budget, loc.notes, id
                    )
            fetch_plan_details.cache_clear()
            return dict(row)

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

@app.delete(
    "/api/locations/{id}", 
    status_code=204, 
    tags=["Locations"],
    responses={
        204: {"description": "Location deleted successfully"},
        404: {"description": "Resource not found"},
        500: {"description": "Internal server error"}
    }
)
async def delete_location(id: uuid.UUID, parent_version: int):
    try:
        async def _op():
            plan_id = await find_plan_id_by_location(id)
            if not plan_id:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": "Location not found",
                        "timestamp": datetime.utcnow().isoformat() + "Z"
                    }
                )

            pool = shard_manager.get_pool(plan_id)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    plan = await conn.fetchrow(
                        "UPDATE travel_plans SET version = version + 1, updated_at = NOW() WHERE id = $1 AND version = $2 RETURNING version",
                        plan_id, parent_version
                    )
                    if not plan:
                        current_v = await conn.fetchval("SELECT version FROM travel_plans WHERE id = $1", plan_id)
                        return JSONResponse(status_code=409, content={"error": "Conflict", "current_version": current_v})

                    await conn.execute("DELETE FROM locations WHERE id = $1", id)

            fetch_plan_details.cache_clear()
            return Response(status_code=204)

        return await execute_with_rebalance_retry(_op)
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "timestamp": datetime.utcnow().isoformat() + "Z"
            }
        )

@app.get(
    "/health", 
    response_model=HealthCheck,
    tags=["System"],
    responses={
        200: {"description": "API is healthy"},
        503: {"description": "API is unhealthy"}
    }
)
async def health_check():
    uptime_ms = (time.time() - start_time) * 1000
    pools = shard_manager.all_pools()
    total_shards = len(pools)

    async def _ping(pool: asyncpg.Pool) -> bool:
        try:
            async with pool.acquire() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    db_start = time.time()
    results = await asyncio.gather(*(_ping(p) for p in pools.values()))
    db_response_time = (time.time() - db_start) * 1000
    active_shards = sum(1 for r in results if r)

    is_healthy = active_shards == total_shards and total_shards > 0
    payload = {
        "status": "healthy" if is_healthy else "degraded",
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "uptime": round(uptime_ms, 2),
        "database": {
            "status": "healthy" if is_healthy else "unhealthy",
            "responseTime": round(db_response_time, 2),
            "shardsActive": active_shards,
            "shardsTotal": total_shards
        }
    }
    return JSONResponse(status_code=200 if is_healthy else 503, content=payload)