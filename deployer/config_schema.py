from pathlib import Path

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


class SettingBaseModel(BaseModel):
    model_config = ConfigDict(
        use_attribute_docstrings=True, extra="forbid", hide_input_in_errors=True
    )


class RepositoryConfig(SettingBaseModel):
    deploy_script: Path | None = None
    static_dir: Path | None = None


class ConfigRepository(SettingBaseModel):
    script: Path
    webhook_secret: SecretStr = Field(min_length=32)

    @field_validator("script")
    @classmethod
    def absolute_script(cls, path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError("Config deployment requires an absolute script path")
        return path


class Settings(SettingBaseModel):
    schema_: str | None = Field(None, alias="$schema")
    webhook_secret: str
    app_root_path: str = ""
    deploy_timeout_seconds: int = Field(default=1800, gt=0)
    heartbeat_interval_seconds: int = Field(default=15, gt=0)
    repositories: dict[str, RepositoryConfig | dict[str, RepositoryConfig]]
    "A dictionary of repositories to deploy. The key is the repository name, and the value is a RepositoryConfig object. The RepositoryConfig object can be a single object, or a dictionary with the keys to be environment names (f.e. staging, pre, production)."

    config_repositories: dict[str, ConfigRepository] = Field(default_factory=dict)
    "Opt-in, commit-only deployments with a separate key per repository."

    @model_validator(mode="after")
    def unique_config_secrets(self) -> Settings:
        seen = {self.webhook_secret}
        for entry in self.config_repositories.values():
            secret = entry.webhook_secret.get_secret_value()
            if secret in seen:
                raise ValueError("Config webhooks must use distinct, dedicated secrets")
            seen.add(secret)
        return self

    @classmethod
    def from_yaml(cls, path: Path) -> Settings:
        with path.open("r", encoding="utf-8") as file:
            data = yaml.safe_load(file) or {}
        return cls.model_validate(data)

    @classmethod
    def save_schema(cls, path: Path) -> None:
        with path.open("w", encoding="utf-8") as file:
            schema = {
                "$schema": "https://json-schema.org/draft-07/schema",
                **cls.model_json_schema(),
            }
            yaml.dump(schema, file, sort_keys=False)
