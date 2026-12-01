from __future__ import annotations

import os
import sys
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parents[3]
PACKAGES_DIR = ROOT_DIR / "python" / "packages"
if str(PACKAGES_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGES_DIR))

from cs_db import SecretBox, create_db_engine, create_session_factory, ping_database  # noqa: E402
from cs_service_kit import Logger, load_env_file  # noqa: E402

from .app import create_gateway_app  # noqa: E402
from .auth import JwksSupabaseVerifier  # noqa: E402
from .config import load_gateway_config  # noqa: E402
from .github_client import (  # noqa: E402
    GitHubClient,
    HttpGitHubClient,
    HttpGitHubUserClient,
    InstallationSync,
    StubGitHubClient,
    seed_dev_github,
)
from .github_ops import ReviewPublisher  # noqa: E402
from .orchestrator_client import OrchestratorClient  # noqa: E402
from .stores import InMemoryStores, SqlStores, seed_dev_stores  # noqa: E402


def build_app():
    service_dir = Path(__file__).resolve().parents[1]
    env = load_env_file(service_dir)
    cfg = load_gateway_config(env)
    logger = Logger()

    orchestrator = OrchestratorClient(
        base_url=cfg.orchestrator_url,
        service_token=cfg.service_token,
        timeout_ms=cfg.orchestrator_timeout_ms,
    )

    github: GitHubClient
    if cfg.github_app is not None:
        key_path = Path(cfg.github_app.private_key_path)
        if not key_path.is_absolute():
            key_path = service_dir / key_path
        pem = key_path.read_text(encoding="utf-8")
        github = HttpGitHubClient(app_id=cfg.github_app.app_id, private_key_pem=pem)
    else:
        stub = StubGitHubClient()
        if cfg.seed == "dev":
            seed_dev_github(stub)
        github = stub

    stores: InMemoryStores | SqlStores
    db_probe = None
    if cfg.database_url:
        engine = create_db_engine(cfg.database_url)
        stores = SqlStores(create_session_factory(engine))

        async def _probe() -> None:
            await ping_database(engine)

        db_probe = _probe
    else:
        mem = InMemoryStores()
        if cfg.seed == "dev":
            dev_repo = (
                (cfg.dev_repository.full_name, cfg.dev_repository.github_repo_id)
                if cfg.dev_repository
                else None
            )
            seed_dev_stores(mem, dev_repo)
        stores = mem

    github_link = None
    if cfg.github_link is not None:
        gh_users = HttpGitHubUserClient(
            client_id=cfg.github_link.client_id,
            client_secret=cfg.github_link.client_secret,
        )
        inst_sync = InstallationSync(
            stores=stores,
            github_users=gh_users,
            secret_box=SecretBox(cfg.github_link.field_encryption_key),
        )
        github_link = (gh_users, inst_sync)

    supabase_verifier = JwksSupabaseVerifier(cfg.supabase_url) if cfg.supabase_url else None
    publisher = ReviewPublisher(
        github=github,
        orchestrator=orchestrator,
        logger=logger,
        stores=stores,
        timeout_s=cfg.review_poll_timeout_ms / 1000.0,
    )
    app = create_gateway_app(
        config=cfg,
        logger=logger,
        orchestrator=orchestrator,
        github=github,
        stores=stores,
        supabase_verifier=supabase_verifier,
        database_probe=db_probe,
        github_link=github_link,
        publisher=publisher,
    )
    return app, cfg.port


if __name__ == "__main__":
    app, port = build_app()
    uvicorn.run(app, host="0.0.0.0", port=port)
else:
    if os.environ.get("SERVICE_TOKEN") and os.environ.get("GITHUB_WEBHOOK_SECRET"):
        app, _ = build_app()
