"""Main FastAPI application for the Open-WebUI companion server.

This server provides tools for Open-WebUI including:
- Gitea integration: Repository management, file operations, issues, PRs, and comments
- Context recall: Per-chat context inspection/compaction and full-history
  search, scoped to the validated calling user (per-user identity)
- Company vetting: deterministic anti-scam checks before recommending a
  company or website (direct lookups; optional search-engine use)
"""

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.context import router as context_router
from app.errors import add_error_handlers
from app.gitea import router as gitea_router
from app.inventory import router as inventory_router
from app.logging import get_logger, setup_logging
from app.routing import StripSlashesMiddleware
from app.vetting import router as vetting_router

# Setup structured logging first
setup_logging(level=settings.LOG_LEVEL, structured=settings.LOG_STRUCTURED)
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup/shutdown events."""
    # Startup
    logger.info(
        "Starting Open-WebUI Companion Server",
        host=settings.HOST,
        port=settings.PORT,
        gitea_configured=settings.is_gitea_configured(),
        owui_configured=settings.is_owui_configured(),
        owui_token_configured=settings.has_static_owui_token(),
        silverbullet_mcp_configured=settings.is_silverbullet_mcp_configured(),
    )

    # Shared HTTP client for Open-WebUI API calls (connection pooling).
    # Endpoints use it via request.app.state; code paths without a
    # Request (tests, background jobs) fall back to per-call clients.
    app.state.owui_client = httpx.AsyncClient(timeout=60.0, follow_redirects=True)

    yield

    await app.state.owui_client.aclose()
    logger.info("Shutting down Open-WebUI Companion Server")


# Create the FastAPI application
app = FastAPI(
    title="Open-WebUI Companion Server",
    description="""
A companion server for Open-WebUI that provides persistent tools for:

## Gitea Integration
- **GiteaCreateRepo**: Create a new repository
- **GiteaListRepos**: List your repositories
- **GiteaSearchRepos**: Find a repository instance-wide by name, owner or description
- **GiteaGetRepo**: Get repository details
- **GiteaCreateFile**: Create or update a file
- **GiteaGetFile**: Get file contents
- **GiteaListFiles**: List files in a directory
- **GiteaCreateIssue**: Create an issue
- **GiteaListIssues**: List issues
- **GiteaCreatePR**: Create a pull request
- **GiteaListPRs**: List pull requests
- **GiteaGetPRDiff**: Get the full unified diff for a PR
- **GiteaGetPRFiles**: Get changed files with stats (additions, deletions)
- **GiteaListPRComments**: List review/inline comments on a PR
- **GiteaPostComment**: Post a comment on an issue or PR
- **GiteaListComments**: List comments on an issue or PR
- **GiteaDeleteComment**: Delete a comment (cleanup)
- **GiteaSubmitPRReview**: Submit a review (approve, request changes, comment)
- **GiteaGetPRSummary**: Get a structured PR summary with stats
- **GiteaGetPRPipeline**: Get pipeline status for a PR (check if CI passed)
- **GiteaGetPipelineOutput**: Get full pipeline logs for a workflow run
- **GiteaHealth**: Check Gitea connection
- **GiteaListReleases**: List releases with filters and pagination
- **GiteaCreateRelease**: Create a release from a tag and metadata
- **GiteaGetRelease**: Get release details by numeric release ID
- **GiteaUpdateRelease**: Edit only supplied release fields
- **GiteaDeleteRelease**: Delete a release by numeric release ID
- **GiteaGetLatestRelease**: Get the latest stable release
- **GiteaGetReleaseByTag**: Get release details by Git tag
- **GiteaDeleteReleaseByTag**: Delete a release and its Git tag
- **GiteaListReleaseAssets**: List files and external links on a release
- **GiteaGetReleaseAsset**: Get one release asset's metadata
- **GiteaCreateReleaseAsset**: Upload binary or external release assets
- **GiteaUpdateReleaseAsset**: Rename or update an external asset
- **GiteaDeleteReleaseAsset**: Delete one release asset

## Context Recall
- **ContextUsage**: Get context usage for a chat (server-computed
  context window)
- **ContextCompact**: Manually compact a chat's context (non-destructive
  contextSummary checkpoint)
- **ContextSearch**: Recall dropped detail by searching message history
- **ContextHealth**: Check Open-WebUI connection and resolved identity

## Company Vetting
Deterministic anti-scam checks before recommending a company/website.
Almost all checks are direct lookups (RDAP, the website itself, the
Wayback Machine); the single optional search-engine query can be
disabled via `VET_ENABLE_MENTIONS=false`.
- **VetCompany**: Vet a company/website -> verdict pass/flag/reject
- **VetHealth**: Check vetting dependencies

## Inventory (Homebox-style, backed by SilverBullet notes under inventory/)
Locations and items are regular .md notes; a note containing other
notes is a location. Arbitrary properties are written to both
frontmatter and the page body.
- **FindInventory**: Find items (default) or locations (type='location')
- **AddInventory**: Add an item, or create a location (type='location')
- **TakeInventory**: Mark an item as taken in its frontmatter (taken: true + taken_at); nothing is deleted
- **InventoryHealth**: Check the SilverBullet MCP bridge + inventory contents

## System Prompt Recommendations
Add this to your Open-WebUI model's system prompt:

> You have access to Gitea tools, context recall and an inventory.
> - Use Gitea tools to create repos, edit files, create PRs, and comment on issues/PRs.
> - After creating or modifying a PR, use GiteaGetPRPipeline to check if CI passed.
> - If a pipeline fails, use GiteaGetPipelineOutput to fetch the
>   logs and diagnose the issue.
> - Always confirm with the user before making changes on Gitea.
> - Use ContextUsage to check how full a chat's context window is before summarizing.
> - Use ContextCompact to compact a full chat (non-destructive: the stored
>   history stays searchable); dropped detail can be recalled with
>   ContextSearch.
> - Use ContextSearch (with chat_id, or without to search all your
>   chats) to find dropped detail.
> - Use VetCompany before recommending any company/website. Verdict
>   `reject` -> do not recommend it, tell the user why, and offer
>   alternatives. Verdict `flag` -> recommend only as explicitly
>   unverified.
> - To add something to the inventory: first FindInventory(type='location')
>   to find the location (or create it with AddInventory(type='location')),
>   then AddInventory(name=..., location=..., properties={...}). If the
>   location is ambiguous the error lists candidates - pick one and retry.
> - To find something: FindInventory(query=...). To take something away:
>   TakeInventory(name=..., location=...) - it marks the item as taken in
>   its frontmatter (taken: true + taken_at); nothing is deleted.
    """,
    version="1.0.0",
    lifespan=lifespan,
)

# Match Forgejo's slash cleanup before Starlette performs route matching.
app.add_middleware(StripSlashesMiddleware)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add global error handlers
add_error_handlers(app)

# Include routers
app.include_router(context_router)
app.include_router(gitea_router)
app.include_router(vetting_router)
app.include_router(inventory_router)


@app.get("/health", tags=["system"])
async def health_check():
    """Health check endpoint for monitoring."""
    return {
        "status": "ok",
        "service": "openwebui-companion",
        "version": "1.0.0",
        "gitea_configured": settings.is_gitea_configured(),
        "owui_configured": settings.is_owui_configured(),
        "owui_token_configured": settings.has_static_owui_token(),
    }


@app.get("/", tags=["system"])
async def root():
    """Root endpoint with API documentation links."""
    return {
        "message": "Open-WebUI Companion Server",
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/health",
    }
