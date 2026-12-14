import os
import re
from typing import Any

import yaml


ENV_VAR_PATTERN = re.compile(r'\$\{(\w+)(?::-([^}]*))?\}')

def _expand_env(value: str) -> str:
    """Expand ${VAR} and ${VAR:-default} patterns in a string value."""
    if not isinstance(value, str):
        return value
    def _replace(m):
        var = m.group(1)
        default = m.group(2) if m.group(2) is not None else ''
        return os.environ.get(var, default)
    return ENV_VAR_PATTERN.sub(_replace, value)

def _expand_env_in_config(obj: Any) -> Any:
    """Recursively expand env vars in all string values in a dict/list."""
    if isinstance(obj, dict):
        return {k: _expand_env_in_config(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env_in_config(v) for v in obj]
    if isinstance(obj, str):
        return _expand_env(obj)
    return obj


def _detect_mode() -> str:
    """Detect 'dev' or 'prod' from environment.

    Priority:
      1. APP_MODE env — explicit choice.
      2. NO_RELOAD=1  — force prod (disable hot reload).
      3. Fallback     — dev (matches JS-side default in paths.mjs / dynamic-config.ts).
    """
    no_reload = os.environ.get("NO_RELOAD", "0").strip() == "1"
    if no_reload:
        return "prod"
    mode = os.environ.get("APP_MODE", "").strip().lower()
    if mode in ("dev", "prod"):
        return mode
    return "dev"


# Runtime-generated auth token (set by main.py lifespan when auth enabled + no env token).
_runtime_token: str = ""


class Config:
    """Configuration manager — loads from config.yml with env-aware mode.

    Reads both:
      - rag-knowledge/config.yml     (shared: server, storage, vector, graph, ...)
      - backend/config.yml           (private: mineru, ...)

    Shared config sections are merged into the private config.
    Env vars override config.yml values where applicable.
    """

    _instance = None
    _config: dict | None = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._config is None:
            self._load_config()

    def _load_config(self):
        from app.utils.paths import CONFIG_PATH, SHARED_CONFIG_PATH

        # 1. Read backend/config.yml (private: mineru, etc.)
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH, encoding="utf-8") as f:
                self._config = yaml.safe_load(f) or {}
        else:
            self._config = {}

        # 2. Read rag-knowledge/config.yml (shared: server, storage, vector, graph, ...)
        shared: dict = {}
        if SHARED_CONFIG_PATH and SHARED_CONFIG_PATH.exists():
            with open(SHARED_CONFIG_PATH, encoding="utf-8") as f:
                shared = yaml.safe_load(f) or {}

        # 3. Merge: server section with mode overlay, other sections directly
        if "server" in shared:
            self._config.setdefault("server", {}).update(shared["server"])

        for section in ("storage", "vector", "embedding", "graph", "search",
                        "ingestion", "experience_auto", "soul"):
            if section in shared:
                self._config[section] = shared[section]

        # 4. Expand ${VAR:-default} env var references in all values
        self._config = _expand_env_in_config(self._config)

    def reload(self):
        self._load_config()

    # ── Server ────────────────────────────────────────────────────────

    @property
    def app_mode(self) -> str:
        return _detect_mode()

    @property
    def server_host(self) -> str:
        return self._server_cfg.get("host", "0.0.0.0")

    @property
    def server_port(self) -> int:
        """Effective backend port. Single source of truth.

        Priority: BACKEND_PORT env (incl. .env) > config.yml server.{mode}.backend_port > 8765.
        Every consumer — main.py bind, lifespan logger, config API — reads this
        so the env-overridden port is reported consistently everywhere.
        """
        env_port = os.environ.get("BACKEND_PORT", "").strip()
        if env_port:
            try:
                return int(env_port)
            except ValueError:
                pass
        return int(self._server_cfg.get("backend_port", 8765))

    @property
    def frontend_port(self) -> str:
        """Effective frontend (web) port. Single source of truth.

        Priority: WEB_PORT / FRONTEND_PORT env (incl. .env) > config.yml
        server.{mode}.frontend_port > "" (empty when not configured).

        The backend never binds this port (the Nuxt web server does); it is
        exposed so the config API / desktop console report the paired web port.
        """
        env_port = (
            os.environ.get("WEB_PORT", "").strip()
            or os.environ.get("FRONTEND_PORT", "").strip()
        )
        if env_port:
            return env_port
        port = self._server_cfg.get("frontend_port")
        return str(port) if port else ""

    @property
    def cors_origins(self) -> list:
        return self._server_cfg.get("cors_origins", ["*"])

    @property
    def auth_enabled(self) -> bool:
        """Whether token auth is enabled (server.auth.enabled, default TRUE since 2026-09-09).

        With the user/token system (auth_service) this gates the global
        AuthMiddleware: all /api/* requests need a valid token (user token,
        MCP service token, or legacy shared token). Set false only for
        maintenance — zero-config local use is no longer the default.
        """
        return bool(self._server_cfg.get("auth", {}).get("enabled", True))

    @property
    def auth_token(self) -> str:
        """The shared auth token. Reads env KB_AUTH_TOKEN first, then runtime-generated.

        Set at runtime via set_runtime_token() when enabled=true and no env token exists.
        """
        env_token = os.environ.get("KB_AUTH_TOKEN", "").strip()
        if env_token:
            return env_token
        return _runtime_token

    def set_runtime_token(self, token: str) -> None:
        """Set a runtime-generated token (when enabled=true and no env token)."""
        global _runtime_token
        _runtime_token = token

    @property
    def _server_cfg(self) -> dict:
        mode = self.app_mode
        base = self._config.get("server", {})
        merged: dict = {}
        for k, v in base.items():
            if k not in ("dev", "prod"):
                merged[k] = v
        merged.update(base.get(mode, {}))
        return merged

    # ── MinerU ────────────────────────────────────────────────────────

    @property
    def mineru(self) -> dict:
        return self._config.get("mineru", {})

    @property
    def mineru_mode(self) -> str:
        """MinerU engine mode: ``"remote"`` (default) or ``"local"``.

        ``remote``  → talk to a mineru-api-compatible HTTP endpoint
                      (``mineru.remote.base_url``); when that endpoint is not
                      reachable the engine automatically falls back to the
                      locally-managed mineru-api subprocess.
        ``local``   → always use the locally-managed mineru-api subprocess
                      (never touches the remote endpoint).

        Any unknown/empty value resolves to ``"remote"`` (with an empty
        base_url that is behaviorally identical to legacy local-only setups,
        because the fallback kicks in immediately).
        """
        raw = str(self.mineru.get("mode", "remote") or "remote").strip().lower()
        return raw if raw in ("remote", "local") else "remote"

    @property
    def mineru_remote(self) -> dict:
        """Remote engine settings (``mineru.remote`` section)."""
        return self.mineru.get("remote", {}) or {}

    @property
    def mineru_remote_base_url(self) -> str:
        """Base URL of the remote mineru-api-compatible endpoint (no trailing slash)."""
        raw = str(self.mineru_remote.get("base_url", "") or "").strip().rstrip("/")
        return raw

    @property
    def mineru_remote_token(self) -> str:
        """Bearer token for the remote endpoint (env-expanded at load time).

        Configure via the ``MINERU_API_TOKEN`` env var in .env; the shipped
        config.yml references ``${MINERU_API_TOKEN:-}`` so no secret ever
        lives in config.yml itself.
        """
        return str(self.mineru_remote.get("token", "") or "").strip()

    @property
    def mineru_remote_timeout(self) -> float:
        """Hard ceiling (seconds) for a remote parse task (poll loop)."""
        try:
            return float(self.mineru_remote.get("timeout", 1800) or 1800)
        except (TypeError, ValueError):
            return 1800.0

    @property
    def mineru_local(self) -> dict:
        """Local engine settings — ``mineru.local`` sub-dict merged with the
        legacy flat keys (``host``/``start_on_boot``/``startup_timeout``/
        ``model_source``) for backward compatibility with pre-dual-mode
        config.yml files. Nested values win over flat ones.
        """
        merged: dict = {}
        for legacy in ("host", "start_on_boot", "startup_timeout", "model_source"):
            if legacy in self.mineru:
                merged[legacy] = self.mineru[legacy]
        merged.update(self.mineru.get("local", {}) or {})
        return merged

    # ── Storage ───────────────────────────────────────────────────────

    @property
    def storage(self) -> dict:
        return self._config.get("storage", {})

    @property
    def storage_tree_fs_root(self) -> str:
        """web 端 tree-file-system 的路径（相对项目根或绝对）。

        .env 的 TREE_STORAGE_PATH 优先级最高，否则从 config.yml 读取。
        """
        env_val = os.environ.get("TREE_STORAGE_PATH", "").strip()
        if env_val:
            return env_val
        return self.storage.get("tree_fs_root", "./storage/tree-file-system")

    # ── Vector ────────────────────────────────────────────────────────

    @property
    def vector(self) -> dict:
        return self._config.get("vector", {})

    @property
    def vector_enabled(self) -> bool:
        return bool(self.vector.get("enabled", False))

    @property
    def vector_persist_dir(self) -> str:
        return self.vector.get("persist_dir", "./chroma_db")

    @property
    def vector_collection_prefix(self) -> str:
        return self.vector.get("collection_prefix", "kb_")

    @property
    def vector_chunk_size(self) -> int:
        return int(self.vector.get("chunk_size", 500))

    @property
    def vector_chunk_overlap(self) -> int:
        return int(self.vector.get("chunk_overlap", 50))

    @property
    def vector_top_k(self) -> int:
        return int(self.vector.get("top_k", 5))

    @property
    def vector_score_threshold(self) -> float:
        return float(self.vector.get("score_threshold", 0.35))

    @property
    def experience_score_threshold(self) -> float:
        """经验向量检索的最低相关度（高于文档阈值，避免聚焦短内容被无关 query 错配）。"""
        return float(self.vector.get("experience_score_threshold", 0.55))

    # ── Embedding ─────────────────────────────────────────────────────

    @property
    def embedding(self) -> dict:
        return self._config.get("embedding", {})

    @property
    def embedding_model_name(self) -> str:
        return self.embedding.get("model_name", "BAAI/bge-m3")

    @property
    def embedding_cache_dir(self) -> str:
        return self.embedding.get("cache_dir", "./models_cache")

    @property
    def embedding_device(self) -> str:
        """Auto-detect best accelerator; fall back to config or cpu.

        Priority:
          1. Config file value (e.g. "cuda", "cpu", "mps")
          2. "auto" or unset → auto-detect: CUDA > MPS > CPU
          3. Fallback → "cpu"
        """
        device = self.embedding.get("device")
        if device and device != "auto":
            return device
        # auto-detect: prefer CUDA, then MPS (Apple Silicon), else CPU
        try:
            import torch
            if torch.cuda.is_available():
                return "cuda"
            if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                return "mps"
        except ImportError:
            pass
        return "cpu"

    # ── Graph (Neo4j) ─────────────────────────────────────────────────

    @property
    def graph(self) -> dict:
        return self._config.get("graph", {})

    @property
    def graph_enabled(self) -> bool:
        return bool(self.graph.get("enabled", False))

    # ── Ingestion（大文档拆分） ────────────────────────────────────────

    @property
    def ingestion_config(self) -> dict:
        """入库规范化配置(ingestion 段)。"""
        return self._config.get("ingestion", {})

    @property
    def large_doc_split(self) -> dict:
        """Structure-aware large-document split parameters.

        ``max_chars`` is a safety target; the shared splitter chooses complete
        Markdown units and only falls back to an oversized atomic unit when a
        logical block cannot be split without rewriting its content.
        """
        cfg = self.ingestion_config.get("large_doc", {}) or {}
        return {
            "auto_split": bool(cfg.get("auto_split", True)),
            "max_chars": int(cfg.get("max_chars", 30000) or 30000),
            "overlap_chars": int(cfg.get("overlap_chars", 0) or 0),
        }

    @property
    def large_doc_split_planner(self) -> dict:
        cfg = self.ingestion_config.get("large_doc", {}) or {}
        try:
            target = float(cfg.get("target_utilization", 0.85) or 0.85)
        except (TypeError, ValueError):
            target = 0.85
        return {
            "strategy": str(cfg.get("strategy", "agent_semantic") or "agent_semantic"),
            "target_utilization": target,
            "allow_oversized_atomic_unit": bool(cfg.get("allow_oversized_atomic_unit", True)),
            "allow_hard_fallback": bool(cfg.get("allow_hard_fallback", False)),
        }

    @property
    def bm25_max_content_chars(self) -> int:
        """BM25 每文档索引字符上限（两阶段检索 stage1 关键词窗口）。"""
        try:
            return int((self._config.get("search", {}).get("two_stage", {})
                        .get("bm25_max_content_chars", 65536)) or 65536)
        except (TypeError, ValueError):
            return 65536

    @property
    def stage1_pool_multiplier(self) -> int:
        """stage1 候选池倍率（跨库均衡前先按 top_k×倍率取样，抗大库淹没）。"""
        try:
            return max(1, int((self._config.get("search", {}).get("two_stage", {})
                               .get("stage1_pool_multiplier", 8)) or 8))
        except (TypeError, ValueError):
            return 8

    @property
    def keyword_build_wait_seconds(self) -> float:
        """冷启动 BM25 构建的响应等待上限（秒）。

        任何 KB 变更都会失效全局关键词索引，下一次两阶段检索要在请求内
        重建（实测 2926 文档 ≈100s）。常规 15s 响应等待会把合法查询变成
        503，因此冷索引请求改用本上限；暖索引仍用常规等待。
        """
        try:
            value = float((self._config.get("search", {}).get("two_stage", {})
                           .get("keyword_build_wait_seconds", 300)) or 300)
        except (TypeError, ValueError):
            return 300.0
        return max(15.0, value)

    @property
    def kb_aware_candidates(self) -> bool:
        """stage1 是否默认按 KB 配额均衡候选（防单一超大库主导）。"""
        return bool((self._config.get("search", {}).get("two_stage", {})
                     .get("kb_aware_candidates", True)))

    @property
    def graph_uri(self) -> str:
        return self.graph.get("uri", "bolt://127.0.0.1:7687")

    @property
    def graph_username(self) -> str:
        return self.graph.get("username", "neo4j")

    @property
    def graph_password(self) -> str:
        """Read Neo4j password. Env NEO4J_PASSWORD wins; falls back to config.yml.

        ${VAR:-default} patterns in config.yml are already expanded by
        _expand_env_in_config() during _load_config(), so only plain
        env-override logic is needed here.
        """
        return os.environ.get("NEO4J_PASSWORD") or self.graph.get("password", "")

    @property
    def graph_database(self) -> str:
        return self.graph.get("database", "neo4j")

    @property
    def graph_pool_config(self) -> dict:
        """Neo4j driver connection-pool settings (kwargs for GraphDatabase.driver).

        Values from config.yml graph.pool section; each key is optional.
        """
        pool = self.graph.get("pool", {})
        cfg: dict[str, int | float] = {}
        raw = pool.get("max_connection_pool_size")
        if raw is not None:
            cfg["max_connection_pool_size"] = int(raw)
        raw = pool.get("connection_acquisition_timeout")
        if raw is not None:
            cfg["connection_acquisition_timeout"] = int(raw)
        raw = pool.get("max_connection_lifetime")
        if raw is not None:
            cfg["max_connection_lifetime"] = int(raw)
        # Python driver never hides our exceptions (5.x+ default)
        return cfg

    @property
    def graph_retry_config(self) -> dict[str, int | float]:
        """Retry settings for transient Neo4j failures.

        Returns {"max_attempts": int, "base_delay": float} from config.yml
        graph.retry section, falling back to sensible defaults.
        """
        retry = self.graph.get("retry", {})
        return {
            "max_attempts": int(retry.get("max_attempts", 3)),
            "base_delay": float(retry.get("base_delay", 0.5)),
        }

    # ── Search ────────────────────────────────────────────────────────

    @property
    def search_config(self) -> dict:
        return self._config.get("search", {})

    @property
    def two_stage_config(self) -> dict:
        return self.search_config.get("two_stage", {})

    # ── Experience Auto-Summarization (Meditation) ───────────────────

    @property
    def experience_auto_config(self) -> dict:
        """Experience meditation scheduler config.

        Returns dict with keys: enabled, interval_hours, lookback_days,
        min_cluster_count, max_drafts_per_run, dry_run.
        """
        return self._config.get("experience_auto", {})

    # ── SOUL ─────────────────────────────────────────────────────────

    @property
    def soul_config(self) -> dict:
        """SOUL 人格系统配置(soul 段)。

        Keys: default_harness (注册表内任一引擎 id), default_model (空=引擎默认).
        """
        return self._config.get("soul", {})

    @property
    def soul_default_harness(self) -> str:
        """全局默认 harness(配置驱动,默认 omp)。非法值回落 omp。"""
        h = str(self.soul_config.get("default_harness", "omp") or "omp").strip().lower()
        try:
            from app.services.harness_registry import is_known_harness
            return h if is_known_harness(h) else "omp"
        except Exception:
            return h if h in ("omp", "claude") else "omp"

    # ── Harness（多执行引擎） ──────────────────────────────────────────

    @property
    def harness_config(self) -> dict:
        """多引擎配置(harness 段)。

        Keys:
          commands: {<harness_id>: 可执行文件路径或命令名} —— 命令覆盖链最后一环
                    (npm shim 损坏时指向包内真实 bin, 如 crush)。
        """
        return self._config.get("harness", {})

    def harness_command(self, harness_id: str) -> str:
        """引擎命令覆盖(config.yml harness.commands.<id>)。空串=走 PATH 探测。"""
        raw = str((self.harness_config.get("commands") or {}).get(harness_id, "") or "")
        return raw.strip()

    @property
    def soul_default_model(self) -> str:
        """全局默认模型(空=引擎默认)。"""
        return str(self.soul_config.get("default_model", "") or "").strip()

    @property
    def soul_train_concurrency(self) -> int:
        """RL 训练并行度(harness semaphore 大小)。

        并行批处理 Actor 管道的 LLM 并发上限。默认 4(配合 4-batch 并行自答/评估)。
        LLM 后端承受力强可调高(如 6-8); 弱可调低(如 2)。
        """
        try:
            return max(1, int(self.soul_config.get("train_concurrency", 4) or 4))
        except (TypeError, ValueError):
            return 4


config = Config()


def get_config() -> Config:
    return config
