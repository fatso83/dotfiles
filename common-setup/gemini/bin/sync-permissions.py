#!/usr/bin/env python3
"""Compile ~/.gemini/permissions.json and sync to Antigravity CLI (settings.json) and IDE (config.json)."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import sys
from pathlib import Path

MANIFEST_PATH = Path.home() / ".gemini" / "permissions.json"
CLI_SETTINGS_PATH = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
IDE_CONFIG_PATH = Path.home() / ".gemini" / "config" / "config.json"
LIST_KEYS = ("allow", "ask", "deny")
REGEX_META_RE = re.compile(r"[()|\[\]*+?{}^$\\]")
SUBCMD_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def compile_git_rules(subcmds: list[str], two_word: list[str]) -> list[str]:
    rules: list[str] = []
    clean_subcmds = dedupe([s for s in subcmds if s])
    if clean_subcmds:
        joined = "|".join(clean_subcmds)
        rules.append(f"command(regex:git ({joined}))")
        rules.append(f"command(regex:git -[Cc] .+ ({joined}))")

    for phrase in dedupe([p for p in two_word if p]):
        if REGEX_META_RE.search(phrase):
            rules.append(f"command(regex:git {phrase})")
        else:
            rules.append(f"command(git {phrase})")
        rules.append(f"command(regex:git -[Cc] .+ {phrase})")
    return rules


def compile_manifest(manifest: dict) -> dict[str, list[str]]:
    git_cfg = manifest.get("git", {})
    allow = compile_git_rules(git_cfg.get("allow", []), git_cfg.get("allow_two_word", []))
    allow.extend(manifest.get("allow", []))

    ask = compile_git_rules(git_cfg.get("ask", []), git_cfg.get("ask_two_word", []))
    ask.extend(manifest.get("ask", []))

    deny = list(manifest.get("deny", []))

    return {
        "allow": dedupe(allow),
        "ask": dedupe(ask),
        "deny": dedupe(deny),
    }


def extract_command_body(rule: str) -> str | None:
    if rule.startswith("command(") and rule.endswith(")") and not rule.startswith("command(regex:"):
        return rule[len("command(") : -1]
    return None


def safe_split(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def import_ide_rules(manifest: dict, ide_perms: dict) -> tuple[dict, list[str]]:
    """Pull new rules from IDE config.json, generalizing git -C and ignoring shadowed rules."""
    updated = json.loads(json.dumps(manifest))
    git_cfg = updated.setdefault("git", {})
    git_allow = git_cfg.setdefault("allow", [])
    git_allow_2w = git_cfg.setdefault("allow_two_word", [])
    git_ask = set(git_cfg.get("ask", []))

    compiled = compile_manifest(updated)
    compiled_sets = {k: set(compiled[k]) for k in LIST_KEYS}

    top_bins = {
        body
        for rule in compiled["allow"]
        if (body := extract_command_body(rule)) is not None and " " not in body and "\n" not in body
    }

    notes: list[str] = []

    for rule in ide_perms.get("allow", []):
        if rule in compiled_sets["allow"]:
            continue

        body = extract_command_body(rule)
        if body is None:
            updated.setdefault("allow", []).append(rule)
            compiled_sets["allow"].add(rule)
            notes.append(f"imported allow: {rule}")
            continue

        tokens = safe_split(body)
        if not tokens:
            continue

        if tokens[0] == "git":
            idx = 1
            while idx + 1 < len(tokens) and tokens[idx] in ("-C", "-c"):
                idx += 2
            rest = tokens[idx:]
            if not rest:
                continue
            subcmd = rest[0]
            two_w = " ".join(rest[:2]) if len(rest) >= 2 else ""
            if two_w in git_allow_2w:
                continue
            if subcmd in git_allow or subcmd in git_ask:
                continue
            if SUBCMD_RE.match(subcmd):
                git_allow.append(subcmd)
                notes.append(f"generalized git subcommand -> git.allow: {subcmd} (from {rule})")
                continue

        if tokens[0] in top_bins:
            continue

        updated.setdefault("allow", []).append(rule)
        compiled_sets["allow"].add(rule)
        notes.append(f"imported allow: {rule}")

    for key in ("ask", "deny"):
        for rule in ide_perms.get(key, []):
            if rule in compiled_sets[key]:
                continue
            updated.setdefault(key, []).append(rule)
            compiled_sets[key].add(rule)
            notes.append(f"imported {key}: {rule}")

    return updated, notes


def summarize_diff(label: str, old: dict[str, list[str]], new: dict[str, list[str]]) -> list[str]:
    lines: list[str] = []
    for key in LIST_KEYS:
        old_list = old.get(key, [])
        new_list = new.get(key, [])
        old_set = set(old_list)
        new_set = set(new_list)
        added = [x for x in new_list if x not in old_set]
        removed = [x for x in old_list if x not in new_set]
        if added or removed:
            lines.append(f"[{label}] {key}: +{len(added)} / -{len(removed)}")
            for item in added:
                lines.append(f"  + {item}")
            for item in removed:
                lines.append(f"  - {item}")
    return lines


def write_json_with_backup(path: Path, data: dict) -> None:
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compile ~/.gemini/permissions.json and sync to CLI settings.json and IDE config.json"
    )
    parser.add_argument(
        "--import-ide",
        action="store_true",
        help="Import new rules from IDE config.json into permissions.json (generalizing git -C) before syncing.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without modifying any files.",
    )
    parser.add_argument("--manifest-path", type=Path, default=MANIFEST_PATH)
    parser.add_argument("--cli-path", type=Path, default=CLI_SETTINGS_PATH)
    parser.add_argument("--ide-path", type=Path, default=IDE_CONFIG_PATH)
    args = parser.parse_args()

    manifest = load_json(args.manifest_path)
    if not manifest:
        print(f"Manifest not found or empty: {args.manifest_path}", file=sys.stderr)
        return 1

    cli_data = load_json(args.cli_path)
    ide_data = load_json(args.ide_path)

    cli_perms = cli_data.get("permissions", {})
    ide_perms = ide_data.get("userSettings", {}).get("globalPermissionGrants", {})

    import_notes: list[str] = []
    if args.import_ide:
        manifest, import_notes = import_ide_rules(manifest, ide_perms)

    target_perms = compile_manifest(manifest)

    diffs = (
        import_notes
        + summarize_diff("CLI settings.json", cli_perms, target_perms)
        + summarize_diff("IDE config.json", ide_perms, target_perms)
    )

    if not diffs:
        print("Already in sync.")
        return 0

    print("\n".join(diffs))
    if args.dry_run:
        print("\n(dry-run: no files modified)")
        return 0

    if import_notes:
        write_json_with_backup(args.manifest_path, manifest)
        print(f"Updated {args.manifest_path} (backup at {args.manifest_path}.bak)")

    if cli_perms != target_perms:
        cli_data["permissions"] = target_perms
        write_json_with_backup(args.cli_path, cli_data)
        print(f"Updated {args.cli_path} (backup at {args.cli_path}.bak)")

    if ide_perms != target_perms:
        ide_data.setdefault("userSettings", {})["globalPermissionGrants"] = target_perms
        write_json_with_backup(args.ide_path, ide_data)
        print(f"Updated {args.ide_path} (backup at {args.ide_path}.bak)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
