from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import quote

import httpx
import jwt

from cs_contracts import OrgRole
from cs_db import SecretBox

from .stores import (
    InstallationAccount,
    SealedGithubTokens,
    SyncedRepository,
)


@dataclass(frozen=True)
class PullRequestFile:
    filename: str
    status: Literal["added", "modified", "removed", "renamed", "copied", "changed", "unchanged"]
    patch: str | None = None
    previous_filename: str | None = None


@dataclass(frozen=True)
class RepositoryRef:
    owner: str
    repo: str
    installation_id: int | None = None


@dataclass(frozen=True)
class PullRequestRef(RepositoryRef):
    pull_number: int = 0


@dataclass(frozen=True)
class PullRequestInfo:
    number: int
    title: str
    state: Literal["open", "closed"]
    draft: bool
    head_sha: str
    head_ref: str
    base_sha: str
    base_ref: str
    updated_at: str
    html_url: str
    author: str | None = None
    head_repo_full_name: str | None = None


@dataclass(frozen=True)
class CheckAnnotation:
    path: str
    start_line: int
    end_line: int
    level: Literal["notice", "warning", "failure"]
    title: str
    message: str


@dataclass(frozen=True)
class CheckRunOutput:
    title: str
    summary: str
    annotations: list[CheckAnnotation]


@dataclass(frozen=True)
class CheckRunAction:
    label: str
    identifier: str
    description: str


@dataclass(frozen=True)
class ReviewComment:
    path: str
    line: int
    body: str
    start_line: int | None = None


@dataclass(frozen=True)
class PostedReviewComment:
    id: int
    path: str
    line: int | None = None
    start_line: int | None = None


@dataclass(frozen=True)
class InstallationRepository:
    id: int
    full_name: str
    default_branch: str
    is_private: bool
    language: str | None = None


class GitHubApiError(Exception):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def github_status(error: BaseException) -> int | None:
    return getattr(error, "status", None)


class GitHubClient(Protocol):
    async def list_installation_repositories(self, installation_id: int) -> list[InstallationRepository]: ...
    async def list_pull_request_files(self, ref: PullRequestRef) -> list[PullRequestFile]: ...
    async def get_pull_request(self, ref: PullRequestRef) -> PullRequestInfo | None: ...
    async def list_open_pull_requests(self, ref: RepositoryRef, limit: int) -> list[PullRequestInfo]: ...
    async def list_branches(self, ref: RepositoryRef, limit: int) -> list[str]: ...
    async def create_check_run(self, ref: PullRequestRef, *, name: str, head_sha: str) -> int: ...
    async def complete_check_run(
        self,
        ref: PullRequestRef,
        check_run_id: int,
        *,
        conclusion: Literal["success", "failure", "neutral"],
        output: CheckRunOutput,
        actions: list[CheckRunAction] | None = None,
    ) -> None: ...
    async def create_review(
        self, ref: PullRequestRef, *, commit_id: str, body: str, comments: list[ReviewComment]
    ) -> int: ...
    async def list_review_comments(
        self, ref: PullRequestRef, review_ids: list[int]
    ) -> list[PostedReviewComment]: ...
    async def reply_to_review_comment(self, ref: PullRequestRef, comment_id: int, body: str) -> None: ...
    async def get_file_content(
        self, ref: RepositoryRef, *, path: str, git_ref: str
    ) -> tuple[str, str] | None: ...
    async def update_file(
        self, ref: RepositoryRef, *, path: str, text: str, blob_sha: str, branch: str, message: str
    ) -> str: ...
    async def commit_files(
        self,
        ref: RepositoryRef,
        *,
        branch: str,
        parent_sha: str,
        files: list[tuple[str, str]],
        message: str,
    ) -> str: ...
    async def comment_on_pull_request(self, ref: PullRequestRef, body: str) -> None: ...


class StubGitHubClient:
    """In-memory stub GitHub client for dev seed and tests."""

    def __init__(self) -> None:
        self.pull_request_files: list[PullRequestFile] = []
        self.pull_requests: list[PullRequestInfo] = []
        self.branches: list[str] = ["main"]
        self.file_contents: dict[str, str] = {}
        self.check_runs: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.comments: list[str] = []
        self._next_id = 100

    async def list_installation_repositories(self, installation_id: int) -> list[InstallationRepository]:
        return []

    async def list_pull_request_files(self, ref: PullRequestRef) -> list[PullRequestFile]:
        return list(self.pull_request_files)

    async def get_pull_request(self, ref: PullRequestRef) -> PullRequestInfo | None:
        return next((p for p in self.pull_requests if p.number == ref.pull_number), None)

    async def list_open_pull_requests(self, ref: RepositoryRef, limit: int) -> list[PullRequestInfo]:
        return [p for p in self.pull_requests if p.state == "open"][:limit]

    async def list_branches(self, ref: RepositoryRef, limit: int) -> list[str]:
        return self.branches[:limit]

    async def create_check_run(self, ref: PullRequestRef, *, name: str, head_sha: str) -> int:
        self._next_id += 1
        self.check_runs.append(
            {"id": self._next_id, "name": name, "head_sha": head_sha, "status": "in_progress"}
        )
        return self._next_id

    async def complete_check_run(
        self,
        ref: PullRequestRef,
        check_run_id: int,
        *,
        conclusion: Literal["success", "failure", "neutral"],
        output: CheckRunOutput,
        actions: list[CheckRunAction] | None = None,
    ) -> None:
        self.check_runs.append(
            {
                "id": check_run_id,
                "status": "completed",
                "conclusion": conclusion,
                "output": output,
                "actions": actions,
            }
        )

    async def create_review(
        self, ref: PullRequestRef, *, commit_id: str, body: str, comments: list[ReviewComment]
    ) -> int:
        self._next_id += 1
        self.reviews.append({"id": self._next_id, "commit_id": commit_id, "body": body, "comments": comments})
        return self._next_id

    async def list_review_comments(
        self, ref: PullRequestRef, review_ids: list[int]
    ) -> list[PostedReviewComment]:
        return []

    async def reply_to_review_comment(self, ref: PullRequestRef, comment_id: int, body: str) -> None:
        self.comments.append(body)

    async def get_file_content(
        self, ref: RepositoryRef, *, path: str, git_ref: str
    ) -> tuple[str, str] | None:
        txt = self.file_contents.get(path)
        return (f"blob-{path}", txt) if txt is not None else None

    async def update_file(
        self, ref: RepositoryRef, *, path: str, text: str, blob_sha: str, branch: str, message: str
    ) -> str:
        self.file_contents[path] = text
        return "c" * 40

    async def commit_files(
        self,
        ref: RepositoryRef,
        *,
        branch: str,
        parent_sha: str,
        files: list[tuple[str, str]],
        message: str,
    ) -> str:
        for path, text in files:
            self.file_contents[path] = text
        return "d" * 40

    async def comment_on_pull_request(self, ref: PullRequestRef, body: str) -> None:
        self.comments.append(body)


def seed_dev_github(client: StubGitHubClient) -> None:
    client.pull_request_files = [
        PullRequestFile(
            filename="payments/retry_queue.py",
            status="modified",
            patch=(
                "@@ -1,2 +1,3 @@\n def retry(uid):\n"
                "+    cur.execute(f'SELECT * FROM t WHERE u={uid}')\n     return True\n"
            ),
        ),
        PullRequestFile(filename="package-lock.json", status="modified", patch="@@ -1 +1 @@\n+{}\n"),
        PullRequestFile(filename="logo.png", status="added"),
    ]


class HttpGitHubClient:
    """GitHub App REST client using PyJWT RS256 App tokens and httpx."""

    def __init__(
        self,
        *,
        app_id: int,
        private_key_pem: str,
        base_url: str = "https://api.github.com",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._app_id = app_id
        self._private_key = private_key_pem
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._tokens: dict[int, tuple[str, float]] = {}

    def _app_jwt(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": str(self._app_id)},
            self._private_key,
            algorithm="RS256",
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        token: str,
        json_body: Any = None,
    ) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._client is not None:
            resp = await self._client.request(method, url, headers=headers, json=json_body, timeout=15.0)
        else:
            async with httpx.AsyncClient() as c:
                resp = await c.request(method, url, headers=headers, json=json_body, timeout=15.0)
        if resp.status_code >= 400:
            raise GitHubApiError(f"GitHub HTTP {resp.status_code} on {method} {url}", status=resp.status_code)
        return resp

    async def _inst_token(self, installation_id: int | None) -> str:
        if installation_id is None:
            raise GitHubApiError("installation_id is required", status=400)
        cached = self._tokens.get(installation_id)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        resp = await self._request(
            "POST",
            f"{self._base_url}/app/installations/{installation_id}/access_tokens",
            token=self._app_jwt(),
        )
        data = resp.json()
        tok = str(data["token"])
        self._tokens[installation_id] = (tok, time.time() + 3000)
        return tok

    async def list_installation_repositories(self, installation_id: int) -> list[InstallationRepository]:
        tok = await self._inst_token(installation_id)
        items: list[InstallationRepository] = []
        url: str | None = f"{self._base_url}/installation/repositories?per_page=100"
        while url:
            resp = await self._request("GET", url, token=tok)
            for r in resp.json().get("repositories", []):
                items.append(
                    InstallationRepository(
                        id=int(r["id"]),
                        full_name=r["full_name"],
                        default_branch=r.get("default_branch") or "main",
                        is_private=bool(r.get("private", True)),
                        language=r.get("language"),
                    )
                )
            url = _next_link(resp.headers.get("link"))
        return items

    async def list_pull_request_files(self, ref: PullRequestRef) -> list[PullRequestFile]:
        tok = await self._inst_token(ref.installation_id)
        items: list[PullRequestFile] = []
        url: str | None = (
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/pulls/{ref.pull_number}/files?per_page=100"
        )
        while url:
            resp = await self._request("GET", url, token=tok)
            for f in resp.json():
                items.append(
                    PullRequestFile(
                        filename=f["filename"],
                        status=f["status"],
                        patch=f.get("patch"),
                        previous_filename=f.get("previous_filename"),
                    )
                )
            url = _next_link(resp.headers.get("link"))
        return items

    async def get_pull_request(self, ref: PullRequestRef) -> PullRequestInfo | None:
        tok = await self._inst_token(ref.installation_id)
        try:
            resp = await self._request(
                "GET", f"{self._base_url}/repos/{ref.owner}/{ref.repo}/pulls/{ref.pull_number}", token=tok
            )
        except GitHubApiError as exc:
            if exc.status == 404:
                return None
            raise
        return _to_pr_info(resp.json())

    async def list_open_pull_requests(self, ref: RepositoryRef, limit: int) -> list[PullRequestInfo]:
        tok = await self._inst_token(ref.installation_id)
        url = (
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/pulls"
            f"?state=open&sort=updated&direction=desc&per_page={min(100, limit)}"
        )
        resp = await self._request("GET", url, token=tok)
        return [_to_pr_info(item) for item in resp.json()[:limit]]

    async def list_branches(self, ref: RepositoryRef, limit: int) -> list[str]:
        tok = await self._inst_token(ref.installation_id)
        out: list[str] = []
        url: str | None = f"{self._base_url}/repos/{ref.owner}/{ref.repo}/branches?per_page=100"
        while url and len(out) < limit:
            resp = await self._request("GET", url, token=tok)
            out.extend(item["name"] for item in resp.json())
            url = _next_link(resp.headers.get("link"))
        return out[:limit]

    async def create_check_run(self, ref: PullRequestRef, *, name: str, head_sha: str) -> int:
        tok = await self._inst_token(ref.installation_id)
        resp = await self._request(
            "POST",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/check-runs",
            token=tok,
            json_body={"name": name, "head_sha": head_sha, "status": "in_progress"},
        )
        return int(resp.json()["id"])

    async def complete_check_run(
        self,
        ref: PullRequestRef,
        check_run_id: int,
        *,
        conclusion: Literal["success", "failure", "neutral"],
        output: CheckRunOutput,
        actions: list[CheckRunAction] | None = None,
    ) -> None:
        tok = await self._inst_token(ref.installation_id)
        anns = [
            {
                "path": a.path,
                "start_line": a.start_line,
                "end_line": a.end_line,
                "annotation_level": a.level,
                "title": a.title,
                "message": a.message,
            }
            for a in output.annotations
        ]
        first = anns[:50]
        payload: dict[str, Any] = {
            "status": "completed",
            "conclusion": conclusion,
            "output": {"title": output.title, "summary": output.summary, "annotations": first},
        }
        if actions:
            payload["actions"] = [
                {"label": a.label, "identifier": a.identifier, "description": a.description} for a in actions
            ]
        await self._request(
            "PATCH",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/check-runs/{check_run_id}",
            token=tok,
            json_body=payload,
        )
        for i in range(50, len(anns), 50):
            await self._request(
                "PATCH",
                f"{self._base_url}/repos/{ref.owner}/{ref.repo}/check-runs/{check_run_id}",
                token=tok,
                json_body={
                    "output": {
                        "title": output.title,
                        "summary": output.summary,
                        "annotations": anns[i : i + 50],
                    }
                },
            )

    async def create_review(
        self, ref: PullRequestRef, *, commit_id: str, body: str, comments: list[ReviewComment]
    ) -> int:
        tok = await self._inst_token(ref.installation_id)
        gh_comments = []
        for c in comments:
            item: dict[str, Any] = {"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body}
            if c.start_line is not None and c.start_line < c.line:
                item["start_line"] = c.start_line
                item["start_side"] = "RIGHT"
            gh_comments.append(item)
        resp = await self._request(
            "POST",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/pulls/{ref.pull_number}/reviews",
            token=tok,
            json_body={"commit_id": commit_id, "body": body, "event": "COMMENT", "comments": gh_comments},
        )
        return int(resp.json()["id"])

    async def list_review_comments(
        self, ref: PullRequestRef, review_ids: list[int]
    ) -> list[PostedReviewComment]:
        tok = await self._inst_token(ref.installation_id)
        out: list[PostedReviewComment] = []
        for rid in review_ids:
            resp = await self._request(
                "GET",
                f"{self._base_url}/repos/{ref.owner}/{ref.repo}/pulls/{ref.pull_number}/reviews/{rid}/comments?per_page=100",
                token=tok,
            )
            for item in resp.json():
                out.append(
                    PostedReviewComment(
                        id=int(item["id"]),
                        path=item["path"],
                        line=item.get("line"),
                        start_line=item.get("start_line"),
                    )
                )
        return out

    async def reply_to_review_comment(self, ref: PullRequestRef, comment_id: int, body: str) -> None:
        tok = await self._inst_token(ref.installation_id)
        await self._request(
            "POST",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/pulls/{ref.pull_number}/comments/{comment_id}/replies",
            token=tok,
            json_body={"body": body},
        )

    async def get_file_content(
        self, ref: RepositoryRef, *, path: str, git_ref: str
    ) -> tuple[str, str] | None:
        tok = await self._inst_token(ref.installation_id)
        encoded = "/".join(quote(p, safe="") for p in path.split("/"))
        try:
            url = (
                f"{self._base_url}/repos/{ref.owner}/{ref.repo}"
                f"/contents/{encoded}?ref={quote(git_ref, safe='')}"
            )
            resp = await self._request("GET", url, token=tok)
        except GitHubApiError as exc:
            if exc.status == 404:
                return None
            raise
        data = resp.json()
        if isinstance(data, list) or data.get("type") != "file" or not data.get("content"):
            return None
        text = base64.b64decode(data["content"]).decode("utf-8")
        return str(data["sha"]), text

    async def update_file(
        self, ref: RepositoryRef, *, path: str, text: str, blob_sha: str, branch: str, message: str
    ) -> str:
        tok = await self._inst_token(ref.installation_id)
        encoded = "/".join(quote(p, safe="") for p in path.split("/"))
        resp = await self._request(
            "PUT",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/contents/{encoded}",
            token=tok,
            json_body={
                "message": message,
                "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                "sha": blob_sha,
                "branch": branch,
            },
        )
        return str(resp.json()["commit"]["sha"])

    async def commit_files(
        self,
        ref: RepositoryRef,
        *,
        branch: str,
        parent_sha: str,
        files: list[tuple[str, str]],
        message: str,
    ) -> str:
        tok = await self._inst_token(ref.installation_id)
        base_commit = (
            await self._request(
                "GET", f"{self._base_url}/repos/{ref.owner}/{ref.repo}/git/commits/{parent_sha}", token=tok
            )
        ).json()
        tree_items = []
        for path, text in files:
            blob = (
                await self._request(
                    "POST",
                    f"{self._base_url}/repos/{ref.owner}/{ref.repo}/git/blobs",
                    token=tok,
                    json_body={
                        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                        "encoding": "base64",
                    },
                )
            ).json()
            tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = (
            await self._request(
                "POST",
                f"{self._base_url}/repos/{ref.owner}/{ref.repo}/git/trees",
                token=tok,
                json_body={"base_tree": base_commit["tree"]["sha"], "tree": tree_items},
            )
        ).json()
        commit = (
            await self._request(
                "POST",
                f"{self._base_url}/repos/{ref.owner}/{ref.repo}/git/commits",
                token=tok,
                json_body={"message": message, "tree": tree["sha"], "parents": [parent_sha]},
            )
        ).json()
        await self._request(
            "PATCH",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/git/refs/heads/{quote(branch, safe='/')}",
            token=tok,
            json_body={"sha": commit["sha"], "force": False},
        )
        return str(commit["sha"])

    async def comment_on_pull_request(self, ref: PullRequestRef, body: str) -> None:
        tok = await self._inst_token(ref.installation_id)
        await self._request(
            "POST",
            f"{self._base_url}/repos/{ref.owner}/{ref.repo}/issues/{ref.pull_number}/comments",
            token=tok,
            json_body={"body": body},
        )


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' in part:
            start = part.find("<") + 1
            end = part.find(">")
            if 0 < start <= end:
                return part[start:end]
    return None


def _to_pr_info(raw: dict[str, Any]) -> PullRequestInfo:
    head = raw["head"]
    base = raw["base"]
    return PullRequestInfo(
        number=int(raw["number"]),
        title=raw["title"],
        state=raw["state"],
        draft=bool(raw.get("draft", False)),
        head_sha=head["sha"],
        head_ref=head["ref"],
        head_repo_full_name=(head.get("repo") or {}).get("full_name"),
        base_sha=base["sha"],
        base_ref=base["ref"],
        updated_at=raw["updated_at"],
        html_url=raw["html_url"],
        author=(raw.get("user") or {}).get("login"),
    )


@dataclass(frozen=True)
class GitHubUserTokens:
    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None


@dataclass(frozen=True)
class UserInstallationInfo:
    github_installation_id: int
    account: InstallationAccount
    suspended_at: datetime | None = None


class HttpGitHubUserClient:
    def __init__(
        self, *, client_id: str, client_secret: str, client: httpx.AsyncClient | None = None
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._client = client

    async def exchange_code(self, code: str) -> GitHubUserTokens:
        async with httpx.AsyncClient() as c:
            client = self._client or c
            resp = await client.post(
                "https://github.com/login/oauth/access_token",
                headers={"Accept": "application/json"},
                json={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "code": code,
                },
                timeout=15.0,
            )
            data = resp.json()
            if resp.status_code >= 400 or "access_token" not in data:
                raise GitHubApiError(
                    data.get("error_description") or "oauth code exchange failed", status=400
                )
            now = datetime.now(UTC)
            return GitHubUserTokens(
                access_token=data["access_token"],
                refresh_token=data.get("refresh_token"),
                expires_at=now + timedelta(seconds=int(data["expires_in"]))
                if data.get("expires_in")
                else None,
            )

    async def get_user(self, access_token: str) -> tuple[int, str]:
        async with httpx.AsyncClient() as c:
            client = self._client or c
            resp = await client.get(
                "https://api.github.com/user",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json"},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise GitHubApiError("get_user failed", status=resp.status_code)
            data = resp.json()
            return int(data["id"]), str(data["login"])

    async def list_installations(self, access_token: str) -> list[UserInstallationInfo]:
        async with httpx.AsyncClient() as c:
            client = self._client or c
            resp = await client.get(
                "https://api.github.com/user/installations?per_page=100",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json"},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise GitHubApiError("list_installations failed", status=resp.status_code)
            out: list[UserInstallationInfo] = []
            for item in resp.json().get("installations", []):
                acc = item["account"]
                acct_type: Literal["user", "organization"] = (
                    "organization" if acc.get("type") == "Organization" else "user"
                )
                out.append(
                    UserInstallationInfo(
                        github_installation_id=int(item["id"]),
                        account=InstallationAccount(
                            github_id=int(acc["id"]), login=acc["login"], type=acct_type
                        ),
                        suspended_at=datetime.fromisoformat(item["suspended_at"].replace("Z", "+00:00"))
                        if item.get("suspended_at")
                        else None,
                    )
                )
            return out

    async def list_installation_repositories(
        self, access_token: str, installation_id: int
    ) -> list[InstallationRepository]:
        async with httpx.AsyncClient() as c:
            client = self._client or c
            resp = await client.get(
                f"https://api.github.com/user/installations/{installation_id}/repositories?per_page=100",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json"},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise GitHubApiError("list_installation_repositories failed", status=resp.status_code)
            return [
                InstallationRepository(
                    id=int(r["id"]),
                    full_name=r["full_name"],
                    default_branch=r.get("default_branch") or "main",
                    is_private=bool(r.get("private", True)),
                    language=r.get("language"),
                )
                for r in resp.json().get("repositories", [])
            ]


class GithubNotLinkedError(Exception):
    pass


@dataclass
class SyncedInstallation:
    organization_id: Any
    account_login: str
    account_type: Literal["user", "organization"]
    repository_count: int


class InstallationSync:
    def __init__(self, *, stores: Any, github_users: HttpGitHubUserClient, secret_box: SecretBox) -> None:
        self._stores = stores
        self._github_users = github_users
        self._box = secret_box

    async def store_tokens(self, user_id: Any, tokens: GitHubUserTokens) -> None:
        await self._stores.save_github_tokens(
            user_id,
            SealedGithubTokens(
                access_token_sealed=self._box.seal(tokens.access_token),
                refresh_token_sealed=self._box.seal(tokens.refresh_token) if tokens.refresh_token else None,
                expires_at=tokens.expires_at,
                refresh_expires_at=tokens.refresh_expires_at,
            ),
        )

    async def sync_for_user(self, user_id: Any) -> list[SyncedInstallation]:
        sealed = await self._stores.get_github_tokens(user_id)
        if sealed is None:
            raise GithubNotLinkedError()
        access_token = self._box.open(sealed.access_token_sealed)
        now = datetime.now(UTC)
        installs = await self._github_users.list_installations(access_token)
        out: list[SyncedInstallation] = []
        for inst in installs:
            org_id, _ = await self._stores.upsert_installation(
                github_installation_id=inst.github_installation_id,
                account=inst.account,
                suspended_at=inst.suspended_at,
            )
            repos = await self._github_users.list_installation_repositories(
                access_token, inst.github_installation_id
            )
            await self._stores.sync_repositories(
                inst.github_installation_id,
                [
                    SyncedRepository(
                        github_repo_id=r.id,
                        full_name=r.full_name,
                        default_branch=r.default_branch,
                        is_private=r.is_private,
                        primary_language=r.language,
                    )
                    for r in repos
                ],
                now,
            )
            await self._stores.set_membership(user_id=user_id, organization_id=org_id, role=OrgRole.ADMIN)
            out.append(
                SyncedInstallation(
                    organization_id=org_id,
                    account_login=inst.account.login,
                    account_type=inst.account.type,
                    repository_count=len(repos),
                )
            )
        return out
