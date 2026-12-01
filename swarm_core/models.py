"""Multi-model catalog, preset routing, difficulty-tier routing (L1-L4), alias resolution, and fallback chains."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .paths import grok_home, plugin_root

VALID_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
DIFFICULTY_ORDER = ("L1", "L2", "L3", "L4")
DIFFICULTY_ALIASES: Dict[str, str] = {
    "l1": "L1",
    "1": "L1",
    "trivial": "L1",
    "easy": "L1",
    "simple": "L1",
    "low": "L1",
    "l2": "L2",
    "2": "L2",
    "standard": "L2",
    "normal": "L2",
    "medium": "L2",
    "routine": "L2",
    "l3": "L3",
    "3": "L3",
    "complex": "L3",
    "hard": "L3",
    "high": "L3",
    "l4": "L4",
    "4": "L4",
    "hardcore": "L4",
    "critical": "L4",
    "extreme": "L4",
    "expert": "L4",
}

_CATALOG_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_CATALOG_TTL_SEC = 60.0


@dataclass(frozen=True)
class ModelSelection:
    model: str
    effort: Optional[str]
    fallback: List[str]
    source: str  # explicit | alias:<k> | difficulty:<L1..L4> | preset:<name> | default
    difficulty: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model,
            "effort": self.effort,
            "fallback": list(self.fallback),
            "source": self.source,
            "difficulty": self.difficulty,
        }


def normalize_difficulty(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned:
        return None
    tier = DIFFICULTY_ALIASES.get(cleaned)
    if not tier:
        raise ValueError(
            f"invalid difficulty {value!r}; expected L1/L2/L3/L4 (or trivial/standard/complex/hardcore)"
        )
    return tier


def next_difficulty_tier(current: Optional[str]) -> Optional[str]:
    tier = normalize_difficulty(current) or "L2"
    idx = DIFFICULTY_ORDER.index(tier)
    if idx + 1 < len(DIFFICULTY_ORDER):
        return DIFFICULTY_ORDER[idx + 1]
    return None


def max_difficulty_tier(tiers: Iterable[Optional[str]]) -> Optional[str]:
    best_idx = -1
    for t in tiers:
        if not t:
            continue
        try:
            norm = normalize_difficulty(t)
        except ValueError:
            continue
        if norm:
            best_idx = max(best_idx, DIFFICULTY_ORDER.index(norm))
    return DIFFICULTY_ORDER[best_idx] if best_idx >= 0 else None


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def config_search_paths(workspace: Optional[str | Path] = None) -> List[Path]:
    paths: List[Path] = [plugin_root() / "config" / "default-models.json"]
    user_cfg = grok_home() / "swarm-models.json"
    if user_cfg.exists():
        paths.append(user_cfg)
    if workspace:
        proj_cfg = Path(workspace).expanduser().resolve() / ".grok" / "swarm-models.json"
        if proj_cfg.exists():
            paths.append(proj_cfg)
    env_cfg = os.environ.get("GROK_SWARM_MODELS_CONFIG")
    if env_cfg:
        p = Path(env_cfg).expanduser().resolve()
        if p.exists():
            paths.append(p)
    return paths


def load_models_config(workspace: Optional[str | Path] = None) -> Dict[str, Any]:
    merged: Dict[str, Any] = {
        "version": 1,
        "default_preset": "balanced",
        "auto_fallback": True,
        "default_max_turns": 120,
        "auto_continue_on_max_turns": 2,
        "aliases": {},
        "difficulty_routing": {
            "auto_escalate": True,
            "escalate_after_rejects": 2,
            "tiers": {},
        },
        "presets": {},
    }
    loaded_from: List[str] = []
    for path in config_search_paths(workspace):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = _deep_merge(merged, data)
                loaded_from.append(str(path))
        except (OSError, json.JSONDecodeError):
            continue
    merged["_sources"] = loaded_from
    return merged


def save_user_models_config(
    patch: Dict[str, Any],
    *,
    scope: str = "user",
    workspace: Optional[str | Path] = None,
) -> Path:
    """Persist custom presets, aliases, or difficulty_routing overrides to user or project config."""
    if scope == "project":
        if not workspace:
            raise ValueError("workspace is required when scope='project'")
        target = Path(workspace).expanduser().resolve() / ".grok" / "swarm-models.json"
    else:
        target = grok_home() / "swarm-models.json"
    existing: Dict[str, Any] = {}
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}
    merged = _deep_merge(existing, patch)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def parse_grok_models_output(stdout: str) -> Tuple[List[str], Optional[str]]:
    models: List[str] = []
    default_model: Optional[str] = None
    for raw in stdout.splitlines():
        line = raw.strip()
        m_def = re.match(r"^Default model:\s*(.+)$", line)
        if m_def:
            default_model = m_def.group(1).strip()
            continue
        m_item = re.match(r"^[-*]\s+([^\s(]+)(?:\s+\(default\))?", line)
        if m_item:
            model_id = m_item.group(1).strip()
            if model_id and model_id not in models:
                models.append(model_id)
            if line.startswith("*") or "(default)" in line:
                default_model = model_id
    return models, default_model


def read_custom_models_from_toml(workspace: Optional[str | Path] = None) -> Dict[str, Dict[str, Any]]:
    """Read custom `[model.<name>]` entries from ~/.grok/config.toml and project .grok/config.toml."""
    custom: Dict[str, Dict[str, Any]] = {}
    candidates = [grok_home() / "config.toml"]
    if workspace:
        candidates.append(Path(workspace).expanduser().resolve() / ".grok" / "config.toml")
    for cfg_path in candidates:
        if not cfg_path.exists():
            continue
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        models_table = data.get("model")
        if isinstance(models_table, dict):
            for key, entry in models_table.items():
                if not isinstance(entry, dict):
                    continue
                custom[str(key)] = {
                    "id": str(key),
                    "model": str(entry.get("model", key)),
                    "name": str(entry.get("name", key)),
                    "description": str(entry.get("description", "")),
                    "base_url": str(entry.get("base_url", "")),
                    "api_backend": str(entry.get("api_backend", "chat_completions")),
                    "source": str(cfg_path),
                }
    return custom


def discover_available_models(
    workspace: Optional[str | Path] = None,
    *,
    force_refresh: bool = False,
    grok_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """Return available hosted + custom models, default model, presets, and L1-L4 difficulty routing."""
    now = time.time()
    grok_cmd = grok_bin or os.environ.get("GROK_SWARM_GROK_BIN") or "grok"
    hosted: List[str] = []
    default_model: Optional[str] = None
    cli_error: Optional[str] = None

    if not force_refresh and _CATALOG_CACHE["data"] is not None and (now - _CATALOG_CACHE["ts"]) < _CATALOG_TTL_SEC:
        cached = _CATALOG_CACHE["data"]
        hosted = list(cached["hosted_models"])
        default_model = cached["default_model"]
        cli_error = cached["cli_error"]
    else:
        try:
            proc = subprocess.run(
                [grok_cmd, "models"],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            if proc.returncode == 0:
                hosted, default_model = parse_grok_models_output(proc.stdout)
            else:
                cli_error = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
        except OSError as exc:
            cli_error = str(exc)
        _CATALOG_CACHE["ts"] = now
        _CATALOG_CACHE["data"] = {
            "hosted_models": hosted,
            "default_model": default_model,
            "cli_error": cli_error,
        }

    custom = read_custom_models_from_toml(workspace)
    all_models = list(hosted)
    for k in custom:
        if k not in all_models:
            all_models.append(k)

    cfg = load_models_config(workspace)
    return {
        "default_model": default_model,
        "hosted_models": hosted,
        "custom_models": custom,
        "all_models": all_models,
        "cli_error": cli_error,
        "default_preset": cfg.get("default_preset", "balanced"),
        "auto_fallback": bool(cfg.get("auto_fallback", True)),
        "aliases": cfg.get("aliases", {}),
        "difficulty_routing": cfg.get("difficulty_routing", {}),
        "presets": cfg.get("presets", {}),
        "config_sources": cfg.get("_sources", []),
    }


def normalize_effort(effort: Optional[str]) -> Optional[str]:
    if effort is None:
        return None
    val = str(effort).strip().lower()
    if not val:
        return None
    if val not in VALID_EFFORTS:
        raise ValueError(f"invalid reasoning effort {effort!r}; expected one of {', '.join(VALID_EFFORTS)}")
    return val


def _pick_from_role_cfg(
    role_cfg: Dict[str, Any],
    *,
    aliases: Dict[str, str],
    explicit_effort: Optional[str],
    available_models: Optional[List[str]],
    source: str,
    difficulty: Optional[str],
) -> Optional[ModelSelection]:
    raw_fallback = [aliases.get(m, m) for m in (role_cfg.get("fallback") or []) if m]
    effort = normalize_effort(explicit_effort) if explicit_effort is not None else normalize_effort(role_cfg.get("effort"))
    primary = role_cfg.get("model")
    if not primary:
        return None
    primary = aliases.get(primary, primary)
    candidates = [primary] + [m for m in raw_fallback if m != primary]
    if available_models:
        avail_set = set(available_models)
        for idx, cand in enumerate(candidates):
            if cand in avail_set:
                return ModelSelection(
                    model=cand,
                    effort=effort,
                    fallback=[m for m in candidates[idx + 1 :] if m in avail_set],
                    source=source,
                    difficulty=difficulty,
                )
    return ModelSelection(
        model=primary,
        effort=effort,
        fallback=[m for m in raw_fallback if m != primary],
        source=source,
        difficulty=difficulty,
    )


def resolve_model_for_role(
    role: str,
    *,
    preset: Optional[str] = None,
    difficulty: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_effort: Optional[str] = None,
    workspace: Optional[str | Path] = None,
    available_models: Optional[List[str]] = None,
    fallback_default: Optional[str] = None,
) -> ModelSelection:
    """Resolve model, effort, and fallback chain.

    Precedence:
    1. explicit_model (or alias)
    2. difficulty tier (L1/L2/L3/L4) -> difficulty_routing.tiers[tier].roles[role]
    3. preset role mapping -> presets[preset].roles[role]
    4. fallback_default / first available model
    """
    cfg = load_models_config(workspace)
    aliases: Dict[str, str] = cfg.get("aliases", {}) or {}
    presets: Dict[str, Any] = cfg.get("presets", {}) or {}
    diff_tiers: Dict[str, Any] = (cfg.get("difficulty_routing") or {}).get("tiers") or {}

    norm_diff = normalize_difficulty(difficulty)
    active_preset_name = preset or cfg.get("default_preset", "balanced")
    preset_obj = presets.get(active_preset_name) or presets.get("balanced") or {}
    preset_role_cfg = (preset_obj.get("roles") or {}).get(role) or (preset_obj.get("roles") or {}).get("worker") or {}

    tier_role_cfg: Dict[str, Any] = {}
    if norm_diff and norm_diff in diff_tiers:
        t_roles = diff_tiers[norm_diff].get("roles") or {}
        tier_role_cfg = t_roles.get(role) or t_roles.get("worker") or {}

    base_role_cfg = tier_role_cfg or preset_role_cfg
    raw_fallback = [aliases.get(m, m) for m in (base_role_cfg.get("fallback") or []) if m]
    effort = normalize_effort(explicit_effort) if explicit_effort is not None else normalize_effort(base_role_cfg.get("effort"))

    if explicit_model:
        cleaned = explicit_model.strip().lstrip("@")
        if cleaned in aliases:
            chosen = aliases[cleaned]
            source = f"alias:{cleaned}"
        else:
            chosen = cleaned
            source = "explicit"
        fallback = [m for m in raw_fallback if m != chosen]
        return ModelSelection(model=chosen, effort=effort, fallback=fallback, source=source, difficulty=norm_diff)

    if norm_diff and tier_role_cfg:
        picked = _pick_from_role_cfg(
            tier_role_cfg,
            aliases=aliases,
            explicit_effort=explicit_effort,
            available_models=available_models,
            source=f"difficulty:{norm_diff}",
            difficulty=norm_diff,
        )
        if picked is not None:
            return picked

    if preset_role_cfg:
        picked = _pick_from_role_cfg(
            preset_role_cfg,
            aliases=aliases,
            explicit_effort=explicit_effort,
            available_models=available_models,
            source=f"preset:{active_preset_name}",
            difficulty=norm_diff,
        )
        if picked is not None:
            return picked

    chosen = fallback_default or (available_models[0] if available_models else "grok-4.6")
    return ModelSelection(model=chosen, effort=effort, fallback=raw_fallback, source="default", difficulty=norm_diff)


def pick_next_fallback(
    current_model: str,
    fallback_chain: List[str],
    tried_models: Optional[List[str]] = None,
    available_models: Optional[List[str]] = None,
) -> Optional[str]:
    tried = set(tried_models or [])
    tried.add(current_model)
    avail_set = set(available_models) if available_models else None
    for cand in fallback_chain:
        if cand in tried:
            continue
        if avail_set is not None and cand not in avail_set:
            continue
        return cand
    return None


def resolve_max_turns(
    *,
    difficulty: Optional[str] = None,
    explicit_max_turns: Optional[int] = None,
    swarm_max_turns: Optional[int] = None,
    workspace: Optional[str | Path] = None,
) -> int:
    """Resolve per-invocation --max-turns budget: explicit > tier > swarm > config default (120)."""
    if explicit_max_turns is not None and int(explicit_max_turns) > 0:
        return int(explicit_max_turns)
    cfg = load_models_config(workspace)
    norm_diff = normalize_difficulty(difficulty)
    if norm_diff:
        tier_obj = ((cfg.get("difficulty_routing") or {}).get("tiers") or {}).get(norm_diff) or {}
        if tier_obj.get("max_turns") and int(tier_obj["max_turns"]) > 0:
            return int(tier_obj["max_turns"])
    if swarm_max_turns is not None and int(swarm_max_turns) > 0:
        return int(swarm_max_turns)
    return max(1, int(cfg.get("default_max_turns", 120)))
