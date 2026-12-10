"""Offline tests for hcl_verse_client.no_das (no network, no credentials)."""
from __future__ import annotations

import json
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hcl_verse_client import no_das  # noqa: E402
from hcl_verse_client.cli import main  # noqa: E402
from hcl_verse_client.no_das import NoDasVerseClient  # noqa: E402

MAIL = "/mail/x.nsf"
UNID = "ABCDEF0123456789ABCDEF0123456789"


class Resp:
    def __init__(self, status=200, text="", content=b"", headers=None):
        self.status_code = status
        self.text = text
        self.content = content
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


def make_client(write=True) -> NoDasVerseClient:
    c = NoDasVerseClient(mail=MAIL, enable_write=write)
    c._username = "someone@ecic.com.tw"
    c.nonce = "NONCE123"
    c.session = MagicMock()
    return c


def posted_fields(client: NoDasVerseClient) -> list[tuple[str, str]]:
    kwargs = client.session.post.call_args.kwargs
    body = kwargs["data"].decode("utf-8")
    return [(urllib.parse.unquote(k), urllib.parse.unquote(v)) for k, v in (p.split("=", 1) for p in body.split("&"))]


class WriteGating(unittest.TestCase):
    def test_writes_refused_without_enable_write(self):
        c = make_client(write=False)
        with self.assertRaises(RuntimeError):
            c.create_draft("s")
        with self.assertRaises(RuntimeError):
            c.create_event("s", "2026-12-10T12:00", "2026-12-10T13:00")
        with self.assertRaises(RuntimeError):
            c.delete_event(UNID)
        c.session.post.assert_not_called()
        c.session.delete.assert_not_called()

    def test_read_only_parser_has_no_write_commands(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr

        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(buf), self.assertRaises(SystemExit):
            main(["draft", "--subject", "x"])
        self.assertIn("invalid choice", buf.getvalue())


class Templates(unittest.TestCase):
    def test_no_personal_or_company_data_in_templates(self):
        for name, tpl in (("draft", no_das._DRAFT_TEMPLATE), ("event", no_das._EVENT_TEMPLATE)):
            for key, val in tpl:
                self.assertNotIn("CN=", val, f"{name}:{key}")
                self.assertNotIn("@", val, f"{name}:{key}")
                self.assertNotIn(".nsf", val, f"{name}:{key}")

    def test_draft_template_saves_and_never_sends(self):
        d = dict(no_das._DRAFT_TEMPLATE)
        self.assertEqual(d["h_SetCommand"], "h_ShimmerSave")
        self.assertEqual(d["SubmitAction"], "new")
        self.assertEqual(d["id"], "$new")

    def test_event_template_has_no_invitees_or_online_meeting(self):
        keys = {k for k, _ in no_das._EVENT_TEMPLATE}
        self.assertNotIn("Principal", keys)
        self.assertFalse(any("OnlineMeeting" in k or "Sametime" in k for k in keys))
        self.assertEqual(dict(no_das._EVENT_TEMPLATE)["AppointmentType"], "3")

    def test_fill_reports_missing_value(self):
        with self.assertRaises(KeyError):
            no_das._fill(no_das._DRAFT_TEMPLATE, {"SUBJECT": "x"})


class Draft(unittest.TestCase):
    def test_create_draft_posts_expected_form(self):
        c = make_client()
        c.session.post.return_value = Resp(text=json.dumps({"unid": UNID.lower()}))
        res = c.create_draft("【測試】主旨 a&b=c", "<p>你好</p>", to=["a@x.com", "b@x.com"], cc="c@x.com")
        self.assertEqual(res["unid"], UNID)
        call = c.session.post.call_args
        self.assertIn(f"{MAIL}/0/$new/?EditDocument&Form=h_PageUI", call.args[0])
        self.assertEqual(call.kwargs["headers"]["X-IBM-INOTES-NONCE"], "NONCE123")
        self.assertEqual(call.kwargs["headers"]["Content-Type"], "application/x-www-form-urlencoded")
        f = dict(posted_fields(c))
        self.assertEqual(f["Subject"], "【測試】主旨 a&b=c")  # & and = survive encoding
        self.assertEqual(f["SendTo"], "a@x.com, b@x.com")
        self.assertEqual(f["CopyTo"], "c@x.com")
        self.assertEqual(f["From"], "someone@ecic.com.tw")
        self.assertEqual(f["Principal"], "")
        self.assertEqual(f["h_SetCommand"], "h_ShimmerSave")
        self.assertEqual(f["%%Nonce"], "NONCE123")
        self.assertTrue(f["Body"].startswith("<html>"))
        self.assertEqual(len(posted_fields(c)), len(no_das._DRAFT_TEMPLATE))

    def test_recipients_optional(self):
        c = make_client()
        c.session.post.return_value = Resp(text=json.dumps({"unid": UNID}))
        c.create_draft("no recipients")
        self.assertEqual(dict(posted_fields(c))["SendTo"], "")

    def test_from_address_override_and_bare_username(self):
        c = make_client()
        c._username = "bare"
        c.session.post.return_value = Resp(text=json.dumps({"unid": UNID}))
        c.create_draft("s")
        self.assertEqual(dict(posted_fields(c))["From"], "bare@ecic.com.tw")
        c.create_draft("s", from_address="other@example.org")
        self.assertEqual(dict(posted_fields(c))["From"], "other@example.org")

    def test_failure_modes_raise(self):
        c = make_client()
        c.session.post.return_value = Resp(status=500, text="boom")
        with self.assertRaises(RuntimeError):
            c.create_draft("s")
        c.session.post.return_value = Resp(text="<html>Form processed</html>")
        with self.assertRaises(RuntimeError):
            c.create_draft("s")
        c.session.post.return_value = Resp(text=json.dumps({"something": "else"}))
        with self.assertRaises(RuntimeError):
            c.create_draft("s")

    def test_error_message_never_contains_nonce(self):
        c = make_client()
        c.session.post.return_value = Resp(status=400, text="bad %%Nonce=NONCE123 end")
        with self.assertRaises(RuntimeError) as cm:
            c.create_draft("s")
        self.assertNotIn("NONCE123", str(cm.exception))


class Calendar(unittest.TestCase):
    def test_domino_local_conversion(self):
        self.assertTrue(no_das._domino_local("2026-12-10T12:00").startswith("20261210T120000$Z=-8"))
        self.assertTrue(no_das._domino_local("2026-12-10T04:00:00+00:00").startswith("20261210T120000$"))

    def test_create_event_form(self):
        c = make_client()
        c.session.post.return_value = Resp(text=json.dumps({"unid": UNID}))
        res = c.create_event("【測試】事件", "2026-12-12T10:00", "2026-12-12T11:00", "<p>說明</p>")
        self.assertTrue(res["ok"])
        call = c.session.post.call_args
        self.assertIn(f"{MAIL}/($Calendar)/$new/?EditDocument&Form=h_PageUI", call.args[0])
        f = dict(posted_fields(c))
        self.assertEqual(f["Form"], "Appointment")
        self.assertEqual(f["Subject"], "【測試】事件")
        self.assertEqual(f["h_Name"], "【測試】事件")
        self.assertEqual(f["$AlarmDescription"], "【測試】事件")
        self.assertTrue(f["StartDate"].startswith("20261212T100000$Z=-8"))
        self.assertTrue(f["EndDate"].startswith("20261212T110000$Z=-8"))
        for k in ("ThisStartDate", "ThisInstDate", "s_InstDate"):
            self.assertEqual(f[k], f["StartDate"])
        self.assertEqual(f["ThisEndDate"], f["EndDate"])
        self.assertNotIn("Principal", f)
        self.assertEqual(call.kwargs["headers"]["X-IBM-INOTES-NONCE"], "NONCE123")

    def test_create_event_validation(self):
        c = make_client()
        with self.assertRaises(ValueError):
            c.create_event("  ", "2026-12-12T10:00", "2026-12-12T11:00")
        with self.assertRaises(ValueError):
            c.create_event("s", "2026-12-12T11:00", "2026-12-12T10:00")
        with self.assertRaises(ValueError):
            c.create_event("s", "2026-12-12T10:00", "2026-12-12T10:00")
        c.session.post.assert_not_called()

    def test_list_events_empty_body_is_empty_list(self):
        c = make_client(write=False)
        c.session.get.return_value = Resp(text="")
        self.assertEqual(c.list_events("2026-12-12T00:00", "2026-12-13T00:00"), [])

    def test_list_events_maps_fields(self):
        c = make_client(write=False)
        c.session.get.return_value = Resp(
            text=json.dumps(
                {
                    "events": [
                        {
                            "href": f"{MAIL}/api/calendar/events/{UNID}-Lotus_Notes_Generated",
                            "id": f"{UNID}-Lotus_Notes_Generated",
                            "summary": "會議",
                            "start": {"date": "2026-12-07", "time": "01:30:00", "utc": True},
                            "end": {"date": "2026-12-07", "time": "02:30:00", "utc": True},
                            "location": "第一會議室",
                        }
                    ]
                }
            )
        )
        ev = c.list_events("2026-12-07T00:00", "2026-12-08T00:00")
        self.assertEqual(ev[0]["summary"], "會議")
        self.assertEqual(ev[0]["start"], "2026-12-07 01:30:00Z")
        self.assertEqual(ev[0]["location"], "第一會議室")
        url = c.session.get.call_args.args[0]
        self.assertIn("/api/calendar/events?since=", url)
        self.assertIn("2026-12-06T16%3A00%3A00Z", url)  # Taipei midnight -> UTC

    def test_delete_event_paths(self):
        c = make_client()
        c.session.delete.return_value = Resp(status=200)
        c.delete_event(f"{UNID}-Lotus_Notes_Generated")
        self.assertIn(f"{MAIL}/api/calendar/events/{UNID}-Lotus_Notes_Generated", c.session.delete.call_args.args[0])
        self.assertEqual(c.session.delete.call_args.kwargs["headers"]["X-IBM-INOTES-NONCE"], "NONCE123")
        c.delete_event(f"{MAIL}/api/calendar/events/{UNID}-Lotus_Notes_Generated")

    def test_delete_event_rejects_arbitrary_targets(self):
        c = make_client()
        for bad in ("", "not-an-id", "/mail/x.nsf/api/data/documents/unid/" + UNID, "../" + UNID, UNID + "x"):
            with self.assertRaises(ValueError, msg=bad):
                c.delete_event(bad)
        c.session.delete.assert_not_called()

    def test_delete_event_failure_raises(self):
        c = make_client()
        c.session.delete.return_value = Resp(status=404, text="nope")
        with self.assertRaises(RuntimeError):
            c.delete_event(UNID)


def inline_json(**over) -> str:
    def item(name, key, *vals):
        return {"@name": name, key: {"text": [{"0": v} for v in vals]}}

    data = {
        "sUnid": UNID,
        "CopyDocItems": {"item": [{"@name": "SendToHtml", "text": {"0": "<b>王小明</b>, 李小華"}}]},
        "BodyItems": {"item": [{"@name": "BodyHtml", "text": {"0": "<div>你好<br>世界</div>"}}]},
        "DXX": {
            "item": [
                item("Subject", "textlist", "備案測試"),
                item("From", "textlist", "CN=Foo Bar/O=Baz"),
                item("PostedDate", "datetimelist", "20261209T120000,00Z"),
                item("h_AttachmentNames", "textlist", "報告 1.docx", "圖.png"),
                item("h_AttachmentLengths", "numberlist", "15588", "42"),
            ]
        },
    }
    data.update(over)
    return ")]}'\n" + json.dumps(data)


class ReadMessage(unittest.TestCase):
    def test_read_message_parses_inline_json(self):
        c = make_client(write=False)
        c.session.get.return_value = Resp(text=inline_json())
        m = c.read_message(UNID)
        self.assertEqual(m["subject"], "備案測試")
        self.assertEqual(m["from"], "CN=Foo Bar/O=Baz")
        self.assertEqual(m["to"], ["王小明, 李小華"])  # falls back to the HTML recipient text
        self.assertIn("2026-12-09", m["date"])
        self.assertEqual(m["body_text"], "你好\n世界")
        self.assertEqual([a["name"] for a in m["attachments"]], ["報告 1.docx", "圖.png"])
        self.assertEqual([a["size"] for a in m["attachments"]], [15588, 42])
        url = c.session.get.call_args.args[0]
        self.assertIn(f"{MAIL}/0/{UNID}/?OpenDocument", url)
        self.assertIn("Form=l_inlineJSON", url)

    def test_read_message_errors(self):
        c = make_client(write=False)
        with self.assertRaises(ValueError):
            c.read_message("not-a-unid")
        c.session.get.return_value = Resp(status=403, text="")
        with self.assertRaises(RuntimeError):
            c.read_message(UNID)
        c.session.get.return_value = Resp(text="<html>login</html>")
        with self.assertRaises(RuntimeError):
            c.read_message(UNID)
        c.session.get.return_value = Resp(text=json.dumps({"sUnid": UNID}))
        with self.assertRaises(RuntimeError):
            c.read_message(UNID)

    def test_download_attachment_quotes_name_and_rejects_paths(self):
        c = make_client(write=False)
        c.session.get.return_value = Resp(content=b"PK\x03\x04")
        self.assertEqual(c.download_attachment(UNID, "報告 1.docx"), b"PK\x03\x04")
        self.assertIn("/$File/%E5%A0%B1%E5%91%8A%201.docx", c.session.get.call_args.args[0])
        for bad in ("", "a/b", "..\\x"):
            with self.assertRaises(ValueError):
                c.download_attachment(UNID, bad)


if __name__ == "__main__":
    unittest.main()
