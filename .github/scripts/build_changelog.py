#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

CATEGORY_ORDER = [
    "新增功能",
    "问题修复",
    "性能优化",
    "界面与体验",
    "其他更新",
]

PREFIX_TO_CATEGORY = {
    "feat": "新增功能",
    "fix": "问题修复",
    "perf": "性能优化",
    "style": "界面与体验",
    "refactor": "界面与体验",
}

INTERNAL_PREFIXES = {"test", "tests", "ci", "build", "chore", "docs"}

HEADING_MAP = {
    "新增功能": "新增功能",
    "features": "新增功能",
    "new features": "新增功能",
    "问题修复": "问题修复",
    "修复": "问题修复",
    "bug fixes": "问题修复",
    "fixes": "问题修复",
    "性能优化": "性能优化",
    "performance": "性能优化",
    "performance improvements": "性能优化",
    "界面与体验": "界面与体验",
    "界面优化": "界面与体验",
    "体验与架构优化": "界面与体验",
    "styles": "界面与体验",
    "refactoring": "界面与体验",
    "code refactoring": "界面与体验",
    "其他更新": "其他更新",
    "other changes": "其他更新",
}

IGNORED_HEADINGS = {
    "tests",
    "test",
    "build & ci",
    "build",
    "ci",
    "documentation",
    "docs",
}

CONVENTIONAL_RE = re.compile(
    r"^\s*(feat|fix|perf|style|refactor|test|tests|ci|build|chore|docs)(?:\([^)]*\))?!?:\s*(.+)$",
    re.IGNORECASE,
)
RELEASE_COMMIT_RE = re.compile(r"^\s*chore(?:\([^)]*\))?!?:\s*release\b", re.IGNORECASE)
MERGE_COMMIT_RE = re.compile(r"^\s*merge\b", re.IGNORECASE)
TRAILING_META_RE = re.compile(
    r"(?:\s+(?:by\s+)?@[A-Za-z0-9_-]+(?:\[bot\])?|\s*\(#\d+\))+\s*$",
    re.IGNORECASE,
)
INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
INLINE_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
HEADING_RE = re.compile(r"^#{1,6}\s*(.+)$")
BULLET_RE = re.compile(r"^[-*+•]\s+(.+)$")
LEADING_SYMBOLS_RE = re.compile(r"^[^\w\u4e00-\u9fff]+")
FULL_CHANGELOG_RE = re.compile(r"^\*{0,2}full changelog\*{0,2}\s*:", re.IGNORECASE)
DIVIDER_RE = re.compile(r"^[-*_]{3,}$")


def strip_v_prefix(ver: str) -> str:
    s = (ver or "").strip()
    if s.startswith(("v", "V")):
        return s[1:]
    return s


def parse_semver(ver: str) -> Optional[Tuple[Tuple[int, ...], Tuple[Tuple[int, object], ...], bool]]:
    s = strip_v_prefix(ver)
    if not s:
        return None
    if "+" in s:
        s = s.split("+", 1)[0]
    pre = ""
    if "-" in s:
        s, pre = s.split("-", 1)
        if not pre:
            return None
    if not s:
        return None
    parts = s.split(".")
    nums: List[int] = []
    for p in parts:
        if not p or not p.isdigit():
            return None
        nums.append(int(p))
    if not pre:
        return (tuple(nums), (), True)
    pre_parts: List[Tuple[int, object]] = []
    for seg in pre.split("."):
        if not seg:
            return None
        if seg.isdigit():
            pre_parts.append((0, int(seg)))
        else:
            pre_parts.append((1, seg))
    return (tuple(nums), tuple(pre_parts), False)


def compare_semver(a: str, b: str) -> Optional[int]:
    pa = parse_semver(a)
    pb = parse_semver(b)
    if pa is None or pb is None:
        return None
    a_nums, a_pre, a_stable = pa
    b_nums, b_pre, b_stable = pb
    max_len = max(len(a_nums), len(b_nums))
    for i in range(max_len):
        x = a_nums[i] if i < len(a_nums) else 0
        y = b_nums[i] if i < len(b_nums) else 0
        if x != y:
            return 1 if x > y else -1
    if a_stable and not b_stable:
        return 1
    if not a_stable and b_stable:
        return -1
    if a_pre == b_pre:
        return 0
    for (ak, av), (bk, bv) in zip(a_pre, b_pre):
        if ak != bk:
            return -1 if ak < bk else 1
        if av != bv:
            return -1 if av < bv else 1
    return 1 if len(a_pre) > len(b_pre) else -1


def semver_sort_key(ver: str) -> Tuple[int, Tuple[int, ...], int, Tuple[Tuple[int, object], ...], str]:
    parsed = parse_semver(ver)
    if parsed is None:
        return (0, (), 0, (), ver)
    nums, pre, stable = parsed
    padded = nums + (0,) * max(0, 4 - len(nums))
    return (1, padded, 1 if stable else 0, pre, ver)


def clean_inline(text: str) -> str:
    res = text.strip()
    while True:
        nxt = TRAILING_META_RE.sub("", res).rstrip()
        if nxt == res:
            break
        res = nxt
    res = INLINE_LINK_RE.sub(r"\1", res)
    res = INLINE_BOLD_RE.sub(r"\1", res)
    res = INLINE_CODE_RE.sub(r"\1", res)
    return res.strip()


def run_git(repo: str, args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def git_rev_parse(repo: str, ref: str) -> Optional[str]:
    proc = run_git(repo, ["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"])
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def git_is_ancestor(repo: str, ancestor_sha: str, descendant_sha: str) -> bool:
    proc = run_git(repo, ["merge-base", "--is-ancestor", ancestor_sha, descendant_sha])
    return proc.returncode == 0


DEFAULT_MAX_HISTORY = 100
CANONICAL_PLATFORMS: Tuple[str, ...] = ("windows", "macos", "android", "ios")
SIGNING_PLATFORMS = {"windows", "macos", "android"}
ALL_PLATFORM_ALIASES = {"all", "*"}
PLATFORM_ALIASES: Dict[str, str] = {
    "windows": "windows",
    "win": "windows",
    "macos": "macos",
    "mac": "macos",
    "osx": "macos",
    "android": "android",
    "apk": "android",
    "tv": "android",
    "android-tv": "android",
    "android_tv": "android",
    "ios": "ios",
    "ipa": "ios",
    "ipad": "ios",
    "ipados": "ios",
}
TAG_BRACKET_RE = re.compile(r"\[([^\[\]]+)\](?!\()|【([^【】]+)】")
PLATFORM_SPLIT_RE = re.compile(r"[,，;/\s|+]+")
WIN_EXE_VER_RE = re.compile(r"^guanying-windows-(.+)-setup\.exe$", re.IGNORECASE)
MAC_DMG_VER_RE = re.compile(r"^guanying-macos-(.+)\.dmg$", re.IGNORECASE)


def _parse_platform_tokens(raw_tokens: str, source_label: str) -> List[str]:
    tokens = [t.strip().lower() for t in PLATFORM_SPLIT_RE.split(raw_tokens or "") if t.strip()]
    if not tokens:
        raise ValueError(f"Empty platform list in {source_label}")
    selected = set()
    for tok in tokens:
        if tok in ALL_PLATFORM_ALIASES:
            return list(CANONICAL_PLATFORMS)
        mapped = PLATFORM_ALIASES.get(tok)
        if not mapped:
            allowed = ", ".join((*CANONICAL_PLATFORMS, "all"))
            raise ValueError(f"Unknown platform '{tok}' in {source_label} (allowed: {allowed})")
        selected.add(mapped)
    return [p for p in CANONICAL_PLATFORMS if p in selected]


def parse_target_platforms(explicit_input: str = "", tag_message: str = "") -> List[str]:
    exp = (explicit_input or "").strip()
    if exp and exp.lower() != "auto":
        return _parse_platform_tokens(exp, "platforms input")

    first_line = ""
    for line in (tag_message or "").splitlines():
        if line.strip():
            first_line = line.strip()
            break
    if not first_line:
        return list(CANONICAL_PLATFORMS)

    matches = list(TAG_BRACKET_RE.finditer(first_line))
    if not matches:
        return list(CANONICAL_PLATFORMS)

    combined_tokens: List[str] = []
    for m in matches:
        inner = (m.group(1) if m.group(1) is not None else m.group(2)) or ""
        for p in _parse_platform_tokens(inner, "tag annotation"):
            if p not in combined_tokens:
                combined_tokens.append(p)
    return [p for p in CANONICAL_PLATFORMS if p in combined_tokens]


def select_previous_release(releases: List[dict], current_tag: str) -> Optional[dict]:
    cur_norm = strip_v_prefix(current_tag)
    for rel in releases or []:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue
        if tag == current_tag or (cur_norm and strip_v_prefix(tag) == cur_norm):
            continue
        return rel
    return None


def _extract_version_from_release_assets(assets: List[dict], platform: str) -> str:
    pattern = WIN_EXE_VER_RE if platform == "windows" else (MAC_DMG_VER_RE if platform == "macos" else None)
    if pattern is None:
        return ""
    for a in assets or []:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "").strip()
        m = pattern.match(name)
        if m:
            ver = strip_v_prefix(m.group(1))
            if parse_semver(ver) is not None:
                return ver
    return ""


def _required_carry_assets(platform: str, ver: str, available_names: set) -> Tuple[List[str], List[str]]:
    if platform == "windows":
        req = [
            f"guanying-windows-{ver}-setup.exe",
            f"guanying-windows-{ver}-setup.exe.sha256",
            f"guanying-windows-{ver}-setup.exe.sig",
            "guanying-windows.zip",
        ]
        opt = ["guanying-windows.zip.sha256"] if "guanying-windows.zip.sha256" in available_names else []
        return req, opt
    if platform == "macos":
        return [
            f"guanying-macos-{ver}.dmg",
            f"guanying-macos-{ver}.dmg.sha256",
            "sparkle_signature.txt",
        ], []
    if platform == "android":
        return [
            "guanying-android-arm64-v8a.apk",
            "guanying-android-arm64-v8a.apk.sha256",
            "guanying-android-arm64-v8a.apk.sig",
            "guanying-android-armeabi-v7a.apk",
            "guanying-android-armeabi-v7a.apk.sha256",
            "guanying-android-armeabi-v7a.apk.sig",
        ], []
    if platform == "ios":
        return [
            "media_player-ios.ipa",
            "media_player-ios.ipa.sha256",
        ], []
    return [], []


def resolve_release_plan(
    version: str,
    explicit_platforms: str = "",
    tag_message: str = "",
    create_release: bool = True,
    prev_release: Optional[dict] = None,
    prev_platforms_meta: Optional[dict] = None,
    manifest: Optional[dict] = None,
) -> dict:
    norm_ver = strip_v_prefix(version)
    if not norm_ver or parse_semver(norm_ver) is None:
        raise ValueError(f"Invalid release version: '{version}'")

    targets = parse_target_platforms(explicit_platforms, tag_message)
    target_set = set(targets)
    is_partial = len(target_set) < len(CANONICAL_PLATFORMS)
    needs_signing = any(p in SIGNING_PLATFORMS for p in targets)

    platform_versions: Dict[str, str] = {}
    carry_files: List[str] = []
    prev_tag = ""

    if not is_partial or not create_release:
        for p in CANONICAL_PLATFORMS:
            platform_versions[p] = norm_ver
    else:
        if not isinstance(prev_release, dict) or not str(prev_release.get("tag_name") or "").strip():
            raise ValueError("Partial platform release requires an existing previous published GitHub Release")
        prev_tag = str(prev_release.get("tag_name") or "").strip()
        prev_top_ver = strip_v_prefix(prev_tag)
        raw_assets = prev_release.get("assets")
        assets_list = raw_assets if isinstance(raw_assets, list) else []
        asset_names = {
            str(a.get("name") or "").strip()
            for a in assets_list
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        }

        meta_platforms: Dict[str, str] = {}
        if isinstance(prev_platforms_meta, dict) and isinstance(prev_platforms_meta.get("platforms"), dict):
            for k, v in prev_platforms_meta["platforms"].items():
                if isinstance(v, str) and v.strip():
                    meta_platforms[str(k).strip().lower()] = strip_v_prefix(v)

        manifest_platforms: Dict[str, str] = {}
        if isinstance(manifest, dict) and isinstance(manifest.get("client"), dict):
            mp = manifest["client"].get("platforms")
            if isinstance(mp, dict):
                for k, v in mp.items():
                    if isinstance(v, str) and v.strip():
                        manifest_platforms[str(k).strip().lower()] = strip_v_prefix(v)
                    elif isinstance(v, dict) and str(v.get("version") or "").strip():
                        manifest_platforms[str(k).strip().lower()] = strip_v_prefix(str(v["version"]))

        for p in CANONICAL_PLATFORMS:
            if p in target_set:
                platform_versions[p] = norm_ver
                continue
            base_ver = (
                meta_platforms.get(p)
                or _extract_version_from_release_assets(assets_list, p)
                or manifest_platforms.get(p)
                or prev_top_ver
            )
            if not base_ver or parse_semver(base_ver) is None:
                raise ValueError(f"Cannot determine baseline version for skipped platform '{p}' from {prev_tag}")
            req_files, opt_files = _required_carry_assets(p, base_ver, asset_names)
            missing = [f for f in req_files if f not in asset_names]
            if missing:
                raise ValueError(
                    f"Previous release {prev_tag} is missing required assets for skipped platform '{p}' (v{base_ver}): {', '.join(missing)}"
                )
            platform_versions[p] = base_ver
            carry_files.extend(req_files)
            carry_files.extend(opt_files)

    return {
        "version": norm_ver,
        "platforms": targets,
        "platforms_csv": ",".join(targets),
        "is_partial": is_partial,
        "needs_signing": needs_signing,
        "prev_tag": prev_tag,
        "build": {p: (p in target_set) for p in CANONICAL_PLATFORMS},
        "platform_versions": platform_versions,
        "carry_files": carry_files,
    }


def resolve_from_tag(
    repo: str,
    to_tag: str,
    releases: List[dict],
    manifest: Optional[dict] = None,
) -> str:
    to_sha = git_rev_parse(repo, to_tag)
    to_ver = strip_v_prefix(to_tag)

    combined_releases: List[dict] = list(releases or [])
    if isinstance(manifest, dict):
        client_node = manifest.get("client")
        if isinstance(client_node, dict):
            top_tag = str(client_node.get("tag_name") or "").strip()
            if not top_tag and client_node.get("version"):
                top_tag = "v" + strip_v_prefix(str(client_node.get("version")))
            if top_tag:
                combined_releases.append({"tag_name": top_tag, "draft": False, "prerelease": False})
            for item in client_node.get("history") or []:
                if not isinstance(item, dict):
                    continue
                h_tag = str(item.get("tag_name") or "").strip()
                if not h_tag and item.get("version"):
                    h_tag = "v" + strip_v_prefix(str(item.get("version")))
                if h_tag:
                    combined_releases.append({"tag_name": h_tag, "draft": False, "prerelease": False})

    ancestors: List[Tuple[int, str]] = []
    existing: List[Tuple[int, str]] = []
    seen = set()

    for idx, rel in enumerate(combined_releases):
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag or tag == to_tag or strip_v_prefix(tag) == to_ver or tag in seen:
            continue
        seen.add(tag)

        cand_sha = git_rev_parse(repo, f"refs/tags/{tag}")
        if not cand_sha:
            continue
        if to_sha and cand_sha == to_sha:
            continue

        existing.append((idx, tag))
        if to_sha and git_is_ancestor(repo, cand_sha, to_sha):
            ancestors.append((idx, tag))

    def pick_best(candidates: List[Tuple[int, str]], prefer_below_to: bool) -> str:
        if not candidates:
            return ""
        pool = candidates
        if prefer_below_to and parse_semver(to_tag) is not None:
            below = [
                c for c in candidates
                if (compare_semver(c[1], to_tag) is not None and compare_semver(c[1], to_tag) < 0)
            ]
            if below:
                pool = below
        pool_sorted = sorted(
            pool,
            key=lambda item: (semver_sort_key(item[1]), -item[0]),
            reverse=True,
        )
        return pool_sorted[0][1]

    if ancestors:
        return pick_best(ancestors, prefer_below_to=True)
    return pick_best(existing, prefer_below_to=True)


def fallback_changelog(component: str) -> str:
    if component == "client":
        return "## 其他更新\n\n- 常规体验优化与问题修复"
    return "## 其他更新\n\n- 常规维护与稳定性优化"


def render_categories(buckets: Dict[str, List[str]]) -> str:
    sections: List[str] = []
    for cat in CATEGORY_ORDER:
        items = buckets.get(cat) or []
        if not items:
            continue
        lines = [f"## {cat}", ""] + [f"- {item}" for item in items]
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def categorize_subjects(subjects: Iterable[str], component: str = "client") -> str:
    buckets: Dict[str, List[str]] = {c: [] for c in CATEGORY_ORDER}
    seen = set()

    for raw in subjects:
        subj = (raw or "").strip()
        if not subj:
            continue
        if MERGE_COMMIT_RE.match(subj) or RELEASE_COMMIT_RE.match(subj):
            continue

        match = CONVENTIONAL_RE.match(subj)
        if match:
            prefix = match.group(1).lower()
            body = clean_inline(match.group(2))
            if not body:
                continue
            if prefix in INTERNAL_PREFIXES:
                continue
            category = PREFIX_TO_CATEGORY[prefix]
        else:
            body = clean_inline(subj)
            if not body:
                continue
            category = "其他更新"

        dedup_key = (category, body)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        buckets[category].append(body)

    rendered = render_categories(buckets)
    if not rendered:
        return fallback_changelog(component)
    return rendered


def format_changelog_text(raw_text: str, component: str = "server") -> str:
    if not raw_text or not raw_text.strip():
        return fallback_changelog(component)

    buckets: Dict[str, List[str]] = {c: [] for c in CATEGORY_ORDER}
    internal_fallback: List[str] = []
    seen = set()
    seen_internal = set()
    current_cat: Optional[str] = None
    skipping_section = False

    lines: List[str] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or DIVIDER_RE.match(line) or FULL_CHANGELOG_RE.match(line):
            continue
        lines.append(line)

    for idx, line in enumerate(lines):
        heading_match = HEADING_RE.match(line)
        if heading_match:
            title = LEADING_SYMBOLS_RE.sub("", heading_match.group(1)).strip()
            lower = title.lower()
            if lower in IGNORED_HEADINGS:
                skipping_section = True
                current_cat = None
                continue
            skipping_section = False
            current_cat = HEADING_MAP.get(lower, HEADING_MAP.get(title, "其他更新"))
            continue

        if not BULLET_RE.match(line) and idx + 1 < len(lines) and BULLET_RE.match(lines[idx + 1]):
            title = LEADING_SYMBOLS_RE.sub("", line).strip()
            lower = title.lower()
            if lower in IGNORED_HEADINGS:
                skipping_section = True
                current_cat = None
                continue
            if lower in HEADING_MAP or title in HEADING_MAP:
                skipping_section = False
                current_cat = HEADING_MAP.get(lower, HEADING_MAP.get(title, "其他更新"))
                continue

        bullet_match = BULLET_RE.match(line)
        content = bullet_match.group(1).strip() if bullet_match else line
        if MERGE_COMMIT_RE.match(content) or RELEASE_COMMIT_RE.match(content):
            continue

        conv_match = CONVENTIONAL_RE.match(content)
        if conv_match:
            prefix = conv_match.group(1).lower()
            cleaned = clean_inline(conv_match.group(2))
            if not cleaned:
                continue
            if prefix in INTERNAL_PREFIXES:
                if cleaned not in seen_internal:
                    seen_internal.add(cleaned)
                    internal_fallback.append(cleaned)
                continue
            category = PREFIX_TO_CATEGORY[prefix]
        else:
            cleaned = clean_inline(content)
            if not cleaned:
                continue
            if skipping_section:
                if cleaned not in seen_internal:
                    seen_internal.add(cleaned)
                    internal_fallback.append(cleaned)
                continue
            category = current_cat or "其他更新"

        dedup_key = (category, cleaned)
        if dedup_key not in seen:
            seen.add(dedup_key)
            buckets[category].append(cleaned)

    rendered = render_categories(buckets)
    if rendered:
        return rendered
    if internal_fallback:
        return "## 其他更新\n\n" + "\n".join(f"- {item}" for item in internal_fallback)
    return fallback_changelog(component)


def generate_changelog(repo: str, from_tag: str, to_tag: str, component: str = "client") -> str:
    if from_tag:
        args = ["log", "--no-merges", "-n", "500", "--pretty=format:%s", f"{from_tag}..{to_tag}"]
    else:
        args = ["log", "--no-merges", "-n", "30", "--pretty=format:%s", to_tag]
    proc = run_git(repo, args)
    if proc.returncode != 0:
        raise RuntimeError(f"git log failed: {proc.stderr.strip()}")
    subjects = [line for line in proc.stdout.splitlines() if line.strip()]
    return categorize_subjects(subjects, component=component)


def sync_manifest(
    manifest_path: Path,
    component: str,
    version: str,
    tag_name: str,
    published_at: str,
    changelog: str,
    image: Optional[str] = None,
    commit: Optional[str] = None,
    platforms: Optional[List[str]] = None,
    platform_versions: Optional[Dict[str, str]] = None,
    max_history: int = DEFAULT_MAX_HISTORY,
) -> dict:
    if manifest_path.exists():
        raw = manifest_path.read_text(encoding="utf-8").strip()
        if raw:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("manifest JSON root must be an object")
        else:
            data = {}
    else:
        data = {}

    norm_ver = strip_v_prefix(version)
    if not norm_ver:
        raise ValueError("version must not be empty")
    effective_tag = (tag_name or "").strip() or f"v{norm_ver}"
    effective_log = (changelog or "").strip()

    norm_platforms: Optional[List[str]] = None
    if platforms is not None:
        norm_platforms = _parse_platform_tokens(",".join(platforms), "sync-manifest platforms")
    elif component == "client":
        norm_platforms = list(CANONICAL_PLATFORMS)

    existing = data.get(component)
    history_map: Dict[str, dict] = {}
    old_ver = ""
    old_platforms: Dict[str, str] = {}
    if isinstance(existing, dict):
        old_ver = strip_v_prefix(str(existing.get("version") or ""))
        raw_old_plats = existing.get("platforms")
        if isinstance(raw_old_plats, dict):
            for k, v in raw_old_plats.items():
                if isinstance(v, str) and v.strip():
                    old_platforms[str(k).strip().lower()] = strip_v_prefix(v)
                elif isinstance(v, dict) and str(v.get("version") or "").strip():
                    old_platforms[str(k).strip().lower()] = strip_v_prefix(str(v["version"]))

        old_history = existing.get("history")
        if isinstance(old_history, list):
            for item in old_history:
                if not isinstance(item, dict):
                    continue
                v = strip_v_prefix(str(item.get("version") or ""))
                if not v:
                    continue
                entry_obj: Dict[str, object] = {
                    "version": v,
                    "tag_name": str(item.get("tag_name") or f"v{v}").strip(),
                    "published_at": str(item.get("published_at") or "").strip(),
                    "changelog": str(item.get("changelog") or "").strip(),
                }
                item_plats = item.get("platforms")
                if isinstance(item_plats, list) and item_plats:
                    cleaned_plats = [str(x).strip().lower() for x in item_plats if str(x).strip()]
                    if cleaned_plats:
                        entry_obj["platforms"] = cleaned_plats
                history_map[v] = entry_obj
        if old_ver and old_ver not in history_map:
            history_map[old_ver] = {
                "version": old_ver,
                "tag_name": str(existing.get("tag_name") or f"v{old_ver}").strip(),
                "published_at": str(existing.get("published_at") or "").strip(),
                "changelog": str(existing.get("changelog") or "").strip(),
            }

    new_entry: Dict[str, object] = {
        "version": norm_ver,
        "tag_name": effective_tag,
        "published_at": (published_at or "").strip(),
        "changelog": effective_log,
    }
    if component == "client" and norm_platforms:
        new_entry["platforms"] = norm_platforms
    history_map[norm_ver] = new_entry

    sorted_history = sorted(
        history_map.values(),
        key=lambda e: semver_sort_key(str(e["version"])),
        reverse=True,
    )[: max(1, max_history)]

    comp_obj: Dict[str, object] = {
        "version": norm_ver,
        "tag_name": effective_tag,
    }
    if commit is not None and commit.strip():
        comp_obj["commit"] = commit.strip()
    comp_obj["published_at"] = (published_at or "").strip()
    if image is not None and image.strip():
        comp_obj["image"] = image.strip()
    if component == "client":
        resolved_plats: Dict[str, str] = {}
        active_set = set(norm_platforms or CANONICAL_PLATFORMS)
        for p in CANONICAL_PLATFORMS:
            if platform_versions and platform_versions.get(p):
                resolved_plats[p] = strip_v_prefix(platform_versions[p])
            elif p in active_set:
                resolved_plats[p] = norm_ver
            elif old_platforms.get(p):
                resolved_plats[p] = old_platforms[p]
            elif old_ver:
                resolved_plats[p] = old_ver
            else:
                resolved_plats[p] = norm_ver
        comp_obj["platforms"] = resolved_plats
    comp_obj["changelog"] = effective_log
    comp_obj["history"] = sorted_history

    data[component] = comp_obj
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return data


def read_text_arg(value: str) -> str:
    if value.startswith("@"):
        return Path(value[1:]).read_text(encoding="utf-8")
    return value


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build categorized changelog and sync versions.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_resolve = sub.add_parser("resolve-from-tag")
    p_resolve.add_argument("--repo", required=True)
    p_resolve.add_argument("--to-tag", required=True)
    p_resolve.add_argument("--releases-json", required=True)
    p_resolve.add_argument("--manifest-json", default="")

    p_gen = sub.add_parser("generate")
    p_gen.add_argument("--repo", required=True)
    p_gen.add_argument("--from-tag", default="")
    p_gen.add_argument("--to-tag", default="HEAD")
    p_gen.add_argument("--component", choices=["client", "server", "license_lite"], default="client")

    p_fmt = sub.add_parser("format-text")
    p_fmt.add_argument("--input", required=True, help="Text or @path/to/file or - for stdin")
    p_fmt.add_argument("--component", choices=["client", "server", "license_lite"], default="server")

    p_sync = sub.add_parser("sync-manifest")
    p_sync.add_argument("--manifest", required=True)
    p_sync.add_argument("--component", choices=["client", "server", "license_lite"], required=True)
    p_sync.add_argument("--version", required=True)
    p_sync.add_argument("--tag", default="")
    p_sync.add_argument("--published-at", required=True)
    p_sync.add_argument("--changelog", required=True)
    p_sync.add_argument("--image", default=None)
    p_sync.add_argument("--commit", default=None)
    p_sync.add_argument("--platforms", default="")
    p_sync.add_argument("--platform-versions-json", default="")
    p_sync.add_argument("--max-history", type=int, default=DEFAULT_MAX_HISTORY)

    p_parse_plats = sub.add_parser("parse-platforms")
    p_parse_plats.add_argument("--explicit", default="")
    p_parse_plats.add_argument("--tag-message", default="")

    p_plan = sub.add_parser("resolve-plan")
    p_plan.add_argument("--version", required=True)
    p_plan.add_argument("--explicit-platforms", default="")
    p_plan.add_argument("--tag-message", default="")
    p_plan.add_argument("--create-release", default="true")
    p_plan.add_argument("--releases-json", default="")
    p_plan.add_argument("--current-tag", default="")
    p_plan.add_argument("--prev-platforms-json", default="")
    p_plan.add_argument("--manifest-json", default="")
    p_plan.add_argument("--github-output", default="")

    args = parser.parse_args(argv)

    if args.command == "resolve-from-tag":
        if args.releases_json == "-":
            raw = sys.stdin.read()
        else:
            raw = Path(args.releases_json).read_text(encoding="utf-8")
        releases = json.loads(raw) if raw.strip() else []
        if not isinstance(releases, list):
            releases = []
        manifest_data = None
        if args.manifest_json and Path(args.manifest_json).is_file():
            try:
                parsed_manifest = json.loads(Path(args.manifest_json).read_text(encoding="utf-8"))
                if isinstance(parsed_manifest, dict):
                    manifest_data = parsed_manifest
            except Exception:
                manifest_data = None
        print(resolve_from_tag(args.repo, args.to_tag, releases, manifest=manifest_data))
        return 0

    if args.command == "generate":
        print(generate_changelog(args.repo, args.from_tag.strip(), args.to_tag.strip(), args.component))
        return 0

    if args.command == "format-text":
        raw = sys.stdin.read() if args.input == "-" else read_text_arg(args.input)
        print(format_changelog_text(raw, args.component))
        return 0

    if args.command == "sync-manifest":
        changelog_text = read_text_arg(args.changelog)
        plats_arg = _parse_platform_tokens(args.platforms, "--platforms") if args.platforms.strip() else None
        plat_vers_arg = None
        if args.platform_versions_json.strip():
            raw_pv = read_text_arg(args.platform_versions_json)
            loaded_pv = json.loads(raw_pv)
            if isinstance(loaded_pv, dict):
                plat_vers_arg = {str(k).strip().lower(): strip_v_prefix(str(v)) for k, v in loaded_pv.items() if str(v).strip()}
        sync_manifest(
            manifest_path=Path(args.manifest),
            component=args.component,
            version=args.version,
            tag_name=args.tag,
            published_at=args.published_at,
            changelog=changelog_text,
            image=args.image,
            commit=args.commit,
            platforms=plats_arg,
            platform_versions=plat_vers_arg,
            max_history=args.max_history,
        )
        return 0

    if args.command == "parse-platforms":
        msg = read_text_arg(args.tag_message) if args.tag_message else ""
        plats = parse_target_platforms(args.explicit, msg)
        print(",".join(plats))
        return 0

    if args.command == "resolve-plan":
        msg = read_text_arg(args.tag_message) if args.tag_message else ""
        cr = str(args.create_release).strip().lower() not in ("false", "0", "no")
        prev_rel = None
        if args.releases_json and Path(args.releases_json).is_file():
            raw_rels = json.loads(Path(args.releases_json).read_text(encoding="utf-8") or "[]")
            if isinstance(raw_rels, list):
                prev_rel = select_previous_release(raw_rels, args.current_tag or f"v{strip_v_prefix(args.version)}")
        elif args.releases_json and Path(args.releases_json).exists():
            pass
        prev_plats_meta = None
        if args.prev_platforms_json and Path(args.prev_platforms_json).is_file():
            try:
                loaded_pm = json.loads(Path(args.prev_platforms_json).read_text(encoding="utf-8"))
                if isinstance(loaded_pm, dict):
                    prev_plats_meta = loaded_pm
            except Exception:
                prev_plats_meta = None
        manifest_obj = None
        if args.manifest_json and Path(args.manifest_json).is_file():
            try:
                loaded_m = json.loads(Path(args.manifest_json).read_text(encoding="utf-8"))
                if isinstance(loaded_m, dict):
                    manifest_obj = loaded_m
            except Exception:
                manifest_obj = None

        plan = resolve_release_plan(
            version=args.version,
            explicit_platforms=args.explicit_platforms,
            tag_message=msg,
            create_release=cr,
            prev_release=prev_rel,
            prev_platforms_meta=prev_plats_meta,
            manifest=manifest_obj,
        )
        if args.github_output:
            lines = [
                f"platforms={plan['platforms_csv']}",
                f"is_partial={'true' if plan['is_partial'] else 'false'}",
                f"needs_signing={'true' if plan['needs_signing'] else 'false'}",
                f"prev_tag={plan['prev_tag']}",
                f"build_windows={'true' if plan['build']['windows'] else 'false'}",
                f"build_macos={'true' if plan['build']['macos'] else 'false'}",
                f"build_android={'true' if plan['build']['android'] else 'false'}",
                f"build_ios={'true' if plan['build']['ios'] else 'false'}",
                f"ver_windows={plan['platform_versions']['windows']}",
                f"ver_macos={plan['platform_versions']['macos']}",
                f"ver_android={plan['platform_versions']['android']}",
                f"ver_ios={plan['platform_versions']['ios']}",
                f"carry_files={','.join(plan['carry_files'])}",
            ]
            with open(args.github_output, "a", encoding="utf-8") as out_f:
                out_f.write("\n".join(lines) + "\n")
        print(json.dumps(plan, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
