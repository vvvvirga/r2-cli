"""Credential and settings resolution.

Precedence (highest first):
  1. explicit CLI flags
  2. R2_* environment variables (AWS_* accepted as a fallback)
  3. ~/.config/r2-cli/config.toml  ([profiles.<name>])
  4. legacy ~/.r2/credentials.json (UTF-8 BOM tolerant, same file the old script used)

The resolved object records where every value came from, so `r2-cli config show`
can explain itself instead of leaving users guessing.
"""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - older interpreters
    tomllib = None  # type: ignore[assignment]

from .errors import ConfigError
from .signer import Credentials
from .transport import Endpoint, resolve_proxy
from .util import mask_secret, read_json_file

LEGACY_CONFIG = Path.home() / ".r2" / "credentials.json"


def default_config_path() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
        return root / "r2-cli" / "config.toml"
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "r2-cli" / "config.toml"


def default_state_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "r2-cli" / "state"
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "r2-cli"


# key -> (env var names, legacy json key, toml key, flag name)
KEY_ENVS = {
    "endpoint": ("R2_ENDPOINT", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL"),
    "account_id": ("R2_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID"),
    "bucket": ("R2_BUCKET",),
    "region": ("R2_REGION", "AWS_REGION", "AWS_DEFAULT_REGION"),
    "access_key_id": ("R2_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID"),
    "secret_access_key": ("R2_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY"),
    "session_token": ("R2_SESSION_TOKEN", "AWS_SESSION_TOKEN"),
    "profile": ("R2_PROFILE", "AWS_PROFILE"),
}
LEGACY_KEYS = {
    "access_key_id": ("access_key", "access_key_id", "aws_access_key_id"),
    "secret_access_key": ("secret_key", "secret_access_key", "aws_secret_access_key"),
    "session_token": ("session_token",),
    "endpoint": ("endpoint", "endpoint_url"),
    "account_id": ("account_id",),
    "bucket": ("bucket",),
    "region": ("region",),
}

DEFAULT_REGION = "auto"


@dataclass(slots=True)
class Settings:
    endpoint: Endpoint
    creds: Credentials
    bucket: str | None = None
    region: str = DEFAULT_REGION
    timeout: float = 60.0
    retries: int = 4
    proxy: str | None = "env"
    verify_tls: bool = True
    state_dir: Path = field(default_factory=default_state_dir)
    config_path: Path | None = None
    source: dict[str, str] = field(default_factory=dict)
    debug: bool = False

    @property
    def is_loopback(self) -> bool:
        return self.endpoint.host in ("127.0.0.1", "localhost", "::1")

    def require_bucket(self, explicit: str | None = None) -> str:
        bucket = explicit or self.bucket
        if not bucket:
            raise ConfigError(
                "缺少桶名：用 --bucket 指定，或在配置里写 bucket，或设置 R2_BUCKET。"
            )
        return bucket

    def described(self) -> dict:
        proxy = resolve_proxy(self.proxy, self.endpoint.host)
        return {
            "endpoint": self.endpoint.base_url,
            "region": self.region,
            "bucket": self.bucket,
            "access_key_id": self.creds.access_key,
            "secret_access_key": mask_secret(self.creds.secret_key),
            "session_token": "yes" if self.creds.session_token else None,
            "timeout": self.timeout,
            "retries": self.retries,
            "proxy": f"{proxy.scheme}://{proxy.host}:{proxy.port}" if proxy else "direct",
            "config_path": str(self.config_path) if self.config_path else None,
            "state_dir": str(self.state_dir),
            "source": dict(self.source),
        }


def _warn_loose_permissions(path: Path) -> None:
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if os.name != "nt" and mode & (stat.S_IRWXG | stat.S_IRWXO):
        sys.stderr.write(
            f"warning: {path} is readable by other users (chmod 600 {path})\n"
        )


def _read_toml(path: Path) -> dict:
    if tomllib is None:
        raise ConfigError("Python >= 3.11 is required for TOML config files")
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件 {path} 不是合法 TOML: {exc}") from exc


def _pick_toml(data: dict, profile: str) -> dict:
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        selected = profiles.get(profile)
        if isinstance(selected, dict):
            merged = {k: v for k, v in data.items() if k != "profiles"}
            merged.update(selected)
            return merged
        if profile != "default":
            raise ConfigError(f"配置文件里没有 profile {profile!r}")
    return {k: v for k, v in data.items() if k != "profiles"}


def _legacy_values(path: Path) -> dict:
    try:
        raw = read_json_file(str(path))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"无法解析旧凭证文件 {path}: {exc}") from exc
    values: dict[str, str] = {}
    for key, candidates in LEGACY_KEYS.items():
        for candidate in candidates:
            value = raw.get(candidate)
            if value:
                values[key] = str(value)
                break
    return values


def resolve_settings(overrides: dict | None = None, *, require_credentials: bool = True) -> Settings:
    overrides = {k: v for k, v in (overrides or {}).items() if v not in (None, "")}
    values: dict[str, str] = {}
    source: dict[str, str] = {}

    def put(layer: str, key: str, value) -> None:
        if value in (None, ""):
            return
        values[key] = str(value)
        source[key] = layer

    config_override = overrides.pop("config", None) or os.environ.get("R2_CLI_CONFIG")
    profile = str(overrides.get("profile") or os.environ.get("R2_PROFILE")
                  or os.environ.get("AWS_PROFILE") or "default")

    config_path: Path | None = None
    if config_override:
        config_path = Path(os.path.expanduser(str(config_override)))
        if not config_path.exists():
            raise ConfigError(f"配置文件不存在: {config_path}")
    elif default_config_path().exists():
        config_path = default_config_path()

    if config_path is not None:
        _warn_loose_permissions(config_path)
        if config_path.suffix.lower() == ".json":
            layer = _legacy_values(config_path)
        else:
            layer = _pick_toml(_read_toml(config_path), profile)
        for key in ("endpoint", "account_id", "bucket", "region", "access_key_id",
                    "secret_access_key", "session_token"):
            put(f"config:{config_path}", key, layer.get(key))

    if LEGACY_CONFIG.exists() and config_path != LEGACY_CONFIG:
        _warn_loose_permissions(LEGACY_CONFIG)
        for key, value in _legacy_values(LEGACY_CONFIG).items():
            if key not in values:
                put("legacy:~/.r2/credentials.json", key, value)

    for key, env_names in KEY_ENVS.items():
        if key in ("profile",):
            continue
        for name in env_names:
            if os.environ.get(name):
                put(f"env:{name}", key, os.environ[name])
                break

    for key in ("endpoint", "account_id", "bucket", "region", "access_key_id",
                "secret_access_key", "session_token"):
        if key in overrides:
            put("flag", key, overrides[key])

    endpoint_url = values.get("endpoint")
    account_id = values.get("account_id")
    if not endpoint_url and account_id:
        endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"
        source.setdefault("endpoint", "derived:account_id")
    if not endpoint_url:
        raise ConfigError(
            "缺少 endpoint：用 --endpoint 或 R2_ENDPOINT 指定，"
            "或提供 account_id（R2_ACCOUNT_ID），也可以写进配置文件。"
        )

    access_key = values.get("access_key_id", "")
    secret_key = values.get("secret_access_key", "")
    if require_credentials and not (access_key and secret_key):
        raise ConfigError(
            "缺少凭证：需要 access_key_id + secret_access_key。\n"
            "  方式一：~/.config/r2-cli/config.toml 的 [profiles.default]\n"
            "  方式二：R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY 环境变量\n"
            "  方式三：--access-key / --secret-key（会落到 shell 历史，不推荐）\n"
            f"  旧格式 {LEGACY_CONFIG} 也仍然支持。"
        )

    proxy = overrides.get("proxy")
    if overrides.get("no_proxy"):
        proxy = "none"
    proxy_setting: str | None = str(proxy) if proxy else "env"

    timeout = overrides.get("timeout")
    retries = overrides.get("retries")
    try:
        timeout_value = float(timeout) if timeout not in (None, "") else 60.0
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"--timeout 需要数字（秒），收到 {timeout!r}") from exc
    try:
        retries_value = int(retries) if retries not in (None, "") else 4
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"--retries 需要整数，收到 {retries!r}") from exc

    state_dir = Path(os.path.expanduser(
        overrides.get("state_dir") or os.environ.get("R2_STATE_DIR") or default_state_dir()
    ))

    return Settings(
        endpoint=Endpoint.parse(endpoint_url),
        creds=Credentials(access_key, secret_key, values.get("session_token")),
        bucket=values.get("bucket"),
        region=values.get("region") or DEFAULT_REGION,
        timeout=timeout_value,
        retries=max(0, retries_value),
        proxy=proxy_setting,
        verify_tls=not bool(overrides.get("insecure")),
        state_dir=state_dir,
        config_path=config_path,
        source=source,
        debug=bool(overrides.get("debug")),
    )


def write_toml_config(path: Path, profile: str, values: dict[str, str]) -> None:
    """Write/merge a single profile into an r2-cli TOML config."""
    existing: dict = {}
    if path.exists():
        existing = _read_toml(path)
    profiles = existing.setdefault("profiles", {})
    current = profiles.setdefault(profile, {})
    for key, value in values.items():
        if value not in (None, ""):
            current[key] = value
    lines: list[str] = []
    for top_key, top_value in existing.items():
        if top_key == "profiles":
            continue
        lines.append(f"{top_key} = {_toml_literal(top_value)}")
    if lines:
        lines.append("")
    for name, data in profiles.items():
        lines.append(f"[profiles.{name}]")
        for key, value in data.items():
            lines.append(f"{key} = {_toml_literal(value)}")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)


def _toml_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'
