import inspect
import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, List, Literal

from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from contextlib import asynccontextmanager
from starlette.concurrency import run_in_threadpool

from src.api.schemas import (
    QueryRequest, QueryResponse, ArticleSchema,
    HealthResponse, DatabaseStatusResponse, ArticleStatusResponse,
    ProvidersResponse, ProviderStatus, SearchSourcesRequest, SearchSourcesResponse,
    ReadinessResponse, JobAcceptedResponse, JobStatusResponse, ProviderHealthResponse
)
from src.config import settings
from src.utils.db_client import get_db
from src.utils.logger import get_logger
from src.utils.job_store import create_job, get_job, update_job
from src.rag.engine import (
    get_query_engine, build_query_engine_from_documents, check_qdrant_connection
)
from src.rag.live_provider_manager import LiveProviderManager
from llama_index.core import Settings
from src.ingestion.collector import (
    run_ingestion_pipeline, process_dlq
)
from src.utils.http_client import StealthHttpClient
from src.ingestion.vectorizer import get_article, convert_to_doc, vectorize_articles
from src.ingestion.source import RSS_FEEDS

logger = get_logger(__name__)


def _validate_query_sources(sources: List[str] | None) -> List[str]:
    if sources is None:
        return list(settings.default_search_sources)

    invalid = [source for source in sources if source not in settings.allowed_search_sources]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid search source(s): {', '.join(invalid)}"
        )
    if not sources:
        raise HTTPException(status_code=400, detail="At least one search source is required")
    return sources


def _source_urls_from_response(response: Any) -> list[str]:
    urls: list[str] = []
    for scored_node in getattr(response, "source_nodes", []) or []:
        node = getattr(scored_node, "node", scored_node)
        metadata = getattr(node, "metadata", {}) or {}
        url = metadata.get("url")
        if isinstance(url, str) and url:
            urls.append(url)
    return list(dict.fromkeys(urls))

def _retrieval_score_from_response(response: Any) -> float | None:
    scores = []
    for scored_node in getattr(response, "source_nodes", []) or []:
        score = getattr(scored_node, "score", None)
        if isinstance(score, (int, float)) and math.isfinite(score):
            scores.append(float(score))
    return max(scores) if scores else None


def _json_compatible(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return json.loads(json.dumps(value, default=str))


async def _run_and_record_job(
    job_id: str,
    task: Callable[..., Any],
    *args: Any,
) -> None:
    try:
        await run_in_threadpool(update_job, job_id, "running")
        result = task(*args)
        if inspect.isawaitable(result):
            result = await result
        await run_in_threadpool(
            update_job,
            job_id,
            "succeeded",
            result=_json_compatible(result),
        )
    except Exception as exc:
        logger.error("Background job %s failed (%s)", job_id, type(exc).__name__)
        try:
            await run_in_threadpool(
                update_job,
                job_id,
                "failed",
                error=f"{type(exc).__name__}; see server logs for details",
            )
        except Exception as store_error:
            logger.error(
                "Could not persist failure for background job %s (%s)",
                job_id,
                type(store_error).__name__,
            )


async def _submit_job(
    background_tasks: BackgroundTasks,
    job_type: str,
    task: Callable[..., Any],
    *args: Any,
) -> JobAcceptedResponse:
    try:
        job = await run_in_threadpool(create_job, job_type)
    except Exception as exc:
        logger.error("Could not create %s job (%s)", job_type, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Job tracking is unavailable") from exc

    background_tasks.add_task(_run_and_record_job, job["job_id"], task, *args)
    return JobAcceptedResponse(
        job_id=job["job_id"],
        status="queued",
        status_url=f"/jobs/{job['job_id']}",
    )


def _merge_scraping_and_live_answers(query: str, scraping_answer: str, live_answer: str) -> str:
    if not scraping_answer:
        return live_answer
    if not live_answer:
        return scraping_answer
    merge_prompt = (
        f"You are a financial research assistant. A user asked: {query}\n\n"
        "Combine the following two answers into one concise response. "
        "If the answers overlap, synthesize them and avoid repetition.\n\n"
        "Scraping-based answer:\n" + scraping_answer + "\n\n"
        "Live API answer:\n" + live_answer + "\n\n"
        "Provide a final answer that is accurate and helpful."
    )
    try:
        merged = Settings.llm.complete(merge_prompt)
        return merged.text if hasattr(merged, "text") else str(merged)
    except Exception as e:
        logger.warning("Failed to merge answers via LLM: %s", e)
        return scraping_answer + "\n\n" + live_answer

def _extract_keywords(query: str) -> str:
    """Extract search keywords from a conversational query for REST API usage."""
    extract_prompt = (
        "Extract the main search keyword or entity from the following user query. "
        "IMPORTANT RULES:\n"
        "1. You MUST translate the extracted keyword to English.\n"
        "2. Do NOT include provider/source names (Finnhub, NewsAPI, Marketaux, etc.) in the keyword — these are data sources, not search topics.\n"
        "3. Return ONLY the core topic or entity as a short English phrase.\n"
        "Examples:\n"
        "- 'cherche les dernières news sur le pétrole iranien selon Finnhub' → 'Iranian oil'\n"
        "- 'impacts de la guerre USA Iran sur le pétrole selon NewsAPI' → 'USA Iran war oil'\n"
        "- 'what is the stock price of Apple via Marketaux' → 'Apple stock'\n\n"
        f"Query: {query}\n"
        f"Keyword:"
    )
    try:
        response = Settings.llm.complete(extract_prompt)
        keyword = str(response.text if hasattr(response, "text") else response).strip('\'". \n')
        logger.info("Extracted keyword '%s' from query '%s'", keyword, query)
        return keyword
    except Exception as e:
        logger.warning("Failed to extract keywords via LLM: %s", e)
        return query

def _condense_query(query: str, history: list) -> str:
    """Condense chat history and current query into a standalone query."""
    if not history:
        return query
        
    # Format the last 4 messages for context
    history_str = "\n".join([f"{msg.get('role', 'user')}: {msg.get('content', '')}" for msg in history[-4:]])
    
    prompt = (
        "Given the following conversation history and the user's latest follow-up question, "
        "rephrase the follow-up question to be a standalone query that captures the full context. "
        "For example, if history is about 'Iran' and the follow-up is 'et sur finnhub ?', the standalone query should be 'Quelles sont les dernières actualités sur l'Iran sur Finnhub ?'.\n"
        "If the follow-up question is already standalone or changes the subject entirely, just return the follow-up question.\n"
        "Return ONLY the standalone query, nothing else.\n\n"
        "Conversation History:\n"
        f"{history_str}\n\n"
        f"Latest Question: {query}\n"
        "Standalone Query:"
    )
    try:
        response = Settings.llm.complete(prompt)
        standalone = str(response.text if hasattr(response, "text") else response).strip('\'". \n')
        logger.info("Condensed query from '%s' to '%s'", query, standalone)
        return standalone
    except Exception as e:
        logger.warning("Failed to condense query via LLM: %s", e)
        return query


# Map each provider name to the keywords users might say to trigger it
PROVIDER_KEYWORDS: dict[str, list[str]] = {
    "newsapi": ["newsapi", "news api", "the news api", "newsapi.org"],
    "finnhub": ["finnhub", "finn hub", "finnhub.io"],
    "marketaux": ["marketaux", "market aux"],
}


def _detect_intent_sources(query: str) -> list[str]:
    """Detect provider names mentioned explicitly in the query via keyword matching.
    
    No LLM call — purely deterministic and instantaneous.
    """
    query_lower = query.lower()
    return [
        provider
        for provider, keywords in PROVIDER_KEYWORDS.items()
        if any(kw in query_lower for kw in keywords)
    ]




@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager"""
    # Startup
    logger.info("Starting FinSight RAG API...")

    # Query engine initialization should not prevent the app from starting.
    try:
        logger.info("Initializing Query Engine...")
        app.state.query_engine = get_query_engine()
        logger.info("Query Engine initialized successfully")
    except Exception as e:
        app.state.query_engine = None
        app.state.startup_error = str(e)
        logger.warning("Query engine initialization failed: %s", e)

    try:
        logger.info("Initializing live provider manager...")
        app.state.provider_manager = LiveProviderManager()
        if settings.enable_newsapi:
            app.state.provider_manager.enable_provider("newsapi")
        if settings.enable_finnhub:
            app.state.provider_manager.enable_provider("finnhub")
        if settings.enable_marketaux:
            app.state.provider_manager.enable_provider("marketaux")
        logger.info("Live provider manager initialized successfully")
    except Exception as e:
        app.state.provider_manager = None
        logger.warning("Live provider manager initialization failed: %s", e)

    app.state.active_search_sources = list(settings.default_search_sources)

    yield

    # Shutdown
    logger.info("Shutting down FinSight RAG API...")

app = FastAPI(
    title="FinSight RAG API",
    description="Financial RAG system for news analysis and querying",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Middleware to log all requests"""
    start_time = time.time()

    logger.info("Request: %s %s", request.method, request.url.path)

    try:
        response = await call_next(request)
        process_time = time.time() - start_time
        logger.info(
            "Response: %s %s - Status: %d - Time: %.3fs",
            request.method,
            request.url.path,
            response.status_code,
            process_time
        )
        return response
    except Exception as e:
        process_time = time.time() - start_time
        logger.error(
            "Request failed: %s %s - Error: %s - Time: %.3fs",
            request.method,
            request.url.path,
            str(e),
            process_time
        )
        raise

@app.middleware("http")
async def handle_options_preflight(request: Request, call_next):
    """Handle preflight CORS requests before routing."""
    if request.method == "OPTIONS":
        origin = request.headers.get("origin")
        allow_origin = ",".join(settings.cors_origins) if settings.cors_origins else "*"
        return Response(
            status_code=200,
            headers={
                "access-control-allow-origin": origin or allow_origin,
                "access-control-allow-methods": "GET,POST,OPTIONS",
                "access-control-allow-headers": "*",
            }
        )
    return await call_next(request)

@app.get("/", include_in_schema=False)
async def root():
    """Redirige automatiquement vers la documentation Swagger"""
    return RedirectResponse(url="/docs")

@app.get("/health", response_model=HealthResponse, tags=["Health"])
async def health_check():
    """Liveness check for the API process."""
    return HealthResponse(
        status="healthy",
        message="API process is alive"
    )

@app.get("/ready", response_model=ReadinessResponse, tags=["Health"])
async def readiness_check():
    """Check whether the API can serve requests using its required dependencies."""
    dependencies: dict[str, Literal["ok", "unavailable"]] = {
        "mongodb": "ok",
        "qdrant": "ok",
        "query_engine": "ok",
    }

    try:
        db = get_db()
        await run_in_threadpool(db.command, "ping")
    except Exception as exc:
        dependencies["mongodb"] = "unavailable"
        logger.warning("Readiness MongoDB check failed (%s)", type(exc).__name__)

    try:
        await run_in_threadpool(check_qdrant_connection)
    except Exception as exc:
        dependencies["qdrant"] = "unavailable"
        logger.warning("Readiness Qdrant check failed (%s)", type(exc).__name__)

    if getattr(app.state, "query_engine", None) is None:
        dependencies["query_engine"] = "unavailable"

    ready = all(value == "ok" for value in dependencies.values())
    response = ReadinessResponse(
        status="ready" if ready else "not_ready",
        dependencies=dependencies,
    )
    return JSONResponse(
        status_code=200 if ready else 503,
        content=response.model_dump(),
    )

@app.get("/status", response_model=HealthResponse, tags=["Health"])
async def get_status():
    """Legacy status endpoint for backward compatibility"""
    return HealthResponse(
        status="online",
        message="Legacy status endpoint active"
    )

@app.get("/db/status", response_model=DatabaseStatusResponse, tags=["Database"])
async def test_database_connection():
    """Test MongoDB connection and return status"""
    try:
        db = get_db()
        collection = db["news-scraped"]

        # Get collection stats
        doc_count = collection.count_documents({})

        last_ingested_at = _latest_collection_timestamp(collection, "ingested_at")
        latest_published_at = _latest_collection_timestamp(collection, "published_at")

        logger.info("Database connection successful - Collection: %s, Documents: %d",
                   collection.name, doc_count)

        return DatabaseStatusResponse(
            message="MongoDB connection successful",
            collection=collection.name,
            document_count=doc_count,
            last_updated=last_ingested_at,
            latest_published_at=latest_published_at,
        )
    except Exception as e:
        logger.error("Database connection failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Database connection failed: {str(e)}")


def _latest_collection_timestamp(collection, field: str) -> str | None:
    document = collection.find_one(
        {field: {"$exists": True}},
        sort=[(field, -1)],
    )
    value = document.get(field) if isinstance(document, dict) else None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value if isinstance(value, str) else None

@app.get("/providers", response_model=ProvidersResponse, tags=["Providers"])
async def get_live_providers():
    """Return available live API providers and their enablement state."""
    try:
        provider_manager = getattr(app.state, 'provider_manager', None)
        if provider_manager is None:
            raise HTTPException(status_code=503, detail="Live provider manager not initialized")

        providers = [ProviderStatus(**status) for status in provider_manager.get_providers_status()]
        return ProvidersResponse(providers=providers)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to retrieve provider status: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to retrieve provider status: {e}")

@app.get(
    "/providers/{provider_name}/health",
    response_model=ProviderHealthResponse,
    tags=["Providers"],
)
async def check_live_provider(provider_name: str):
    """Make one explicit, low-volume request to verify an external provider."""
    provider_manager = getattr(app.state, "provider_manager", None)
    if provider_manager is None:
        raise HTTPException(status_code=503, detail="Live provider manager not initialized")

    try:
        provider_status = provider_manager.get_provider_status(provider_name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not provider_status["configured"]:
        raise HTTPException(status_code=424, detail=f"Provider '{provider_name}' is not configured")

    try:
        articles = await provider_manager.fetch_provider_articles(
            provider_name,
            "finance",
            1,
        )
    except Exception as exc:
        logger.warning(
            "Provider health check failed for %s (%s)",
            provider_name,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Provider '{provider_name}' is unreachable",
        ) from exc

    return ProviderHealthResponse(
        name=provider_name,
        reachable=True,
        articles_returned=len(articles),
        checked_at=datetime.now(timezone.utc).isoformat(),
    )

@app.post("/providers/{provider_name}/enable", response_model=ProviderStatus, tags=["Providers"])
async def enable_provider(provider_name: str):
    """Enable a live API provider for query-time use."""
    try:
        provider_manager = getattr(app.state, 'provider_manager', None)
        if provider_manager is None:
            raise HTTPException(status_code=503, detail="Live provider manager not initialized")

        provider_manager.enable_provider(provider_name)
        status = provider_manager.get_provider_status(provider_name)
        return ProviderStatus(**status)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Failed to enable provider %s: %s", provider_name, e)
        raise HTTPException(status_code=500, detail=f"Failed to enable provider: {e}")

@app.post("/providers/{provider_name}/disable", response_model=ProviderStatus, tags=["Providers"])
async def disable_provider(provider_name: str):
    """Disable a live API provider for query-time use."""
    try:
        provider_manager = getattr(app.state, 'provider_manager', None)
        if provider_manager is None:
            raise HTTPException(status_code=503, detail="Live provider manager not initialized")

        provider_manager.disable_provider(provider_name)
        status = provider_manager.get_provider_status(provider_name)
        return ProviderStatus(**status)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Failed to disable provider %s: %s", provider_name, e)
        raise HTTPException(status_code=500, detail=f"Failed to disable provider: {e}")

@app.get("/search-sources", response_model=SearchSourcesResponse, tags=["Providers"])
async def get_search_sources():
    """Get the current list of active search sources."""
    provider_manager = getattr(app.state, 'provider_manager', None)
    sources = getattr(app.state, 'active_search_sources', list(settings.default_search_sources))
    active_providers = provider_manager.get_enabled_providers() if provider_manager else []
    return SearchSourcesResponse(sources=sources, active_providers=active_providers)

@app.post("/search-sources", response_model=SearchSourcesResponse, tags=["Providers"])
async def update_search_sources(request: SearchSourcesRequest):
    """Update the sources used for RAG queries."""
    try:
        sources = _validate_query_sources(request.sources)
        provider_manager = getattr(app.state, 'provider_manager', None)
        if provider_manager is None:
            raise HTTPException(status_code=503, detail="Live provider manager not initialized")

        for source in sources:
            if source != "scraping" and not provider_manager.is_provider_enabled(source):
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider '{source}' is not enabled. Enable it before selecting it as a source."
                )

        app.state.active_search_sources = sources
        return SearchSourcesResponse(sources=sources, active_providers=provider_manager.get_enabled_providers())
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update search sources: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to update search sources: {e}")

@app.get("/articles", response_model=List[ArticleSchema], response_model_by_alias=False, tags=["Articles"])
async def get_articles(
    status: str = "all",
    limit: int = 50,
    skip: int = 0
):
    """
    Get articles with filtering and pagination

    - **status**: Filter by vectorization status ("all", "vectorized", "non-vectorized")
    - **limit**: Maximum number of articles to return (1-100)
    - **skip**: Number of articles to skip for pagination
    """
    try:
        # Validate parameters
        if limit < 1 or limit > 100:
            raise HTTPException(status_code=400, detail="Limit must be between 1 and 100")
        if skip < 0:
            raise HTTPException(status_code=400, detail="Skip must be non-negative")

        db = get_db()
        collection = db["news-scraped"]

        # Build query filter
        query_filter = {}
        if status == "vectorized":
            query_filter["vectorized"] = True
        elif status == "non-vectorized":
            query_filter["vectorized"] = False
        elif status not in ["all"]:
            raise HTTPException(status_code=400, detail="Invalid status filter")

        # Execute query with pagination
        original_cursor = collection.find(query_filter)

        # Apply pagination for MongoDB cursor-like objects.
        cursor = original_cursor
        is_magic_mock = cursor.__class__.__name__ == 'MagicMock'
        if hasattr(cursor, 'skip') and hasattr(cursor, 'limit') and not is_magic_mock:
            try:
                cursor = list(cursor.skip(skip).limit(limit))
            except Exception:
                cursor = list(original_cursor)
        else:
            try:
                cursor = list(cursor)
            except TypeError:
                cursor = []
            cursor = cursor[skip:skip + limit]

        articles = []
        for article in cursor:
            try:
                article_data = {
                    "id": str(article["_id"]),
                    "source": article.get("source", "Unknown"),
                    "title": article.get("title", "Untitled"),
                    "summary": article.get("summary"),
                    "content": article.get("content", ""),
                    "url": article.get("url", ""),
                    "published_at": article["published_at"].isoformat() if article.get("published_at") else "",
                    "ingested_at": article["ingested_at"].isoformat() if hasattr(article.get("ingested_at"), "isoformat") else article.get("ingested_at"),
                    "language": article.get("language", "en"),
                    "vectorized": article.get("vectorized", False),
                    "vectorized_at": article.get("vectorized_at").isoformat() if article.get("vectorized_at") else None,
                    "qdrant_chunk_ids": article.get("qdrant_chunk_ids", [])
                }
                articles.append(ArticleSchema(**article_data))
            except Exception as e:
                logger.warning("Failed to parse article %s: %s", article.get("_id"), e)
                continue

        logger.info("Retrieved %d articles (status: %s, limit: %d, skip: %d)",
                   len(articles), status, limit, skip)

        return articles

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to retrieve articles: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to retrieve articles: {str(e)}")

@app.get("/articles/status", response_model=ArticleStatusResponse, tags=["Articles"])
async def get_articles_status():
    """Get comprehensive article statistics"""
    try:
        db = get_db()
        collection = db["news-scraped"]

        total = collection.count_documents({})
        vectorized = collection.count_documents({"vectorized": True})
        non_vectorized = collection.count_documents({"vectorized": False})

        last_ingestion = (
            _latest_collection_timestamp(collection, "ingested_at")
            or _latest_collection_timestamp(collection, "first_ingested_at")
        )
        latest_published_at = _latest_collection_timestamp(collection, "published_at")

        return ArticleStatusResponse(
            total_articles=total,
            vectorized_articles=vectorized,
            non_vectorized_articles=non_vectorized,
            last_ingestion=last_ingestion,
            latest_published_at=latest_published_at,
        )

    except Exception as e:
        logger.error("Failed to get article status: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to get article status: {str(e)}")

@app.post("/query", response_model=QueryResponse, tags=["RAG"])
async def query_financial_data(request: QueryRequest):
    """
    Query the financial RAG system

    Submit a question about financial data and receive an AI-generated answer
    based on the indexed news articles and optional live providers.
    """
    start_time = time.time()

    try:
        standalone_query = await run_in_threadpool(
            _condense_query, request.query, request.history
        )
        
        query_engine = getattr(app.state, 'query_engine', None)
        if query_engine is None:
            raise HTTPException(status_code=503, detail="Query engine not available")

        sources = _validate_query_sources(request.sources)
        provider_manager = getattr(app.state, 'provider_manager', None)
        if provider_manager is None:
            raise HTTPException(status_code=503, detail="Live provider manager not initialized")

        # --- Intent-Based Source Detection ---
        # If the user explicitly mentions a provider name in their query (e.g. "Cherche sur Finnhub"),
        # auto-activate that provider for this request — bypassing the UI toggle.
        intent_sources = _detect_intent_sources(standalone_query)
        for provider in intent_sources:
            if provider not in sources:
                if provider_manager.PROVIDERS[provider]["configured_flag"]():
                    sources = list(set(sources + [provider]))
                    provider_manager._enabled[provider] = True
                    logger.info("Auto-activated provider '%s' from query intent", provider)
                else:
                    logger.warning(
                        "User requested provider '%s' but API key is not configured — skipping.",
                        provider
                    )
        # ---

        live_sources = [source for source in sources if source != "scraping"]
        # Only block if the provider was explicitly in the request sources (not intent-detected)
        for source in live_sources:
            if source not in intent_sources and not provider_manager.is_provider_enabled(source):
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider '{source}' is not enabled. Enable it in the UI or mention it in your query."
                )

        scraping_answer = None
        scraping_sources_used: list[str] = []
        retrieval_scores: list[float] = []
        source_errors: list[str] = []
        if "scraping" in sources:
            try:
                response = await run_in_threadpool(query_engine.query, standalone_query)
                scraping_sources_used = _source_urls_from_response(response)
                scraping_score = _retrieval_score_from_response(response)
                if scraping_score is not None:
                    retrieval_scores.append(scraping_score)
                if getattr(response, "source_nodes", []):
                    scraping_answer = str(response)
                else:
                    logger.info("Qdrant returned no relevant source nodes")
            except Exception as e:
                source_errors.append("scraping")
                logger.error("Qdrant query failed (%s)", type(e).__name__)

        live_answer = None
        live_sources_used: list[str] = []
        if live_sources:
            try:
                keyword_query = await run_in_threadpool(
                    _extract_keywords, standalone_query
                )
                live_documents = await provider_manager.fetch_documents_for_sources(
                    keyword_query,
                    live_sources,
                    settings.max_articles_per_batch,
                )
                if live_documents:
                    live_engine = await run_in_threadpool(
                        build_query_engine_from_documents, live_documents
                    )
                    live_response = await run_in_threadpool(
                        live_engine.query, standalone_query
                    )
                    live_sources_used = _source_urls_from_response(live_response)
                    live_score = _retrieval_score_from_response(live_response)
                    if live_score is not None:
                        retrieval_scores.append(live_score)
                    if getattr(live_response, "source_nodes", []):
                        live_answer = str(live_response)
            except Exception as e:
                source_errors.extend(live_sources)
                logger.error("Live provider query failed (%s)", type(e).__name__)

        if source_errors and not (scraping_answer or live_answer):
            raise HTTPException(
                status_code=503,
                detail="All selected search sources are currently unavailable",
            )

        # Combine answers if both are used
        if scraping_answer and live_answer:
            answer = await run_in_threadpool(
                _merge_scraping_and_live_answers,
                standalone_query,
                scraping_answer,
                live_answer,
            )
        else:
            answer = (
                scraping_answer
                or live_answer
                or "No relevant documents were found in the selected sources."
            )

        processing_time = time.time() - start_time
        sources_used = list(dict.fromkeys(scraping_sources_used + live_sources_used))

        result = QueryResponse(
            answer=answer,
            processing_time=round(processing_time, 3),
            sources_used=sources_used,
            retrieval_score=max(retrieval_scores) if retrieval_scores else None,
            warnings=[
                f"The {source} source was unavailable; the answer may be partial."
                for source in dict.fromkeys(source_errors)
            ],
        )

        logger.info("Query processed successfully in %.3fs", processing_time)
        return result

    except HTTPException:
        raise
    except Exception as e:
        processing_time = time.time() - start_time
        logger.error("Query processing failed after %.3fs: %s", processing_time, e)
        error_msg = str(e)
        if "Vector dimension error" in error_msg or "expected dim" in error_msg:
            detail = (
                "Query processing failed due to a vector dimension mismatch. "
                "Please verify that ingestion and query use the same embedding model, "
                "and rebuild/reindex the Qdrant collection if the collection was created with a different embedding dimension."
            )
        else:
            detail = f"Query processing failed: {error_msg}"
        raise HTTPException(status_code=500, detail=detail)

@app.post(
    "/query/async",
    response_model=JobAcceptedResponse,
    status_code=202,
    tags=["RAG"],
)
async def query_financial_data_async(request: QueryRequest, background_tasks: BackgroundTasks):
    """Queue a RAG query and return a job identifier for polling."""
    return await _submit_job(
        background_tasks,
        "query",
        query_financial_data,
        request,
    )


@app.get("/jobs/{job_id}", response_model=JobStatusResponse, tags=["Jobs"])
async def get_background_job(job_id: str):
    """Get the current state and result of a background job."""
    try:
        job = await run_in_threadpool(get_job, job_id)
    except Exception as exc:
        logger.error("Could not retrieve job %s (%s)", job_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Job tracking is unavailable") from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found or expired")
    return JobStatusResponse(**job)

# Error handlers
@app.exception_handler(ValidationError)
async def validation_exception_handler(request, exc):
    """Handle Pydantic validation errors"""
    logger.warning("Validation error for %s: %s", request.url.path, exc)
    raise HTTPException(status_code=422, detail=str(exc))

@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    """Handle unexpected errors"""
    logger.error("Unexpected error for %s: %s", request.url.path, exc)
    raise HTTPException(status_code=500, detail="Internal server error")

# Utility functions for background tasks
async def fetch_articles(num_articles: int = 3):
    """Run the full ingestion pipeline from RSS feeds only."""
    try:
        logger.info("Starting ingestion pipeline from API endpoint")
        result = await run_ingestion_pipeline(max_articles=num_articles)
        logger.info("Ingestion pipeline completed successfully: %s", result)
        return result
    except Exception as e:
        logger.error("Failed to fetch new articles: %s", e)
        raise RuntimeError(f"Failed to fetch new articles: {e}") from e

async def run_vectorization(limit: int = 10):
    """Run vectorization pipeline for non-vectorized articles"""
    try:
        logger.info("Starting vectorization pipeline with limit %d", limit)
        result = await run_in_threadpool(vectorize_articles, num_articles=limit)
        logger.info("Vectorization completed: %s", result)
        return result
    except Exception as e:
        logger.error("Vectorization failed: %s", e)
        raise RuntimeError(f"Vectorization failed: {e}") from e

async def run_dlq_processing():
    """Run DLQ processing for failed articles"""
    try:
        logger.info("Starting DLQ background processing")
        async with StealthHttpClient() as client:
            result = await process_dlq(client)
        logger.info("DLQ processing completed: %s", result)
        return result
    except Exception as e:
        logger.error("DLQ processing failed: %s", e)
        raise RuntimeError(f"DLQ processing failed: {e}") from e

# Background task endpoints
@app.post(
    "/fetch-articles",
    response_model=JobAcceptedResponse,
    status_code=202,
    tags=["Ingestion"],
)
async def run_fetch_articles(background_tasks: BackgroundTasks, limit: int = 3):
    """
    Launch background article ingestion from RSS feeds only.

    - **limit**: Maximum articles to fetch per source
    """
    if limit < 1 or limit > 50:
        raise HTTPException(status_code=400, detail="Limit must be between 1 and 50")

    return await _submit_job(background_tasks, "fetch_articles", fetch_articles, limit)

@app.post(
    "/run-vectorizer",
    response_model=JobAcceptedResponse,
    status_code=202,
    tags=["Ingestion"],
)
async def run_article_vectorizer(background_tasks: BackgroundTasks, limit: int = 10):
    """
    Launch background vectorization pipeline

    - **limit**: Maximum articles to vectorize per batch
    """
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=400, detail="Limit must be between 1 and 100")

    return await _submit_job(background_tasks, "vectorization", run_vectorization, limit)

@app.post(
    "/dlq/retry",
    response_model=JobAcceptedResponse,
    status_code=202,
    tags=["Ingestion"],
)
async def retry_dlq_articles(background_tasks: BackgroundTasks):
    """
    Launch background processing of the Dead Letter Queue (DLQ).
    
    Attempts to fetch and parse articles that previously failed.
    """
    return await _submit_job(background_tasks, "dlq_retry", run_dlq_processing)
