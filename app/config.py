from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    xero_client_id: str
    xero_client_secret: SecretStr
    xero_redirect_uri: str
    database_url: str
    token_encryption_key: SecretStr
    xero_authorize_url: str
    xero_token_url: str
    xero_revoke_url: str
    xero_connections_url: str
    xero_api_url: str = "https://api.xero.com/api.xro/2.0"

@lru_cache
def get_settings() -> Settings:
    return Settings()
