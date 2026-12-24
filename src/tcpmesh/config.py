"""Application configuration via Pydantic settings."""

from pydantic import Field
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


MIN_PAYLOAD_EXPONENT = 6
MAX_SUPPORTED_PAYLOAD_EXPONENT = 16


class Settings(BaseSettings):
    """Runtime configuration sourced from environment variables."""

    model_config = SettingsConfigDict(extra="ignore")

    mqtt_host: str = Field("localhost", validation_alias="MQTT_HOST")
    mqtt_username: str = Field("username", validation_alias="MQTT_USERNAME")
    mqtt_password: str = Field("password", validation_alias="MQTT_PASSWORD")
    listen_address: str = Field("0.0.0.0", validation_alias="LISTEN_ADDRESS")  # nosec B104
    listen_port: int = Field(55555, validation_alias="LISTEN_PORT")
    peers: str = Field("peer1=192.168.49.80:55555", validation_alias="PEERS")
    local_site_name: str = Field("local", validation_alias="LOCAL_SITE_NAME")
    hello_interval: int = Field(300, gt=0, validation_alias="HELLO_INTERVAL")
    tcp_info_interval: int = Field(60, gt=0, validation_alias="TCP_INFO_INTERVAL")
    tcp_keepalive_idle: int | None = Field(None, gt=0, validation_alias="TCP_KEEPALIVE_IDLE")
    tcp_keepalive_interval: int | None = Field(None, gt=0, validation_alias="TCP_KEEPALIVE_INTERVAL")
    tcp_keepalive_count: int = Field(3, gt=0, validation_alias="TCP_KEEPALIVE_COUNT")
    max_payload_exponent: int = Field(
        12, ge=MIN_PAYLOAD_EXPONENT, le=MAX_SUPPORTED_PAYLOAD_EXPONENT,
        validation_alias="MAX_PAYLOAD_EXPONENT",
    )
    history_path: str = Field("/data/tcpmesh.db", validation_alias="HISTORY_PATH")
    history_retention_days: int = Field(
        30, ge=1, le=365, validation_alias="HISTORY_RETENTION_DAYS"
    )
    log_level: str = Field("INFO", validation_alias="LOG_LEVEL")
    api_address: str = Field("0.0.0.0", validation_alias="API_ADDRESS")  # nosec B104
    api_port: int = Field(8080, validation_alias="API_PORT")

    @model_validator(mode="after")
    def derive_keepalive_defaults(self) -> "Settings":
        if self.tcp_keepalive_idle is None:
            self.tcp_keepalive_idle = max(1, self.hello_interval // 10)
        if self.tcp_keepalive_interval is None:
            self.tcp_keepalive_interval = max(1, self.hello_interval // 100)
        return self


settings = Settings()
