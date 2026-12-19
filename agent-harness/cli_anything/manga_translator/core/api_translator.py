"""Direct API translation engine reusing desktop MTU configuration (.env + config.json)."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from cli_anything.manga_translator.core.gemlatch_translator import (
    _REFUSAL_PATTERN,
    _build_subset_batch,
    _is_moderation_refusal,
    _load_semantic_linebreak_config,
    _merge_patch,
    _prepare_batch_attachments,
    append_gemlatch_log,
    create_gemlatch_log_path,
    extract_translation_block,
    find_missing_entries,
    load_prompt_instructions,
    resolve_default_prompt_file,
    slice_manifest_batches,
)
from cli_anything.manga_translator.core.glossary import (
    NEW_TERMS_END_MARKER,
    NEW_TERMS_START_MARKER,
    SessionGlossary,
    load_extract_glossary_default,
    parse_new_terms_block,
)
from cli_anything.manga_translator.core.manifest import parse_patch_text
from cli_anything.manga_translator.utils.manga_backend import deep_merge_dict, find_repo_root

_API_REFUSAL_MARKERS = (
    "prohibited_content",
    "content_filter",
    "safety",
    "recitation",
    "blocked",
    "inappropriate",
)

_RPM_LOCK = threading.Lock()
_RPM_LAST_TS: dict[str, float] = {}
_RR_LOCK = threading.Lock()
_RR_COUNTER: dict[str, int] = {}


class ApiTranslateError(RuntimeError):
    """Structured error raised by direct API translation calls."""

    def __init__(
        self,
        message: str,
        *,
        error: str = "api_error",
        exit_code: int = 2,
        refusal: bool = False,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error = error
        self.exit_code = exit_code
        self.refusal = refusal
        self.details = details or {}


@dataclass
class ApiRuntimeSettings:
    provider: str
    translator_name: str
    base_url: str
    model: str
    api_key: str
    candidates: list[dict[str, Any]] = field(default_factory=list)
    strategy: str = "failover"
    max_requests_per_minute: int = 0
    custom_api_params: dict[str, Any] = field(default_factory=dict)
    use_custom_api_params: bool = False
    proxy: Optional[str] = None


def _load_dotenv_best_effort(repo_root: Optional[Path] = None) -> None:
    try:
        from manga_translator.utils.dotenv_utils import load_app_dotenv

        load_app_dotenv(override=True)
        return
    except Exception:
        pass

    root = repo_root
    if root is None:
        try:
            root = find_repo_root()
        except Exception:
            root = None
    if root is None:
        return
    env_path = root / ".env"
    if not env_path.is_file():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                os.environ[k] = v
    except Exception:
        pass


def _read_repo_config_json(repo_root: Optional[Path]) -> dict[str, Any]:
    if repo_root is None:
        return {}
    for name in ("config.json", "config-example.json"):
        p = repo_root / "config" / name
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
    return {}


def _read_custom_api_params(repo_root: Optional[Path]) -> dict[str, Any]:
    if repo_root is None:
        return {}
    for candidate in (
        repo_root / "config" / "custom_api_params.json",
        repo_root / "examples" / "custom_api_params.json",
    ):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
    return {}


def _map_translator_to_provider(translator_name: str) -> Optional[str]:
    norm = str(translator_name or "").strip().lower()
    if norm in {"openai", "openai_hq", "chatgpt", "gpt"}:
        return "openai"
    if norm in {"gemini", "gemini_hq"}:
        return "gemini"
    if norm in {"sakura", "sakura_hq"}:
        return "sakura"
    return None


def _collect_env_candidates(
    provider: str,
    *,
    api_key_env: Optional[str],
    api_base_env: Optional[str],
    model_env: Optional[str],
    default_base: str,
    default_model: str,
    allow_empty_key: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Collect multi-slot rotation endpoints matching ``manga_translator.runtime_api_resolver``."""
    try:
        from manga_translator.runtime_api_resolver import resolve_runtime_api_config

        cfg = resolve_runtime_api_config(
            None,
            feature="translator",
            provider=provider,
            api_key_env=api_key_env,
            api_base_env=api_base_env,
            model_env=model_env,
            fallback_api_key_env=None,
            fallback_api_base_env=None,
            fallback_model_env=None,
            default_api_base=default_base,
            default_model=default_model,
            allow_empty_local_api_key=allow_empty_key,
        )
        cands = [
            {
                "slot": int(ep.slot),
                "api_key": str(ep.api_key or ""),
                "base_url": str(ep.base_url or default_base).rstrip("/"),
                "model": str(ep.model_name or default_model),
            }
            for ep in (cfg.candidates or ())
        ]
        if cands:
            return cands, str(cfg.strategy or "failover")
    except Exception:
        pass

    strategy_env = f"{api_key_env}_ROTATION_STRATEGY" if api_key_env else ""
    strategy = (os.getenv(strategy_env, "failover") or "failover").strip().lower()
    if strategy not in {"failover", "round_robin"}:
        strategy = "failover"

    cands: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    max_slot = 1
    for env_k in os.environ:
        for prefix in (api_key_env, api_base_env, model_env):
            if prefix and env_k.startswith(prefix + "_"):
                suffix = env_k[len(prefix) + 1 :]
                if suffix.isdigit():
                    max_slot = max(max_slot, int(suffix))

    base_primary = (os.getenv(api_base_env, "") if api_base_env else "") or default_base
    model_primary = (os.getenv(model_env, "") if model_env else "") or default_model

    for slot in range(1, max_slot + 1):
        suffix = "" if slot == 1 else f"_{slot}"
        k_val = (os.getenv(f"{api_key_env}{suffix}", "") if api_key_env else "").strip()
        b_val = ((os.getenv(f"{api_base_env}{suffix}", "") if api_base_env else "").strip() or base_primary).rstrip("/")
        m_val = (os.getenv(f"{model_env}{suffix}", "") if model_env else "").strip() or model_primary
        if not k_val:
            if allow_empty_key:
                k_val = "sakura"
            else:
                continue
        sig = (k_val, b_val, m_val)
        if sig in seen:
            continue
        seen.add(sig)
        cands.append({"slot": slot, "api_key": k_val, "base_url": b_val, "model": m_val})

    return cands, strategy


def resolve_api_runtime_settings(
    repo_root: Optional[Path] = None,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    config_overrides: Optional[dict[str, Any]] = None,
) -> ApiRuntimeSettings:
    """Resolve effective API translation settings from desktop MTU ``.env`` + ``config/config.json``."""
    effective_root = repo_root
    if effective_root is None:
        try:
            effective_root = find_repo_root()
        except Exception:
            effective_root = None

    _load_dotenv_best_effort(effective_root)
    cfg = _read_repo_config_json(effective_root)
    if config_overrides:
        cfg = deep_merge_dict(cfg, config_overrides)

    translator_cfg = cfg.get("translator") if isinstance(cfg.get("translator"), dict) else {}
    translator_name = str(translator_cfg.get("translator") or "").strip()

    resolved_provider = _map_translator_to_provider(provider) if provider else _map_translator_to_provider(translator_name)
    if not resolved_provider:
        if (os.getenv("OPENAI_API_KEY") or "").strip():
            resolved_provider = "openai"
        elif (os.getenv("GEMINI_API_KEY") or "").strip():
            resolved_provider = "gemini"
        elif (os.getenv("SAKURA_API_BASE") or "").strip():
            resolved_provider = "sakura"
        else:
            resolved_provider = "openai"

    if resolved_provider == "openai":
        cands, strategy = _collect_env_candidates(
            "openai",
            api_key_env="OPENAI_API_KEY",
            api_base_env="OPENAI_API_BASE",
            model_env="OPENAI_MODEL",
            default_base="https://api.openai.com/v1",
            default_model="gpt-4o",
            allow_empty_key=False,
        )
        default_base = (os.getenv("OPENAI_API_BASE") or "https://api.openai.com/v1").rstrip("/")
        default_model = os.getenv("OPENAI_MODEL") or "gpt-4o"
    elif resolved_provider == "gemini":
        cands, strategy = _collect_env_candidates(
            "gemini",
            api_key_env="GEMINI_API_KEY",
            api_base_env="GEMINI_API_BASE",
            model_env="GEMINI_MODEL",
            default_base="https://generativelanguage.googleapis.com",
            default_model="gemini-2.0-flash",
            allow_empty_key=False,
        )
        default_base = (os.getenv("GEMINI_API_BASE") or "https://generativelanguage.googleapis.com").rstrip("/")
        default_model = os.getenv("GEMINI_MODEL") or "gemini-2.0-flash"
    elif resolved_provider == "sakura":
        cands, strategy = _collect_env_candidates(
            "sakura",
            api_key_env="SAKURA_API_KEY",
            api_base_env="SAKURA_API_BASE",
            model_env="SAKURA_MODEL",
            default_base="http://127.0.0.1:8080/v1",
            default_model="sakura",
            allow_empty_key=True,
        )
        default_base = (os.getenv("SAKURA_API_BASE") or "http://127.0.0.1:8080/v1").rstrip("/")
        default_model = os.getenv("SAKURA_MODEL") or "sakura"
    else:
        raise ApiTranslateError(
            f"Unsupported API provider '{resolved_provider}'. Expected openai, gemini, or sakura.",
            error="api_config_error",
            exit_code=2,
        )

    if base_url or model:
        override_base = str(base_url).rstrip("/") if base_url else None
        override_model = str(model) if model else None
        for c in cands:
            if override_base:
                c["base_url"] = override_base
            if override_model:
                c["model"] = override_model

    primary_key = cands[0]["api_key"] if cands else ""
    primary_base = (cands[0]["base_url"] if cands else (str(base_url).rstrip("/") if base_url else default_base))
    primary_model = (cands[0]["model"] if cands else (str(model) if model else default_model))

    use_custom_params = bool(cfg.get("use_custom_api_params", False))
    custom_params = _read_custom_api_params(effective_root) if use_custom_params else {}
    max_rpm = int(translator_cfg.get("max_requests_per_minute") or 0)
    proxy = (os.getenv("OPENAI_HTTP_PROXY") or "").strip() or None

    return ApiRuntimeSettings(
        provider=resolved_provider,
        translator_name=translator_name or resolved_provider,
        base_url=primary_base,
        model=primary_model,
        api_key=primary_key,
        candidates=cands,
        strategy=strategy,
        max_requests_per_minute=max_rpm,
        custom_api_params=custom_params,
        use_custom_api_params=use_custom_params,
        proxy=proxy,
    )


def inspect_api_config(
    repo_root: Optional[Path] = None,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    config_overrides: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Return a sanitized summary of resolved desktop API settings (never exposes raw API keys)."""
    settings = resolve_api_runtime_settings(
        repo_root=repo_root,
        provider=provider,
        model=model,
        base_url=base_url,
        config_overrides=config_overrides,
    )
    has_key = bool(settings.candidates) and bool(settings.api_key)
    return {
        "ok": has_key,
        "provider": settings.provider,
        "translator_name": settings.translator_name,
        "base_url": settings.base_url,
        "model": settings.model,
        "has_api_key": has_key,
        "slot_count": len(settings.candidates),
        "strategy": settings.strategy,
        "max_requests_per_minute": settings.max_requests_per_minute,
        "use_custom_api_params": settings.use_custom_api_params,
        "error": None if has_key else "api_key_missing",
    }


def _throttle_rpm(key: str, max_rpm: int) -> None:
    if max_rpm <= 0:
        return
    min_interval = 60.0 / float(max_rpm)
    with _RPM_LOCK:
        now = time.monotonic()
        last = _RPM_LAST_TS.get(key, 0.0)
        next_ts = max(now, last + min_interval)
        wait = next_ts - now
        _RPM_LAST_TS[key] = next_ts
    if wait > 0:
        time.sleep(wait)


def _order_candidates(settings: ApiRuntimeSettings) -> list[dict[str, Any]]:
    cands = list(settings.candidates)
    if len(cands) <= 1 or settings.strategy != "round_robin":
        return cands
    rr_key = f"{settings.provider}:{settings.model}"
    with _RR_LOCK:
        idx = _RR_COUNTER.get(rr_key, 0) % len(cands)
        _RR_COUNTER[rr_key] = idx + 1
    return cands[idx:] + cands[:idx]


def _default_http_post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_sec: float,
    proxy: Optional[str] = None,
) -> tuple[int, dict[str, Any], str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    handlers: list[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=float(timeout_sec)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {}, raw
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {}
        return int(exc.code), parsed if isinstance(parsed, dict) else {}, raw


def _encode_image_base64(path: str) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")


def _extract_safe_openai_custom_params(custom_params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(custom_params, dict):
        return {}
    block = custom_params.get("openai") if isinstance(custom_params.get("openai"), dict) else custom_params
    reserved = {"model", "messages", "stream"}
    out: dict[str, Any] = {}
    for k, v in block.items():
        if k in reserved or k in {"gemini", "sakura", "common"} or isinstance(v, dict) and k in {"gemini", "sakura"}:
            continue
        out[k] = v
    return out


def _extract_safe_gemini_generation_config(custom_params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(custom_params, dict):
        return {}
    block = custom_params.get("gemini") if isinstance(custom_params.get("gemini"), dict) else {}
    gen = block.get("generationConfig") if isinstance(block.get("generationConfig"), dict) else {}
    if gen:
        return dict(gen)
    allowed = {"temperature", "topP", "topK", "maxOutputTokens", "thinkingConfig"}
    return {k: v for k, v in block.items() if k in allowed}


def _build_openai_request(
    system_prompt: str,
    user_prompt: str,
    *,
    candidate: dict[str, Any],
    attach_files: Optional[list[str]],
    custom_params: dict[str, Any],
    context_turns: Optional[list[dict[str, Any]]] = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    base = str(candidate["base_url"]).rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {candidate['api_key']}",
    }
    if attach_files:
        user_content: Any = [{"type": "text", "text": user_prompt}]
        for fp in attach_files:
            if fp and Path(fp).is_file():
                b64 = _encode_image_base64(fp)
                user_content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    }
                )
    else:
        user_content = user_prompt

    messages: list[dict[str, Any]] = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})
    for turn in context_turns or []:
        u_tsv = str(turn.get("user_tsv") or "").strip()
        a_tsv = str(turn.get("assistant_tsv") or "").strip()
        if u_tsv and a_tsv:
            messages.append({"role": "user", "content": u_tsv})
            messages.append({"role": "assistant", "content": a_tsv})
    messages.append({"role": "user", "content": user_content})

    payload: dict[str, Any] = {
        "model": candidate["model"],
        "messages": messages,
        "stream": False,
    }
    for k, v in _extract_safe_openai_custom_params(custom_params).items():
        payload.setdefault(k, v)
    return url, headers, payload


def _build_gemini_request(
    system_prompt: str,
    user_prompt: str,
    *,
    candidate: dict[str, Any],
    attach_files: Optional[list[str]],
    custom_params: dict[str, Any],
    context_turns: Optional[list[dict[str, Any]]] = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    base = str(candidate["base_url"]).rstrip("/")
    model = str(candidate["model"])
    if ":generateContent" in base:
        url = base
    elif base.endswith("/v1beta") or base.endswith("/v1"):
        url = f"{base}/models/{model}:generateContent"
    else:
        url = f"{base}/v1beta/models/{model}:generateContent"
    sep = "&" if "?" in url else "?"
    url = f"{url}{sep}key={candidate['api_key']}"
    headers = {"Content-Type": "application/json"}

    parts: list[dict[str, Any]] = [{"text": user_prompt}]
    for fp in attach_files or []:
        if fp and Path(fp).is_file():
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": _encode_image_base64(fp),
                    }
                }
            )

    contents: list[dict[str, Any]] = []
    for turn in context_turns or []:
        u_tsv = str(turn.get("user_tsv") or "").strip()
        a_tsv = str(turn.get("assistant_tsv") or "").strip()
        if u_tsv and a_tsv:
            contents.append({"role": "user", "parts": [{"text": u_tsv}]})
            contents.append({"role": "model", "parts": [{"text": a_tsv}]})
    contents.append({"role": "user", "parts": parts})

    payload: dict[str, Any] = {
        "contents": contents,
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "OFF"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "OFF"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "OFF"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "OFF"},
        ],
    }
    if system_prompt.strip():
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    gen_cfg = _extract_safe_gemini_generation_config(custom_params)
    if gen_cfg:
        payload["generationConfig"] = gen_cfg
    return url, headers, payload


def _parse_openai_response(data: dict[str, Any]) -> tuple[str, Optional[str]]:
    choices = data.get("choices") or []
    if not choices:
        return "", "empty_choices"
    first = choices[0] if isinstance(choices[0], dict) else {}
    finish = str(first.get("finish_reason") or "").lower()
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, list):
        text = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    else:
        text = str(content or "")
    if finish == "content_filter":
        return text, "content_filter"
    return text, None


def _parse_gemini_response(data: dict[str, Any]) -> tuple[str, Optional[str]]:
    prompt_fb = data.get("promptFeedback") if isinstance(data.get("promptFeedback"), dict) else {}
    block_reason = str(prompt_fb.get("blockReason") or "").strip()
    if block_reason:
        return "", block_reason
    cands = data.get("candidates") or []
    if not cands:
        return "", "empty_candidates"
    first = cands[0] if isinstance(cands[0], dict) else {}
    finish = str(first.get("finishReason") or "").strip().upper()
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") or []
    text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
    if finish in {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"} and not text.strip():
        return text, finish
    return text, None


def call_api_translate(
    system_prompt: str,
    user_prompt: str,
    *,
    settings: ApiRuntimeSettings,
    attach_files: Optional[list[str]] = None,
    timeout_sec: int = 180,
    http_post_fn: Optional[Callable[..., tuple[int, dict[str, Any], str]]] = None,
    context_turns: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Execute one direct API call with RPM throttling and multi-slot failover."""
    ordered = _order_candidates(settings)
    if not ordered:
        raise ApiTranslateError(
            f"No API key configured for provider '{settings.provider}'. "
            "Configure your API key in desktop MTU (.env / Settings) or pass --api-provider.",
            error="api_config_error",
            exit_code=2,
        )

    post_fn = http_post_fn or _default_http_post
    last_error: Optional[ApiTranslateError] = None

    for cand in ordered:
        _throttle_rpm(f"{settings.provider}:{cand['model']}", settings.max_requests_per_minute)
        if settings.provider == "gemini":
            url, headers, payload = _build_gemini_request(
                system_prompt,
                user_prompt,
                candidate=cand,
                attach_files=attach_files,
                custom_params=settings.custom_api_params,
                context_turns=context_turns,
            )
        else:
            url, headers, payload = _build_openai_request(
                system_prompt,
                user_prompt,
                candidate=cand,
                attach_files=attach_files,
                custom_params=settings.custom_api_params,
                context_turns=context_turns,
            )

        try:
            status_code, resp_json, raw_text = post_fn(
                url,
                headers,
                payload,
                float(timeout_sec),
                settings.proxy,
            )
        except Exception as exc:
            last_error = ApiTranslateError(
                f"API network error on {settings.provider} slot #{cand['slot']}: {exc}",
                error="api_network_error",
                exit_code=2,
                details={"provider": settings.provider, "slot": cand["slot"]},
            )
            continue

        if status_code >= 400:
            err_excerpt = raw_text[:400]
            lower_err = err_excerpt.lower()
            if status_code in {401, 403}:
                last_error = ApiTranslateError(
                    f"API auth error (HTTP {status_code}) on {settings.provider} slot #{cand['slot']}: {err_excerpt}",
                    error="api_auth_error",
                    exit_code=2,
                    details={"status_code": status_code, "slot": cand["slot"]},
                )
                continue
            if status_code == 429:
                last_error = ApiTranslateError(
                    f"API rate limited (HTTP 429) on {settings.provider} slot #{cand['slot']}: {err_excerpt}",
                    error="api_rate_limited",
                    exit_code=15,
                    details={"status_code": status_code, "slot": cand["slot"]},
                )
                continue
            if any(m in lower_err for m in _API_REFUSAL_MARKERS):
                raise ApiTranslateError(
                    f"API content policy refusal (HTTP {status_code}): {err_excerpt}",
                    error="api_refusal",
                    exit_code=2,
                    refusal=True,
                    details={"status_code": status_code, "slot": cand["slot"]},
                )
            last_error = ApiTranslateError(
                f"API HTTP {status_code} on {settings.provider} slot #{cand['slot']}: {err_excerpt}",
                error="api_http_error",
                exit_code=2,
                details={"status_code": status_code, "slot": cand["slot"]},
            )
            continue

        if settings.provider == "gemini":
            reply_text, block_flag = _parse_gemini_response(resp_json)
        else:
            reply_text, block_flag = _parse_openai_response(resp_json)

        if block_flag and block_flag.lower() not in {"empty_choices", "empty_candidates"}:
            raise ApiTranslateError(
                f"API response blocked ({block_flag}) on {settings.provider} slot #{cand['slot']}.",
                error="api_refusal",
                exit_code=2,
                refusal=True,
                details={"block_reason": block_flag, "slot": cand["slot"]},
            )

        if not reply_text.strip():
            last_error = ApiTranslateError(
                f"Empty API response ({block_flag or 'blank'}) on {settings.provider} slot #{cand['slot']}.",
                error="api_empty_response",
                exit_code=2,
                details={"slot": cand["slot"]},
            )
            continue

        if _REFUSAL_PATTERN.search(reply_text) and "<<<TRANSLATIONS_START>>>" not in reply_text:
            raise ApiTranslateError(
                f"API model refusal: {reply_text[:300]}",
                error="api_refusal",
                exit_code=2,
                refusal=True,
                details={"slot": cand["slot"], "reply_excerpt": reply_text[:300]},
            )

        return {
            "summary": reply_text,
            "provider": settings.provider,
            "model": cand["model"],
            "slot": cand["slot"],
            "usage": resp_json.get("usage") or resp_json.get("usageMetadata") or {},
        }

    assert last_error is not None
    raise last_error


def build_api_prompts(
    batch: dict[str, Any],
    *,
    target_lang: str,
    prompt_instructions: str,
    glossary: Optional[dict[str, str]] = None,
    batch_index: int = 1,
    total_batches: int = 1,
    is_retry: bool = False,
    line_break_instructions: str = "",
    multimodal: bool = False,
    extract_glossary: bool = False,
) -> tuple[str, str]:
    """Build ``(system_prompt, user_prompt)`` for stateless direct API translation."""
    sys_parts: list[str] = [
        f"You are translating manga dialogue into target language: {target_lang}.",
        "STRICT OUTPUT RULES:",
        "1. Preserve the EXACT structure and IDs (`#D` with `D0`, `D1`... and `#P<n>` with integer region IDs).",
    ]
    if line_break_instructions:
        sys_parts.append(
            "2. Input rows include `L<n>` (original_region_count): `<ID>\\tL<n>\\t<source>`. "
            "Output strictly `<ID>\\t<translation>` (do NOT repeat `L<n>`), inserting `[BR]` per the semantic line-break rules."
        )
    else:
        sys_parts.append(
            "2. Output strictly `<ID>\\t<translation>` (escape literal newlines as `\\n` or `[BR]`)."
        )
    sys_parts.append("3. Do NOT skip any ID. Output ONLY translated text (no notes, explanations, or original text).")
    sys_parts.append(
        "4. Wrap the complete TSV strictly between `<<<TRANSLATIONS_START>>>` and `<<<TRANSLATIONS_END>>>`."
    )
    sys_parts.append(
        "COHERENCE RULES:\n"
        "- Read all bubbles on the page together first; when adjacent bubbles form a split sentence "
        "(e.g., ending with `を/が/て/から/けど/のに/…`), translate as one natural Chinese sentence "
        "and split cleanly back into their original IDs WITHOUT repeating subjects/conjunctions.\n"
        "- Use Japanese first-person pronouns (`俺/僕/私/あたし`) and sentence endings to keep "
        "speaker identity, gender tone, and honorifics consistent."
    )
    if multimodal:
        sys_parts.append(
            "5. Attached manga page image(s) provide visual context for speaker gender, tone, and SFX. Use them only to improve translation accuracy."
        )
    if extract_glossary:
        sys_parts.append(
            f"6. If new recurring proper nouns/names appear, append a glossary block wrapped between `{NEW_TERMS_START_MARKER}` and `{NEW_TERMS_END_MARKER}` "
            "with TSV rows `Category\\tOriginal\\tTranslation` (Category in: Person, Location, Org, Item, Skill, Work)."
        )
    if prompt_instructions.strip():
        rendered_prompt = prompt_instructions.strip().replace("{{{target_lang}}}", target_lang)
        sys_parts.append(f"\nTRANSLATION GUIDELINES:\n{rendered_prompt}")
    if line_break_instructions.strip():
        sys_parts.append(f"\nSEMANTIC LINE-BREAK RULES ([BR]):\n{line_break_instructions.strip()}")
    if glossary:
        gl_lines = [f"{k} => {v}" for k, v in glossary.items()]
        sys_parts.append("\nGLOSSARY (use these exact translations):\n" + "\n".join(gl_lines))

    system_prompt = "\n".join(sys_parts)
    header = f"Batch: {batch_index}/{total_batches}" + (" (MISSING-ENTRY RETRY)" if is_retry else "")
    user_prompt = f"{header}\n\nSOURCE TSV TO TRANSLATE:\n{batch['tsv']}\n"
    return system_prompt, user_prompt


def translate_via_api(
    project: dict[str, Any],
    manifest: dict[str, Any],
    *,
    target_lang: str = "CHS",
    prompt_file: Optional[str] = None,
    batch_regions: int = 150,
    batch_pages: int = 5,
    max_retries: int = 3,
    timeout_sec: int = 180,
    on_batch_done: Optional[Callable[[int, int, dict[str, Any], dict[str, Any]], None]] = None,
    skip_on_refusal: bool = True,
    semantic_linebreak: Optional[bool] = None,
    multimodal: bool = False,
    multimodal_max_size: int = 1280,
    glossary_file: Optional[str] = None,
    extract_glossary: Optional[bool] = None,
    save_glossary: bool = False,
    save_glossary_name: Optional[str] = None,
    api_provider: Optional[str] = None,
    api_model: Optional[str] = None,
    api_base: Optional[str] = None,
    call_fn: Optional[Callable[..., dict[str, Any]]] = None,
    repo_root: Optional[Path] = None,
    context_size: Optional[int] = None,
) -> dict[str, Any]:
    """Translate an exported Compact TSV manifest in batches via direct API calls."""
    effective_root = repo_root
    if effective_root is None:
        try:
            effective_root = find_repo_root()
        except Exception:
            effective_root = None

    settings = resolve_api_runtime_settings(
        repo_root=effective_root,
        provider=api_provider,
        model=api_model,
        base_url=api_base,
        config_overrides=project.get("config_overrides") if isinstance(project.get("config_overrides"), dict) else None,
    )
    if call_fn is None and not settings.candidates:
        raise ApiTranslateError(
            f"No API key configured for provider '{settings.provider}'. "
            "Configure your API key in desktop MTU (.env) or pass --api-provider.",
            error="api_config_error",
            exit_code=2,
        )

    prompt_instructions = load_prompt_instructions(prompt_file, repo_root=effective_root)
    resolved_prompt = resolve_default_prompt_file(prompt_file, repo_root=effective_root)
    cfg_lb_enabled, cfg_lb_prompt = _load_semantic_linebreak_config(effective_root)
    use_semantic_lb = cfg_lb_enabled if semantic_linebreak is None else bool(semantic_linebreak)
    lb_instructions = cfg_lb_prompt if use_semantic_lb else ""
    extra_glossary = project.get("glossary") if isinstance(project.get("glossary"), dict) else {}
    use_extract_glossary = (
        load_extract_glossary_default(effective_root) if extract_glossary is None else bool(extract_glossary)
    )
    session_glossary = SessionGlossary()
    session_glossary.load_initial(glossary_file, repo_root=effective_root, extra_flat=extra_glossary)

    batches = slice_manifest_batches(
        manifest,
        max_regions_per_batch=batch_regions,
        include_line_counts=use_semantic_lb,
        max_pages=max(1, int(batch_pages)) if batch_pages else None,
    )
    log_path = create_gemlatch_log_path("cli_api", repo_root=effective_root)
    append_gemlatch_log(
        log_path,
        {
            "event": "api_session_start",
            "provider": settings.provider,
            "model": settings.model,
            "base_url": settings.base_url,
            "slot_count": len(settings.candidates),
            "total_batches": len(batches),
            "target_lang": target_lang,
            "prompt_file": resolved_prompt,
            "semantic_linebreak": use_semantic_lb,
            "multimodal": bool(multimodal),
            "extract_glossary": use_extract_glossary,
            "save_glossary": bool(save_glossary),
        },
    )

    if not batches:
        session_glossary.clear()
        return {
            "ok": True,
            "via": "api",
            "provider": settings.provider,
            "model": settings.model,
            "batches": 0,
            "translated_dedup": 0,
            "translated_regions": 0,
            "missing": {"missing_dedup": [], "missing_regions": [], "missing_count": 0},
            "skipped_batches": [],
            "extracted_terms_count": 0,
            "saved_glossary_path": "",
            "log_file": str(log_path) if log_path else "",
            "patch": {"dedup": {}, "pages": {}},
        }

    caller = call_fn or call_api_translate
    combined_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
    skipped_batches: list[dict[str, Any]] = []
    extracted_terms_count = 0
    from cli_anything.manga_translator.core.manifest import (
        build_prev_context_turns,
        load_context_size_default,
    )

    effective_ctx_size = (
        load_context_size_default(effective_root) if context_size is None else max(0, int(context_size))
    )

    saved_glossary_path = ""
    try:
        with tempfile.TemporaryDirectory(prefix="mtu_api_mm_") as mm_tmp:
            mm_dir = Path(mm_tmp)
            for idx, batch in enumerate(batches, start=1):
                batch_patch: dict[str, Any] = {"dedup": {}, "pages": {}}
                batch_texts = list((batch.get("dedup_entries") or {}).values()) + [
                    t for rows in (batch.get("pages") or {}).values() for _rid, t in rows
                ]
                attachments: list[str] = []
                if multimodal:
                    attachments = _prepare_batch_attachments(project, batch, mm_dir, max_size=multimodal_max_size)

                batch_page_keys = sorted(int(k) for k in (batch.get("pages") or {}).keys())
                ctx_turns = (
                    build_prev_context_turns(project, min(batch_page_keys), context_size=effective_ctx_size)
                    if (batch_page_keys and effective_ctx_size > 0)
                    else []
                )

                cur_batch = batch
                last_refusal = False
                missing_info: dict[str, Any] = {"missing_dedup": [], "missing_regions": [], "missing_count": 0}

                for attempt in range(max(0, int(max_retries)) + 1):
                    matched_gl = session_glossary.match_for_texts(batch_texts)
                    sys_prompt, usr_prompt = build_api_prompts(
                        cur_batch,
                        target_lang=target_lang,
                        prompt_instructions=prompt_instructions,
                        glossary=matched_gl,
                        batch_index=idx,
                        total_batches=len(batches),
                        is_retry=(attempt > 0),
                        line_break_instructions=lb_instructions,
                        multimodal=bool(attachments and attempt == 0),
                        extract_glossary=use_extract_glossary,
                    )
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "api_batch_request",
                            "batch": idx,
                            "total_batches": len(batches),
                            "attempt": attempt,
                            "region_count": cur_batch.get("region_count", 0),
                            "attachments": len(attachments) if attempt == 0 else 0,
                        },
                    )
                    try:
                        report = caller(
                            sys_prompt,
                            usr_prompt,
                            settings=settings,
                            attach_files=(attachments if (attachments and attempt == 0) else None),
                            timeout_sec=timeout_sec,
                            context_turns=ctx_turns or None,
                        )
                    except ApiTranslateError as exc:
                        append_gemlatch_log(
                            log_path,
                            {
                                "event": "api_batch_error",
                                "batch": idx,
                                "attempt": attempt,
                                "error": exc.error,
                                "refusal": exc.refusal,
                                "message": str(exc)[:500],
                            },
                        )
                        if exc.error in {"api_config_error", "api_auth_error"}:
                            raise
                        last_refusal = last_refusal or exc.refusal or _is_moderation_refusal(str(exc))
                        if not skip_on_refusal and attempt >= max(0, int(max_retries)):
                            raise
                        continue

                    if use_extract_glossary:
                        extracted_terms_count += session_glossary.merge_terms(parse_new_terms_block(report))
                    block = extract_translation_block(report)
                    parsed = parse_patch_text(block) if block else {"dedup": {}, "pages": {}}
                    _merge_patch(batch_patch, parsed)
                    missing_info = find_missing_entries(batch, batch_patch)
                    append_gemlatch_log(
                        log_path,
                        {
                            "event": "api_batch_response",
                            "batch": idx,
                            "attempt": attempt,
                            "has_block": bool(block),
                            "missing_count": missing_info["missing_count"],
                            "slot": report.get("slot") if isinstance(report, dict) else None,
                        },
                    )
                    if missing_info["missing_count"] == 0:
                        break
                    cur_batch = _build_subset_batch(batch, missing_info)

                if missing_info["missing_count"] > 0:
                    if skip_on_refusal:
                        skipped_batches.append(
                            {
                                "batch": idx,
                                "pages": sorted((batch.get("pages") or {}).keys()),
                                "missing_count": missing_info["missing_count"],
                                "refusal": last_refusal,
                            }
                        )
                    else:
                        raise ApiTranslateError(
                            f"API batch {idx}/{len(batches)} still missing {missing_info['missing_count']} entries after {max_retries} retries.",
                            error="api_incomplete_translation",
                            exit_code=2,
                            details={"batch": idx, "missing": missing_info},
                        )

                _merge_patch(combined_patch, batch_patch)
                if on_batch_done is not None:
                    on_batch_done(idx, len(batches), batch_patch, missing_info)
    finally:
        if save_glossary and session_glossary.count() > 0:
            pages_list = project.get("pages") or []
            default_name = save_glossary_name or (
                Path(pages_list[0]["image_path"]).expanduser().resolve().parent.name
                if pages_list and pages_list[0].get("image_path")
                else (project.get("name") or "auto_glossary")
            )
            saved_glossary_path = str(session_glossary.save_to(str(default_name), repo_root=effective_root))
        session_glossary.clear()

    full_missing = find_missing_entries(
        {
            "expected_dedup_ids": list((manifest.get("entries") or {}).get("dedup", {}).keys()),
            "expected_page_regions": [
                [int(pidx), int(row["id"])]
                for pidx, rows in (manifest.get("entries") or {}).get("pages", {}).items()
                for row in rows
            ],
        },
        combined_patch,
    )
    translated_regions = sum(len(v) for v in combined_patch["pages"].values())
    append_gemlatch_log(
        log_path,
        {
            "event": "api_session_end",
            "batches": len(batches),
            "translated_dedup": len(combined_patch["dedup"]),
            "translated_regions": translated_regions,
            "missing_count": full_missing["missing_count"],
            "skipped_batches": len(skipped_batches),
            "extracted_terms_count": extracted_terms_count,
            "saved_glossary_path": saved_glossary_path,
        },
    )
    return {
        "ok": True,
        "via": "api",
        "provider": settings.provider,
        "model": settings.model,
        "batches": len(batches),
        "translated_dedup": len(combined_patch["dedup"]),
        "translated_regions": translated_regions,
        "missing": full_missing,
        "skipped_batches": skipped_batches,
        "extracted_terms_count": extracted_terms_count,
        "saved_glossary_path": saved_glossary_path,
        "log_file": str(log_path) if log_path else "",
        "patch": combined_patch,
    }
