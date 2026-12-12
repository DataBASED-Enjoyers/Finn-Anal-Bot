"""Model profiles from YAML, credentials from .env; no process-env mutation."""
from __future__ import annotations
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit
import yaml
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*))?\}")
STRING_FIELDS = {"api_key", "base_url", "model", "provider", "ca_file", "proxy_url"}


class ConfigError(ValueError):
    """Configuration error without secret values."""


@dataclass(repr=False)
class Settings:
    config_path: Path
    env_path: Path
    model_name: str
    api_model: str
    provider: str
    base_url: str
    api_key: str = field(repr=False)
    params: dict[str, Any] = field(repr=False)
    timeout_seconds: float
    web_base_url: str
    web_api_key: str = field(repr=False)
    ca_file: str | None
    missing_key_env: list[str]
    secrets: tuple[str, ...] = field(repr=False)
    network_options: dict[str, Any] = field(default_factory=dict, repr=False)
    runtime: dict[str, Any] = field(default_factory=dict)
    pricing: dict[str, Any] = field(default_factory=dict)

    def model_identity(self) -> dict:
        identity = {"requested_model": self.api_model, "profile": self.model_name,
                    "provider_url": self.base_url, "thinking": self.params.get("thinking"),
                    "reasoning_effort": self.params.get("reasoning_effort")}
        if urlsplit(self.base_url).hostname == "api.deepseek.com" and self.api_model in {
            "deepseek-v4-flash", "deepseek-flash"
        }:
            identity.update(documented_version="DeepSeek-V4.1-Flash-1017",
                            documentation_checked="2026-12-10",
                            documentation_url="https://api-docs.deepseek.com/quick_start/pricing/")
        return identity

    def redact(self, value: Any) -> str:
        result = str(value)
        for secret in self.secrets:
            result = result.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [REDACTED]", result)

    def sanitize(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, (list, tuple)):
            return [self.sanitize(item) for item in value]
        if isinstance(value, dict):
            hidden = {"authorization", "proxy-authorization", "api_key", "access_token", "refresh_token", "password"}
            return {self.redact(key) if isinstance(key, str) else key:
                    "[REDACTED]" if isinstance(key, str) and key.casefold() in hidden else self.sanitize(item)
                    for key, item in value.items()}
        return value


def init_local_files(root: Path = ROOT) -> dict[str, str]:
    """Create files exclusively; never overwrite an existing local config."""
    result = {}
    for source, destination in [(".env.example", ".env"), ("config.example.yaml", "config.yaml")]:
        content = (root / source).read_text(encoding="utf-8")
        try:
            fd = os.open(root / destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if destination == ".env" else 0o644)
        except FileExistsError:
            result[destination] = "preserved"
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        result[destination] = "created"
    return result


def _base_url(value: Any, location: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{location}: expected an HTTP(S) URL")
    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise ConfigError(f"{location}: invalid base URL") from error
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError(f"{location}: use an HTTP(S) base URL without credentials, query or fragment")
    return value.rstrip("/")


def load_settings(
    config_path: Path | None = None,
    env_path: Path | None = None,
    model_name: str | None = None,
) -> Settings:
    if config_path is None:
        config_path = ROOT / "config.yaml"
        if not config_path.exists():
            config_path = ROOT / "config.example.yaml"
    config_path = Path(config_path).resolve()
    env_path = Path(env_path).resolve() if env_path is not None else config_path.parent / ".env"
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"Cannot read configuration file: {config_path}") from error
    except yaml.YAMLError as error:
        raise ConfigError("Invalid YAML configuration; check indentation and syntax") from error
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), dict):
        raise ConfigError("Configuration must contain default_model and a models mapping")
    selected = model_name if model_name is not None else raw.get("default_model")
    if not isinstance(selected, str) or selected not in raw["models"]:
        raise ConfigError("default_model/--model must name an existing models profile")
    if not isinstance(raw["models"][selected], dict):
        raise ConfigError("Selected models profile must be a mapping")
    try:
        environment = {
            **({key: value for key, value in dotenv_values(env_path, interpolate=False).items() if value is not None} if env_path.exists() else {}),
            **os.environ,
        }
    except OSError as error:
        raise ConfigError(f"Cannot read environment file: {env_path}") from error
    missing_keys = set()
    secret_values = {
        value for name, value in environment.items()
        if value and re.search(r"KEY|TOKEN|SECRET|PASSWORD", name, re.I)
    }

    def resolve(value, location):
        if isinstance(value, dict):
            return {key: resolve(item, location + (str(key),)) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(item, location) for item in value]
        if not isinstance(value, str):
            return value

        def replace(match):
            name, fallback = match.groups()
            content = environment.get(name)
            if not content:
                if fallback is not None:
                    content = fallback
                elif location[-1] == "api_key":
                    missing_keys.add(name)
                    content = ""
                else:
                    raise ConfigError(f"{'.'.join(location)}: set {name} in .env or process environment")
            if location[-1] == "api_key" and content:
                secret_values.add(content)
            return content

        resolved = ENV_REF.sub(replace, value)
        if "${" in resolved:
            raise ConfigError(f"{'.'.join(location)}: unsupported environment reference")
        if ENV_REF.fullmatch(value) and location[-1] not in STRING_FIELDS:
            try:
                return yaml.safe_load(resolved)
            except yaml.YAMLError as error:
                raise ConfigError(f"{'.'.join(location)}: environment value is not valid YAML") from error
        return resolved

    def check_key_reference(section, location):
        value = section.get("api_key", "")
        if value not in (None, "") and (not isinstance(value, str) or not ENV_REF.fullmatch(value)):
            raise ConfigError(f"{location}.api_key: use an environment reference such as ${{DEEPSEEK_API_KEY}}")

    profile_raw = raw["models"][selected]
    check_key_reference(profile_raw, "models." + selected)
    # Inactive profiles need no credentials or environment values.
    profile = resolve(profile_raw, ("models", selected))
    if profile.get("provider", "openai_compatible") != "openai_compatible":
        raise ConfigError("Selected model provider must be openai_compatible")
    api_model = profile.get("model")
    if not isinstance(api_model, str) or not api_model.strip():
        raise ConfigError("Selected models profile must contain a nonempty model ID")
    params = profile.get("params", {})
    if not isinstance(params, dict):
        raise ConfigError("models profile params must be a mapping")
    if {"model", "messages", "tools", "tool_choice", "stream", "stream_options", "api_key", "base_url"} & params.keys():
        raise ConfigError("params must contain generation parameters only; model, credentials and request data have separate fields")
    try:
        json.dumps(params, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ConfigError("Model params must contain JSON-compatible values") from error
    maximum = params.get("max_tokens", 4096)
    if type(maximum) is not int or maximum < 1:
        raise ConfigError("params.max_tokens must be a positive integer")
    if "thinking" in params and (
        not isinstance(params["thinking"], dict)
        or params["thinking"].get("type") not in {"enabled", "disabled"}
    ):
        raise ConfigError("params.thinking must contain type: enabled or disabled")
    timeout = profile.get("timeout_seconds", 60)
    if type(timeout) not in {int, float} or not math.isfinite(timeout) or timeout <= 0:
        raise ConfigError("timeout_seconds must be a positive number")
    web_raw = raw.get("web", {})
    if not isinstance(web_raw, dict):
        raise ConfigError("web must be a mapping")
    check_key_reference(web_raw, "web")
    web = resolve(web_raw, ("web",))
    if web and web.get("provider", "deepseek") != "deepseek":
        raise ConfigError("The current doctor supports the deepseek web provider")
    network = raw.get("network", {})
    if not isinstance(network, dict):
        raise ConfigError("network must be a mapping")
    network = resolve(network, ("network",))
    if type(network.get("use_env_proxy", True)) is not bool:
        raise ConfigError("network.use_env_proxy must be true or false")
    public_timeout = network.get("public_timeout_seconds", 20)
    if type(public_timeout) not in {int, float} or not math.isfinite(public_timeout) or public_timeout <= 0:
        raise ConfigError("network.public_timeout_seconds must be positive")
    proxy = network.get("proxy_url") or ""
    if not isinstance(proxy, str):
        raise ConfigError("network.proxy_url must be an HTTP(S) URL or empty")
    if proxy:
        try:
            proxy_parts = urlsplit(proxy)
            if proxy_parts.scheme not in {"http", "https"} or not proxy_parts.hostname:
                raise ValueError()
        except ValueError as error:
            raise ConfigError("network.proxy_url: use an HTTP(S) proxy; SOCKS requires a separate client") from error
        secret_values.add(proxy)
    extra_sections = {}
    for section in ("runtime", "pricing"):
        value = raw.get(section, {})
        if not isinstance(value, dict):
            raise ConfigError(section + " must be a mapping")
        extra_sections[section] = resolve(value, (section,))
    certificate = network.get("ca_file") or environment.get("SSL_CERT_FILE") or environment.get("REQUESTS_CA_BUNDLE")
    if certificate is not None and not isinstance(certificate, str):
        raise ConfigError("network.ca_file must be a path string")
    if certificate and not Path(certificate).is_absolute():
        certificate = str(config_path.parent / certificate)
    return Settings(
        config_path=config_path, env_path=env_path, model_name=selected,
        api_model=api_model, provider="openai_compatible",
        base_url=_base_url(profile.get("base_url"), "models." + selected + ".base_url"),
        api_key=profile.get("api_key") or "", params=params, timeout_seconds=float(timeout),
        web_base_url=_base_url(web.get("base_url"), "web.base_url") if web else "",
        web_api_key=web.get("api_key") or "", ca_file=certificate or None,
        missing_key_env=sorted(missing_keys), secrets=tuple(sorted(secret_values, key=len, reverse=True)),
        network_options=network, runtime=extra_sections["runtime"], pricing=extra_sections["pricing"],
    )
