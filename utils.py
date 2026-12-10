"""Pure helper functions: formatting, file-name rules, caption rendering."""
import html
import os
import re
from html.parser import HTMLParser
from urllib.parse import unquote


# ----------------------------------------------------------------- formatting
def hsize(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.2f}{unit}"
        n /= 1024
    return f"{n:.2f}PB"


def htime(s):
    s = int(max(float(s or 0), 0))
    d, r = divmod(s, 86400)
    h, r = divmod(r, 3600)
    m, sec = divmod(r, 60)
    if d:
        return f"{d}d{h}h{m}m"
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{sec}s"
    return f"{sec}s"


def bar(pct, width=12):
    filled = int(min(max(pct, 0), 100) / 100 * width)
    return "⬢" * filled + "⬡" * (width - filled)


def shorten(text, limit=60):
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ----------------------------------------------------------------- caption fonts
# key -> (button label, html tag or None)
FONTS = {
    "default": ("Default", None),
    "bold": ("Bold", "b"),
    "italic": ("Italic", "i"),
    "underline": ("Underline", "u"),
    "strike": ("Strikethrough", "s"),
    "mono": ("Mono/Code", "code"),
    "spoiler": ("Spoiler", "spoiler"),
    "pre": ("Preformatted", "pre"),
}


def font_wrap(escaped_text, font):
    tag = FONTS.get(font, FONTS["default"])[1]
    return f"<{tag}>{escaped_text}</{tag}>" if tag else escaped_text


# ----------------------------------------------------------------- name rules
def parse_words(text):
    return [w.strip() for w in re.split(r"[,\n]", text or "") if w.strip()]


def parse_pairs(text):
    pairs = []
    for item in parse_words(text):
        if ":" in item:
            old, new = item.split(":", 1)
            if old.strip():
                pairs.append((old.strip(), new.strip()))
    return pairs


def safe_filename(name):
    name = re.sub(r"[\\/\x00]", "_", name or "").strip()
    stem, ext = os.path.splitext(name)
    while len((stem + ext).encode("utf-8")) > 240 and stem:
        stem = stem[:-1]
    return (stem + ext) or "file"


def parse_remove(text):
    """``Love|Power|R:www\\.site\\.com[\\s_-]*``  ->  [(is_regex, pattern), ...]. Raises ValueError."""
    rules = []
    for raw in re.split(r"(?<!\\)\|", text or ""):
        rule = raw.strip().replace("\\|", "|")
        if not rule:
            continue
        if rule.startswith("R:"):
            pattern = rule[2:]
            try:
                re.compile(pattern)
            except re.error as e:
                raise ValueError(f"Invalid regex <code>{html.escape(pattern)}</code>: {html.escape(str(e))}") from e
            rules.append((True, pattern))
        else:
            rules.append((False, rule))
    return rules


def parse_replace(text):
    """One rule per line ``OLD|NEW|CASE|TIMES``  ->  [(old, new, ignore_case, times), ...]. Raises ValueError."""
    rules = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        old = parts[0].strip()
        if not old:
            raise ValueError(f"Rule <code>{html.escape(line)}</code> has no OLD text.")
        new = parts[1] if len(parts) > 1 else ""
        case = parts[2].strip().upper() if len(parts) > 2 else "0"
        if case not in ("", "0", "1", "I"):
            raise ValueError(f"CASE must be 0, 1 or I in <code>{html.escape(line)}</code>")
        times = parts[3].strip() if len(parts) > 3 else "0"
        if times and not times.isdigit():
            raise ValueError(f"TIMES must be a number in <code>{html.escape(line)}</code>")
        rules.append((old, new, case not in ("1", "I"), int(times or 0)))
    return rules


def clean_name(filename, settings):
    """Remove rules, then replace rules (top to bottom). The extension is never touched."""
    stem, ext = os.path.splitext(filename)
    new = stem
    try:
        for is_regex, pattern in parse_remove(settings.get("remove", "")):
            new = re.sub(pattern, "", new) if is_regex else new.replace(pattern, "")
        for old, rep, ignore_case, times in parse_replace(settings.get("replace", "")):
            new = re.sub(re.escape(old), lambda _m, r=rep: r, new, count=times, flags=re.I if ignore_case else 0)
    except (ValueError, re.error):
        new = stem
    new = re.sub(r"\s{2,}", " ", new).strip()
    return (new or stem) + ext


def _plain_affix(text):
    return re.sub(r"<.*?>", "", (text or "").replace("\\s", " "))


def affix_name(filename, settings):
    """Add prefix / suffix to the real file name (HTML tags are removed, ``\\s`` becomes a space)."""
    stem, ext = os.path.splitext(filename)
    return safe_filename(f"{_plain_affix(settings.get('prefix'))}{stem}{_plain_affix(settings.get('suffix'))}{ext}")


def caption_name(filename, settings):
    """Same as affix_name but for the caption: HTML tags in prefix / suffix are kept (already escaped HTML)."""
    stem, ext = os.path.splitext(filename)
    pre = _clean_html((settings.get("prefix") or "").replace("\\s", " "))
    suf = _clean_html((settings.get("suffix") or "").replace("\\s", " "))
    return f"{pre}{html.escape(stem)}{suf}{html.escape(ext)}"


def apply_rules(filename, settings):
    return affix_name(clean_name(filename, settings), settings)


def tidy_name(name):
    """Underscores -> spaces (and %20 style escapes decoded) so names look like the original title."""
    stem, ext = os.path.splitext(name)
    stem = unquote(stem).replace("_", " ")
    stem = re.sub(r"\s{2,}", " ", stem).strip()
    return safe_filename((stem or name) + ext) if stem else name


def parse_size(text):
    m = re.fullmatch(r"\s*([\d.]+)\s*(b|kb|mb|gb)?\s*", (text or "").lower())
    if not m:
        return None
    mult = {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, None: 1024**2}[m.group(2)]
    try:
        return int(float(m.group(1)) * mult)
    except ValueError:
        return None


# ----------------------------------------------------------------- media type
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v", ".ts", ".3gp", ".mpg", ".mpeg",
             ".mts", ".m2ts", ".ogv"}
AUDIO_EXT = {".mp3", ".m4a", ".flac", ".wav", ".ogg", ".oga", ".opus", ".aac", ".wma", ".mka", ".ac3"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def media_kind(path):
    """video | audio | image | other. Extension based: Python's mimetypes does not know .mkv."""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    return "other"


# ----------------------------------------------------------------- caption
ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote",
                "tg-spoiler", "spoiler"}
_TAG = re.compile(r"<(/?)([a-zA-Z][\w-]*)([^<>]*)>")
_PIPE, _LBRACE, _RBRACE = "\ue000", "\ue001", "\ue002"


def _clean_html(text):
    """Keep Telegram-supported tags (``<spoiler>`` is accepted too), escape everything else."""
    out, pos = [], 0
    for m in _TAG.finditer(text):
        out.append(html.escape(text[pos : m.start()]))
        closing, name, attrs = m.group(1), m.group(2).lower(), m.group(3)
        if name == "spoiler":
            name = "tg-spoiler"
        if name in ALLOWED_TAGS:
            if name == "a" and not closing:
                href = re.search(r"href\s*=\s*[\"']([^\"']+)[\"']", attrs)
                if href and href.group(1).startswith(("http://", "https://", "tg://")):
                    out.append(f'<a href="{html.escape(href.group(1), quote=True)}">')
                else:
                    out.append(html.escape(m.group(0)))
            else:
                out.append(f"</{name}>" if closing else f"<{name}>")
        else:
            out.append(html.escape(m.group(0)))
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


class _Balance(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack, self.ok = [], True

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.ok = False
        else:
            self.stack.pop()


def _balanced(text):
    p = _Balance()
    try:
        p.feed(text)
        p.close()
    except Exception:  # noqa: BLE001
        return False
    return p.ok and not p.stack


def _fit(raw, limit=1000):
    escaped = html.escape(raw)
    while len(escaped) > limit and raw:
        raw = raw[:-20]
        escaped = html.escape(raw)
    return escaped


def render_caption(settings, filename_html, size, info=None, md5=""):
    """Build the HTML caption.

    Template syntax (same as WZML-X):  ``\\s`` space, ``\\|`` a real |, variables
    {filename} {size} {duration} {quality} {languages} {subtitles} {md5_hash}, and after the first
    ``|`` any number of  ``key:new_key:count``  replacements.  ``filename_html`` is already escaped HTML.
    """
    info = info or {}
    template = settings.get("caption") or "{filename}"
    template = (
        template.replace("\\|", _PIPE).replace("\\{", _LBRACE).replace("\\}", _RBRACE).replace("\\s", " ")
    )
    parts = template.split("|")
    body, rems = parts[0], parts[1:]
    width, height = info.get("width", 0), info.get("height", 0)
    plain_name = html.unescape(re.sub(r"<[^>]+>", "", filename_html))
    values = {
        "filename": None,  # inserted as ready-made HTML
        "size": hsize(size),
        "duration": htime(info.get("duration", 0)) if info.get("duration") else "N/A",
        "quality": info.get("quality") or (f"{height}p" if height else "N/A"),
        "resolution": f"{height}p" if height else "N/A",
        "languages": info.get("languages") or "N/A",
        "subtitles": info.get("subtitles") or "N/A",
        "md5_hash": md5 or "N/A",
        "ext": os.path.splitext(plain_name)[1].lstrip(".").upper() or "N/A",
    }
    rich, plain = [], []
    for part in re.split(r"(\{\w+\})", body):
        key = part[1:-1].lower() if part.startswith("{") and part.endswith("}") else None
        if key == "filename":
            rich.append(filename_html)
            plain.append(plain_name)
        elif key in values:
            rich.append(html.escape(str(values[key])))
            plain.append(str(values[key]))
        else:
            rich.append(_clean_html(part))
            plain.append(part)
    text = "".join(rich)
    for rem in rems:  # key:new_key:count  (count empty / missing = every occurrence)
        args = rem.split(":")
        if not args[0]:
            continue
        count = int(args[2]) if len(args) >= 3 and args[2].strip().lstrip("-").isdigit() else -1
        text = text.replace(args[0], args[1] if len(args) > 1 else "", count)
    text = text.replace(_PIPE, "|").replace(_LBRACE, "{").replace(_RBRACE, "}")
    has_tags = bool(re.search(r"<[a-z/]", text))
    if not _balanced(text) or len(text) > 1000:
        text = _fit("".join(plain).replace(_PIPE, "|").replace(_LBRACE, "{").replace(_RBRACE, "}"))
        has_tags = False
    font = settings.get("font", "default")
    if has_tags and font in ("mono", "pre"):  # Telegram cannot nest tags inside code / pre
        font = "default"
    return font_wrap(text, font)


KNOWN_EXT = {
    "mkv", "mp4", "avi", "mov", "webm", "ts", "m4v", "flv", "wmv", "mpg", "mpeg", "3gp", "m2ts", "vob", "ogv",
    "mp3", "m4a", "aac", "flac", "wav", "ogg", "opus", "wma", "ac3", "dts", "mka",
    "srt", "ass", "ssa", "vtt", "sub", "idx", "sup",
    "zip", "rar", "7z", "tar", "gz", "xz", "bz2", "iso", "z01", "001",
    "apk", "exe", "msi", "dmg", "deb", "pdf", "epub", "mobi", "cbz", "cbr", "txt", "nfo", "doc", "docx", "xls",
    "xlsx", "ppt", "pptx", "jpg", "jpeg", "png", "gif", "webp", "bmp", "torrent", "json", "csv",
}


def named(new_name, ext):
    """The name for -n: ``new_name`` keeps its own extension only when it is a real file extension
    (".mkv", ".zip" ...). "Show.S01E01.1080p" or "Title.(Group).NC" have no extension, so ``ext`` is added."""
    own = os.path.splitext(new_name)[1].lstrip(".").lower()
    if own in KNOWN_EXT:
        return new_name
    return new_name + (ext or "")
