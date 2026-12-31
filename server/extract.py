#!/usr/bin/env python3
"""Extract file name + Quark share link pairs from group chat messages.

Message format observed in Quark group chats:
  one or more blocks of "<file name / description>" followed by a line
  containing a Quark share link (https://pan.quark.cn/s/<hash>), sometimes
  prefixed with "K " or "夸克：", sometimes accompanied by other links.

Only Quark share links are kept; everything else (other links,
rank headers, separators, detail lines, notices) is discarded.
"""
import re

QUARK_URL_RE = re.compile(r"https?://pan\.quark\.cn/s/([A-Za-z0-9]+)", re.I)
ANY_URL_RE = re.compile(r"https?://", re.I)

# Decorative leading marks (flags / bullet emoji) and circled numbers.
_LEAD_DECOR_RE = re.compile(r"^[🏳️🔴⭐🔥📌✅⚪🔵🟢🔺▪️▫️•·★☆◆◇■□]+")
_CIRCLED_NUM_RE = re.compile(r"^[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]+")
# A separator line made only of dashes / underscores / dots / spaces.
_SEP_LINE_RE = re.compile(r"^[-—_=~·•\s]+$")


def normalize_url(url):
    """Canonicalize a Quark share URL to https://pan.quark.cn/s/<lower hash>."""
    m = QUARK_URL_RE.search(url or "")
    if not m:
        return ""
    return "https://pan.quark.cn/s/" + m.group(1).lower()


def _is_name_line(s):
    """Reject lines that are clearly not a resource title."""
    if not s or _SEP_LINE_RE.fullmatch(s):
        return False
    if ANY_URL_RE.search(s):
        return False
    # Ranking headers like "🔴本周热门榜单26.12.18更新" / "🔴本周全球榜单26.12.23更新"
    if "榜" in s and ("🔴" in s or "口碑" in s or "排行榜" in s) and "『" not in s and "《" not in s:
        return False
    if "资源搜索" in s:
        return False
    return True


def _clean_name(line):
    s = line.strip()
    s = _LEAD_DECOR_RE.sub("", s).strip()
    s = _CIRCLED_NUM_RE.sub("", s).strip()
    return s.strip()


def extract_resources(content):
    """Return [(name, canonical_url), ...] for one raw message, in order."""
    if not content:
        return []
    lines = content.splitlines()
    out = []
    for i, line in enumerate(lines):
        m = QUARK_URL_RE.search(line)
        if not m:
            continue
        url = normalize_url(m.group(0))
        # Walk back to the head of this resource's description block:
        # stop at a blank line or at any previous link line.
        candidates = []
        for j in range(i - 1, -1, -1):
            prev = lines[j].strip()
            if not prev or ANY_URL_RE.search(prev):
                break
            candidates.append(prev)
        candidates.reverse()
        name = ""
        for c in candidates:
            if _is_name_line(c):
                name = _clean_name(c)
                break
        out.append((name, url))
    return out


# 匹配归一化：仅保留字母、数字、中文，移除点号/中点/连字符/下划线/空格/表情等分隔符
_PUNCT_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+", re.U)
_REGEX_META_RE = re.compile(r"[\\^$.|?*+()\[\]{}]")


def normalize_match_text(text):
    """Strip punctuation/separators so names with dividers still match keywords."""
    return _PUNCT_RE.sub("", text or "").lower()


def compile_keywords(text):
    """Compile newline/comma-separated keyword regexes; raise ValueError on bad regex.

    Plain-text keywords (no regex metacharacters) also get a punctuation-stripped
    variant, so e.g. '哈利·波特' matches '哈利波特与魔法石' and vice versa.
    """
    patterns = []
    for raw in re.split(r"[\n\r,，;；]+", text or ""):
        s = raw.strip()
        if not s:
            continue
        try:
            patterns.append(re.compile(s, re.I))
            if not _REGEX_META_RE.search(s):
                compact = normalize_match_text(s)
                if compact and compact != s.lower():
                    patterns.append(re.compile(re.escape(compact), re.I))
        except re.error as e:
            raise ValueError(f"关键字正则不合法：{s}（{e}）") from e
    return patterns


def match_keywords(name, patterns):
    """True when patterns is empty or at least one regex matches the resource name.

    Matches both the raw name and its punctuation-stripped form, so divider
    characters (·, ., -, _, &, spaces, ...) never break a keyword hit.
    """
    if not patterns:
        return True
    raw = name or ""
    compact = normalize_match_text(raw)
    for p in patterns:
        if p.search(raw) or (compact and p.search(compact)):
            return True
    return False
