#!/usr/bin/env python3
"""HTTPS client for HCL Verse (Domino 14) on mail1.ecic.com.tw.

Talks to Domino over HTTPS only (IMAP/SMTP are firewalled). A cookie jar
holds the session. move_to_folder and send_mail are implemented (send is a
real send; recipients must be confirmed by the user).

Credentials (never printed or written):
  username: HCL_USERNAME or HCL_USER (required)
  password: HCL_PASSWORD or HCL_PASS

Usage:
  verse-mail test
  verse-mail --enable-write move <UNID> <src-folder> <dst-folder>
  verse-mail --enable-write send --to ADDR --subject "..." --html "<p>...</p>"
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import quopri
import re
import sys
import urllib.parse
from html.parser import HTMLParser
from typing import Any

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DEFAULT_BASE = "https://mail1.ecic.com.tw"
PORTAL_BASE = "https://portal.ecic.com.tw"
CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
AUTH_COOKIES = ("LtpaToken", "DomAuthSessId")
TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8), name="Asia/Taipei")
MAILFILE_RE = re.compile(r"/mail/[A-Za-z0-9_.-]+\.nsf", re.I)
NONCE_RE = re.compile(r"(?:^|&)N:([^&]+)")
UNID_RE = re.compile(r"^[0-9A-Fa-f]{32}$")
FOLDER_ALIASES = {
    "inbox": "($Inbox)",
    "收件匣": "($Inbox)",
    "($inbox)": "($Inbox)",
    "sent": "($Sent)",
    "(sent)": "(Sent)",
    "已傳送": "($Sent)",
    "drafts": "($Drafts)",
    "draft": "($Drafts)",
    "(drafts)": "($Drafts)",
}


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style"):
            self._skip = True
        if tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = False
        if tag in ("p", "div", "tr", "li"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def _html_to_text(html: str) -> str:
    p = _HTMLText()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html or "").strip()
    return p.text()


def _credentials() -> tuple[str, str]:
    user = (
        os.environ.get("HCL_USERNAME")
        or os.environ.get("HCL_USER")
        or ""
    ).strip()
    pw = (os.environ.get("HCL_PASSWORD") or os.environ.get("HCL_PASS") or "")
    pw = pw.replace("\n", "").replace("\r", "")
    if not user or not pw:
        raise RuntimeError(
            "找不到帳密。請設定自己的 HCL_USERNAME（或 HCL_USER）與 HCL_PASSWORD。"
        )
    return user, pw


def _scalar(value: Any) -> Any:
    """Unwrap DAS {data: ...} / list-of-one values into a plain scalar."""
    if isinstance(value, dict):
        if "data" in value:
            return _scalar(value["data"])
        if "0" in value and len(value) <= 2:
            return _scalar(value["0"])
    if isinstance(value, list):
        if not value:
            return ""
        if len(value) == 1:
            return _scalar(value[0])
        return ", ".join(str(_scalar(x)) for x in value)
    return value


def _as_text(value: Any) -> str:
    v = _scalar(value)
    if v is None:
        return ""
    return str(v).strip()


def _decode_bytes(data: bytes, charset: str | None) -> str:
    candidates = []
    if charset:
        candidates.append(charset)
    candidates.extend(["utf-8", "big5", "cp950", "gbk", "latin-1"])
    seen = set()
    for enc in candidates:
        key = enc.lower().replace("_", "-")
        if key in seen:
            continue
        seen.add(key)
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def _parse_content_type(header: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in (header or "").split(";")]
    mime = (parts[0] or "").lower() if parts else ""
    charset = None
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            if k.strip().lower() == "charset":
                charset = v.strip().strip('"').strip("'")
    return mime, charset


def decode_mime_part(part: dict) -> tuple[str, str, str]:
    """Return (mime, decoded_text, charset) for one Body.content[] item."""
    raw_ct = part.get("contentType") or part.get("content-type") or ""
    mime, charset = _parse_content_type(str(raw_ct))
    encoding = (
        part.get("contentTransferEncoding")
        or part.get("content-transfer-encoding")
        or ""
    ).strip().lower()
    data = part.get("data", "")
    if data is None:
        blob = b""
    elif isinstance(data, bytes):
        blob = data
    else:
        text = str(data)
        if encoding in ("base64", "b64"):
            cleaned = re.sub(r"\s+", "", text)
            pad = (-len(cleaned)) % 4
            blob = base64.b64decode(cleaned + ("=" * pad), validate=False)
        elif encoding in ("quoted-printable", "quotedprintable", "qp"):
            blob = quopri.decodestring(text.encode("utf-8", "replace"))
        else:
            blob = text.encode("utf-8", "replace")
    return mime, _decode_bytes(blob, charset), charset


def decode_body(body: Any) -> tuple[str, str]:
    """Return (plain_text, html) from a DAS Body field."""
    if body is None or body == "":
        return "", ""
    if isinstance(body, str):
        if "<html" in body.lower() or "<div" in body.lower() or "<br" in body.lower():
            return _html_to_text(body), body
        return body, ""
    if not isinstance(body, dict):
        return str(body), ""

    parts = body.get("content")
    if parts is None and "data" in body:
        # Single part shaped like {contentType, data}
        parts = [body]
    if not isinstance(parts, list):
        text = _as_text(body)
        return text, ""

    plains: list[str] = []
    htmls: list[str] = []

    def walk(items: list) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            mime, text, _ = decode_mime_part(item)
            inner = item.get("content")
            if isinstance(inner, list):
                walk(inner)
                continue
            if mime.startswith("multipart/"):
                continue
            if mime.startswith("text/html"):
                htmls.append(text)
            elif mime.startswith("text/plain"):
                plains.append(text)
            elif mime.startswith("text/"):
                plains.append(text)

    walk(parts)
    html = "\n\n".join(h for h in htmls if h.strip())
    plain = "\n\n".join(p for p in plains if p.strip())
    if not plain and html:
        plain = _html_to_text(html)
    return plain, html


def parse_domino_datetime(raw: Any) -> str:
    """Pretty-print a Domino datetime (keep original if unknown). Taipei-labelled when possible."""
    s = _as_text(raw)
    if not s:
        return ""
    # 20261118T090000,00+08  or  20261118T090000,00Z
    m = re.match(
        r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(?:[,.]\d+)?(?:\s*)?(Z|[+-]\d{2})?",
        s,
    )
    if m:
        y, mo, d, hh, mm, ss, off = m.groups()
        try:
            naive = dt.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss))
        except ValueError:
            return s
        if off == "Z":
            aware = naive.replace(tzinfo=dt.timezone.utc).astimezone(TZ_TAIPEI)
            return aware.strftime("%Y-%m-%d %H:%M:%S Asia/Taipei")
        if off and re.match(r"[+-]\d{2}", off):
            hours = int(off)
            aware = naive.replace(tzinfo=dt.timezone(dt.timedelta(hours=hours)))
            return aware.astimezone(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S Asia/Taipei")
        # no offset: treat as already Taipei wall time
        return naive.strftime("%Y-%m-%d %H:%M:%S Asia/Taipei")
    # ISO
    try:
        iso = s.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo:
            return parsed.astimezone(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S Asia/Taipei")
        return parsed.strftime("%Y-%m-%d %H:%M:%S Asia/Taipei")
    except ValueError:
        return s


def _viewentry_value(item: dict) -> Any:
    if "text" in item:
        t = item["text"]
        return t.get("0") if isinstance(t, dict) else t
    if "textlist" in item:
        tl = item["textlist"]
        if isinstance(tl, dict) and "text" in tl:
            texts = tl["text"]
            if isinstance(texts, list):
                bits = []
                for x in texts:
                    if isinstance(x, dict):
                        bits.append(str(x.get("0", x)))
                    else:
                        bits.append(str(x))
                return ", ".join(bits)
            if isinstance(texts, dict):
                return texts.get("0") or str(texts)
        return str(tl)
    if "datetime" in item:
        d = item["datetime"]
        return d.get("0") if isinstance(d, dict) else d
    if "datetimelist" in item:
        dl = item["datetimelist"]
        if isinstance(dl, dict) and "datetime" in dl:
            dts = dl["datetime"]
            if isinstance(dts, list) and dts:
                first = dts[0]
                return first.get("0") if isinstance(first, dict) else first
        return str(dl)
    if "number" in item:
        n = item["number"]
        return n.get("0") if isinstance(n, dict) else n
    return None


def parse_viewentry(entry: dict) -> dict:
    """Extract unid / date / subject / from from a ReadViewEntries viewentry."""
    unid = entry.get("@unid") or entry.get("@unidex") or ""
    named: dict[str, Any] = {}
    texts: list[str] = []
    dates: list[str] = []
    for item in entry.get("entrydata") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("@name") or "")
        val = _viewentry_value(item)
        if val is None:
            continue
        if name:
            named[name] = val
        if "datetime" in item or "datetimelist" in item:
            dates.append(str(val))
        else:
            s = str(val).strip()
            if s:
                texts.append(s)

    def _textish(*keys: str) -> str:
        """Pick the first named column that looks like a person/subject string, not a number."""
        for key in keys:
            if key not in named:
                continue
            s = _as_text(named[key])
            if not s:
                continue
            if re.fullmatch(r"\d{1,8}", s):
                # e.g. this mailbox's Inbox $86 is a number (211), not Who
                continue
            return s
        return ""

    subject = _textish("Subject", "$73", "$92", "_Subject")
    # $93 is the Who column on this Domino 14 Inbox; $86 is a numeric icon/size field here
    frm = _textish("From", "Who", "INetFrom", "$93", "_From", "$86")
    date_raw = _as_text(
        named.get("DeliveredDate")
        or named.get("PostedDate")
        or named.get("$70")
        or named.get("Date")
        or (dates[0] if dates else "")
    )

    # Heuristic fallback when columns are unnamed: typically Who, Date, Subject
    if not subject or not frm:
        cleaned = [t for t in texts if t not in ("0", "1") and not re.fullmatch(r"\d{1,8}", t)]
        if not frm and cleaned:
            frm = cleaned[0]
        if not subject:
            rest = [t for t in cleaned if t != frm]
            if rest:
                subject = max(rest, key=len)

    return {
        "unid": unid,
        "subject": subject,
        "from": frm,
        "date": parse_domino_datetime(date_raw) if date_raw else "",
        "date_raw": date_raw,
        "position": entry.get("@position"),
    }


def _sort_key_date(row: dict) -> str:
    return row.get("date_raw") or row.get("date") or ""


class VerseClient:
    """HTTPS session for HCL Verse / Domino Access Services.

    Write operations require ``enable_write=True`` explicitly.
    """

    def __init__(
        self,
        base: str = DEFAULT_BASE,
        mail: str | None = None,
        username: str | None = None,
        password: str | None = None,
        enable_write: bool = False,
        verify: bool = False,
        timeout: int = 45,
    ) -> None:
        self.base = base.rstrip("/")
        self.mail = mail  # discovered on login if omitted
        self._username = username
        self._password = password
        self.enable_write = enable_write
        self.verify = verify
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": CHROME_UA,
                "Accept": "application/json, text/javascript, text/html, */*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,zh-TW;q=0.8",
            }
        )
        self.nonce: str | None = None
        self.mail_source: str | None = None  # "discovered" | "default" | "provided"

    # ------------------------------------------------------------------ login
    def login(self, username: str | None = None, password: str | None = None) -> dict:
        """POST {BASE}/names.nsf?Login. Success → LtpaToken or DomAuthSessId cookie."""
        user = username or self._username
        pw = password or self._password
        if not user or not pw:
            user, pw = _credentials()
            self._username = user
        # keep password only in memory on the instance for a possible retry
        self._password = pw

        def attempt(base: str, user_name: str) -> tuple[int, list[str], str]:
            url = f"{base}/names.nsf?Login"
            resp = self.session.post(
                url,
                data={"Username": user_name, "Password": pw, "RedirectTo": "/api"},
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": base,
                    "Referer": f"{base}/verse",
                },
                timeout=self.timeout,
                verify=self.verify,
                allow_redirects=True,
            )
            cookies = [c.name for c in self.session.cookies if c.name in AUTH_COOKIES]
            return resp.status_code, cookies, resp.url

        # Drop any prior auth cookies before a fresh login (ignore if absent)
        for c in list(self.session.cookies):
            if c.name in AUTH_COOKIES:
                try:
                    self.session.cookies.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass

        status, cookies, final_url = attempt(self.base, user)
        retried_as = None
        if not cookies and "@" not in user:
            # Common alternate form used by existing box tools
            alt = f"{user}@ecic.com.tw"
            status, cookies, final_url = attempt(self.base, alt)
            retried_as = alt
            if cookies:
                self._username = alt

        if not cookies and self.base != PORTAL_BASE:
            # Last-resort: same Login form on the portal host
            p_status, p_cookies, p_url = attempt(PORTAL_BASE, self._username or user)
            if p_cookies:
                status, cookies, final_url = p_status, p_cookies, p_url

        if not cookies:
            raise RuntimeError(
                "登入失敗：沒有拿到 LtpaToken / DomAuthSessId"
                + (f"（已另試 {retried_as}）" if retried_as else "")
                + f"；HTTP {status}，最終 URL host={urllib.parse.urlparse(final_url).hostname}"
            )

        if not self.mail:
            found = self.discover_mailfile()
            if found:
                self.mail = found
                self.mail_source = "discovered"
            else:
                raise RuntimeError(
                    "無法從登入資訊探索此帳號的 mailfile；為避免讀取錯誤信箱，已停止。"
                )
        else:
            self.mail_source = "provided"
            # still run discovery for the test report, but do not override
            _ = self.discover_mailfile(set_if_missing=False)

        return {
            "ok": True,
            "http_status": status,
            "auth_cookies": cookies,  # names only
            "username": self._username,
            "mail": self.mail,
            "mail_source": self.mail_source,
        }

    def discover_mailfile(self, set_if_missing: bool = True) -> str | None:
        """Find /mail/<file>.nsf from /verse HTML, redirects, or known endpoints."""
        found: list[str] = []

        def collect(text: str | None) -> None:
            if not text:
                return
            for m in MAILFILE_RE.findall(text):
                if m not in found:
                    found.append(m)

        try:
            resp = self.session.get(
                f"{self.base}/verse",
                timeout=self.timeout,
                verify=self.verify,
                allow_redirects=True,
            )
            collect(resp.url)
            collect(resp.text[:400_000])
            for h in resp.history:
                collect(h.headers.get("Location") or h.headers.get("location") or "")
                collect(h.url)
        except requests.RequestException:
            pass

        # Common Verse bootstrap / user-info endpoints (all GET, read-only)
        for path in (
            "/verse/api/user",
            "/api",
            "/api/user",
        ):
            try:
                resp = self.session.get(
                    f"{self.base}{path}",
                    timeout=self.timeout,
                    verify=self.verify,
                    allow_redirects=True,
                )
                collect(resp.url)
                collect(resp.text[:200_000])
            except requests.RequestException:
                continue

        mail = found[0] if found else None
        if mail and set_if_missing and not self.mail:
            self.mail = mail
            self.mail_source = "discovered"
        self._discovered_mailfiles = found
        return mail

    def _require_mail(self) -> str:
        if not self.mail:
            raise RuntimeError("MAILFILE 未知：請先 login() 或傳入 mail=")
        if not self.mail.startswith("/"):
            return "/" + self.mail
        return self.mail

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base + path

    def _get(self, path: str, **kwargs) -> requests.Response:
        resp = self.session.get(
            self._url(path),
            timeout=kwargs.pop("timeout", self.timeout),
            verify=self.verify,
            allow_redirects=True,
            **kwargs,
        )
        return resp

    # ------------------------------------------------------------------ nonce
    def get_nonce(self) -> str:
        """GET /verse then GET {MAIL}/iNotes/Mail/?OpenDocument; parse ShimmerS cookie.

        URL-decode ShimmerS and take the 32-char value of N: via
        ``(?:^|&)N:([^&]+)``. The nonce is stable for the session.
        """
        mail = self._require_mail()
        self._get("/verse")
        # iNotes frameset open — this is the mailbox shell, not a single message
        self._get(f"{mail}/iNotes/Mail/?OpenDocument")

        raw_values: list[str] = []
        for c in self.session.cookies:
            if c.name == "ShimmerS" and c.value:
                raw_values.append(c.value)

        if not raw_values:
            raise RuntimeError("找不到 ShimmerS cookie，無法取出 Nonce")

        for raw in raw_values:
            decoded = urllib.parse.unquote(raw)
            m = NONCE_RE.search(decoded)
            if not m:
                # sometimes the cookie is double-encoded
                decoded2 = urllib.parse.unquote(decoded)
                m = NONCE_RE.search(decoded2)
            if m:
                nonce = m.group(1).strip()
                self.nonce = nonce
                return nonce

        raise RuntimeError("ShimmerS cookie 已取得，但無法用 N: 正規式解析 Nonce")

    # ---------------------------------------------------------------- folders
    def list_folders(self, page_size: int = 100) -> list[dict]:
        """GET {MAIL}/api/data/collections; keep entries with @folder=true.

        Returns a list of {title, unid, href, raw_keys...}.
        """
        mail = self._require_mail()
        folders: list[dict] = []
        seen: set[str] = set()
        page = 0
        # DAS typically uses ps/page; also try start/count if needed
        while page < 50:
            path = f"{mail}/api/data/collections?ps={page_size}&page={page}"
            resp = self._get(path, headers={"Accept": "application/json"})
            if resp.status_code != 200:
                if page == 0:
                    raise RuntimeError(
                        f"list_folders 失敗：HTTP {resp.status_code} "
                        f"(content-type={resp.headers.get('Content-Type', '')})"
                    )
                break
            data = self._json(resp)
            entries = self._collection_entries(data)
            if not entries:
                break
            new = 0
            for e in entries:
                if not self._is_folder(e):
                    continue
                title = _as_text(e.get("@title") or e.get("title") or e.get("name"))
                unid = _as_text(e.get("@unid") or e.get("unid"))
                key = unid or title
                if not key or key in seen:
                    continue
                seen.add(key)
                folders.append(
                    {
                        "title": title,
                        "unid": unid,
                        "href": _as_text(e.get("@href") or e.get("href")),
                    }
                )
                new += 1
            if len(entries) < page_size:
                break
            # if a page added nothing folder-wise but was full of views, keep going
            page += 1
        self._folders_cache = folders
        return folders

    @staticmethod
    def _is_folder(entry: dict) -> bool:
        flag = entry.get("@folder", entry.get("folder"))
        if isinstance(flag, str):
            return flag.strip().lower() in ("true", "1", "yes")
        return bool(flag)

    @staticmethod
    def _collection_entries(data: Any) -> list[dict]:
        if isinstance(data, list):
            return [e for e in data if isinstance(e, dict)]
        if isinstance(data, dict):
            for key in ("@entries", "entries", "items", "data", "collections"):
                val = data.get(key)
                if isinstance(val, list):
                    return [e for e in val if isinstance(e, dict)]
            # single object
            if "@title" in data or "@unid" in data:
                return [data]
        return []

    def _json(self, resp: requests.Response) -> Any:
        try:
            return resp.json()
        except ValueError as e:
            snippet = resp.text[:120].replace("\n", " ")
            # never leak a login form / token-looking payload
            low = snippet.lower()
            if "password" in low or "ltpatoken" in low or "shimmers" in low:
                snippet = "<redacted>"
            raise RuntimeError(
                f"回應不是 JSON（HTTP {resp.status_code}, {snippet!r}）"
            ) from e

    def resolve_folder(self, name_or_unid: str) -> dict | None:
        """Match a folder by exact title, trailing name, or UNID."""
        target = (name_or_unid or "").strip()
        if not target:
            return None
        target = FOLDER_ALIASES.get(target.lower(), target)
        folders = getattr(self, "_folders_cache", None) or self.list_folders()
        if UNID_RE.match(target):
            for f in folders:
                if f["unid"].lower() == target.lower():
                    return f
        for f in folders:
            if f["title"] == target:
                return f
        # nested titles sometimes look like "parent>child" or "parent\\child"
        for f in folders:
            title = f["title"]
            if title.endswith(">" + target) or title.endswith("/" + target) or title.endswith("\\" + target):
                return f
        # case-insensitive exact
        low = target.lower()
        for f in folders:
            if f["title"].lower() == low:
                return f
        return None

    # ---------------------------------------------------------------- views
    def list_view(self, name_or_unid: str, count: int = 500, start: int = 1) -> dict:
        """GET {MAIL}/{view}?ReadViewEntries&outputformat=JSON&count=...

        ``name_or_unid`` may be a reserved view like ``($Inbox)``, a folder
        title (resolved to its UNID via collections), or a 32-char UNID.
        Returns {total, entries:[{unid,subject,from,date,...}], view_used}.
        """
        mail = self._require_mail()
        view = (name_or_unid or "").strip()
        if not view:
            raise ValueError("list_view 需要資料夾名稱或 UNID")

        # Inbox alias
        aliases = {
            "inbox": "($Inbox)",
            "收件匣": "($Inbox)",
            "sent": "($Sent)",
            "已傳送": "($Sent)",
            "drafts": "($Drafts)",
            "draft": "($Drafts)",
        }
        view = aliases.get(view.lower(), view)

        candidates: list[str] = []
        if view.startswith("(") or UNID_RE.match(view) or view.startswith("$"):
            candidates.append(view)
        else:
            folder = self.resolve_folder(view)
            if folder and folder.get("unid"):
                candidates.append(folder["unid"])
            candidates.append(view)
            if folder and folder.get("title") and folder["title"] not in candidates:
                candidates.append(folder["title"])

        last_err = None
        for cand in candidates:
            encoded = urllib.parse.quote(cand, safe="()$")
            path = (
                f"{mail}/{encoded}?ReadViewEntries"
                f"&outputformat=JSON&count={int(count)}&start={int(start)}"
            )
            resp = self._get(path, headers={"Accept": "application/json, text/javascript, */*;q=0.01"})
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code} for view {cand!r}"
                continue
            try:
                data = self._json(resp)
            except RuntimeError as e:
                last_err = str(e)
                continue
            raw_entries = data.get("viewentry") or []
            if isinstance(raw_entries, dict):
                raw_entries = [raw_entries]
            entries = [parse_viewentry(e) for e in raw_entries if isinstance(e, dict)]
            total = data.get("@toplevelentries")
            try:
                total_n = int(total)
            except (TypeError, ValueError):
                total_n = len(entries)
            return {
                "total": total_n,
                "count": len(entries),
                "entries": entries,
                "view_used": cand,
                "start": start,
            }

        raise RuntimeError(f"list_view 失敗（{name_or_unid}）：{last_err or '沒有可用的視圖路徑'}")

    def find_in_view(self, name_or_unid: str, unid: str, page_size: int = 200) -> dict | None:
        """Page through a view and return the matching entry, or None.

        Needed because ReadViewEntries is typically oldest-first and a single
        request may cap out below @toplevelentries (e.g. Sign has 595 docs).
        """
        target = (unid or "").strip().upper()
        if not UNID_RE.match(target):
            raise ValueError(f"UNID 格式不正確：{unid!r}")
        start = 1
        seen = 0
        total = None
        while True:
            result = self.list_view(name_or_unid, count=page_size, start=start)
            if total is None:
                total = result["total"]
            for e in result.get("entries") or []:
                if (e.get("unid") or "").upper() == target:
                    return e
            n = result["count"]
            if n == 0:
                return None
            seen += n
            start += n
            if seen >= total or start > total:
                return None

    # ------------------------------------------------------------- documents
    def get_document(self, unid: str) -> dict:
        """GET {MAIL}/api/data/documents/unid/<UNID> and decode MIME Body.

        Returns subject / from / to / date / body_text / body_html.
        Uses DAS only (does not open the memo in iNotes, so it should not
        mark the message read).
        """
        mail = self._require_mail()
        unid = (unid or "").strip()
        if not UNID_RE.match(unid):
            raise ValueError(f"UNID 格式不正確：{unid!r}")
        path = f"{mail}/api/data/documents/unid/{unid}"
        resp = self._get(path, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"get_document 失敗：HTTP {resp.status_code} unid={unid}")
        data = self._json(resp)
        if not isinstance(data, dict):
            raise RuntimeError("get_document 回應不是物件")

        subject = _as_text(data.get("Subject") or data.get("subject"))
        frm = _as_text(
            data.get("From")
            or data.get("Principal")
            or data.get("INetFrom")
            or data.get("$UpdatedBy")
        )
        to = _as_text(data.get("SendTo") or data.get("INetSendTo") or data.get("Recipients"))
        cc = _as_text(data.get("CopyTo") or data.get("INetCopyTo"))
        date_raw = _as_text(
            data.get("DeliveredDate")
            or data.get("PostedDate")
            or data.get("ComposedDate")
            or data.get("$Created")
            or data.get("@modified")
        )
        body_text, body_html = decode_body(data.get("Body") or data.get("body"))
        return {
            "unid": _as_text(data.get("@unid")) or unid,
            "subject": subject,
            "from": frm,
            "to": to,
            "cc": cc,
            "date": parse_domino_datetime(date_raw) if date_raw else "",
            "date_raw": date_raw,
            "body_text": body_text,
            "body_html": body_html,
        }

    # -------------------------------------------------------------- calendar
    def list_calendar(
        self,
        since: dt.datetime | str | None = None,
        before: dt.datetime | str | None = None,
    ) -> list[dict]:
        """GET {MAIL}/api/calendar/events?since=&before= (UTC, max 100).

        ``since`` / ``before`` may be datetime or ISO strings. Naive datetimes
        are treated as Asia/Taipei. If both omitted, returns today's events
        (Taipei calendar day).
        """
        mail = self._require_mail()
        if since is None or before is None:
            start, end = _taipei_today_utc_window()
            since = since or start
            before = before or end
        since_s = _as_utc_iso(since)
        before_s = _as_utc_iso(before)
        q = urllib.parse.urlencode({"since": since_s, "before": before_s})
        path = f"{mail}/api/calendar/events?{q}"
        resp = self._get(path, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"list_calendar 失敗：HTTP {resp.status_code}")
        data = self._json(resp)
        events = data.get("events") if isinstance(data, dict) else data
        if events is None:
            events = []
        if not isinstance(events, list):
            raise RuntimeError("list_calendar 回應格式無法辨識")
        out = []
        for e in events:
            if not isinstance(e, dict):
                continue
            out.append(
                {
                    "summary": _as_text(e.get("summary") or e.get("title")),
                    "start": e.get("start"),
                    "end": e.get("end"),
                    "unid": _as_text(e.get("href") or e.get("id") or e.get("@unid")),
                    "location": _as_text(e.get("location") or e.get("x-lotus-room")),
                }
            )
        return out

    def _require_write(self) -> None:
        if not self.enable_write:
            raise RuntimeError(
                "寫入功能預設關閉；建立 VerseClient(enable_write=True) 才能搬信或寄信。"
            )

    # ----------------------------------------------------------- write operations
    def resolve_folder_unid(self, name_or_unid: str) -> str:
        """Return a 32-char folder UNID from a title, alias, or UNID."""
        target = (name_or_unid or "").strip()
        if not target:
            raise ValueError("資料夾名稱或 UNID 不可為空")
        if UNID_RE.match(target):
            return target.upper()
        folder = self.resolve_folder(target)
        if not folder or not folder.get("unid"):
            raise RuntimeError(f"找不到資料夾：{name_or_unid!r}")
        return folder["unid"]

    def move_to_folder(self, unids, dest_folder, source_folder=None) -> dict:
        """Move one or more messages from source_folder to dest_folder.

        POST {MAIL}/iNotes/Mail/?EditDocument&Form=l_HaikuErrorStatusJSON
             &ui=&PresetFields=s_NoMarkRead;1&xhr=1&sq=1

        Headers:
          X-IBM-INOTES-NONCE: <Nonce>
          X-Verse-Request: mail
          X-Requested-With: XMLHttpRequest
          Referer: {BASE}/verse
          Origin: {BASE}
          User-Agent: a real Chrome UA (required; already on the session)

        form-urlencoded fields:
          s_ViewName        = source folder UNID (Inbox UNID from collections)
          h_SetCommand      = h_ShimmerMoveCopyDocsToFolder
          h_DestFolder      = destination folder UNID
          h_Move            = 1
          h_EditAction      = h_Next
          h_SetEditNextScene= l_HaikuErrorStatusJSON
          h_SetDeleteList   = UNID(s) to move
          h_SetDeleteListCS = (empty)
          %%Nonce           = <Nonce>

        Success: JSON with sErrorProblem == "". Returns a dict with ok,
        http_status, sErrorProblem, and the source/dest UNIDs used.
        Never includes the nonce or credentials.
        """
        self._require_write()
        mail = self._require_mail()
        if source_folder is None or str(source_folder).strip() == "":
            raise ValueError("move_to_folder 需要 source_folder（s_ViewName 為來源資料夾 UNID）")

        if isinstance(unids, (str, bytes)):
            unid_list = [unids.decode() if isinstance(unids, bytes) else unids]
        else:
            unid_list = list(unids)
        unid_list = [u.strip().upper() for u in unid_list if str(u).strip()]
        if not unid_list:
            raise ValueError("move_to_folder 需要至少一個文件 UNID")
        for u in unid_list:
            if not UNID_RE.match(u):
                raise ValueError(f"UNID 格式不正確：{u!r}")

        src_unid = self.resolve_folder_unid(source_folder)
        dst_unid = self.resolve_folder_unid(dest_folder)
        if src_unid == dst_unid:
            raise ValueError("來源與目的資料夾是同一個")

        if not self.nonce:
            self.get_nonce()
        nonce = self.nonce
        if not nonce:
            raise RuntimeError("無法取得 Nonce，中止搬信")

        # Multiple UNIDs: concatenate (classic iNotes delete-list). One UNID is typical.
        delete_list = "".join(unid_list)
        path = (
            f"{mail}/iNotes/Mail/?EditDocument"
            f"&Form=l_HaikuErrorStatusJSON&ui=&PresetFields=s_NoMarkRead;1&xhr=1&sq=1"
        )
        # Preserve documented field order. requests urlencode will turn
        # %%Nonce into %25%25Nonce, matching the browser encoding.
        form = [
            ("s_ViewName", src_unid),
            ("h_SetCommand", "h_ShimmerMoveCopyDocsToFolder"),
            ("h_DestFolder", dst_unid),
            ("h_Move", "1"),
            ("h_EditAction", "h_Next"),
            ("h_SetEditNextScene", "l_HaikuErrorStatusJSON"),
            ("h_SetDeleteList", delete_list),
            ("h_SetDeleteListCS", ""),
            ("%%Nonce", nonce),
        ]
        headers = {
            "X-IBM-INOTES-NONCE": nonce,
            "X-Verse-Request": "mail",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.base}/verse",
            "Origin": self.base,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json, text/javascript, */*;q=0.01",
        }
        resp = self.session.post(
            self._url(path),
            data=form,
            headers=headers,
            timeout=self.timeout,
            verify=self.verify,
            allow_redirects=True,
        )
        problem, parsed = _parse_haiku_status(resp)
        ok = resp.status_code == 200 and parsed is not None and problem == ""
        result = {
            "ok": ok,
            "http_status": resp.status_code,
            "sErrorProblem": problem,
            "source_unid": src_unid,
            "dest_unid": dst_unid,
            "moved": unid_list,
        }
        if not ok:
            snippet = _safe_response_snippet(resp)
            extra = f"；sErrorProblem={problem}" if problem else ""
            raise RuntimeError(
                f"搬信失敗：HTTP {resp.status_code}{extra}"
                + (f"；回應：{snippet}" if snippet else "")
            )
        return result

    def send_mail(self, to, subject, body, cc=None, bcc=None, unid=None) -> dict:
        """Send a memo via the documented two-step iNotes / DAS flow.

        You cannot POST a new memo to a made-up path (404 "Entry not found
        in index"). Do it in two steps, both with the Chrome UA, nonce
        headers, and ``%%Nonce`` in the body:

        Step 1 — DAS creates a draft and returns the server-assigned UNID:
          POST {MAIL}/api/data/documents?form=Memo
          JSON: {"Form":"Memo","Subject":..., "SendTo":...,
                 "Body":{"type":"multipart","content":[
                    {"contentType":"text/html; charset=UTF-8","data":"<html>..."}
                 ]}}
          201 Location header's last segment is the 32-char UNID.

        Step 2 — issue the send command against that draft:
          POST {MAIL}/0/<UNID>/?EditDocument=&Form=h_PageUI&ui=dwa_form&xhr=1&sq=1
          form-urlencoded, browser-identical encoding: leading ``&``,
          spaces as %20 (not +), keep !* '(), field order as below,
          ``%%Nonce`` encoded as %25%25Nonce:

          id=<UNID>, BodyType=HTML, Form=Memo, SendTo=<to>, CopyTo=,
          BlindCopyTo=, Body=<HTML>, Subject=<subject>, SubmitAction=new,
          ReturnReceipt=0, HighPriority=0, Sign=0, Encrypt=0,
          s_AllAttachmentNames=, s_SaveFollowUp=0, FollowUpStatus=0,
          FollowUpText=, $KeepPrivate=0,
          s_MailerPrefix=HCL Verse Build 20805-885, HideSendBy=0,
          SaveOptions=1, h_SetCommand=h_ShimmerSendMail, MailOptions=1,
          h_SetPublishAction=h_Publish, h_SetSaveDoc=1, s_ImageUseCidRef=,
          BodyImgCids=, s_EmbeddedImageInfo=, s_DataUriInfo=,
          s_ConvertQuickrIconImageInfo=, s_NotesLinkIconInfo=,
          Importance=2, DeliveryPriority=N, %%Nonce=<Nonce>,
          h_SetReturnURL=[[./&Form=s_GetDocUnid_JSON&PresetFields=s_ScanUnid;NEW]],
          h_EditAction=h_Next

        Success is JSON ``{"unid": "<same UNID>"}``. An HTML "Form processed"
        body means the draft was saved but not sent (usually a bad UA or
        missing browser-like headers). Failed sends leave a draft behind.

        If ``unid`` is already a draft UNID, step 1 is skipped and only
        step 2 is posted (used when retrying the same draft).

        Returns a dict (never includes the nonce or password): ok, unid,
        step1_status, step2_status, reason, encoding_ok flags, header names.
        Recipients must be confirmed by the user before calling this.
        """
        self._require_write()
        mail = self._require_mail()
        to_s = _addr_field(to)
        cc_s = _addr_field(cc)
        bcc_s = _addr_field(bcc)
        if not to_s:
            raise ValueError("send_mail 需要收件人")
        subject = "" if subject is None else str(subject)
        html = _as_html_body(body)

        if not self.nonce:
            self.get_nonce()
        nonce = self.nonce
        if not nonce:
            raise RuntimeError("無法取得 Nonce，中止寄信")

        write_headers = {
            "User-Agent": CHROME_UA,
            "X-IBM-INOTES-NONCE": nonce,
            "X-Verse-Request": "mail",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.base}/verse",
            "Origin": self.base,
            "Accept": "application/json, text/javascript, */*;q=0.01",
        }

        draft_unid = (unid or "").strip().upper() or None
        step1_status = None
        location = None
        if draft_unid:
            if not UNID_RE.match(draft_unid):
                raise ValueError(f"UNID 格式不正確：{draft_unid!r}")
        else:
            payload = {
                "Form": "Memo",
                "Subject": subject,
                "SendTo": to_s,
                "Body": {
                    "type": "multipart",
                    "content": [
                        {
                            "contentType": "text/html; charset=UTF-8",
                            "data": html,
                        }
                    ],
                },
            }
            if cc_s:
                payload["CopyTo"] = cc_s
            if bcc_s:
                payload["BlindCopyTo"] = bcc_s
            headers1 = dict(write_headers)
            headers1["Content-Type"] = "application/json; charset=UTF-8"
            resp1 = self.session.post(
                self._url(f"{mail}/api/data/documents?form=Memo"),
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers1,
                timeout=self.timeout,
                verify=self.verify,
                allow_redirects=True,
            )
            step1_status = resp1.status_code
            location = resp1.headers.get("Location") or resp1.headers.get("location") or ""
            draft_unid = _unid_from_location(location)
            if not draft_unid:
                try:
                    body1 = resp1.json()
                except ValueError:
                    body1 = None
                if isinstance(body1, dict):
                    draft_unid = _as_text(body1.get("@unid") or body1.get("unid")).upper() or None
                    if draft_unid and not UNID_RE.match(draft_unid):
                        draft_unid = None
            if not draft_unid:
                return {
                    "ok": False,
                    "unid": None,
                    "step1_status": step1_status,
                    "step2_status": None,
                    "reason": "step1_no_unid",
                    "step1_snippet": _safe_response_snippet(resp1),
                    "to": to_s,
                    "subject": subject,
                }

        fields = [
            ("id", draft_unid),
            ("BodyType", "HTML"),
            ("Form", "Memo"),
            ("SendTo", to_s),
            ("CopyTo", cc_s),
            ("BlindCopyTo", bcc_s),
            ("Body", html),
            ("Subject", subject),
            ("SubmitAction", "new"),
            ("ReturnReceipt", "0"),
            ("HighPriority", "0"),
            ("Sign", "0"),
            ("Encrypt", "0"),
            ("s_AllAttachmentNames", ""),
            ("s_SaveFollowUp", "0"),
            ("FollowUpStatus", "0"),
            ("FollowUpText", ""),
            ("$KeepPrivate", "0"),
            ("s_MailerPrefix", "HCL Verse Build 20805-885"),
            ("HideSendBy", "0"),
            ("SaveOptions", "1"),
            ("h_SetCommand", "h_ShimmerSendMail"),
            ("MailOptions", "1"),
            ("h_SetPublishAction", "h_Publish"),
            ("h_SetSaveDoc", "1"),
            ("s_ImageUseCidRef", ""),
            ("BodyImgCids", ""),
            ("s_EmbeddedImageInfo", ""),
            ("s_DataUriInfo", ""),
            ("s_ConvertQuickrIconImageInfo", ""),
            ("s_NotesLinkIconInfo", ""),
            ("Importance", "2"),
            ("DeliveryPriority", "N"),
            ("%%Nonce", nonce),
            (
                "h_SetReturnURL",
                "[[./&Form=s_GetDocUnid_JSON&PresetFields=s_ScanUnid;NEW]]",
            ),
            ("h_EditAction", "h_Next"),
        ]
        encoded = _browser_form_encode(fields, leading_amp=True)
        encoding_check = _encoding_diagnostics(encoded)
        headers2 = dict(write_headers)
        headers2["Content-Type"] = "application/x-www-form-urlencoded"
        path2 = f"{mail}/0/{draft_unid}/?EditDocument=&Form=h_PageUI&ui=dwa_form&xhr=1&sq=1"
        resp2 = self.session.post(
            self._url(path2),
            data=encoded,
            headers=headers2,
            timeout=self.timeout,
            verify=self.verify,
            allow_redirects=True,
        )
        step2_status = resp2.status_code
        parsed, form_processed, returned_unid = _parse_send_response(resp2)
        same = bool(returned_unid and returned_unid.upper() == draft_unid.upper())
        ok = parsed is not None and same and not form_processed
        if ok:
            reason = "sent"
        elif form_processed:
            reason = "form_processed"
        elif parsed is not None and returned_unid and not same:
            reason = "unid_mismatch"
        elif parsed is None:
            reason = "step2_non_json"
        else:
            reason = "step2_unexpected_json"

        header_names = [
            "User-Agent",
            "X-IBM-INOTES-NONCE",
            "X-Verse-Request",
            "X-Requested-With",
            "Referer",
            "Origin",
            "Content-Type",
            "Accept",
        ]
        return {
            "ok": ok,
            "unid": draft_unid,
            "returned_unid": returned_unid,
            "step1_status": step1_status,
            "step2_status": step2_status,
            "reason": reason,
            "form_processed": form_processed,
            "step2_snippet": _safe_response_snippet(resp2),
            "to": to_s,
            "subject": subject,
            "encoding": encoding_check,
            "ua": CHROME_UA,
            "write_header_names": header_names,
            "nonce_header_present": True,
        }


def _addr_field(value) -> str:
    """Flatten a recipient (str or sequence) into a comma-separated string."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        parts = [str(x).strip() for x in value if str(x).strip()]
        return ", ".join(parts)
    return str(value).strip()


def _as_html_body(body: str | None) -> str:
    text = "" if body is None else str(body)
    stripped = text.lstrip().lower()
    if stripped.startswith("<html"):
        return text
    return f"<html><body>{text}</body></html>"


def _browser_form_encode(fields: list[tuple[str, str]], leading_amp: bool = True) -> bytes:
    """Encode like Chrome: spaces as %20 (not +), keep !*'(), optional leading &.

    ``%%Nonce`` therefore becomes ``%25%25Nonce``.
    """
    safe = "!*'()"
    parts: list[str] = []
    for key, val in fields:
        ek = urllib.parse.quote(str(key), safe=safe)
        ev = urllib.parse.quote("" if val is None else str(val), safe=safe)
        parts.append(f"{ek}={ev}")
    body = "&".join(parts)
    if leading_amp:
        body = "&" + body
    return body.encode("utf-8")


def _encoding_diagnostics(encoded: bytes) -> dict:
    """Describe encoding choices without exposing the nonce value."""
    text = encoded.decode("utf-8", "replace")
    redacted = re.sub(r"%25%25Nonce=[^&]*", "%25%25Nonce=<redacted>", text)
    # Don't return the redacted body (it still has subject/to); only flags.
    return {
        "leading_amp": text.startswith("&"),
        "has_plus_for_space": ("+" in text) and ("%20" in text or " " not in text),
        "literal_space": " " in text,
        "pct25pct25Nonce_present": "%25%25Nonce=" in text,
        "literal_pctpctNonce": "%%Nonce=" in text,
        "length": len(encoded),
        "starts_with": redacted[:2],
    }


def _unid_from_location(loc: str | None) -> str | None:
    if not loc:
        return None
    raw = loc.strip()
    # drop query/fragment
    path = raw.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    seg = path.split("/")[-1] if path else ""
    if UNID_RE.match(seg):
        return seg.upper()
    m = UNID_RE.search(raw)
    return m.group(0).upper() if m else None


def _parse_send_response(resp: requests.Response) -> tuple[dict | None, bool, str | None]:
    """Return (parsed_json, form_processed, returned_unid)."""
    raw = (resp.text or "").strip()
    lowered = raw.lower()
    form_processed = "form processed" in lowered
    stripped = re.sub(r"^\)\]\}'?,?\s*", "", raw)
    data = None
    try:
        data = json.loads(stripped)
    except ValueError:
        m = re.search(r'\{\s*"unid"\s*:\s*"([0-9A-Fa-f]{32})"\s*\}', raw)
        if m:
            data = {"unid": m.group(1)}
        else:
            data = None
    returned = None
    if isinstance(data, dict):
        returned = _as_text(data.get("unid") or data.get("@unid")).upper() or None
        if returned and not UNID_RE.match(returned):
            returned = None
    else:
        data = None
    return data, form_processed, returned


def _safe_response_snippet(resp: requests.Response, limit: int = 180) -> str:
    """Short response preview with secrets stripped — never includes nonce/password/cookies."""
    text = (resp.text or "").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"(?i)(password|passwd|ltpatoken|domauthsessid|shimmers|nonce)(=|\s*:\s*)[^,&\s\"']+", r"\1=<redacted>", text)
    text = re.sub(r"%25%25Nonce=[^&]*", "%25%25Nonce=<redacted>", text)
    text = re.sub(r"%%Nonce=[^&]*", "%%Nonce=<redacted>", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "..."
    return text


def _parse_haiku_status(resp: requests.Response) -> tuple[str, dict | None]:
    """Return (sErrorProblem, parsed_json_or_None). Success is problem == '' and JSON present."""
    raw = (resp.text or "").strip()
    raw = re.sub(r"^\)\]\}'?,?\s*", "", raw)
    data = None
    try:
        data = json.loads(raw)
    except ValueError:
        m = re.search(r"\{[^{}]*sErrorProblem[^{}]*\}", raw, re.I)
        if m:
            try:
                data = json.loads(m.group(0))
            except ValueError:
                data = None
    if not isinstance(data, dict):
        # Non-JSON body (often HTML "Form processed") is a failure
        if re.search(r"sErrorProblem", raw, re.I):
            m = re.search(r"sErrorProblem\s*['\"]?\s*[:=]\s*['\"]([^'\"]*)['\"]", raw, re.I)
            return (m.group(1) if m else "unparsed"), None
        return ("non-json response", None)
    problem = data.get("sErrorProblem")
    if problem is None:
        # some responses nest the status
        for v in data.values():
            if isinstance(v, dict) and "sErrorProblem" in v:
                problem = v.get("sErrorProblem")
                break
    if problem is None:
        problem = ""
    return str(problem), data


def _taipei_today_utc_window(now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    now = now or dt.datetime.now(TZ_TAIPEI)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ_TAIPEI)
    else:
        now = now.astimezone(TZ_TAIPEI)
    start_local = dt.datetime.combine(now.date(), dt.time.min, tzinfo=TZ_TAIPEI)
    end_local = start_local + dt.timedelta(days=1)
    return start_local.astimezone(dt.timezone.utc), end_local.astimezone(dt.timezone.utc)


def _as_utc_iso(value: dt.datetime | str) -> str:
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z") or re.search(r"[+-]\d{2}:\d{2}$", s) or re.search(r"[+-]\d{4}$", s):
            return s if s.endswith("Z") or "T" in s else s
        try:
            parsed = dt.datetime.fromisoformat(s)
        except ValueError:
            return s
        value = parsed
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ_TAIPEI)
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _latest_entries(result: dict, n: int = 5) -> list[dict]:
    rows = list(result.get("entries") or [])
    dated = [r for r in rows if r.get("date_raw") or r.get("date")]
    if dated:
        dated.sort(key=_sort_key_date, reverse=True)
        return dated[:n]
    return rows[:n]


def _print_rows(rows: list[dict], limit: int = 5) -> None:
    for i, r in enumerate(rows[:limit], 1):
        subj = (r.get("subject") or "(無主旨)").replace("\n", " ")
        print(f"  {i}. {r.get('date') or '(無日期)'}  {subj}")
        if r.get("from"):
            print(f"      from: {r['from']}")


def cmd_test(args: argparse.Namespace) -> int:
    print("=== verse_http.py 唯讀測試 ===")
    print(f"BASE={args.base}")
    client = VerseClient(base=args.base, mail=args.mail, verify=False)

    # 1. login
    print("\n[1] 登入")
    try:
        info = client.login()
        print(
            f"  OK  HTTP {info['http_status']}  cookie={','.join(info['auth_cookies'])}  "
            f"user={info['username']}  MAIL={info['mail']} ({info['mail_source']})"
        )
        discovered = getattr(client, "_discovered_mailfiles", [])
        if discovered:
            print(f"  探索到的 mailfile: {', '.join(discovered)}")
    except Exception as e:
        print(f"  FAIL  {type(e).__name__}: {e}")
        return 1

    # 2. nonce (print only length + first 4 chars)
    print("\n[2] Nonce")
    try:
        nonce = client.get_nonce()
        prefix = nonce[:4] if nonce else ""
        print(f"  OK  length={len(nonce)}  first4={prefix}")
        if len(nonce) != 32:
            print("  注意：規格寫 32 碼，實際長度不同")
    except Exception as e:
        print(f"  FAIL  {type(e).__name__}: {e}")

    # 3. folders
    print("\n[3] 資料夾 (collections, @folder=true)")
    folders = []
    try:
        folders = client.list_folders()
        titles = [f["title"] or f["unid"] for f in folders]
        print(f"  OK  count={len(folders)}")
        print("  名稱: " + ", ".join(titles))
    except Exception as e:
        print(f"  FAIL  {type(e).__name__}: {e}")

    # 4. inbox
    print("\n[4] 收件匣 ($Inbox)")
    inbox = None
    try:
        inbox = client.list_view("($Inbox)", count=500)
        print(f"  OK  total={inbox['total']}  returned={inbox['count']}  view={inbox['view_used']}")
        latest = _latest_entries(inbox, 5)
        print("  最新 5 封：")
        _print_rows(latest)
    except Exception as e:
        print(f"  FAIL  {type(e).__name__}: {e}")

    # 5. 04Done
    print("\n[5] 資料夾 04Done")
    done = None
    exists = any((f.get("title") or "") == "04Done" for f in folders)
    if folders and not exists:
        # maybe a nested name
        exists = any("04Done" in (f.get("title") or "") for f in folders)
    if folders and not exists:
        print("  SKIP  collections 裡沒有名為 04Done 的資料夾")
    else:
        try:
            done = client.list_view("04Done", count=500)
            print(f"  OK  total={done['total']}  returned={done['count']}  view={done['view_used']}")
        except Exception as e:
            print(f"  FAIL  {type(e).__name__}: {e}")

    # 6. decode one document (prefer 04Done, else inbox)
    print("\n[6] 讀取並解碼一封信（DAS GET，不經 iNotes）")
    source = None
    pick = None
    if done and done.get("entries"):
        source = "04Done"
        pick = _latest_entries(done, 1)[0]
    elif inbox and inbox.get("entries"):
        source = "($Inbox)"
        pick = _latest_entries(inbox, 1)[0]
    if not pick or not pick.get("unid"):
        print("  SKIP  沒有可讀的 UNID")
    else:
        try:
            doc = client.get_document(pick["unid"])
            body = (doc.get("body_text") or "").replace("\r\n", "\n")
            preview = body[:300]
            print(f"  OK  來源={source}  unid={doc['unid']}")
            print(f"  Subject: {doc.get('subject') or '(無主旨)'}")
            print(f"  From:    {doc.get('from')}")
            print(f"  To:      {doc.get('to')}")
            print(f"  Date:    {doc.get('date')}")
            print(f"  Body({len(body)} chars) 前 300 字：")
            print("  ---")
            for line in preview.split("\n"):
                print(f"  {line}")
            print("  ---")
        except Exception as e:
            print(f"  FAIL  {type(e).__name__}: {e}")

    # 7. today's calendar
    print("\n[7] 今天的行事曆（台北日，since/before 以 UTC 送出）")
    try:
        start, end = _taipei_today_utc_window()
        events = client.list_calendar(start, end)
        today = dt.datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d")
        print(
            f"  OK  count={len(events)}  date={today} Asia/Taipei  "
            f"since={_as_utc_iso(start)}  before={_as_utc_iso(end)}"
        )
        for i, ev in enumerate(events[:10], 1):
            print(f"  {i}. {ev.get('summary') or '(無標題)'}")
        if len(events) > 10:
            print(f"  ... 另有 {len(events) - 10} 筆")
        if len(events) >= 100:
            print("  注意：DAS 一次最多 100 筆，可能被截斷")
    except Exception as e:
        print(f"  FAIL  {type(e).__name__}: {e}")

    print("\n=== 測試結束（未呼叫 move_to_folder / send_mail）===")
    return 0


def cmd_move(args: argparse.Namespace) -> int:
    client = VerseClient(base=args.base, mail=args.mail, enable_write=True, verify=False)
    try:
        client.login()
        result = client.move_to_folder(args.unid, args.dst, source_folder=args.src)
    except Exception as e:
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    print(
        f"OK  moved {result['moved'][0]}  {args.src} -> {args.dst}  "
        f"HTTP {result['http_status']}  sErrorProblem=''  "
        f"src_folder={result['source_unid']}  dst_folder={result['dest_unid']}"
    )
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    client = VerseClient(base=args.base, mail=args.mail, enable_write=True, verify=False)
    try:
        client.login()
        result = client.send_mail(args.to, args.subject, args.html)
    except Exception as e:
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    flags = result.get("encoding") or {}
    print(
        f"{'OK' if result['ok'] else 'FAIL'}  reason={result.get('reason')}  "
        f"unid={result.get('unid') or '-'}  "
        f"step1={result.get('step1_status')}  step2={result.get('step2_status')}  "
        f"to={result.get('to')}  subject={result.get('subject')}"
    )
    print(
        f"  encoding leading_amp={flags.get('leading_amp')}  "
        f"%25%25Nonce={flags.get('pct25pct25Nonce_present')}  "
        f"literal_space={flags.get('literal_space')}  "
        f"form_processed={result.get('form_processed')}"
    )
    if not result["ok"] and result.get("step2_snippet"):
        print(f"  snippet={result['step2_snippet']}")
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--enable-write",
        action="store_true",
        help="明確啟用搬信與寄信子命令（預設僅提供唯讀功能）",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("test", help="唯讀測試：登入、Nonce、資料夾、收件匣、04Done、一封信、今天行事曆")
    t.add_argument("--base", default=DEFAULT_BASE, help="Domino 主機，預設 mail1")
    t.add_argument("--mail", default=None, help="明確指定 mailfile 路徑（預設自動探索目前使用者信箱）")
    t.set_defaults(func=cmd_test)
    if args_write_enabled(argv):
        m = sub.add_parser("move", help="把一封信從來源資料夾搬到目的資料夾")
        m.add_argument("unid", help="信件 UNID（32 碼 hex）")
        m.add_argument("src", help="來源資料夾名稱或 UNID，例如 Inbox / ($Inbox) / Other")
        m.add_argument("dst", help="目的資料夾名稱或 UNID，例如 Other / Sign")
        m.add_argument("--base", default=DEFAULT_BASE, help="Domino 主機，預設 mail1")
        m.add_argument("--mail", default=None, help="MAILFILE 路徑（預設自動探索）")
        m.set_defaults(func=cmd_move)
        s = sub.add_parser("send", help="寄出一封 HTML 信（真實寄出，請先確認收件人）")
        s.add_argument("--to", required=True, help="收件人（逗號分隔）；本工具會真實寄出")
        s.add_argument("--subject", required=True, help="主旨")
        s.add_argument("--html", required=True, help="HTML 本文")
        s.add_argument("--base", default=DEFAULT_BASE, help="Domino 主機，預設 mail1")
        s.add_argument("--mail", default=None, help="MAILFILE 路徑（預設自動探索）")
        s.set_defaults(func=cmd_send)
    # Operations that do not need Domino Data Service (see no_das.py)
    from .no_das import register_commands

    register_commands(sub, args_write_enabled(argv))
    args = p.parse_args(argv)
    return args.func(args)


def args_write_enabled(argv: list[str] | None) -> bool:
    """Inspect the global opt-in flag before exposing any write subcommands."""
    values = sys.argv[1:] if argv is None else argv
    return "--enable-write" in values


if __name__ == "__main__":
    sys.exit(main())
