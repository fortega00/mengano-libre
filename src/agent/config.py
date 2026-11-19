import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    db_path: Path = Path("data/app.db")
    internal_token: str = "mengano-local-internal"
    verdict_secret: str = "mengano-local-verdict"
    agent_api_url: str = "http://localhost:8000"
    public_agent_url: str = "http://localhost:8000"
    marketplace_webhook_url: str = "http://localhost:8080/webhook/messages"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "posventa@mengano.test"
    smtp_to: str = "operaciones@mengano.test"
    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-flash"
    deepseek_judge_model: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_seed: int = 42
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = ""
    langfuse_project_id: str = ""

    @classmethod
    def load(cls, require_model: bool = False) -> "Settings":
        load_dotenv()
        defaults = cls()
        settings = cls(
            db_path=Path(os.getenv("AGENT_DB_PATH", str(defaults.db_path))),
            internal_token=os.getenv("INTERNAL_TOKEN") or defaults.internal_token,
            verdict_secret=os.getenv("VERDICT_SECRET") or defaults.verdict_secret,
            agent_api_url=os.getenv("AGENT_API_URL", defaults.agent_api_url),
            public_agent_url=os.getenv("PUBLIC_AGENT_URL", defaults.public_agent_url),
            marketplace_webhook_url=os.getenv("MARKETPLACE_WEBHOOK_URL", defaults.marketplace_webhook_url),
            smtp_host=os.getenv("SMTP_HOST", defaults.smtp_host),
            smtp_port=int(os.getenv("SMTP_PORT", str(defaults.smtp_port))),
            smtp_from=os.getenv("SMTP_FROM", defaults.smtp_from),
            smtp_to=os.getenv("SMTP_TO", defaults.smtp_to),
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
            deepseek_model=os.getenv("DEEPSEEK_MODEL") or defaults.deepseek_model,
            deepseek_judge_model=os.getenv("DEEPSEEK_JUDGE_MODEL", "").strip(),
            deepseek_base_url=os.getenv("DEEPSEEK_BASE_URL", defaults.deepseek_base_url),
            deepseek_seed=int(os.getenv("DEEPSEEK_SEED", str(defaults.deepseek_seed))),
            langfuse_public_key=os.getenv("LANGFUSE_PUBLIC_KEY", ""),
            langfuse_secret_key=os.getenv("LANGFUSE_SECRET_KEY", ""),
            langfuse_host=os.getenv("LANGFUSE_HOST", ""),
            langfuse_project_id=os.getenv("LANGFUSE_PROJECT_ID", ""),
        )
        if require_model and not settings.deepseek_api_key:
            raise SystemExit("Configurá DEEPSEEK_API_KEY en .env para iniciar el worker.")
        return settings
