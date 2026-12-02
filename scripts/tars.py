#!/usr/bin/env python3
"""Deterministic state, URL hashing, decay scoring, and index helper for TARS."""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_DECAY_LAMBDA = 0.003
DEFAULT_STALE_DAYS = 7
ACTIVE_THRESHOLD = 0.45
PROBATION_THRESHOLD = 0.25

DEFAULT_PATTERN_MIN_OCCURRENCES = 2
DEFAULT_PATTERN_MIN_RATE = 0.50
DEFAULT_PATTERN_WINDOW = 20

VALID_SOURCES = ("user", "agent")
VALID_KINDS = ("toolchain", "environment", "validation", "workflow", "preference")
AGENT_ALLOWED_KINDS = ("toolchain", "environment", "validation", "workflow")
CANONICAL_EXTENSION_TAGS = (
    "unit-tests",
    "integration-tests",
    "docs",
    "validation",
    "error-handling",
    "types",
    "refactor",
    "cli",
    "logging",
    "security",
    "ui",
)
_EXTENSION_ALIASES = {
    "unittest": "unit-tests",
    "unittests": "unit-tests",
    "unit-test": "unit-tests",
    "test": "unit-tests",
    "tests": "unit-tests",
    "pytest": "unit-tests",
    "widget-test": "unit-tests",
    "widget-tests": "unit-tests",
    "integration-test": "integration-tests",
    "e2e": "integration-tests",
    "e2e-test": "integration-tests",
    "e2e-tests": "integration-tests",
    "doc": "docs",
    "documentation": "docs",
    "readme": "docs",
    "docstring": "docs",
    "docstrings": "docs",
    "dartdoc": "docs",
    "validate": "validation",
    "input-validation": "validation",
    "schema-validation": "validation",
    "error": "error-handling",
    "errors": "error-handling",
    "exception": "error-handling",
    "exceptions": "error-handling",
    "retry": "error-handling",
    "retries": "error-handling",
    "type": "types",
    "typing": "types",
    "type-hint": "types",
    "type-hints": "types",
    "interface": "types",
    "interfaces": "types",
    "cleanup": "refactor",
    "refactoring": "refactor",
    "flag": "cli",
    "flags": "cli",
    "args": "cli",
    "command-line": "cli",
    "log": "logging",
    "logs": "logging",
    "telemetry": "logging",
    "metrics": "logging",
    "auth": "security",
    "permission": "security",
    "permissions": "security",
    "sanitization": "security",
    "style": "ui",
    "styling": "ui",
    "layout": "ui",
    "a11y": "ui",
    "accessibility": "ui",
}

_SCP_RE = re.compile(r"^(?:(?P<user>[^@:/\\]+)@)?(?P<host>[^:/\\]+):(?P<path>.+)$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_LEARNING_ID_RE = re.compile(r"^([A-Z])(\d+)(?:_.*)?\.md$")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-(?:live|test|proj)?-?[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(?:password|passwd|api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{4,}"
    ),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
)


def contains_secret(text: str) -> bool:
    """Return True if text appears to contain an API key, token, private key, or password."""
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48].strip("-")
    return slug or "rule"


def normalize_extension_tag(tag: str) -> str:
    """Normalize extension label to canonical kebab-case tag or custom:<slug>."""
    raw = (tag or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("custom:"):
        rest = raw.split(":", 1)[1].strip()
        slug = re.sub(r"[^a-z0-9]+", "-", rest).strip("-")
        return f"custom:{slug}" if slug else ""
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if not slug:
        return ""
    if slug in CANONICAL_EXTENSION_TAGS:
        return slug
    if slug in _EXTENSION_ALIASES:
        return _EXTENSION_ALIASES[slug]
    return f"custom:{slug}"


def _parse_date(value: str | _dt.date | None) -> _dt.date:
    if isinstance(value, _dt.date) and not isinstance(value, _dt.datetime):
        return value
    if not value:
        return _dt.date.today()
    return _dt.date.fromisoformat(str(value).strip())


def _canonical_fs_path(path: str | Path) -> str:
    resolved = os.path.realpath(os.fspath(path)).replace("\\", "/")
    if len(resolved) > 1:
        resolved = resolved.rstrip("/")
    return resolved


def _lowercase_authority_host(authority: str, strip_ssh_port: bool = False) -> str:
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    if authority.startswith("["):
        end_bracket = authority.find("]")
        if end_bracket != -1:
            host = authority[: end_bracket + 1].lower()
            rest = authority[end_bracket + 1 :]
            if strip_ssh_port and rest == ":22":
                rest = ""
            return host + rest
    if ":" in authority:
        host, port = authority.rsplit(":", 1)
        if strip_ssh_port and port == "22":
            return host.lower()
        return f"{host.lower()}:{port}"
    return authority.lower()


def normalize_remote_url(url: str) -> str:
    """Normalize a Git remote URL so HTTPS, SSH, .git, and trailing-/ forms match."""
    raw = (url or "").strip()
    if not raw:
        return ""

    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        scheme_lower = scheme.lower()
        authority, _, path = rest.partition("/")
        host = _lowercase_authority_host(
            authority, strip_ssh_port=(scheme_lower == "ssh")
        )
        normalized = f"{host}/{path}" if path else host
    elif not _WIN_DRIVE_RE.match(raw):
        scp_match = _SCP_RE.match(raw)
        if scp_match:
            host = scp_match.group("host").lower()
            path = scp_match.group("path").lstrip("/")
            normalized = f"{host}/{path}" if path else host
        else:
            normalized = raw.replace("\\", "/")
    else:
        normalized = raw.replace("\\", "/")

    normalized = normalized.rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    normalized = normalized.rstrip("/")
    return normalized


def _run_git(repo_path: str | Path, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", os.fspath(repo_path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _strip_yaml_comment(raw: str) -> str:
    in_quote: str | None = None
    for idx, ch in enumerate(raw):
        if ch in ("'", '"') and (idx == 0 or raw[idx - 1] != "\\"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx].rstrip()
    return raw.strip()


def _parse_yaml_scalar(raw: str) -> Any:
    cleaned = _strip_yaml_comment(raw)
    if cleaned == "":
        return ""
    if cleaned.startswith("[") and cleaned.endswith("]"):
        inner = cleaned[1:-1].strip()
        if not inner:
            return []
        return [_unquote(part.strip()) for part in inner.split(",") if part.strip()]
    low = cleaned.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"-?\d+", cleaned):
        return int(cleaned)
    if re.fullmatch(r"-?\d+\.\d+", cleaned):
        return float(cleaned)
    return _unquote(cleaned)


def _unquote(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def parse_yaml_mapping(text: str) -> dict[str, Any]:
    """Parse simple flat and single-level nested YAML mappings using stdlib only."""
    data: dict[str, Any] = {}
    current_block: dict[str, Any] | None = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key = key.strip()
        if indent > 0 and current_block is not None:
            current_block[key] = _parse_yaml_scalar(val)
            continue
        parsed_val = _parse_yaml_scalar(val)
        if parsed_val == "" and _strip_yaml_comment(val) == "":
            nested: dict[str, Any] = {}
            data[key] = nested
            current_block = nested
        else:
            data[key] = parsed_val
            current_block = None
    return data


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Return (frontmatter_dict, body) from Markdown text."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    fm_text = match.group(1)
    body = text[match.end() :]
    return parse_yaml_mapping(fm_text), body


def _format_yaml_value(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float):
        return f"{val:.2f}"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(str(item) for item in val) + "]"
    s = str(val)
    if s == "" or any(ch in s for ch in (":", "#", "[", "]")):
        escaped = s.replace('"', '\\"')
        return f'"{escaped}"'
    return s


def update_frontmatter_fields(text: str, updates: dict[str, Any]) -> str:
    """Update top-level scalar/list keys in YAML frontmatter without disturbing body."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        lines = ["---"]
        for key, val in updates.items():
            lines.append(f"{key}: {_format_yaml_value(val)}")
        lines.append("---")
        return "\n".join(lines) + "\n" + text

    fm_lines = match.group(1).splitlines()
    body = text[match.end() :]
    remaining = dict(updates)
    out_lines: list[str] = []

    for line in fm_lines:
        if line.strip() and not line.startswith((" ", "\t", "#")) and ":" in line:
            key, _, rest = line.partition(":")
            key_clean = key.strip()
            if key_clean in remaining:
                val_str = _format_yaml_value(remaining.pop(key_clean))
                comment = ""
                if "#" in rest:
                    stripped_val = _strip_yaml_comment(rest)
                    idx = rest.find("#", len(stripped_val))
                    if idx != -1:
                        comment = "  " + rest[idx:].strip()
                out_lines.append(f"{key_clean}: {val_str}{comment}")
                continue
        out_lines.append(line)

    for key, val in remaining.items():
        out_lines.append(f"{key}: {_format_yaml_value(val)}")

    newline = "\r\n" if "\r\n" in text[: match.end()] else "\n"
    return f"---{newline}" + newline.join(out_lines) + f"{newline}---{newline}" + body


def compute_project_id(
    repo_root: str | Path, remote_url: str | None = None
) -> dict[str, str]:
    """Compute <folder-name>_<6-char-sha256> from normalized origin URL or path."""
    canonical_root = _canonical_fs_path(repo_root)
    folder_name = Path(canonical_root).name or "root"

    raw_remote = (
        _run_git(canonical_root, ["config", "--get", "remote.origin.url"])
        if remote_url is None
        else remote_url.strip()
    )
    normalized_remote = normalize_remote_url(raw_remote)
    hash_input = normalized_remote if normalized_remote else canonical_root
    short_hash = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()[:6]

    return {
        "repo_path": canonical_root,
        "folder_name": folder_name,
        "remote_url": raw_remote,
        "normalized_remote": normalized_remote,
        "hash_input": hash_input,
        "hash": short_hash,
        "project_id": f"{folder_name}_{short_hash}",
    }


def resolve_project(
    repo_path: str | Path = ".",
    remote_url: str | None = None,
    tars_root: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve repo root, normalized project ID, storage paths, and mismatch warning."""
    top = _run_git(repo_path, ["rev-parse", "--show-toplevel"])
    resolved_root = _canonical_fs_path(top if top else repo_path)
    info = compute_project_id(resolved_root, remote_url=remote_url)

    root_dir = Path(tars_root) if tars_root else Path.home() / ".tars"
    project_dir = root_dir / "projects" / info["project_id"]
    meta_path = project_dir / "meta.yaml"

    warning = ""
    if meta_path.is_file():
        meta = parse_yaml_mapping(meta_path.read_text(encoding="utf-8"))
        stored_repo = meta.get("repo_path")
        if stored_repo:
            stored_canon = _canonical_fs_path(str(stored_repo))
            if stored_canon != resolved_root:
                warning = (
                    f"Stored meta.yaml repo_path ({stored_canon}) differs from "
                    f"current repo_root ({resolved_root})."
                )

    return {
        **info,
        "tars_root": _canonical_fs_path(root_dir),
        "project_dir": _canonical_fs_path(project_dir),
        "meta_exists": meta_path.is_file(),
        "warning": warning,
    }


def compute_score(
    applied_count: int,
    accepted_count: int,
    last_used: str | _dt.date,
    today: str | _dt.date | None = None,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    superseded: bool = False,
) -> dict[str, Any]:
    """Compute Bayesian-smoothed exponential decay score and lifecycle status."""
    last_dt = _parse_date(last_used)
    today_dt = _parse_date(today)
    delta_t = max(0, (today_dt - last_dt).days)

    raw = ((accepted_count + 1) / (applied_count + 2)) * math.exp(
        -decay_lambda * delta_t
    )
    score = round(raw, 2)

    if superseded:
        status = "deprecated"
    elif score >= ACTIVE_THRESHOLD:
        status = "active"
    elif score >= PROBATION_THRESHOLD:
        status = "probation"
    else:
        status = "deprecated"

    return {
        "applied_count": applied_count,
        "accepted_count": accepted_count,
        "last_used": last_dt.isoformat(),
        "today": today_dt.isoformat(),
        "delta_t": delta_t,
        "score": score,
        "status": status,
        "superseded": superseded,
    }


def next_learning_id(learning_dir: str | Path, prefix: str) -> str:
    """Allocate the next 3-digit ID (scanning all files including deprecated)."""
    clean_prefix = prefix.strip().upper()
    if len(clean_prefix) != 1 or not clean_prefix.isalpha():
        raise ValueError(f"Invalid prefix {prefix!r}; expected single letter (L or P).")

    dir_path = Path(learning_dir)
    max_num = 0
    if dir_path.is_dir():
        for entry in dir_path.iterdir():
            if not entry.is_file():
                continue
            m = _LEARNING_ID_RE.match(entry.name)
            if m and m.group(1) == clean_prefix:
                max_num = max(max_num, int(m.group(2)))
    return f"{clean_prefix}{max_num + 1:03d}"


def _extract_summary(body: str, fallback_id: str) -> str:
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
            if heading:
                return heading
        return line
    return fallback_id


def rebuild_index(
    learning_dir: str | Path,
    title: str | None = None,
    today: str | _dt.date | None = None,
    write: bool = False,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
) -> dict[str, Any]:
    """Recalculate decay across all rules in learning_dir and rebuild _index.md."""
    dir_path = Path(learning_dir)
    today_dt = _parse_date(today)

    if title is None:
        is_global = dir_path.parent.name == "global"
        title = "Global Learnings Index" if is_global else "Project Learnings Index"

    entries: list[dict[str, Any]] = []
    updated_files: list[str] = []

    if dir_path.is_dir():
        learning_files = sorted(
            p
            for p in dir_path.iterdir()
            if p.is_file() and p.suffix == ".md" and p.name != "_index.md"
        )
        for file_path in learning_files:
            raw_text = file_path.read_text(encoding="utf-8")
            fm, body = parse_frontmatter(raw_text)
            if not fm:
                continue

            rule_id = str(fm.get("id") or file_path.stem.split("_", 1)[0])
            applied = int(fm.get("applied_count", 0))
            accepted = int(fm.get("accepted_count", 0))
            last_used = str(fm.get("last_used") or fm.get("created") or today_dt.isoformat())

            raw_check = compute_score(
                applied, accepted, last_used, today=today_dt, decay_lambda=decay_lambda
            )
            explicitly_superseded = bool(fm.get("superseded_by")) or (
                str(fm.get("status", "")).lower() == "deprecated"
                and raw_check["score"] >= PROBATION_THRESHOLD
            )
            result = compute_score(
                applied,
                accepted,
                last_used,
                today=today_dt,
                decay_lambda=decay_lambda,
                superseded=explicitly_superseded,
            )

            old_score = fm.get("score")
            old_status = str(fm.get("status", ""))
            if write and (
                old_score is None
                or round(float(old_score), 2) != result["score"]
                or old_status != result["status"]
            ):
                new_text = update_frontmatter_fields(
                    raw_text, {"score": result["score"], "status": result["status"]}
                )
                file_path.write_text(new_text, encoding="utf-8")
                updated_files.append(file_path.name)

            if result["status"] in ("active", "probation"):
                tags_raw = fm.get("tags", [])
                tags = tags_raw if isinstance(tags_raw, list) else [str(tags_raw)]
                source = str(fm.get("source") or "user").lower()
                kind = str(fm.get("kind") or "preference").lower()
                entries.append(
                    {
                        "id": rule_id,
                        "score": result["score"],
                        "status": result["status"],
                        "source": source,
                        "kind": kind,
                        "tags": [str(t) for t in tags],
                        "summary": _extract_summary(body, rule_id),
                        "file": file_path.name,
                    }
                )

    entries.sort(key=lambda item: (-item["score"], item["id"]))
    index_lines = [
        f"# {title}",
        "<!-- Format: ID | score | source | tags | one-line summary -->",
    ]
    for item in entries:
        tags_str = "[" + ", ".join(item["tags"]) + "]"
        index_lines.append(
            f"{item['id']} | {item['score']:.2f} | {item['source']} | {tags_str} | {item['summary']}"
        )
    index_content = "\n".join(index_lines) + "\n"

    index_path = dir_path / "_index.md"
    if write:
        dir_path.mkdir(parents=True, exist_ok=True)
        index_path.write_text(index_content, encoding="utf-8")

    return {
        "learning_dir": _canonical_fs_path(dir_path),
        "index_path": _canonical_fs_path(index_path),
        "today": today_dt.isoformat(),
        "entry_count": len(entries),
        "entries": entries,
        "updated_files": updated_files,
        "written": write,
    }


def _find_learning_file(dir_path: Path, rule_id: str) -> Path | None:
    if not dir_path.is_dir():
        return None
    target = rule_id.strip().upper()
    for p in sorted(dir_path.iterdir()):
        if not p.is_file() or p.suffix != ".md" or p.name == "_index.md":
            continue
        stem_id = p.stem.split("_", 1)[0].upper()
        if stem_id == target:
            return p
    return None


def _normalize_tags(tags: list[str] | str, source: str, kind: str) -> list[str]:
    raw_list = tags.split(",") if isinstance(tags, str) else list(tags)
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_list:
        tag = str(item).strip().lower()
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    if source == "agent" and kind not in seen:
        cleaned.append(kind)
    return cleaned


def record_learning(
    learning_dir: str | Path,
    prefix: str,
    title: str,
    body: str,
    tags: list[str] | str,
    source: str = "user",
    kind: str = "preference",
    scope: str | None = None,
    supersedes: str | None = None,
    today: str | _dt.date | None = None,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
) -> dict[str, Any]:
    """Validate, write, optionally supersede, and index a TARS learning rule."""
    clean_source = source.strip().lower()
    clean_kind = kind.strip().lower()
    if clean_source not in VALID_SOURCES:
        raise ValueError(f"Invalid source {source!r}; expected one of {VALID_SOURCES}.")
    if clean_kind not in VALID_KINDS:
        raise ValueError(f"Invalid kind {kind!r}; expected one of {VALID_KINDS}.")
    if clean_source == "agent" and clean_kind not in AGENT_ALLOWED_KINDS:
        raise ValueError(
            f"Agent-discovered learnings cannot have kind={clean_kind!r}; "
            f"allowed: {AGENT_ALLOWED_KINDS}."
        )

    clean_title = title.strip()
    clean_body = body.strip()
    if not clean_title or not clean_body:
        raise ValueError("Learning title and body must be non-empty.")
    if contains_secret(f"{clean_title}\n{clean_body}"):
        raise ValueError("Refused to store potential secret or credential in learning.")

    dir_path = Path(learning_dir)
    old_file: Path | None = None
    clean_supersedes = supersedes.strip().upper() if supersedes else None
    if clean_supersedes:
        old_file = _find_learning_file(dir_path, clean_supersedes)
        if old_file is None:
            raise ValueError(
                f"Cannot supersede unknown rule {clean_supersedes!r} in {dir_path}."
            )
        old_fm, _ = parse_frontmatter(old_file.read_text(encoding="utf-8"))
        old_source = str(old_fm.get("source") or "user").lower()
        if clean_source == "agent" and old_source == "user":
            raise ValueError(
                f"Agent-discovered learning cannot supersede user rule {clean_supersedes!r}."
            )

    clean_prefix = prefix.strip().upper()
    clean_scope = (
        scope.strip().lower()
        if scope
        else ("global" if clean_prefix == "L" else "project")
    )
    today_dt = _parse_date(today)
    today_iso = today_dt.isoformat()
    norm_tags = _normalize_tags(tags, clean_source, clean_kind)
    rule_id = next_learning_id(dir_path, clean_prefix)
    filename = f"{rule_id}_{_slugify(clean_title)}.md"

    dir_path.mkdir(parents=True, exist_ok=True)
    file_path = dir_path / filename
    supersedes_val = clean_supersedes if clean_supersedes else "null"
    tags_val = "[" + ", ".join(norm_tags) + "]"
    content = (
        f"---\n"
        f"id: {rule_id}\n"
        f"scope: {clean_scope}\n"
        f"source: {clean_source}\n"
        f"kind: {clean_kind}\n"
        f"tags: {tags_val}\n"
        f"status: active\n"
        f"created: {today_iso}\n"
        f"last_used: {today_iso}\n"
        f"applied_count: 0\n"
        f"accepted_count: 0\n"
        f"rework_count: 0\n"
        f"score: 0.50\n"
        f"supersedes: {supersedes_val}\n"
        f"---\n"
        f"# {clean_title}\n"
        f"{clean_body}\n"
    )
    file_path.write_text(content, encoding="utf-8")

    if old_file is not None:
        old_raw = old_file.read_text(encoding="utf-8")
        old_updated = update_frontmatter_fields(
            old_raw, {"status": "deprecated", "superseded_by": rule_id}
        )
        old_file.write_text(old_updated, encoding="utf-8")

    index_res = rebuild_index(
        dir_path, today=today_dt, write=True, decay_lambda=decay_lambda
    )
    return {
        "id": rule_id,
        "file": filename,
        "path": _canonical_fs_path(file_path),
        "scope": clean_scope,
        "source": clean_source,
        "kind": clean_kind,
        "tags": norm_tags,
        "score": 0.50,
        "status": "active",
        "supersedes": clean_supersedes,
        "index": index_res,
    }


def inspect_scratchpad(
    project_dir: str | Path,
    stale_days: int = DEFAULT_STALE_DAYS,
    pause_stale: bool = False,
    today: str | _dt.date | None = None,
) -> dict[str, Any]:
    """Inspect scratchpad tasks, auto-pause stale active/awaiting-go tasks, flag stale paused tasks."""
    proj_path = Path(project_dir)
    scratchpad_dir = proj_path / "scratchpad"
    meta_path = proj_path / "meta.yaml"
    today_dt = _parse_date(today)

    meta = parse_yaml_mapping(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    active_task_id = meta.get("active_task_id")

    tasks: list[dict[str, Any]] = []
    auto_paused: list[str] = []
    stale_paused: list[str] = []
    active_task: str | None = None
    awaiting_go_task: str | None = None
    paused_tasks: list[dict[str, Any]] = []
    clear_active_pointer = False

    if scratchpad_dir.is_dir():
        for task_dir in sorted(p for p in scratchpad_dir.iterdir() if p.is_dir()):
            task_md = task_dir / "task.md"
            if not task_md.is_file():
                continue
            raw_text = task_md.read_text(encoding="utf-8")
            fm, body = parse_frontmatter(raw_text)
            task_id = str(fm.get("id") or task_dir.name)
            status = str(fm.get("status") or "paused")
            updated_raw = str(fm.get("updated") or fm.get("created") or today_dt.isoformat())
            age_days = max(0, (today_dt - _parse_date(updated_raw)).days)
            is_stale = age_days >= stale_days

            if pause_stale and status in ("active", "awaiting-go") and is_stale:
                task_md.write_text(
                    update_frontmatter_fields(raw_text, {"status": "paused"}),
                    encoding="utf-8",
                )
                status = "paused"
                auto_paused.append(task_dir.name)
                if active_task_id == task_dir.name:
                    clear_active_pointer = True

            record = {
                "id": task_id,
                "dir": task_dir.name,
                "status": status,
                "updated": updated_raw,
                "age_days": age_days,
                "stale": is_stale,
                "rework_count": int(fm.get("rework_count", 0)),
                "touched_files": fm.get("touched_files", []),
                "summary": _extract_summary(body, task_dir.name),
            }
            tasks.append(record)

            if status == "active":
                active_task = task_dir.name
            elif status == "awaiting-go":
                awaiting_go_task = task_dir.name
            elif status == "paused":
                paused_tasks.append(record)
                if is_stale:
                    stale_paused.append(task_dir.name)

    if pause_stale and clear_active_pointer and meta_path.is_file():
        meta_raw = meta_path.read_text(encoding="utf-8")
        updated_meta = re.sub(
            r"(?m)^active_task_id:.*$", "active_task_id: null", meta_raw
        )
        meta_path.write_text(updated_meta, encoding="utf-8")
        active_task_id = None

    return {
        "project_dir": _canonical_fs_path(proj_path),
        "today": today_dt.isoformat(),
        "stale_days": stale_days,
        "active_task_id": active_task_id,
        "active_task": active_task,
        "awaiting_go_task": awaiting_go_task,
        "paused_tasks": paused_tasks,
        "auto_paused": auto_paused,
        "stale_paused": stale_paused,
        "tasks": tasks,
    }


def _resolve_tars_root(project_dir: Path, tars_root: str | Path | None) -> Path:
    if tars_root is not None:
        return Path(tars_root)
    if project_dir.parent.name == "projects":
        return project_dir.parent.parent
    return Path.home() / ".tars"


def _parse_tag_collection(raw: list[str] | str | None) -> list[str]:
    if raw is None:
        return []
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        val = str(item).strip().lower()
        if val and val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def _load_archived_outcomes(tasks_dirs: list[Path]) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    for tasks_dir in tasks_dirs:
        if not tasks_dir.is_dir():
            continue
        for task_dir in sorted(p for p in tasks_dir.iterdir() if p.is_dir()):
            outcome_md = task_dir / "outcome.md"
            if not outcome_md.is_file():
                continue
            fm, _ = parse_frontmatter(outcome_md.read_text(encoding="utf-8"))
            if not fm:
                continue
            status = str(fm.get("status") or "").strip().lower()
            task_tags = _parse_tag_collection(fm.get("task_tags", []))
            raw_exts = fm.get("extensions", [])
            ext_items = raw_exts.split(",") if isinstance(raw_exts, str) else list(raw_exts or [])
            seen_ext: set[str] = set()
            norm_exts: list[str] = []
            for item in ext_items:
                tag = normalize_extension_tag(str(item))
                if tag and tag not in seen_ext:
                    seen_ext.add(tag)
                    norm_exts.append(tag)
            ext_count = int(fm.get("extension_count", len(norm_exts)))
            rework_count = int(fm.get("rework_count", 0))
            closed_at = str(fm.get("closed_at") or task_dir.name[:10])
            outcomes.append(
                {
                    "dir": task_dir.name,
                    "status": status,
                    "closed_at": closed_at,
                    "task_tags": task_tags,
                    "extensions": norm_exts,
                    "extension_count": ext_count,
                    "rework_count": rework_count,
                }
            )
    outcomes.sort(key=lambda o: (o["closed_at"], o["dir"]), reverse=True)
    return outcomes


def mine_extension_patterns(
    project_dir: str | Path,
    tags: list[str] | str,
    tars_root: str | Path | None = None,
    scope: str = "auto",
    exclude: list[str] | str | None = None,
    min_occurrences: int = DEFAULT_PATTERN_MIN_OCCURRENCES,
    min_rate: float = DEFAULT_PATTERN_MIN_RATE,
    window: int = DEFAULT_PATTERN_WINDOW,
) -> dict[str, Any]:
    """Mine recurring extension patterns from archived accepted outcome.md files."""
    proj_path = Path(project_dir)
    root_dir = _resolve_tars_root(proj_path, tars_root)
    query_tags = _parse_tag_collection(tags)
    query_set = set(query_tags)
    excluded = {
        normalize_extension_tag(item)
        for item in _parse_tag_collection(exclude)
        if normalize_extension_tag(item)
    }

    clean_scope = scope.strip().lower()
    if clean_scope not in ("auto", "project", "global"):
        raise ValueError(f"Invalid scope {scope!r}; expected auto, project, or global.")

    proj_outcomes = _load_archived_outcomes([proj_path / "tasks"])
    proj_matches = [
        o
        for o in proj_outcomes
        if o["status"] == "accepted" and query_set and (set(o["task_tags"]) & query_set)
    ]

    if clean_scope == "project":
        scope_used = "project"
        matched = proj_matches
    elif clean_scope == "auto" and len(proj_matches) >= min_occurrences:
        scope_used = "project"
        matched = proj_matches
    else:
        projects_root = root_dir / "projects"
        all_tasks_dirs = (
            [p / "tasks" for p in sorted(projects_root.iterdir()) if p.is_dir()]
            if projects_root.is_dir()
            else []
        )
        all_outcomes = _load_archived_outcomes(all_tasks_dirs)
        scope_used = "global" if clean_scope == "global" or all_outcomes else "project"
        matched = [
            o
            for o in all_outcomes
            if o["status"] == "accepted" and query_set and (set(o["task_tags"]) & query_set)
        ]

    matched = matched[: max(0, window)]
    total = len(matched)
    suggestions: list[dict[str, Any]] = []

    if total >= min_occurrences and total > 0:
        positions_by_tag: dict[str, list[int]] = {}
        for outcome in matched:
            for pos, tag in enumerate(outcome["extensions"], start=1):
                if tag in excluded:
                    continue
                positions_by_tag.setdefault(tag, []).append(pos)

        for tag, positions in positions_by_tag.items():
            count = len(positions)
            rate = count / total
            if count >= min_occurrences and rate >= min_rate:
                suggestions.append(
                    {
                        "tag": tag,
                        "count": count,
                        "total": total,
                        "rate": round(rate, 2),
                        "avg_position": round(sum(positions) / count, 2),
                    }
                )
        suggestions.sort(
            key=lambda s: (-s["rate"], -s["count"], s["avg_position"], s["tag"])
        )

    return {
        "scope_used": scope_used,
        "query_tags": sorted(query_tags),
        "excluded": sorted(excluded),
        "matched_tasks": total,
        "min_occurrences": min_occurrences,
        "min_rate": min_rate,
        "suggested_extensions": suggestions,
    }


def compute_metrics(
    project_dir: str | Path,
    tars_root: str | Path | None = None,
    scope: str = "project",
) -> dict[str, Any]:
    """Compute quality (rework/first_pass) and extension metrics from archived tasks."""
    proj_path = Path(project_dir)
    root_dir = _resolve_tars_root(proj_path, tars_root)
    clean_scope = scope.strip().lower()
    if clean_scope not in ("project", "global"):
        raise ValueError(f"Invalid scope {scope!r}; expected project or global.")

    if clean_scope == "project":
        tasks_dirs = [proj_path / "tasks"]
    else:
        projects_root = root_dir / "projects"
        tasks_dirs = (
            [p / "tasks" for p in sorted(projects_root.iterdir()) if p.is_dir()]
            if projects_root.is_dir()
            else []
        )

    outcomes = _load_archived_outcomes(tasks_dirs)
    accepted_list = [o for o in outcomes if o["status"] == "accepted"]
    abandoned_count = sum(1 for o in outcomes if o["status"] == "abandoned")
    blocked_count = sum(1 for o in outcomes if o["status"] == "blocked")
    accepted_count = len(accepted_list)

    first_pass_count = sum(1 for o in accepted_list if o["rework_count"] == 0)
    extended_task_count = sum(1 for o in accepted_list if o["extension_count"] > 0)

    ext_counts: dict[str, int] = {}
    for o in accepted_list:
        for tag in o["extensions"]:
            ext_counts[tag] = ext_counts.get(tag, 0) + 1

    top_extensions = [
        {
            "tag": tag,
            "count": count,
            "rate": round(count / accepted_count, 2) if accepted_count else 0.0,
        }
        for tag, count in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        "scope": clean_scope,
        "total_closed": len(outcomes),
        "accepted": accepted_count,
        "abandoned": abandoned_count,
        "blocked": blocked_count,
        "first_pass_count": first_pass_count,
        "first_pass_rate": round(first_pass_count / accepted_count, 2)
        if accepted_count
        else 0.0,
        "avg_rework_count": round(
            sum(o["rework_count"] for o in accepted_list) / accepted_count, 2
        )
        if accepted_count
        else 0.0,
        "avg_extension_count": round(
            sum(o["extension_count"] for o in accepted_list) / accepted_count, 2
        )
        if accepted_count
        else 0.0,
        "extended_task_count": extended_task_count,
        "extended_task_rate": round(extended_task_count / accepted_count, 2)
        if accepted_count
        else 0.0,
        "top_extensions": top_extensions,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tars.py",
        description="Deterministic state, project hashing, decay math, and index helper for TARS.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_proj = sub.add_parser("project-id", help="Resolve normalized project ID and paths.")
    p_proj.add_argument("--repo", default=".", help="Path inside target repository/folder.")
    p_proj.add_argument("--remote", default=None, help="Override git origin remote URL.")
    p_proj.add_argument("--tars-root", default=None, help="Override ~/.tars root path.")
    p_proj.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_score = sub.add_parser("score", help="Calculate decay score and learning status.")
    p_score.add_argument("--applied", type=int, required=True, help="applied_count")
    p_score.add_argument("--accepted", type=int, required=True, help="accepted_count")
    p_score.add_argument("--last-used", required=True, help="last_used date (YYYY-MM-DD)")
    p_score.add_argument("--today", default=None, help="Reference date (YYYY-MM-DD)")
    p_score.add_argument("--superseded", action="store_true", help="Force deprecated status.")
    p_score.add_argument("--lambda", dest="decay_lambda", type=float, default=DEFAULT_DECAY_LAMBDA)
    p_score.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_next = sub.add_parser("next-id", help="Return next 3-digit learning ID (L### or P###).")
    p_next.add_argument("--dir", required=True, help="Learning directory path.")
    p_next.add_argument("--prefix", required=True, choices=["L", "P", "l", "p"], help="ID prefix.")

    p_idx = sub.add_parser("rebuild-index", help="Recalculate decay and rebuild _index.md.")
    p_idx.add_argument("--dir", required=True, help="Learning directory path.")
    p_idx.add_argument("--title", default=None, help="Custom markdown title for _index.md.")
    p_idx.add_argument("--today", default=None, help="Reference date (YYYY-MM-DD).")
    p_idx.add_argument("--write", action="store_true", help="Write updates back to disk.")
    p_idx.add_argument("--lambda", dest="decay_lambda", type=float, default=DEFAULT_DECAY_LAMBDA)
    p_idx.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_stat = sub.add_parser("status", help="Inspect scratchpad tasks and auto-pause stale ones.")
    p_stat.add_argument("--project-dir", required=True, help="Path to ~/.tars/projects/<id>.")
    p_stat.add_argument("--stale-days", type=int, default=DEFAULT_STALE_DAYS)
    p_stat.add_argument("--pause-stale", action="store_true", help="Pause stale active/awaiting-go tasks.")
    p_stat.add_argument("--today", default=None, help="Reference date (YYYY-MM-DD).")
    p_stat.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_rec = sub.add_parser("record-learning", help="Validate, write, and index a learning rule.")
    p_rec.add_argument("--dir", required=True, help="Learning directory path.")
    p_rec.add_argument("--prefix", required=True, choices=["L", "P", "l", "p"], help="ID prefix.")
    p_rec.add_argument("--title", required=True, help="Concise rule title.")
    p_rec.add_argument("--body", required=True, help="Actionable 1-3 sentence rule body.")
    p_rec.add_argument("--tags", required=True, help="Comma-separated tag list.")
    p_rec.add_argument("--source", default="user", choices=list(VALID_SOURCES))
    p_rec.add_argument("--kind", default="preference", choices=list(VALID_KINDS))
    p_rec.add_argument("--scope", default=None, choices=["global", "project"])
    p_rec.add_argument("--supersedes", default=None, help="Existing rule ID replaced by this rule.")
    p_rec.add_argument("--today", default=None, help="Reference date (YYYY-MM-DD).")
    p_rec.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_pat = sub.add_parser("patterns", help="Mine recurring extension patterns from archived tasks.")
    p_pat.add_argument("--project-dir", required=True, help="Path to ~/.tars/projects/<id>.")
    p_pat.add_argument("--tags", required=True, help="Comma-separated incoming task_tags.")
    p_pat.add_argument("--tars-root", default=None, help="Override ~/.tars root path.")
    p_pat.add_argument("--scope", default="auto", choices=["auto", "project", "global"])
    p_pat.add_argument("--exclude", default="", help="Comma-separated extensions to exclude.")
    p_pat.add_argument("--min-occurrences", type=int, default=DEFAULT_PATTERN_MIN_OCCURRENCES)
    p_pat.add_argument("--min-rate", type=float, default=DEFAULT_PATTERN_MIN_RATE)
    p_pat.add_argument("--window", type=int, default=DEFAULT_PATTERN_WINDOW)
    p_pat.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_met = sub.add_parser("metrics", help="Summarize quality and extension metrics from tasks/.")
    p_met.add_argument("--project-dir", required=True, help="Path to ~/.tars/projects/<id>.")
    p_met.add_argument("--tars-root", default=None, help="Override ~/.tars root path.")
    p_met.add_argument("--scope", default="project", choices=["project", "global"])
    p_met.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "project-id":
        res = resolve_project(
            repo_path=args.repo, remote_url=args.remote, tars_root=args.tars_root
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res["warning"]:
                print(f"WARNING: {res['warning']}", file=sys.stderr)
            print(res["project_id"])
        return 0

    if args.command == "score":
        res = compute_score(
            applied_count=args.applied,
            accepted_count=args.accepted,
            last_used=args.last_used,
            today=args.today,
            decay_lambda=args.decay_lambda,
            superseded=args.superseded,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{res['score']:.2f} {res['status']}")
        return 0

    if args.command == "next-id":
        print(next_learning_id(args.dir, args.prefix))
        return 0

    if args.command == "rebuild-index":
        res = rebuild_index(
            learning_dir=args.dir,
            title=args.title,
            today=args.today,
            write=args.write,
            decay_lambda=args.decay_lambda,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{res['entry_count']} active/probation entries -> {res['index_path']}")
        return 0

    if args.command == "status":
        res = inspect_scratchpad(
            project_dir=args.project_dir,
            stale_days=args.stale_days,
            pause_stale=args.pause_stale,
            today=args.today,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"active={res['active_task']} awaiting_go={res['awaiting_go_task']} "
                f"paused={len(res['paused_tasks'])} auto_paused={len(res['auto_paused'])}"
            )
        return 0

    if args.command == "record-learning":
        try:
            res = record_learning(
                learning_dir=args.dir,
                prefix=args.prefix,
                title=args.title,
                body=args.body,
                tags=args.tags,
                source=args.source,
                kind=args.kind,
                scope=args.scope,
                supersedes=args.supersedes,
                today=args.today,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{res['id']} ({res['scope']}, {res['source']}, {res['kind']}) -> {res['file']}")
        return 0

    if args.command == "patterns":
        res = mine_extension_patterns(
            project_dir=args.project_dir,
            tags=args.tags,
            tars_root=args.tars_root,
            scope=args.scope,
            exclude=args.exclude,
            min_occurrences=args.min_occurrences,
            min_rate=args.min_rate,
            window=args.window,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            items = ", ".join(
                f"{s['tag']}({s['count']}/{s['total']})"
                for s in res["suggested_extensions"]
            )
            print(f"scope={res['scope_used']} matched={res['matched_tasks']} suggestions=[{items}]")
        return 0

    if args.command == "metrics":
        res = compute_metrics(
            project_dir=args.project_dir,
            tars_root=args.tars_root,
            scope=args.scope,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"accepted={res['accepted']} first_pass={res['first_pass_rate']:.2f} "
                f"avg_rework={res['avg_rework_count']:.2f} avg_ext={res['avg_extension_count']:.2f}"
            )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
