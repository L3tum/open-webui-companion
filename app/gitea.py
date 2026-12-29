"""Gitea integration endpoints for Open-WebUI.

Provides tools for repository management, file operations, issue tracking,
pull requests, comments, releases, and release assets via the Gitea REST API.
"""

import base64
import fnmatch
from email.parser import BytesParser
from email.policy import default
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.datastructures import QueryParams
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.config import settings
from app.errors import GiteaError
from app.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/gitea", tags=["gitea"])

# Instance-wide repo search: Gitea's max page size for API listings, and a
# safety cap on pages walked (50 repos/page * 100 pages = 5,000 repos).
SEARCH_PAGE_SIZE = 50
SEARCH_MAX_PAGES = 100


class RepoCreate(BaseModel):
    """Schema for creating a new repository."""

    name: str = Field(..., description="Repository name")
    description: str = Field(default="", description="Repository description")
    private: bool = Field(default=True, description="Whether the repo is private")
    auto_init: bool = Field(default=True, description="Initialize with README")


class FileCreate(BaseModel):
    """Schema for creating or updating a file."""

    owner: str = Field(..., description="Repository owner (username or org)")
    repo: str = Field(..., description="Repository name")
    path: str = Field(..., description="File path within the repo")
    content: str = Field(..., description="File content")
    message: str = Field(
        default="Add file via companion server", description="Commit message"
    )
    branch: str = Field(default="", description="Branch name (uses default if empty)")


class IssueCreate(BaseModel):
    """Schema for creating an issue."""

    owner: str = Field(..., description="Repository owner")
    repo: str = Field(..., description="Repository name")
    title: str = Field(..., description="Issue title")
    body: str = Field(default="", description="Issue description")
    labels: list[str] = Field(default_factory=list, description="Label names")


class PRCreate(BaseModel):
    """Schema for creating a pull request."""

    owner: str = Field(..., description="Repository owner")
    repo: str = Field(..., description="Repository name")
    title: str = Field(..., description="PR title")
    body: str = Field(default="", description="PR description")
    head: str = Field(..., description="Source branch name")
    base: str = Field(..., description="Target branch name")


class IssueUpdate(BaseModel):
    """Schema for updating an issue."""

    title: str | None = Field(default=None, description="New issue title")
    body: str | None = Field(default=None, description="New issue description")


class PRUpdate(BaseModel):
    """Schema for updating a pull request."""

    title: str | None = Field(default=None, description="New PR title")
    body: str | None = Field(default=None, description="New PR description")


class FileListResponse(BaseModel):
    """Schema for a single file/directory entry in a listing."""

    name: str = Field(..., description="Entry name")
    path: str = Field(..., description="Full path within the repo")
    type: str = Field(..., description="Entry type: file or dir")
    size: int = Field(default=0, description="Size in bytes (files only)")
    download_url: str = Field(
        default="", description="Direct download URL (files only)"
    )


class CommentCreate(BaseModel):
    """Schema for creating a comment on an issue or PR."""

    body: str = Field(..., description="Comment text")


class PRFileChange(BaseModel):
    """Schema for a single file changed in a PR."""

    filename: str = Field(..., description="File path")
    status: str = Field(
        ..., description="Change status: added, removed, modified, renamed"
    )
    additions: int = Field(default=0, description="Lines added")
    deletions: int = Field(default=0, description="Lines deleted")
    changes: int = Field(default=0, description="Total line changes")
    binary: bool = Field(default=False, description="Is a binary file")
    patch: str = Field(default="", description="Unified diff patch")


class RepoSearchResult(BaseModel):
    """Schema for a single repository matched by an instance-wide search."""

    full_name: str = Field(..., description="Owner/repo full name")
    name: str = Field(..., description="Repository name")
    owner: str = Field(..., description="Owner (username or organisation)")
    description: str = Field(default="", description="Repository description")
    html_url: str = Field(default="", description="Web UI URL")
    clone_url: str = Field(default="", description="HTTPS clone URL")
    private: bool = Field(
        default=False, description="Whether the repository is private"
    )
    default_branch: str = Field(default="", description="Default branch")
    size: int = Field(default=0, description="Repository size in KB")
    updated_at: str = Field(default="", description="ISO 8601 timestamp of last update")
    matched_in: list[str] = Field(
        default_factory=list,
        description="Fields the search term matched in: name, owner and/or description",
    )


class RepoSearchResponse(BaseModel):
    """Schema for the instance-wide repository search response."""

    query: str = Field(..., description="The search term that was searched for")
    results: list[RepoSearchResult] = Field(
        default_factory=list, description="Repositories matching the search term"
    )
    repos_scanned: int = Field(
        default=0,
        description="How many repositories were walked while searching",
    )
    truncated: bool = Field(
        default=False,
        description="True when the walk stopped at the page cap and more repos may exist",
    )
    message: str = Field(default="", description="Human-readable summary")


# Maps the companion's review type names to the Gitea/Forgejo API values.
# Current Gitea (>= 1.24) / Forgejo accept `event` with uppercase values;
# Gitea <= 1.23 accepted `type` with lowercase values.
_REVIEW_EVENT_MAP = {
    "approved": ("APPROVED", "approve"),
    "changes_requested": ("REQUEST_CHANGES", "request_changes"),
    "comment": ("COMMENT", "comment"),
}


class ReleaseCreate(BaseModel):
    """Options for creating a repository release."""

    tag_name: str = Field(..., min_length=1, description="Git tag for the release")
    target_commitish: str = Field(
        default="",
        description="Commit or branch to tag (defaults to the repo default branch)",
    )
    name: str = Field(default="", description="Release title (defaults to the tag)")
    body: str = Field(default="", description="Release notes in Markdown")
    draft: bool = Field(default=False, description="Create a draft release")
    prerelease: bool = Field(default=False, description="Mark as a pre-release")
    hide_archive_links: bool = Field(
        default=False, description="Hide source archive links in the release"
    )


class ReleaseUpdate(BaseModel):
    """Optional fields for editing a release.

    Only fields explicitly supplied by the caller are sent upstream. String
    fields are forwarded when supplied. Forgejo ignores empty string values
    when editing a release.
    """

    tag_name: str | None = Field(default=None, description="New Git tag")
    target_commitish: str | None = Field(
        default=None, description="New commit or branch to tag"
    )
    name: str | None = Field(default=None, description="New release title")
    body: str | None = Field(default=None, description="New release notes")
    draft: bool | None = Field(default=None, description="Set or clear draft state")
    prerelease: bool | None = Field(
        default=None, description="Set or clear pre-release state"
    )
    hide_archive_links: bool | None = Field(
        default=None, description="Set or clear hidden archive links"
    )


class AssetUpdate(BaseModel):
    """Metadata for an uploaded or external release asset."""

    name: str | None = Field(default=None, description="New asset filename")
    browser_download_url: str | None = Field(
        default=None, description="New URL for an external asset"
    )


class ReviewCreate(BaseModel):
    """Schema for submitting a PR review."""

    body: str = Field(default="", description="Review comment text")
    type: str = Field(
        ..., description="Review type: approved, changes_requested, comment"
    )
    commit_id: str = Field(
        default="", description="Commit ID to review (uses latest if empty)"
    )


class PRSummaryResponse(BaseModel):
    """Schema for PR summary response."""

    pr_number: int = Field(..., description="PR number")
    title: str = Field(..., description="PR title")
    state: str = Field(default="", description="PR state: open, closed, merged")
    body: str = Field(default="", description="PR description/body")
    files_changed: int = Field(default=0, description="Number of files changed")
    total_additions: int = Field(default=0, description="Total lines added")
    total_deletions: int = Field(default=0, description="Total lines deleted")
    changed_files: list[str] = Field(
        default_factory=list, description="List of changed file paths"
    )
    base_branch: str = Field(default="", description="Target base branch")
    head_branch: str = Field(default="", description="Source head branch")
    summary: str = Field(default="", description="Auto-generated summary of the PR")


# ─── Pipeline / Actions models ──────────────────────────────────────────────


class PipelineStatusResponse(BaseModel):
    """Schema for pipeline status response."""

    run_id: int = Field(..., description="Workflow run ID")
    run_number: int = Field(
        default=0, description="Run number within the workflow (index_in_repo)"
    )
    status: str = Field(
        ...,
        description="Run status: success, failure, running, waiting, cancelled, skipped",
    )
    conclusion: str = Field(
        default="",
        description="Run conclusion: success, failure, neutral, cancelled, timed_out, or empty if still running",
    )
    name: str = Field(default="", description="Workflow name")
    display_title: str = Field(
        default="", description="Human-readable title for the run"
    )
    event: str = Field(
        default="", description="Trigger event: push, pull_request, schedule, etc."
    )
    branch: str = Field(default="", description="Branch the run was triggered on")
    commit_sha: str = Field(default="", description="Commit SHA")
    html_url: str = Field(default="", description="URL to view the run in the web UI")
    started_at: str = Field(
        default="", description="ISO 8601 timestamp when the run started"
    )
    updated_at: str = Field(default="", description="ISO 8601 timestamp of last update")


class PipelineJob(BaseModel):
    """Schema for a single job in a pipeline run."""

    job_id: int = Field(..., description="Job/Task ID")
    name: str = Field(default="", description="Job name")
    status: str = Field(default="", description="Job status")
    conclusion: str = Field(default="", description="Job conclusion")
    started_at: str = Field(
        default="", description="ISO 8601 timestamp when the job started"
    )
    url: str = Field(default="", description="URL to view the job in the web UI")


class PipelineOutputResponse(BaseModel):
    """Schema for pipeline output/logs response."""

    run_id: int = Field(..., description="Workflow run ID")
    status: str = Field(..., description="Run status")
    conclusion: str = Field(default="", description="Run conclusion")
    name: str = Field(default="", description="Workflow name")
    jobs: list[PipelineJob] = Field(
        default_factory=list, description="List of jobs in this run"
    )
    logs: str = Field(
        default="",
        description="Combined log output from all jobs, or note if logs are unavailable",
    )


async def _gitea_request(method: str, url: str, **kwargs) -> dict | str:
    """Make a request to the Gitea API with error handling.

    Returns parsed JSON for JSON endpoints, or the raw text for
    text endpoints (e.g. ``/pulls/{n}.diff``).
    """
    settings.require_gitea_config()

    kwargs.setdefault("headers", settings.gitea_headers)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(method, url, **kwargs)
            response.raise_for_status()
            try:
                return response.json()
            except ValueError:
                # Text response (e.g. diff/patch endpoints)
                return response.text
    except httpx.HTTPStatusError as e:
        error_body = e.response.text[:500]
        logger.error(
            "Gitea API request failed",
            method=method,
            url=str(url),
            status_code=e.response.status_code,
            response=error_body,
        )
        raise GiteaError(
            f"Gitea API error {e.response.status_code}: {error_body}",
            status_code=e.response.status_code,
        ) from e
    except httpx.RequestError as e:
        logger.error(
            "Gitea API request error", method=method, url=str(url), error=str(e)
        )
        raise GiteaError(f"Failed to connect to Gitea: {e}") from e


async def _gitea_response(method: str, url: str, **kwargs) -> Response:
    """Proxy a Forgejo response without changing its body or status."""
    settings.require_gitea_config()
    headers = kwargs.pop("headers", {})
    headers.setdefault("Authorization", settings.gitea_headers["Authorization"])
    kwargs["headers"] = headers

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            upstream = await client.request(method, url, **kwargs)
    except httpx.RequestError as e:
        logger.error(
            "Gitea API request error", method=method, url=str(url), error=str(e)
        )
        raise GiteaError(f"Failed to connect to Gitea: {e}") from e

    content_type = upstream.headers.get("content-type")
    response_headers = {"Content-Type": content_type} if content_type else None
    logger.info(
        "Gitea API response",
        method=method,
        url=str(url),
        status_code=upstream.status_code,
    )
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=response_headers,
    )


# ─── Repository endpoints ───────────────────────────────────────────────────


@router.post(
    "/repos", summary="Create a new repository", operation_id="GiteaCreateRepo"
)
async def create_repo(repo: RepoCreate) -> dict:
    """
    Create a new repository on Gitea.

    Creates a new repository with the specified name and settings.
    Optionally initializes it with a README file.
    """
    logger.info("Creating repository", name=repo.name, private=repo.private)

    result = await _gitea_request(
        "POST",
        f"{settings.gitea_api_url}/user/repos",
        json={
            "name": repo.name,
            "description": repo.description,
            "private": repo.private,
            "auto_init": repo.auto_init,
        },
    )

    logger.info("Repository created", name=repo.name, clone_url=result.get("clone_url"))
    return result


@router.get("/repos", summary="List repositories", operation_id="GiteaListRepos")
async def list_repos(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=30, ge=1, le=100, description="Items per page"),
) -> list:
    """List repositories accessible to the authenticated user."""
    return await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/user/repos",
        params={"page": page, "limit": limit},
    )


@router.get(
    "/repos/search",
    summary="Search repositories across the instance",
    operation_id="GiteaSearchRepos",
)
async def search_repos(
    q: str = Query(
        ..., min_length=1, description="Search term (case-insensitive substring)"
    ),
    max_results: int = Query(
        default=25,
        ge=1,
        le=100,
        description="Maximum number of matching repositories to return",
    ),
) -> RepoSearchResponse:
    """Search repositories across the whole Gitea instance.

    GiteaListRepos only returns the token holder's own repositories (and a
    single page at that). This tool walks every page of the instance-wide
    repository listing — all public repositories plus any private ones the
    token can access — and returns those whose name, owner or description
    contains the search term (case-insensitive substring match).

    Use this to locate a repository when its owner is unknown. The walk
    stops early once ``max_results`` matches are found and is capped at
    ``SEARCH_MAX_PAGES`` pages; ``truncated`` is true when the cap was hit,
    in which case the search term should be narrowed.
    """
    term = q.strip().lower()
    if not term:
        raise GiteaError("Search term must not be blank", status_code=400)

    api = settings.gitea_api_url
    page = 1
    results: list[RepoSearchResult] = []
    scanned = 0
    truncated = False
    stopped_early = False

    while len(results) < max_results:
        if page > SEARCH_MAX_PAGES:
            truncated = True
            break

        data = await _gitea_request(
            "GET",
            f"{api}/repos/search",
            params={"page": page, "limit": SEARCH_PAGE_SIZE},
        )
        # Gitea wraps search results in {"ok": true, "data": [...]};
        # tolerate a bare list as well.
        repos = data if isinstance(data, list) else data.get("data") or []
        if not isinstance(repos, list) or not repos:
            break

        for repo in repos:
            scanned += 1
            if not isinstance(repo, dict):
                continue
            owner = (repo.get("owner") or {}).get("login", "")
            name = repo.get("name", "")
            full_name = repo.get("full_name") or (f"{owner}/{name}" if owner else name)
            description = repo.get("description") or ""

            matched_in = []
            if name and term in name.lower():
                matched_in.append("name")
            if owner and term in owner.lower():
                matched_in.append("owner")
            if term in description.lower():
                matched_in.append("description")
            if not matched_in:
                continue

            results.append(
                RepoSearchResult(
                    full_name=full_name,
                    name=name,
                    owner=owner,
                    description=description,
                    html_url=repo.get("html_url", ""),
                    clone_url=repo.get("clone_url", ""),
                    private=bool(repo.get("private", False)),
                    default_branch=repo.get("default_branch", ""),
                    size=int(repo.get("size") or 0),
                    updated_at=repo.get("updated_at") or "",
                    matched_in=matched_in,
                )
            )
            if len(results) >= max_results:
                stopped_early = True
                break

        # A short page is the last one; otherwise keep walking until we
        # have enough matches or hit the page cap.
        if stopped_early or len(repos) < SEARCH_PAGE_SIZE:
            break
        page += 1

    if stopped_early:
        message = (
            f"First {len(results)} matches for '{q}' found after scanning "
            f"{scanned} repositories; further scanning stopped at max_results."
        )
    elif results:
        message = f"{len(results)} of {scanned} scanned repositories match '{q}'"
    else:
        message = f"No repositories matching '{q}' among {scanned} scanned."
    if truncated:
        message += " Walk hit the page cap — narrow the search term."

    logger.info(
        "Instance-wide repo search",
        q=q,
        scanned=scanned,
        matches=len(results),
        truncated=truncated,
    )
    return RepoSearchResponse(
        query=q,
        results=results,
        repos_scanned=scanned,
        truncated=truncated,
        message=message,
    )


@router.get(
    "/repos/{owner}/{repo}",
    summary="Get repository details",
    operation_id="GiteaGetRepo",
)
async def get_repo(owner: str, repo: str) -> dict:
    """Get details of a specific repository."""
    return await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}",
    )


# ─── File endpoints ─────────────────────────────────────────────────────────


@router.post(
    "/files", summary="Create or update a file", operation_id="GiteaCreateFile"
)
async def create_file(file: FileCreate) -> dict:
    """
    Create or update a file in a repository.

    Creates a new file (POST) or updates an existing one (PUT with SHA).
    """
    logger.info(
        "Creating/updating file",
        owner=file.owner,
        repo=file.repo,
        path=file.path,
        branch=file.branch or "default",
    )

    # Determine branch — fetch repo default if not provided
    branch = file.branch
    if not branch:
        try:
            repo_info = await _gitea_request(
                "GET",
                f"{settings.gitea_api_url}/repos/{file.owner}/{file.repo}",
            )
            branch = repo_info.get("default_branch", "main")
            logger.info(
                "Using repo default branch",
                owner=file.owner,
                repo=file.repo,
                branch=branch,
            )
        except GiteaError:
            branch = "main"  # fallback

    # Check if file exists
    file_exists = False
    file_sha = None
    try:
        existing = await _gitea_request(
            "GET",
            f"{settings.gitea_api_url}/repos/{file.owner}/{file.repo}/contents/{file.path}",
            params={"ref": branch},
        )
        # Handle directory response (API returns a list for directories)
        if isinstance(existing, list):
            logger.info(
                "Path is a directory, treating file as new",
                owner=file.owner,
                repo=file.repo,
                path=file.path,
            )
            file_exists = False
        else:
            file_exists = True
            file_sha = existing["sha"]
    except GiteaError as e:
        if e.status_code != 404:
            raise

    encoded_content = base64.b64encode(file.content.encode()).decode()
    payload = {
        "content": encoded_content,
        "message": file.message,
        "branch": branch,
    }

    if file_exists:
        # Update existing file — PUT with SHA
        payload["sha"] = file_sha
        method = "PUT"
        logger.info(
            "Updating existing file",
            owner=file.owner,
            repo=file.repo,
            path=file.path,
            sha=file_sha[:12],
        )
    else:
        # Create new file — POST without SHA
        method = "POST"
        logger.info(
            "Creating new file",
            owner=file.owner,
            repo=file.repo,
            path=file.path,
        )

    result = await _gitea_request(
        method,
        f"{settings.gitea_api_url}/repos/{file.owner}/{file.repo}/contents/{file.path}",
        json=payload,
    )

    logger.info("File written", owner=file.owner, repo=file.repo, path=file.path)
    return result


# NOTE: registered BEFORE GiteaGetFile, whose `{path:path}` catch-all would
# otherwise swallow the fixed `ls` segment (Starlette matches in registration
# order). The fixed segment comes right after `/files` so the two routes are
# unambiguous — a file literally named `ls` is still fetchable via GiteaGetFile.
@router.get(
    "/files/ls/{owner}/{repo}/{path:path}",
    summary="List files in directory",
    operation_id="GiteaListFiles",
)
async def list_files(
    owner: str,
    repo: str,
    path: str = "",
    branch: str = Query(default="", description="Branch name"),
    filter: str = Query(
        default="", description="Glob pattern to filter by (e.g. '*.py', 'README*')"
    ),
) -> list[FileListResponse]:
    """
    List files and directories at the given path.

    Supports an optional glob filter to narrow results.
    """
    params = {"ref": branch} if branch else {}

    entries = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/contents/{path}",
        params=params,
    )

    # Apply filter if provided
    if filter:
        entries = [e for e in entries if fnmatch.fnmatch(e.get("name", ""), filter)]

    return [
        FileListResponse(
            name=e.get("name", ""),
            path=e.get("path", ""),
            type=e.get("type", "file"),
            size=e.get("size", 0),
            download_url=e.get("download_url", ""),
        )
        for e in entries
    ]


@router.get(
    "/files/{owner}/{repo}/{path:path}",
    summary="Get file contents",
    operation_id="GiteaGetFile",
)
async def get_file(
    owner: str,
    repo: str,
    path: str,
    branch: str = Query(default="", description="Branch name"),
) -> str:
    """
    Get the contents of a file from a repository.

    Returns the decoded file content as a string.
    If the path is a directory, returns a formatted listing of its contents.
    """
    params = {"ref": branch} if branch else {}

    response = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/contents/{path}",
        params=params,
    )

    # Handle directory listing (API returns a list for directories)
    if isinstance(response, list):
        logger.info(
            "Path is a directory, returning listing",
            owner=owner,
            repo=repo,
            path=path,
            entries=len(response),
        )
        lines = [f"Directory listing for `{path}` ({len(response)} entries):\n"]
        for entry in response:
            name = entry.get("name", "unknown")
            entry_type = "📁" if entry.get("type") == "dir" else "📄"
            lines.append(f"  {entry_type} {name}")
        return "\n".join(lines)

    # Decode the base64 content (single file)
    content = response.get("content", "")
    encoding = response.get("encoding", "base64")

    if encoding == "base64":
        return base64.b64decode(content).decode("utf-8")
    return content


# ─── Issue endpoints ────────────────────────────────────────────────────────


@router.post("/issues", summary="Create an issue", operation_id="GiteaCreateIssue")
async def create_issue(issue: IssueCreate) -> dict:
    """Create a new issue in a repository."""
    logger.info("Creating issue", owner=issue.owner, repo=issue.repo, title=issue.title)

    result = await _gitea_request(
        "POST",
        f"{settings.gitea_api_url}/repos/{issue.owner}/{issue.repo}/issues",
        json={
            "title": issue.title,
            "body": issue.body,
            "labels": issue.labels,
        },
    )

    logger.info(
        "Issue created", owner=issue.owner, repo=issue.repo, index=result.get("number")
    )
    return result


@router.get(
    "/issues/{owner}/{repo}", summary="List issues", operation_id="GiteaListIssues"
)
async def list_issues(
    owner: str,
    repo: str,
    state: str = Query(default="open", description="Issue state: open, closed, or all"),
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=30, ge=1, le=100, description="Items per page"),
) -> list:
    """List issues in a repository."""
    return await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/issues",
        params={"state": state, "page": page, "limit": limit},
    )


@router.patch(
    "/issues/{owner}/{repo}/{index}",
    summary="Update an issue",
    operation_id="GiteaUpdateIssue",
)
async def update_issue(owner: str, repo: str, index: int, update: IssueUpdate) -> dict:
    """
    Update an issue's title and/or description.

    Only the fields provided in the request body will be updated.
    Omitted fields remain unchanged.
    """
    logger.info("Updating issue", owner=owner, repo=repo, index=index)

    payload = {}
    if update.title is not None:
        payload["title"] = update.title
    if update.body is not None:
        payload["body"] = update.body

    result = await _gitea_request(
        "PATCH",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/issues/{index}",
        json=payload,
    )

    logger.info("Issue updated", owner=owner, repo=repo, index=index)
    return result


# ─── Pull request endpoints ─────────────────────────────────────────────────


@router.post("/pulls", summary="Create a pull request", operation_id="GiteaCreatePR")
async def create_pr(pr: PRCreate) -> dict:
    """
    Create a new pull request.

    Creates a PR from the head branch to the base branch.
    """
    logger.info(
        "Creating PR",
        owner=pr.owner,
        repo=pr.repo,
        head=pr.head,
        base=pr.base,
        title=pr.title,
    )

    result = await _gitea_request(
        "POST",
        f"{settings.gitea_api_url}/repos/{pr.owner}/{pr.repo}/pulls",
        json={
            "title": pr.title,
            "body": pr.body,
            "head": pr.head,
            "base": pr.base,
        },
    )

    logger.info(
        "PR created",
        owner=pr.owner,
        repo=pr.repo,
        index=result.get("number"),
        url=result.get("html_url"),
    )
    return result


@router.get(
    "/pulls/{owner}/{repo}", summary="List pull requests", operation_id="GiteaListPRs"
)
async def list_prs(
    owner: str,
    repo: str,
    state: str = Query(default="open", description="PR state: open, closed, or all"),
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=30, ge=1, le=100, description="Items per page"),
) -> list:
    """List pull requests in a repository."""
    return await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls",
        params={"state": state, "page": page, "limit": limit},
    )


@router.patch(
    "/pulls/{owner}/{repo}/{index}",
    summary="Update a pull request",
    operation_id="GiteaUpdatePR",
)
async def update_pr(owner: str, repo: str, index: int, update: PRUpdate) -> dict:
    """
    Update a pull request's title and/or description.

    Only the fields provided in the request body will be updated.
    Omitted fields remain unchanged.
    """
    logger.info("Updating PR", owner=owner, repo=repo, index=index)

    payload = {}
    if update.title is not None:
        payload["title"] = update.title
    if update.body is not None:
        payload["body"] = update.body

    result = await _gitea_request(
        "PATCH",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}",
        json=payload,
    )

    logger.info("PR updated", owner=owner, repo=repo, index=index)
    return result


# ─── Comment endpoints ──────────────────────────────────────────────────────


@router.post(
    "/issues/{owner}/{repo}/{index}/comments",
    summary="Post a comment on an issue or PR",
    operation_id="GiteaPostComment",
)
async def post_comment(
    owner: str, repo: str, index: int, comment: CommentCreate
) -> dict:
    """
    Post a comment on an issue or pull request.

    Works for both issues and PRs — they share the same comments endpoint in Gitea.
    """
    logger.info("Posting comment", owner=owner, repo=repo, index=index)

    result = await _gitea_request(
        "POST",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/issues/{index}/comments",
        json={"body": comment.body},
    )

    logger.info("Comment posted", owner=owner, repo=repo, index=index)
    return result


@router.get(
    "/issues/{owner}/{repo}/{index}/comments",
    summary="List comments on an issue or PR",
    operation_id="GiteaListComments",
)
async def list_comments(
    owner: str,
    repo: str,
    index: int,
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=30, ge=1, le=100, description="Items per page"),
) -> list:
    """List comments on an issue or pull request."""
    return await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/issues/{index}/comments",
        params={"page": page, "limit": limit},
    )


# ─── PR detail endpoints ────────────────────────────────────────────────────


@router.get(
    "/pulls/{owner}/{repo}/{index}/diff",
    summary="Get PR diff",
    operation_id="GiteaGetPRDiff",
)
async def get_pr_diff(
    owner: str,
    repo: str,
    index: int,
    style: str = Query(
        default="unified", description="Diff style: unified (diff) or patch"
    ),
) -> str:
    """
    Get the full unified diff for a pull request.

    Returns the raw diff text showing all changes in the PR.
    """
    logger.info("Getting PR diff", owner=owner, repo=repo, pr_index=index)

    # Current Gitea/Forgejo only expose /pulls/{index}.{diff|patch} —
    # the old /pulls/{index}/diff route was removed.
    extension = "patch" if style == "patch" else "diff"
    response = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}.{extension}",
    )

    # The diff endpoint returns text, not JSON
    if isinstance(response, str):
        return PlainTextResponse(response)
    # If it came back as a dict (some Gitea versions), try to extract
    if isinstance(response, dict):
        return PlainTextResponse(
            response.get("content", response.get("diff", str(response)))
        )
    return PlainTextResponse(str(response))


@router.get(
    "/pulls/{owner}/{repo}/{index}/files",
    summary="Get PR changed files",
    operation_id="GiteaGetPRFiles",
)
async def get_pr_files(
    owner: str,
    repo: str,
    index: int,
) -> list[PRFileChange]:
    """
    Get the list of files changed in a pull request.

    Returns file-level change summaries (additions, deletions, status).
    """
    logger.info("Getting PR files", owner=owner, repo=repo, pr_index=index)

    files_data = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}/files",
    )

    return [
        PRFileChange(
            filename=f.get("filename", ""),
            status=f.get("status", ""),
            additions=f.get("additions", 0),
            deletions=f.get("deletions", 0),
            changes=f.get("changes", 0),
            binary=f.get("binary", False),
            patch=f.get("patch", ""),
        )
        for f in files_data
    ]


@router.get(
    "/pulls/{owner}/{repo}/{index}/comments",
    summary="List PR review comments",
    operation_id="GiteaListPRComments",
)
async def list_pr_comments(owner: str, repo: str, index: int) -> list:
    """
    List review comments on a pull request.

    Returns inline code comments (distinct from general issue comments).
    On current Gitea/Forgejo, comments are grouped per review, so this
    fetches the review list and then each review's comments.
    """
    logger.info("Listing PR review comments", owner=owner, repo=repo, pr_index=index)
    api = f"{settings.gitea_api_url}/repos/{owner}/{repo}"

    # Current Gitea (>= 1.24) / Forgejo: comments live under /pulls/{n}/reviews/{id}/comments
    try:
        reviews = await _gitea_request("GET", f"{api}/pulls/{index}/reviews")
    except GiteaError as e:
        if e.status_code != 404:
            raise
        # Very old Gitea: fall through to the legacy flat endpoint below
        reviews = None

    if isinstance(reviews, list):
        comments = []
        for review in reviews[:50]:
            review_id = review.get("id")
            if not review_id:
                continue
            try:
                review_comments = await _gitea_request(
                    "GET", f"{api}/pulls/{index}/reviews/{review_id}/comments"
                )
            except GiteaError as e:
                if e.status_code == 404:
                    continue
                raise
            if isinstance(review_comments, list):
                comments.extend(review_comments)
        comments.sort(key=lambda c: c.get("id", 0))
        logger.info(
            "PR review comments fetched",
            owner=owner,
            repo=repo,
            pr_index=index,
            reviews=len(reviews),
            comments=len(comments),
        )
        return comments

    # Legacy Gitea (<= 1.23) fallback: flat comments endpoint
    return await _gitea_request("GET", f"{api}/pulls/{index}/comments")


@router.delete(
    "/issues/{owner}/{repo}/{index}/comments/{comment_id}",
    summary="Delete a comment",
    operation_id="GiteaDeleteComment",
)
async def delete_comment(
    owner: str,
    repo: str,
    index: int,
    comment_id: int,
) -> dict:
    """
    Delete a comment on an issue or pull request.

    Use this to clean up outdated or incorrect comments.
    """
    logger.info(
        "Deleting comment", owner=owner, repo=repo, index=index, comment_id=comment_id
    )

    await _gitea_request(
        "DELETE",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/issues/comments/{comment_id}",
    )

    logger.info("Comment deleted", owner=owner, repo=repo, comment_id=comment_id)
    return {"status": "deleted", "comment_id": comment_id}


@router.post(
    "/pulls/{owner}/{repo}/{index}/reviews",
    summary="Submit a PR review",
    operation_id="GiteaSubmitPRReview",
)
async def submit_pr_review(
    owner: str,
    repo: str,
    index: int,
    review: ReviewCreate,
) -> dict:
    """
    Submit a review on a pull request.

    Review types: `approved`, `changes_requested`, or `comment`.
    """
    logger.info(
        "Submitting PR review",
        owner=owner,
        repo=repo,
        pr_index=index,
        review_type=review.type,
    )

    # Gitea >= 1.24 / Forgejo use `event` with uppercase values (APPROVED,
    # REQUEST_CHANGES, COMMENT); older Gitea (<= 1.23) used `type` with
    # lowercase values. Send both: each generation reads its own field and
    # ignores the other. (Sending only `type` on current versions silently
    # creates a PENDING review that is never posted.)
    event, legacy_type = _REVIEW_EVENT_MAP.get(review.type, (None, None))
    if event is None:
        raise GiteaError(
            f"Invalid review type '{review.type}'. "
            "Use 'approved', 'changes_requested', or 'comment'.",
            status_code=400,
        )
    if review.type == "changes_requested" and not review.body.strip():
        raise GiteaError(
            "A review body is required when requesting changes.",
            status_code=400,
        )

    payload = {
        "event": event,
        "type": legacy_type,
        "body": review.body,
    }
    if review.commit_id:
        payload["commit_id"] = review.commit_id

    result = await _gitea_request(
        "POST",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}/reviews",
        json=payload,
    )

    logger.info("PR review submitted", owner=owner, repo=repo, pr_index=index)
    return result


@router.post(
    "/pulls/{owner}/{repo}/{index}/summary",
    summary="Get PR summary",
    operation_id="GiteaGetPRSummary",
)
async def get_pr_summary(
    owner: str,
    repo: str,
    index: int,
) -> PRSummaryResponse:
    """
    Get a structured summary of a pull request.

    Combines PR metadata with file change statistics to produce
    a concise overview. Useful for quick triage before deep review.
    """
    logger.info("Getting PR summary", owner=owner, repo=repo, pr_index=index)

    # Fetch PR details
    pr_data = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}",
    )

    # Fetch changed files
    files_data = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}/files",
    )

    # Calculate stats
    total_additions = sum(f.get("additions", 0) for f in files_data)
    total_deletions = sum(f.get("deletions", 0) for f in files_data)
    changed_files = [f.get("filename", "") for f in files_data]

    # Build auto-summary
    base_branch = pr_data.get("base", {}).get("ref", "")
    head_branch = pr_data.get("head", {}).get("ref", "")
    pr_title = pr_data.get("title", "")
    pr_body = pr_data.get("body", "")
    pr_state = pr_data.get("state", "")

    # Generate a concise summary from available data
    summary_parts = []
    summary_parts.append(f"**PR #{index}: {pr_title}**")
    summary_parts.append(f"State: {pr_state} | {head_branch} → {base_branch}")
    summary_parts.append(
        f"Changes: {len(files_data)} files, +{total_additions} -{total_deletions} lines"
    )
    if pr_body:
        # Truncate body for summary
        body_preview = pr_body[:200]
        if len(pr_body) > 200:
            body_preview += "..."
        summary_parts.append(f"Description: {body_preview}")

    summary = "\n".join(summary_parts)

    return PRSummaryResponse(
        pr_number=pr_data.get("number", index),
        title=pr_title,
        state=pr_state,
        body=pr_body,
        files_changed=len(files_data),
        total_additions=total_additions,
        total_deletions=total_deletions,
        changed_files=changed_files,
        base_branch=base_branch,
        head_branch=head_branch,
        summary=summary,
    )


# ─── Health check ───────────────────────────────────────────────────────────


@router.get("/health", summary="Check Gitea connection", operation_id="GiteaHealth")
async def gitea_health() -> dict:
    """Check if Gitea is configured and accessible."""
    if not settings.is_gitea_configured():
        return {"status": "error", "message": "Gitea is not configured"}

    try:
        # GET /user is the Gitea "get the authenticated user" endpoint;
        # there is no /user/info (it 404s on every Gitea version).
        response = await _gitea_request("GET", f"{settings.gitea_api_url}/user")
        return {
            "status": "ok",
            "username": response.get("login", "unknown"),
            "instance": settings.GITEA_INSTANCE_URL,
        }
    except GiteaError as e:
        return {"status": "error", "message": str(e)}


@router.get("/token", summary="Get Gitea API token", operation_id="GiteaGetToken")
async def get_token() -> dict:
    """
    Get the configured Gitea API token.

    This endpoint is **disabled by default** for security reasons.
    Enable it by setting the `EXPOSE_GITEA_TOKEN=true` environment variable.

    Primarily useful for agents that need the token to perform
    git operations (e.g., cloning repos, committing changes).

    Returns 403 if the endpoint is not explicitly enabled.
    """
    if not settings.is_gitea_configured():
        raise HTTPException(
            status_code=403,
            detail="Gitea is not configured. Set GITEA_TOKEN and GITEA_INSTANCE_URL environment variables.",
        )

    if not settings.EXPOSE_GITEA_TOKEN:
        raise HTTPException(
            status_code=403,
            detail="Token endpoint is disabled. Set EXPOSE_GITEA_TOKEN=true to enable it.",
        )

    logger.info("Gitea token retrieved via API")
    return {
        "token": settings.GITEA_TOKEN,
        "instance": settings.GITEA_INSTANCE_URL,
    }


# ─── Pipeline / Actions endpoints ───────────────────────────────────────────
# These use the Gitea/Forgejo Actions API. Note: Forgejo's Actions API differs
# from GitHub Actions. The endpoints /actions/runs/{id}/jobs and job log
# endpoints may not be available on all Forgejo versions. We fall back to
# /actions/tasks?run_id={id} for job listing when /jobs is unavailable.


@router.get(
    "/pulls/{owner}/{repo}/{index}/pipeline",
    summary="Get pipeline status for a PR",
    operation_id="GiteaGetPRPipeline",
)
async def get_pr_pipeline(
    owner: str,
    repo: str,
    index: int,
) -> PipelineStatusResponse:
    """
    Get the latest pipeline (workflow run) status for a pull request.

    Fetches the most recent workflow run triggered by this PR and returns
    its status. An agent can use this after getting PR details to check
    whether CI has passed.

    Returns the latest run's status, which can be:
    - `success`: Pipeline passed
    - `failure`: Pipeline failed
    - `running`: Pipeline is still in progress
    - `waiting`: Pipeline is waiting for a runner
    - `cancelled`: Pipeline was cancelled
    - `skipped`: Pipeline was skipped
    """
    logger.info("Getting PR pipeline status", owner=owner, repo=repo, pr_index=index)

    # Get PR details to find the head branch
    pr_data = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/pulls/{index}",
    )

    head_branch = pr_data.get("head", {}).get("ref", "")
    if not head_branch:
        raise GiteaError(
            f"Could not determine head branch for PR #{index}", status_code=404
        )

    logger.info("Looking up pipeline for branch", branch=head_branch)

    # List workflow runs, filtered by the PR's head branch and pull_request event.
    # Gitea filters by `branch`, Forgejo by `ref` — send both so the branch
    # filter works on either flavor (each server ignores the unknown one).
    # Note: Gitea/Forgejo returns runs sorted by ID ascending (oldest first) by default.
    # We fetch all matching runs and select the latest one (highest ID).
    runs_data = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/actions/runs",
        params={
            "branch": head_branch,
            "ref": head_branch,
            "event": "pull_request",
        },
    )

    # The API returns {"workflow_runs": [...], "total_count": N}
    runs = (
        runs_data if isinstance(runs_data, list) else runs_data.get("workflow_runs", [])
    )

    if not runs:
        return PipelineStatusResponse(
            run_id=0,
            run_number=0,
            status="pending",
            conclusion="",
            name="",
            display_title=f"No pipeline runs found for PR #{index}",
            event="",
            branch=head_branch,
            commit_sha="",
            html_url="",
            started_at="",
            updated_at="",
        )

    # Select the most recent run (highest ID), since the API returns ascending order
    run = max(runs, key=lambda r: r.get("id", 0))

    # Map fields — Gitea and Forgejo use different field names for workflow
    # runs (Gitea: display_title/head_branch/head_sha/started_at/updated_at;
    # Forgejo: title/prettyref/commit_sha/started/updated).
    display_title = run.get("display_title") or run.get("title") or ""
    return PipelineStatusResponse(
        run_id=run.get("id", 0),
        run_number=run.get("index_in_repo") or run.get("run_number", 0),
        status=run.get("status", "unknown"),
        conclusion=run.get("conclusion", ""),
        name=run.get("name") or display_title,
        display_title=display_title,
        event=run.get("event", ""),
        branch=run.get("head_branch") or run.get("prettyref") or head_branch,
        commit_sha=run.get("head_sha") or run.get("commit_sha", ""),
        html_url=run.get("html_url") or run.get("url", ""),
        started_at=run.get("started_at")
        or run.get("run_started_at")
        or run.get("started", ""),
        updated_at=run.get("updated_at") or run.get("updated", ""),
    )


async def _fetch_gitea_log_text(url: str) -> str:
    """Fetch a Gitea log endpoint and return its text content.

    Handles both response shapes: plain text, and a JSON object with a
    downloadable ``url``. Log size is capped at 50 KB.
    """
    response = await _gitea_request("GET", url)
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        log_url = response.get("url", "")
        if log_url:
            async with httpx.AsyncClient(timeout=30.0) as client:
                log_content = await client.get(
                    log_url,
                    headers=settings.gitea_headers,
                )
                log_content.raise_for_status()
                return log_content.text[:50000]  # Limit log size
    return str(response)


async def _fetch_job_logs(
    api_url: str, owner: str, repo: str, run_id: int, job_id: int
) -> str | None:
    """Fetch logs for a single workflow job.

    Tries both known per-job log routes: the legacy
    ``/actions/runs/{run_id}/jobs/{job_id}/logs`` and the current
    Gitea/Forgejo route ``/actions/jobs/{job_id}/logs``.
    Returns ``None`` if neither route is available on this instance.
    """
    candidates = [
        f"{api_url}/repos/{owner}/{repo}/actions/runs/{run_id}/jobs/{job_id}/logs",
        f"{api_url}/repos/{owner}/{repo}/actions/jobs/{job_id}/logs",
    ]
    for url in candidates:
        try:
            return await _fetch_gitea_log_text(url)
        except GiteaError as e:
            if e.status_code != 404:
                raise
    return None


@router.get(
    "/actions/runs/{owner}/{repo}/{run_id}/logs",
    summary="Get pipeline output/logs",
    operation_id="GiteaGetPipelineOutput",
)
async def get_pipeline_output(
    owner: str,
    repo: str,
    run_id: int,
) -> PipelineOutputResponse:
    """
    Get the full pipeline output and logs for a workflow run.

    Fetches all jobs in the specified workflow run and retrieves their logs.
    This is useful for debugging pipeline failures — after checking the status
    with GiteaGetPRPipeline, you can fetch the detailed output.

    Returns combined logs from all jobs, along with job-level status information.

    Note: On some Forgejo versions, individual job logs are not available via API.
    In that case, job statuses and URLs are returned instead.
    """
    logger.info("Getting pipeline output", owner=owner, repo=repo, run_id=run_id)

    # Get run details
    run_data = await _gitea_request(
        "GET",
        f"{settings.gitea_api_url}/repos/{owner}/{repo}/actions/runs/{run_id}",
    )

    # Try to get jobs — first attempt the standard /jobs endpoint,
    # fall back to /actions/tasks for older Forgejo versions
    jobs_list = []
    try:
        jobs_data = await _gitea_request(
            "GET",
            f"{settings.gitea_api_url}/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
        )
        jobs_list = (
            jobs_data
            if isinstance(jobs_data, list)
            else jobs_data.get("jobs") or jobs_data.get("workflow_jobs", [])
        )
        logger.info("Fetched jobs via /jobs endpoint", count=len(jobs_list))
    except GiteaError as e:
        if e.status_code == 404:
            logger.info(
                "/jobs endpoint not available, falling back to /actions/tasks",
                run_id=run_id,
            )
            # Fall back to the tasks endpoint available on older Forgejo.
            # Note: /actions/tasks?run_id=X doesn't filter on some Forgejo versions,
            # so we fetch all tasks and filter client-side by run_number.
            run_number = run_data.get("index_in_repo") or run_data.get("run_number")
            tasks_data = await _gitea_request(
                "GET",
                f"{settings.gitea_api_url}/repos/{owner}/{repo}/actions/tasks",
            )
            all_tasks = (
                tasks_data
                if isinstance(tasks_data, list)
                else tasks_data.get("workflow_runs", [])
            )
            # Filter to only tasks for this run
            if run_number is not None:
                jobs_list = [t for t in all_tasks if t.get("run_number") == run_number]
                logger.info(
                    "Filtered tasks by run_number",
                    run_number=run_number,
                    total=all_tasks.__len__(),
                    matched=len(jobs_list),
                )
            else:
                # No run_number available, use all tasks (unlikely but safe fallback)
                jobs_list = all_tasks
                logger.warning("No run_number found, returning all tasks")
        else:
            raise

    # Build job summaries
    jobs = [
        PipelineJob(
            job_id=job.get("id", 0),
            name=job.get("name", ""),
            status=job.get("status", ""),
            conclusion=job.get("conclusion", ""),
            started_at=job.get("started_at") or job.get("run_started_at", ""),
            url=job.get("url") or job.get("html_url", ""),
        )
        for job in jobs_list
    ]

    # Fetch logs for each job
    log_sections = []
    logs_available = True

    for job in jobs_list:
        job_id = job.get("id", 0)
        job_name = job.get("name", f"job-{job_id}")
        log_sections.append(f"\n{'=' * 60}")
        log_sections.append(f"Job: {job_name} (ID: {job_id})")
        log_sections.append(f"Status: {job.get('status', 'unknown')}")
        log_sections.append(f"Conclusion: {job.get('conclusion', 'N/A')}")
        log_sections.append(f"{'=' * 60}\n")

        log_text = await _fetch_job_logs(
            settings.gitea_api_url, owner, repo, run_id, job_id
        )
        if log_text is not None:
            log_sections.append(log_text)
        else:
            # Per-job logs endpoint not available on this instance
            logs_available = False
            job_url = job.get("url") or job.get("html_url", "")
            if job_url:
                log_sections.append(
                    f"[Logs not available via API. View in browser: {job_url}]"
                )
            else:
                log_sections.append(f"[Logs not available via API for job {job_id}]")
            logger.info(
                "Logs endpoint not available for job",
                owner=owner,
                repo=repo,
                run_id=run_id,
                job_id=job_id,
            )

    combined_logs = "\n".join(log_sections)

    if not logs_available and jobs_list:
        # Last resort: current Gitea/Forgejo expose run-level logs.
        try:
            run_logs = await _fetch_gitea_log_text(
                f"{settings.gitea_api_url}/repos/{owner}/{repo}/actions/runs/{run_id}/logs"
            )
        except GiteaError as e:
            if e.status_code == 404:
                run_logs = None
            else:
                raise
        if run_logs:
            log_sections.insert(
                0,
                "\n".join(
                    [
                        "=" * 60,
                        "Run-level logs (per-job logs unavailable on this instance)",
                        "=" * 60,
                        run_logs,
                    ]
                ),
            )
            combined_logs = "\n".join(log_sections)
            logs_available = True
        else:
            combined_logs = (
                "Note: Individual job logs are not available via the API on this Gitea/Forgejo instance.\n"
                "Job statuses and URLs are provided below. Use the URLs to view logs in the web UI.\n\n"
                + combined_logs
            )

    return PipelineOutputResponse(
        run_id=run_data.get("id", run_id),
        status=run_data.get("status", "unknown"),
        conclusion=run_data.get("conclusion", ""),
        name=run_data.get("name")
        or run_data.get("title")
        or run_data.get("display_title", ""),
        jobs=jobs,
        logs=combined_logs,
    )


# ─── Release and release asset endpoints ───────────────────────────────────


def _releases_url(owner: str, repo: str) -> str:
    """Build the Forgejo releases URL without losing escaped path components."""
    return (
        f"{settings.gitea_api_url}/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/releases"
    )


def _multipart_asset_metadata(
    body: bytes, content_type: str
) -> tuple[dict[str, str], bool, str]:
    """Read only multipart metadata; the original body is forwarded intact."""
    fields: dict[str, str] = {}
    attachment_values: list[str] = []
    attachment_filenames: list[str] = []
    form_values: dict[str, list[str]] = {"name": [], "external_url": []}
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
        "latin-1", errors="replace"
    )
    message = BytesParser(policy=default).parsebytes(header + body)
    if not message.is_multipart():
        return fields, False, ""

    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        field_name = part.get_param("name", header="content-disposition")
        if not field_name:
            continue
        payload = part.get_payload(decode=True) or b""
        if field_name == "attachment":
            part_filename = part.get_filename() or ""
            value = payload.decode(
                part.get_content_charset() or "utf-8", errors="replace"
            )
            if part_filename:
                # Go's multipart FileName applies filepath.Base on Linux.
                filename = part_filename.rstrip("/").rsplit("/", 1)[-1] or "/"
                attachment_filenames.append(filename)
            else:
                # Go stores an empty multipart filename as a form value.
                attachment_values.append(value)
            continue
        if field_name in {"name", "external_url"}:
            form_values[field_name].append(
                payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            )

    # FormFile succeeds only for the first actual file part named attachment.
    has_attachment = bool(attachment_filenames)
    filename = attachment_filenames[0] if has_attachment else ""
    # Form values exclude file parts. Query values are merged by the caller
    # before these multipart values so they retain their usual precedence.
    for field_name, values in form_values.items():
        if values:
            fields[field_name] = values[0]
    for value in attachment_values:
        fields.setdefault("attachment", value)
    return fields, has_attachment, filename


def _asset_metadata(
    body: bytes, content_type: str, query: QueryParams
) -> tuple[dict[str, str], bool, str, str]:
    """Return form values and upload kind without consuming the request stream."""
    fields = {
        key: query.getlist(key)[0]
        for key in ("name", "external_url", "attachment")
        if key in query
    }
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type == "multipart/form-data":
        multipart_fields, has_attachment, filename = _multipart_asset_metadata(
            body, content_type
        )
        # Go's FormValue gives URL query values precedence over multipart
        # form values. File parts are not form values and cannot override
        # a query parameter named "attachment".
        for key, value in multipart_fields.items():
            fields.setdefault(key, value)
        return fields, has_attachment, filename, media_type
    if media_type == "application/x-www-form-urlencoded":
        try:
            parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            parsed = {}
        for field_name in ("name", "external_url", "attachment"):
            values = parsed.get(field_name)
            if values:
                # URL-encoded body values take precedence over query values.
                fields[field_name] = values[0]

    # Go server requests have a non-nil Body even when it is empty. Forgejo
    # therefore treats every non-multipart body, including URL-encoded forms,
    # as a raw attachment unless parsing above found an external-URL conflict.
    return fields, True, "", media_type


def _validate_asset_upload(
    fields: dict[str, str], has_attachment: bool, filename: str, media_type: str
) -> None:
    """Validate only the rules that need metadata; forward everything else."""
    if not has_attachment and not fields.get("external_url"):
        raise GiteaError(
            "One of 'attachment' or 'external_url' is required",
            status_code=400,
        )
    if has_attachment and fields.get("external_url"):
        raise GiteaError(
            "'attachment' and 'external_url' are mutually exclusive",
            status_code=400,
        )
    # Multipart uploads may use the filename on the attachment part as a
    # fallback. Other uploads need an explicit ``name`` form/query value.
    if (
        has_attachment
        and not fields.get("name")
        and not (media_type == "multipart/form-data" and filename)
    ):
        raise GiteaError(
            "Missing 'name' parameter for raw asset upload",
            status_code=400,
        )


_ASSET_UPLOAD_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Optional filename override",
                        },
                        "attachment": {
                            "type": "string",
                            "format": "binary",
                            "description": "File bytes to attach",
                        },
                        "external_url": {
                            "type": "string",
                            "format": "uri",
                            "description": "External asset URL; mutually exclusive with attachment",
                        },
                    },
                }
            },
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            },
            "application/x-www-form-urlencoded": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "external_url": {"type": "string", "format": "uri"},
                    },
                }
            },
        },
    }
}


@router.get(
    "/releases/{owner}/{repo}",
    summary="List repository releases",
    operation_id="GiteaListReleases",
)
async def list_releases(
    owner: str,
    repo: str,
    draft: bool | None = Query(default=None, description="Filter draft state"),
    pre_release: bool | None = Query(
        default=None, alias="pre-release", description="Filter pre-release state"
    ),
    q: str | None = Query(default=None, description="Release title/tag search"),
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=30, ge=1, le=50, description="Items per page"),
) -> Response:
    """List releases, optionally filtering drafts, pre-releases, and text."""
    params: dict[str, str | int | bool] = {"page": page, "limit": limit}
    if draft is not None:
        params["draft"] = draft
    if pre_release is not None:
        params["pre-release"] = pre_release
    if q is not None:
        params["q"] = q
    return await _gitea_response("GET", _releases_url(owner, repo), params=params)


@router.post(
    "/releases/{owner}/{repo}",
    summary="Create a repository release",
    operation_id="GiteaCreateRelease",
)
async def create_release(owner: str, repo: str, release: ReleaseCreate) -> Response:
    """Create a release from a Git tag and optional release metadata."""
    return await _gitea_response(
        "POST", _releases_url(owner, repo), json=release.model_dump()
    )


# Fixed paths must be registered before the numeric release-ID route.
@router.get(
    "/releases/{owner}/{repo}/latest",
    summary="Get the latest repository release",
    operation_id="GiteaGetLatestRelease",
)
async def get_latest_release(owner: str, repo: str) -> Response:
    """Get the newest non-draft, non-prerelease release."""
    return await _gitea_response("GET", f"{_releases_url(owner, repo)}/latest")


@router.get(
    "/releases/{owner}/{repo}/tags/{tag}",
    summary="Get a release by tag",
    operation_id="GiteaGetReleaseByTag",
)
async def get_release_by_tag(owner: str, repo: str, tag: str) -> Response:
    """Get a release by its Git tag."""
    return await _gitea_response(
        "GET", f"{_releases_url(owner, repo)}/tags/{quote(tag, safe='')}"
    )


@router.delete(
    "/releases/{owner}/{repo}/tags/{tag}",
    summary="Delete a release by tag",
    operation_id="GiteaDeleteReleaseByTag",
)
async def delete_release_by_tag(owner: str, repo: str, tag: str) -> Response:
    """Delete a release and its tag by tag name."""
    return await _gitea_response(
        "DELETE", f"{_releases_url(owner, repo)}/tags/{quote(tag, safe='')}"
    )


@router.get(
    "/releases/{owner}/{repo}/{release_id:int}",
    summary="Get a release",
    operation_id="GiteaGetRelease",
)
async def get_release(owner: str, repo: str, release_id: int) -> Response:
    """Get release details by numeric release ID."""
    return await _gitea_response("GET", f"{_releases_url(owner, repo)}/{release_id}")


@router.patch(
    "/releases/{owner}/{repo}/{release_id:int}",
    summary="Update a release",
    operation_id="GiteaUpdateRelease",
)
async def update_release(
    owner: str,
    repo: str,
    release_id: int,
    update: ReleaseUpdate,
) -> Response:
    """Update only the release fields explicitly supplied by the caller."""
    payload = update.model_dump(exclude_unset=True, exclude_none=True)
    return await _gitea_response(
        "PATCH", f"{_releases_url(owner, repo)}/{release_id}", json=payload
    )


@router.delete(
    "/releases/{owner}/{repo}/{release_id:int}",
    summary="Delete a release",
    operation_id="GiteaDeleteRelease",
)
async def delete_release(owner: str, repo: str, release_id: int) -> Response:
    """Delete a release by numeric release ID."""
    return await _gitea_response("DELETE", f"{_releases_url(owner, repo)}/{release_id}")


@router.get(
    "/releases/{owner}/{repo}/{release_id:int}/assets",
    summary="List release assets",
    operation_id="GiteaListReleaseAssets",
)
async def list_release_assets(owner: str, repo: str, release_id: int) -> Response:
    """List all files and external links attached to a release."""
    return await _gitea_response(
        "GET", f"{_releases_url(owner, repo)}/{release_id}/assets"
    )


@router.get(
    "/releases/{owner}/{repo}/{release_id:int}/assets/{asset_id:int}",
    summary="Get a release asset",
    operation_id="GiteaGetReleaseAsset",
)
async def get_release_asset(
    owner: str, repo: str, release_id: int, asset_id: int
) -> Response:
    """Get one release asset's metadata."""
    return await _gitea_response(
        "GET",
        f"{_releases_url(owner, repo)}/{release_id}/assets/{asset_id}",
    )


@router.post(
    "/releases/{owner}/{repo}/{release_id:int}/assets",
    summary="Upload a release asset",
    operation_id="GiteaCreateReleaseAsset",
    openapi_extra=_ASSET_UPLOAD_OPENAPI,
)
async def create_release_asset(
    owner: str,
    repo: str,
    release_id: int,
    request: Request,
    name: str | None = Query(
        default=None, description="Filename override, required for raw binary uploads"
    ),
    external_url: str | None = Query(
        default=None, description="External asset URL for a raw request"
    ),
) -> Response:
    """Upload an asset while preserving Forgejo's multipart/raw-body contract.

    Multipart requests use an ``attachment`` file part and optional ``name``
    and ``external_url`` fields. Raw ``application/octet-stream`` requests use
    the request body as the file and the ``name`` query parameter as its
    filename. ``external_url`` may instead be supplied as a form/query value.
    The original body and content type are sent upstream unchanged.
    """
    body = await request.body()
    content_type = request.headers.get("content-type", "")
    fields, has_attachment, filename, media_type = _asset_metadata(
        body, content_type, request.query_params
    )
    _validate_asset_upload(fields, has_attachment, filename, media_type)

    headers = {"Content-Type": content_type} if content_type else {}
    upstream_url = f"{_releases_url(owner, repo)}/{release_id}/assets"
    if request.url.query:
        upstream_url += f"?{request.url.query}"
    return await _gitea_response("POST", upstream_url, content=body, headers=headers)


@router.patch(
    "/releases/{owner}/{repo}/{release_id:int}/assets/{asset_id:int}",
    summary="Update a release asset",
    operation_id="GiteaUpdateReleaseAsset",
)
async def update_release_asset(
    owner: str,
    repo: str,
    release_id: int,
    asset_id: int,
    update: AssetUpdate,
) -> Response:
    """Rename an asset or update an external asset's download URL."""
    payload = update.model_dump(exclude_unset=True, exclude_none=True)
    return await _gitea_response(
        "PATCH",
        f"{_releases_url(owner, repo)}/{release_id}/assets/{asset_id}",
        json=payload,
    )


@router.delete(
    "/releases/{owner}/{repo}/{release_id:int}/assets/{asset_id:int}",
    summary="Delete a release asset",
    operation_id="GiteaDeleteReleaseAsset",
)
async def delete_release_asset(
    owner: str, repo: str, release_id: int, asset_id: int
) -> Response:
    """Delete one asset from a release."""
    return await _gitea_response(
        "DELETE",
        f"{_releases_url(owner, repo)}/{release_id}/assets/{asset_id}",
    )
