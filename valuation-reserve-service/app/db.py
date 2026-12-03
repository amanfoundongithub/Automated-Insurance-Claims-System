import redis.asyncio as aioredis
from motor.motor_asyncio import AsyncIOMotorClient

from app.config import settings

mongo_client = AsyncIOMotorClient(settings.mongodb_uri, uuidRepresentation="standard")
db = mongo_client.get_default_database()

# Collections owned by valuation-reserve-service
valuations_col = db["claim_valuations"]
processed_events_col = db["valuation_processed_events"]
outbox_events_col = db["valuation_outbox_events"]

# Read collections from upstream services
claims_col = db["claims"]
policies_col = db["policies"]
claim_lifecycle_col = db["claim_lifecycle"]

redis_client = aioredis.Redis(
    host=settings.redis_host,
    port=settings.redis_port,
    socket_timeout=settings.redis_timeout,
    decode_responses=True,
)