"""Operations that do NOT need Domino Data Service (DAS).

The mailbox database property "允許 Domino 資料服務 / Allow Domino Data Service"
may be set to 永不 (Never); then every ``/api/data/...`` call answers HTTP 403.
HCL Verse itself does not use DAS: its web client talks to iNotes endpoints.
This module uses those same endpoints, so it works on any mailbox Verse can open.

What is here (all verified against a real mailbox on 2026-12-10, see README):

* ``read_message``      GET  ``{MAIL}/0/{UNID}/?OpenDocument&Form=l_inlineJSON``
* ``download_attachment`` GET ``{MAIL}/0/{UNID}/$File/{name}``
* ``list_events``       GET  ``{MAIL}/api/calendar/events`` (Calendar service, not DAS)
* ``create_draft``      POST ``{MAIL}/0/$new/?EditDocument&Form=h_PageUI``  (saves a draft, never sends)
* ``create_event``      POST ``{MAIL}/($Calendar)/$new/?EditDocument&Form=h_PageUI``  (no invitations)
* ``delete_event``      DELETE ``{MAIL}/api/calendar/events/{id}``

Write operations require ``enable_write=True``, like the rest of this package.
The form field templates below are replays of what the Verse web client posts;
they carry no personal data. Everything user specific (From, subject, times) is
filled in at call time.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import urllib.parse
from typing import Any

import requests

from .cli import (
    CHROME_UA,
    DEFAULT_BASE,
    TZ_TAIPEI,
    UNID_RE,
    VerseClient,
    _addr_field,
    _as_html_body,
    _as_text,
    _as_utc_iso,
    _browser_form_encode,
    _safe_response_snippet,
    _taipei_today_utc_window,
    parse_domino_datetime,
)

# Domino time zone string for Taiwan (UTC+8, no DST), as Verse sends it.
TAIPEI_TZ = "Z=-8$DO=0$ZN=China/Singapore/Taiwan/W. Australia/North Asia/Mongolia"

_JSON_PREFIX = re.compile(r"^\)\]\}'?,?\s*")
EVENT_ID_RE = re.compile(r"^[0-9A-Fa-f]{32}(-Lotus_Notes_Generated)?$")

# --- form templates ---------------------------------------------------------
# Placeholders (replaced by _fill): {SUBJECT} {BODY} {TO} {CC} {BCC} {FROM}
# {START} {END} {NONCE}. The nonce is also sent as a header.  Everything else is sent as is.
_DRAFT_TEMPLATE: list[tuple[str, str]] = [
    ("id", "$new"),
    ("BodyType", "HTML"),
    ("Form", "Memo"),
    ("SendTo", "{TO}"),
    ("CopyTo", "{CC}"),
    ("BlindCopyTo", "{BCC}"),
    ("Body", "{BODY}"),
    ("Subject", "{SUBJECT}"),
    ("SubmitAction", "new"),
    ("ReturnReceipt", "0"),
    ("HighPriority", "0"),
    ("Sign", "0"),
    ("Encrypt", "0"),
    ("FollowUpStatus", "0"),
    ("FollowUpText", ""),
    ("$KeepPrivate", "0"),
    ("s_MailerPrefix", "HCL Verse Build 20805-885"),
    ("HideSendBy", "0"),
    ("Principal", ""),
    ("From", "{FROM}"),
    ("SaveOptions", "1"),
    ("h_SetCommand", "h_ShimmerSave"),  # save only; the send command is h_ShimmerSendMail
    ("MailOptions", "0"),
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
    ("%%Nonce", "{NONCE}"),
    ("h_SetReturnURL", "[[./&Form=s_GetDocUnid_JSON&PresetFields=s_ScanUnid;NEW]]"),
    ("h_EditAction", "h_Next"),
]

# Calendar entry without invitations and without an online (Zoom) meeting.
# Verse pre-checks "線上會議"; this template simply never asks for one.
_EVENT_TEMPLATE: list[tuple[str, str]] = [
    ("h_EditAction", "h_Next"),
    ("h_SetEditCurrentScene", "l_StdPageEdit"),
    ("Sign", "0"),
    ("Encrypt", "0"),
    ("h_SetReturnURL", "[[./&Form=l_CallListener]]"),
    ("h_NoSceneTrail", "0"),
    ("h_SetCommand", "h_ShimmerSave"),
    ("h_SetSaveDoc", "1"),
    ("h_Name", "{SUBJECT}"),
    ("h_SetPublishAction", "h_Publish"),
    ("s_DisclaimerIsAdded", "0"),
    ("AppointmentType", "3"),  # 3 = calendar entry for yourself, no invitees
    ("s_SendNotice", "0"),
    ("Body", "{BODY}"),
    ("MailOptions", "1"),
    ("Form", "Appointment"),
    ("DeliveryReport", "B"),
    ("DeliveryPriority", "N"),
    ("Importance", "2"),
    ("Alarms", "1"),
    ("$Alarm", "1"),
    ("$AlarmOffset", "-15"),
    ("$AlarmUnit", "M"),
    ("AlarmTiming", "-1"),
    ("$AlarmDescription", "{SUBJECT}"),
    ("tmpAlarmOffset", "-15"),
    ("tmpAlarmUnit", "M"),
    ("tmpAlarmTiming", "-1"),
    ("s_SetReplyFlag", "0"),
    ("s_SetForwardedFrom", "0"),
    ("s_IgnoreQuota", "0"),
    ("s_ConvertImage", "0"),
    ("%%PostCharset", "UTF-8"),
    ("%%Nonce", "{NONCE}"),
    ("StartDate", "{START}"),
    ("EndDate", "{END}"),
    ("StartTimeZone", TAIPEI_TZ),
    ("EndTimeZone", TAIPEI_TZ),
    ("LocalTimeZone", TAIPEI_TZ),
    ("$PublicAccess", "1"),
    ("$BusyPriority", "1"),
    ("s_IsPublished", "0"),
    ("ThisStartDate", "{START}"),
    ("ThisEndDate", "{END}"),
    ("ThisInstDate", "{START}"),
    ("s_InstDate", "{START}"),
    ("s_PlainEditor", "0"),
    ("s_UsePlainTextAndHTML", "0"),
    ("s_UsePlainText", "0"),
    ("ExcludeFromView", "S;D;"),
    ("Subject", "{SUBJECT}"),
    ("RequestResponse", "1"),
    ("PencilIn", "1"),
    ("OrgTable", "C0"),
    ("Alarm", "1"),
    ("AlarmOffset", "-15"),
]

_TOKEN = re.compile(r"^\{([A-Z]+)\}$")


def _fill(template: list[tuple[str, str]], values: dict[str, str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, val in template:
        m = _TOKEN.match(val)
        if m:
            name = m.group(1)
            if name not in values:
                raise KeyError(f"範本欄位 {key} 缺少值 {name}")
            val = values[name]
        out.append((key, val))
    return out


def _domino_local(value: dt.datetime | str) -> str:
    """Datetime -> Domino local-time string with the Taipei zone, e.g. 20261210T120000$Z=-8$DO=0$ZN=..."""
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value.strip())
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ_TAIPEI)
    local = value.astimezone(TZ_TAIPEI)
    return f"{local.strftime('%Y%m%dT%H%M%S')}${TAIPEI_TZ}"


def _loads(text: str) -> Any:
    """Parse a Domino JSON body, tolerating the )]}' prefix and an empty body."""
    raw = _JSON_PREFIX.sub("", (text or "").strip())
    if not raw:
        return None
    return json.loads(raw)


def _item_strings(item: Any) -> list[str]:
    """Flatten a Domino item ({"@name":..., "text"/"textlist":...}) into its string values."""
    out: list[str] = []

    def walk(o: Any) -> None:
        if o is None:
            return
        if isinstance(o, str):
            out.append(o)
        elif isinstance(o, dict):
            for k, v in o.items():
                if k != "@name":
                    walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)

    walk(item)
    return out


def _find_item(group: Any, name: str) -> Any:
    items = (group or {}).get("item") if isinstance(group, dict) else None
    for it in items or []:
        if isinstance(it, dict) and str(it.get("@name", "")).lower() == name.lower():
            return it
    return None


_BLOCK_TAGS = r"br|p|div|tr|li|ul|ol|table|h[1-6]|blockquote|pre|hr"


def _strip_html(html: str) -> str:
    """HTML -> plain text. Block tags become line breaks; inline tags are simply dropped."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", html or "")
    text = re.sub(rf"(?i)</?(?:{_BLOCK_TAGS})\b[^>]*>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    for a, b in (("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"), ("&amp;", "&")):
        text = text.replace(a, b)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class NoDasVerseClient(VerseClient):
    """VerseClient plus operations that work when DAS is disabled on the mailbox."""

    # ------------------------------------------------------------------ helpers
    def _write_headers(self, *, form: bool = False) -> dict[str, str]:
        self._require_write()
        if not self.nonce:
            self.get_nonce()
        if not self.nonce:
            raise RuntimeError("無法取得 Nonce，中止寫入")
        headers = {
            "User-Agent": CHROME_UA,
            "X-IBM-INOTES-NONCE": self.nonce,
            "X-Verse-Request": "mail",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.base}/verse",
            "Origin": self.base,
            "Accept": "application/json, text/javascript, */*;q=0.01",
        }
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        return headers

    def _post_form(self, path: str, fields: list[tuple[str, str]]) -> requests.Response:
        return self.session.post(
            self._url(path),
            data=_browser_form_encode(fields, leading_amp=False),
            headers=self._write_headers(form=True),
            timeout=self.timeout,
            verify=self.verify,
            allow_redirects=True,
        )

    def default_from_address(self) -> str:
        user = (self._username or "").strip()
        if not user:
            raise ValueError("無法判斷寄件人，請傳入 from_address")
        return user if "@" in user else f"{user}@ecic.com.tw"

    # --------------------------------------------------------------- read mail
    def _inline_json(self, unid: str) -> dict:
        unid = (unid or "").strip()
        if not UNID_RE.match(unid):
            raise ValueError(f"UNID 格式不正確：{unid!r}")
        mail = self._require_mail()
        path = (
            f"{mail}/0/{unid}/?OpenDocument&sq=1&Form=l_inlineJSON"
            "&PresetFields=s_HandleAttachmentNames;1,s_HandleMime;1&xhr=1"
        )
        resp = self._get(path, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"讀信失敗：HTTP {resp.status_code} unid={unid}")
        try:
            data = _loads(resp.text)
        except ValueError as e:
            raise RuntimeError(f"讀信失敗：回應不是 JSON unid={unid}") from e
        if not isinstance(data, dict) or "DXX" not in data:
            raise RuntimeError(f"讀信失敗：回應缺少 DXX unid={unid}")
        return data

    def read_message(self, unid: str) -> dict:
        """Read one message without DAS. Body is Domino's HTML rendering."""
        data = self._inline_json(unid)

        def dx(name: str) -> list[str]:
            return [s for s in _item_strings(_find_item(data["DXX"], name)) if s]

        def html_item(name: str) -> str:
            return re.sub(r"\s+", " ", _strip_html(" ".join(_item_strings(_find_item(data.get("CopyDocItems"), name)))))

        subject = " ".join(dx("Subject")) or html_item("SubjectHtml")
        sender = (dx("INetFrom") or dx("From") or dx("Principal") or [""])[0]
        to = dx("InetSendTo") or dx("SendTo") or ([html_item("SendToHtml")] if html_item("SendToHtml") else [])
        cc = dx("InetCopyTo") or dx("CopyTo") or ([html_item("CopyToHtml")] if html_item("CopyToHtml") else [])
        date_raw = (dx("PostedDate") or dx("DeliveredDate") or [""])[0]
        body_html = "".join(_item_strings(_find_item(data.get("BodyItems"), "BodyHtml")))
        names = dx("h_AttachmentNames")
        sizes = [s for s in dx("h_AttachmentLengths")]
        attachments = [
            {"name": n, "size": int(sizes[i]) if i < len(sizes) and str(sizes[i]).isdigit() else None}
            for i, n in enumerate(names)
        ]
        return {
            "unid": unid.upper(),
            "subject": subject,
            "from": sender,
            "to": to,
            "cc": cc,
            "date_raw": date_raw,
            "date": parse_domino_datetime(date_raw) if date_raw else "",
            "body_html": body_html,
            "body_text": _strip_html(body_html),
            "attachments": attachments,
        }

    def download_attachment(self, unid: str, name: str) -> bytes:
        unid = (unid or "").strip()
        if not UNID_RE.match(unid):
            raise ValueError(f"UNID 格式不正確：{unid!r}")
        if not name or "/" in name or "\\" in name:
            raise ValueError("附件檔名不可為空或含路徑字元")
        mail = self._require_mail()
        resp = self._get(f"{mail}/0/{unid}/$File/{urllib.parse.quote(name, safe='')}")
        if resp.status_code != 200:
            raise RuntimeError(f"下載附件失敗：HTTP {resp.status_code}")
        return resp.content

    # ---------------------------------------------------------------- calendar
    def list_events(
        self,
        since: dt.datetime | str | None = None,
        before: dt.datetime | str | None = None,
    ) -> list[dict]:
        """Calendar service events (max 100). No events -> empty body -> ``[]``."""
        mail = self._require_mail()
        if since is None or before is None:
            start, end = _taipei_today_utc_window()
            since = since or start
            before = before or end
        q = urllib.parse.urlencode({"since": _as_utc_iso(since), "before": _as_utc_iso(before)})
        resp = self._get(f"{mail}/api/calendar/events?{q}", headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"讀行事曆失敗：HTTP {resp.status_code}")
        try:
            data = _loads(resp.text)
        except ValueError as e:
            raise RuntimeError("讀行事曆失敗：回應不是 JSON") from e
        events = data.get("events") if isinstance(data, dict) else data
        out = []
        for e in events or []:
            if not isinstance(e, dict):
                continue

            def when(v: Any) -> str:
                if isinstance(v, dict):
                    return f"{v.get('date', '')} {v.get('time', '')}{'Z' if v.get('utc') else ''}".strip()
                return _as_text(v)

            out.append(
                {
                    "summary": _as_text(e.get("summary") or e.get("title")),
                    "start": when(e.get("start")),
                    "end": when(e.get("end")),
                    "href": _as_text(e.get("href")),
                    "id": _as_text(e.get("id")),
                    "location": _as_text(e.get("location")),
                }
            )
        return out

    def create_event(
        self,
        subject: str,
        start: dt.datetime | str,
        end: dt.datetime | str,
        body: str | None = None,
    ) -> dict:
        """Create a calendar entry for yourself. No invitations, no online meeting.

        Naive datetimes are Asia/Taipei. Returns ``{"ok", "http_status", "unid"?}``;
        look the event up again with :meth:`list_events` to get its id.
        """
        subject = (subject or "").strip()
        if not subject:
            raise ValueError("create_event 需要主旨")
        s = dt.datetime.fromisoformat(start) if isinstance(start, str) else start
        e = dt.datetime.fromisoformat(end) if isinstance(end, str) else end
        if s.tzinfo is None:
            s = s.replace(tzinfo=TZ_TAIPEI)
        if e.tzinfo is None:
            e = e.replace(tzinfo=TZ_TAIPEI)
        if e <= s:
            raise ValueError("結束時間必須晚於開始時間")
        self._require_write()
        mail = self._require_mail()
        fields = _fill(
            _EVENT_TEMPLATE,
            {
                "SUBJECT": subject,
                "BODY": "<div></div>" if not body else str(body),
                "START": _domino_local(s),
                "END": _domino_local(e),
                "NONCE": self._ensure_nonce(),
            },
        )
        path = (
            f"{mail}/($Calendar)/$new/?EditDocument&Form=h_PageUI"
            "&PresetFields=s_DisclaimerIsAdded;0&ui=dwa_form&xhr=1&sq=1"
        )
        resp = self._post_form(path, fields)
        return self._save_result(resp, "create_event")

    def delete_event(self, event_id: str) -> dict:
        """Delete one calendar entry by id (or the href returned by list_events)."""
        self._require_write()
        mail = self._require_mail()
        eid = (event_id or "").strip()
        if eid.startswith("/"):
            if "/api/calendar/events/" not in eid:
                raise ValueError("event_id 路徑必須是 /api/calendar/events/…")
            path = eid
        else:
            if not EVENT_ID_RE.match(eid):
                raise ValueError(f"事件 ID 格式不正確：{event_id!r}")
            path = f"{mail}/api/calendar/events/{eid}"
        headers = self._write_headers()
        resp = self.session.delete(
            self._url(path), headers=headers, timeout=self.timeout, verify=self.verify, allow_redirects=True
        )
        if resp.status_code not in (200, 204):
            raise RuntimeError(f"刪除事件失敗：HTTP {resp.status_code}；{_safe_response_snippet(resp)}")
        return {"ok": True, "http_status": resp.status_code, "path": path}

    # ------------------------------------------------------------------- draft
    def create_draft(
        self,
        subject: str,
        body: str | None = None,
        to: Any = None,
        cc: Any = None,
        bcc: Any = None,
        from_address: str | None = None,
    ) -> dict:
        """Save a draft in the Drafts folder. NEVER sends; recipients are optional."""
        self._require_write()
        mail = self._require_mail()
        fields = _fill(
            _DRAFT_TEMPLATE,
            {
                "SUBJECT": "" if subject is None else str(subject),
                "BODY": _as_html_body(body),
                "TO": _addr_field(to),
                "CC": _addr_field(cc),
                "BCC": _addr_field(bcc),
                "FROM": (from_address or self.default_from_address()).strip(),
                "NONCE": self._ensure_nonce(),
            },
        )
        path = f"{mail}/0/$new/?EditDocument&Form=h_PageUI&ui=dwa_form&xhr=1&sq=1"
        resp = self._post_form(path, fields)
        return self._save_result(resp, "create_draft")

    def _ensure_nonce(self) -> str:
        if not self.nonce:
            self.get_nonce()
        if not self.nonce:
            raise RuntimeError("無法取得 Nonce，中止寫入")
        return self.nonce

    def _save_result(self, resp: requests.Response, what: str) -> dict:
        if resp.status_code != 200:
            raise RuntimeError(f"{what} 失敗：HTTP {resp.status_code}；{_safe_response_snippet(resp)}")
        try:
            data = _loads(resp.text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # An HTML body here usually means the form was rejected or the session expired.
            raise RuntimeError(f"{what} 失敗：回應不是預期的 JSON；{_safe_response_snippet(resp)}")
        unid = _as_text(data.get("unid") or data.get("@unid")).upper()
        if unid and not UNID_RE.match(unid):
            unid = ""
        result = {"ok": True, "http_status": resp.status_code, "response_keys": sorted(data.keys())}
        if unid:
            result["unid"] = unid
        elif what == "create_draft":
            raise RuntimeError(f"{what} 失敗：回應沒有文件 UNID；{_safe_response_snippet(resp)}")
        return result


# ---------------------------------------------------------------------- CLI
def _client(args: argparse.Namespace, write: bool = False) -> NoDasVerseClient:
    c = NoDasVerseClient(base=args.base, mail=args.mail, enable_write=write, verify=False)
    c.login()
    return c


def _read_html(args: argparse.Namespace) -> str | None:
    if getattr(args, "html_file", None):
        with open(args.html_file, encoding="utf-8") as fh:
            return fh.read()
    if getattr(args, "html", None) is not None:
        return args.html
    if getattr(args, "text", None) is not None:
        import html as _html

        return "<br>".join(_html.escape(line) for line in args.text.splitlines())
    return None


def cmd_read(args: argparse.Namespace) -> int:
    try:
        m = _client(args).read_message(args.unid)
    except Exception as e:  # noqa: BLE001 - CLI boundary
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    print(f"主旨：{m['subject']}\n寄件人：{m['from']}\n收件人：{', '.join(m['to'])}\n日期：{m['date'] or m['date_raw']}")
    print(f"附件：{', '.join(a['name'] for a in m['attachments']) or '無'}\n")
    print(m["body_text"] if args.text_only else m["body_html"])
    return 0


def cmd_calendar_list(args: argparse.Namespace) -> int:
    try:
        client = _client(args)
        start = dt.datetime.combine(dt.date.fromisoformat(args.from_date), dt.time.min, tzinfo=TZ_TAIPEI) if args.from_date else None
        if args.from_date:
            end = start + dt.timedelta(days=args.days)
            events = client.list_events(start, end)
        else:
            events = client.list_events()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    print(f"共 {len(events)} 筆")
    for e in events:
        print(f"{e['start']} ~ {e['end']} | {e['summary']}" + (f" @{e['location']}" if e["location"] else "") + (f" | {e['href']}" if args.ids else ""))
    return 0


def cmd_calendar_add(args: argparse.Namespace) -> int:
    try:
        res = _client(args, write=True).create_event(args.subject, args.start, args.end, _read_html(args))
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    print(f"OK  已建立行事曆事件（無邀請、無線上會議） HTTP {res['http_status']}" + (f" unid={res['unid']}" if res.get("unid") else ""))
    return 0


def cmd_calendar_delete(args: argparse.Namespace) -> int:
    try:
        res = _client(args, write=True).delete_event(args.event_id)
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    print(f"OK  已刪除 HTTP {res['http_status']}")
    return 0


def cmd_draft(args: argparse.Namespace) -> int:
    try:
        res = _client(args, write=True).create_draft(
            args.subject, _read_html(args), to=args.to, cc=args.cc, bcc=args.bcc, from_address=args.from_address
        )
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  {type(e).__name__}: {e}")
        return 1
    print(f"OK  已存成草稿（未寄出） unid={res['unid']}")
    return 0


def register_commands(sub: Any, write_enabled: bool) -> None:
    """Add the non-DAS subcommands to the main argparse subparsers."""

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--base", default=DEFAULT_BASE, help="Domino 主機，預設 mail1")
        p.add_argument("--mail", default=None, help="MAILFILE 路徑（預設自動探索）")

    r = sub.add_parser("read", help="不靠 DAS 讀一封信（Verse 網頁用的端點）")
    r.add_argument("unid", help="信件 UNID（32 碼 hex）")
    r.add_argument("--text-only", action="store_true", help="只印純文字內文")
    common(r)
    r.set_defaults(func=cmd_read)

    cl = sub.add_parser("calendar-list", help="讀行事曆（預設今天）")
    cl.add_argument("--from-date", help="起始日期 YYYY-MM-DD（台北時間）")
    cl.add_argument("--days", type=int, default=7, help="搭配 --from-date 的天數，預設 7")
    cl.add_argument("--ids", action="store_true", help="一併列出事件位址（刪除時要用）")
    common(cl)
    cl.set_defaults(func=cmd_calendar_list)

    if not write_enabled:
        return

    ca = sub.add_parser("calendar-add", help="新增行事曆事件（只給自己：不邀請任何人、不建線上會議）")
    ca.add_argument("--subject", required=True)
    ca.add_argument("--start", required=True, help="開始時間 YYYY-MM-DDTHH:MM（台北時間）")
    ca.add_argument("--end", required=True, help="結束時間 YYYY-MM-DDTHH:MM（台北時間）")
    ca.add_argument("--html", help="說明（HTML）")
    ca.add_argument("--text", help="說明（純文字）")
    common(ca)
    ca.set_defaults(func=cmd_calendar_add)

    cd = sub.add_parser("calendar-delete", help="刪除一筆行事曆事件（用 calendar-list --ids 取得位址）")
    cd.add_argument("event_id", help="事件 ID 或 /…/api/calendar/events/… 位址")
    common(cd)
    cd.set_defaults(func=cmd_calendar_delete)

    d = sub.add_parser("draft", help="存成草稿（不會寄出；可不填收件人）")
    d.add_argument("--subject", required=True)
    d.add_argument("--html", help="HTML 本文")
    d.add_argument("--text", help="純文字本文")
    d.add_argument("--html-file", help="從檔案讀入 HTML 本文")
    d.add_argument("--to", help="收件人（逗號分隔，可省略）")
    d.add_argument("--cc")
    d.add_argument("--bcc")
    d.add_argument("--from-address", help="寄件人 email（預設用登入帳號）")
    common(d)
    d.set_defaults(func=cmd_draft)


if __name__ == "__main__":  # pragma: no cover
    sys.exit("請改用 verse-mail 命令")
