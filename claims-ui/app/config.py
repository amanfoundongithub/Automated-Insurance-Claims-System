from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env.local", extra="ignore")

    app_name: str = "claims-ui"
    proxy_timeout_seconds: float = 15.0

    ingestion_url: str = "http://127.0.0.1:8081"
    orchestrator_url: str = "http://127.0.0.1:8082"
    policy_url: str = "http://127.0.0.1:8083"
    risk_url: str = "http://127.0.0.1:8084"
    valuation_url: str = "http://127.0.0.1:8085"
    settlement_url: str = "http://127.0.0.1:8086"

    def backends(self) -> dict[str, str]:
        return {
            "ingestion": self.ingestion_url.rstrip("/"),
            "orchestrator": self.orchestrator_url.rstrip("/"),
            "policy": self.policy_url.rstrip("/"),
            "risk": self.risk_url.rstrip("/"),
            "valuation": self.valuation_url.rstrip("/"),
            "settlement": self.settlement_url.rstrip("/"),
        }

    def health_path(self, service: str) -> str:
        return "/health" if service in {"risk", "valuation"} else "/actuator/health"


settings = Settings()
