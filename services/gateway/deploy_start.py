from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ALEMBIC_DIR = _REPO_ROOT / "python" / "packages" / "cs_db"
_GATEWAY_DIR = _REPO_ROOT / "services" / "gateway"


def main() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{_REPO_ROOT / 'python' / 'packages'}{os.pathsep}{_GATEWAY_DIR}"
    if env.get("DATABASE_URL"):
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=_ALEMBIC_DIR,
            env=env,
            check=True,
        )
    os.chdir(_GATEWAY_DIR)
    port = env.get("PORT", "3000")
    os.execvpe(
        sys.executable,
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", port],
        env,
    )


if __name__ == "__main__":
    main()
