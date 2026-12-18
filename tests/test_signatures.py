import copy
import csv
from email.message import EmailMessage
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

import set_signatures as app


def settings():
    return {"fromName": "Test", "defaultFrom": "one@example.org", "signPosition": "bottom",
            "signs": [{"text": "old", "lang": "ru", "emails": ["one@example.org", "alias@example.org"], "isDefault": True}]}


class FakeAPI:
    def __init__(self):
        self.state = {str(n): settings() for n in (1, 2)}
        self.posts = []

    def users(self, org):
        return [{"id": str(n), "email": f"{n}@example.org", "name": {"first": "Test"}} for n in (1, 2)]

    def get(self, org, uid):
        return copy.deepcopy(self.state[uid])

    def set(self, org, uid, data):
        self.posts.append((uid, copy.deepcopy(data)))
        self.state[uid] = copy.deepcopy(data)
        return data


class Tests(unittest.TestCase):
    def setUp(self):
        sleep = patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.run = self.root / "run"
        self.api = FakeAPI()

    def prepare(self):
        app.prepare(self.api, "123", "<b>Новая подпись</b>", self.run)

    def edit(self, transform):
        path = self.run / "users.csv"
        with path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f, delimiter=";"))
        transform(rows)
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=app.COLUMNS, delimiter=";")
            writer.writeheader()
            writer.writerows(rows)

    def test_signature_is_idempotent_and_preserves_sender_and_other_aliases(self):
        before = settings()
        after = app.desired_settings(before, "новая", "ru")
        self.assertEqual(after["fromName"], before["fromName"])
        self.assertEqual(after["defaultFrom"], before["defaultFrom"])
        self.assertEqual(after["signPosition"], "under")
        self.assertEqual(after["signs"][0]["emails"], ["alias@example.org"])
        self.assertFalse(after["signs"][0]["isDefault"])
        self.assertTrue(after["signs"][1]["isDefault"])
        self.assertEqual(after, app.desired_settings(after, "новая", "ru"))
        self.assertEqual(before, settings())

    def test_eml_decodes_html_and_cyrillic(self):
        message = EmailMessage()
        message.set_content("plain")
        message.add_alternative("<b>Подпись</b>", subtype="html")
        path = self.root / "test.eml"
        path.write_bytes(message.as_bytes())
        self.assertIn("<b>Подпись</b>", app.signature_file(path))

    def test_plain_eml_escapes_markup(self):
        message = EmailMessage()
        message.set_content("<hello>\nмир")
        path = self.root / "plain.eml"
        path.write_bytes(message.as_bytes())
        self.assertIn("&lt;hello&gt;<br>", app.signature_file(path))

    def test_empty_and_local_images_rejected(self):
        for value in ("", "  ", '<img src="cid:1">', '<img src="file:///test">'):
            with self.subTest(value=value), self.assertRaises(app.Error):
                app.validate_html(value)

    def test_selection_and_multiline_html(self):
        self.prepare()
        self.edit(lambda rows: rows[0].update(apply="0"))
        self.edit(lambda rows: rows[1].update(signature_html='<b>Hi;</b>\n"Привет"'))
        rows = app.read_selection(self.run, "123")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["signature_html"], '<b>Hi;</b>\n"Привет"')

    def test_invalid_csv_stops_before_writes(self):
        for key, value in (("user_id", "999"), ("org_id", "2"), ("email", "other@example.org"), ("apply", "yes"), ("signature_html", "")):
            with self.subTest(key=key):
                folder = self.root / key
                app.prepare(self.api, "123", "signature", folder)
                self.run = folder
                self.edit(lambda rows: rows[0].update({key: value}))
                with self.assertRaises(app.Error):
                    app.read_selection(folder, "123")
        self.assertFalse(self.api.posts)

    def test_duplicate_ids_rejected(self):
        self.prepare()
        self.edit(lambda rows: rows.append(rows[0].copy()))
        with self.assertRaises(app.Error):
            app.read_selection(self.run, "123")

    def test_wrong_org_rejected(self):
        self.prepare()
        with self.assertRaises(app.Error):
            app.read_selection(self.run, "456")

    def plan(self):
        before = settings()
        return [{"user_id": "1", "before": before, "after": app.desired_settings(before, "new", "ru")}]

    def apply(self, plans=None):
        with patch("sys.stdout", new_callable=io.StringIO):
            return app.apply_plan(self.api, "123", plans or self.plan(), self.root / "report.jsonl", delay=0)

    def test_write_and_readback(self):
        self.assertEqual(self.apply(), 0)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.api.state["1"]["signPosition"], "under")
        self.assertEqual(self.apply(), 0)
        self.assertEqual(len(self.api.posts), 1)

    def test_timeout_after_success_is_verified_without_retry(self):
        original = self.api.set
        def set_then_timeout(*args):
            original(*args)
            raise app.Error("timeout")
        self.api.set = set_then_timeout
        self.assertEqual(self.apply(), 0)
        self.assertEqual(len(self.api.posts), 1)

    def test_failure_stops_remaining_users(self):
        self.api.set = lambda *args: (_ for _ in ()).throw(app.Error("HTTP 403"))
        plans = self.plan() + [{**self.plan()[0], "user_id": "2"}]
        self.assertEqual(self.apply(plans), 2)
        events = (self.root / "report.jsonl").read_text()
        self.assertNotIn('"user_id": "2"', events)

    def test_conflict_does_not_overwrite(self):
        self.api.state["1"]["fromName"] = "Changed concurrently"
        self.assertEqual(self.apply(), 2)
        self.assertFalse(self.api.posts)

    def test_unknown_when_readback_fails(self):
        original = self.api.set
        def set_then_break_get(*args):
            original(*args)
            self.api.get = lambda *args: (_ for _ in ()).throw(app.Error("offline"))
        self.api.set = set_then_break_get
        self.assertEqual(self.apply(), 2)
        self.assertIn('"status": "unknown"', (self.root / "report.jsonl").read_text())

    def test_full_cli_edit_confirm_backup_apply_restore(self):
        signature = self.root / "signature.html"
        signature.write_text("<b>Привет</b>", encoding="utf-8")
        def edit_and_enter(prompt):
            self.assertFalse(self.api.posts)
            self.edit(lambda rows: rows[0].update(apply="0"))
            return ""
        with patch.object(app, "API", return_value=self.api), patch.dict("os.environ", {"OAUTH_TOKEN": "test"}), patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=edit_and_enter), patch("sys.stdout", new_callable=io.StringIO):
            result = app.main(["--org-id", "123", "--signature", str(signature), "--output", str(self.run)])
        self.assertEqual(result, 0)
        self.assertEqual([x[0] for x in self.api.posts], ["2"])
        backup = next(self.run.glob("backup_*.json"))
        saved = json.loads(backup.read_text())
        self.assertEqual(saved["plans"][0]["before"], settings())
        with patch.object(app, "API", return_value=self.api), patch.dict("os.environ", {"OAUTH_TOKEN": "test"}), patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=""), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(app.main(["--org-id", "123", "--restore", str(backup)]), 0)
        self.assertEqual(self.api.state["2"], settings())

    def test_dry_run_and_cancel_have_zero_writes(self):
        self.prepare()
        for answer, dry in (("", True), ("cancel", False)):
            with patch.object(app, "API", return_value=self.api), patch.dict("os.environ", {"OAUTH_TOKEN": "test"}), patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=answer), patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                result = app.main(["--org-id", "123", "--resume", str(self.run)] + (["--dry-run"] if dry else []))
            self.assertEqual(result, 0 if dry else 1)
            self.assertFalse(self.api.posts)

    def test_piped_confirmation_rejected(self):
        with patch("sys.stdin.isatty", return_value=False), self.assertRaises(app.Error):
            app.confirm("test")

    def test_pagination_all_pages(self):
        api = app.API("test")
        with patch.object(api, "request", side_effect=[{"items": [{"id": "1"}], "total": 2}, {"items": [{"id": "2"}], "total": 2}]) as request:
            self.assertEqual(len(api.users("123")), 2)
            self.assertIn("offset=1", request.call_args.args[1])

    def test_pagination_duplicates_and_empty_pages(self):
        for second in ([{"id": "1"}], []):
            api = app.API("test")
            with patch.object(api, "request", side_effect=[{"items": [{"id": "1"}], "total": 2}, {"items": second, "total": 2}]), self.assertRaises(app.Error):
                api.users("123")

    def test_http_get_retries_but_post_does_not(self):
        api = app.API("secret-token")
        for method, expected in (("GET", 4), ("POST", 1)):
            with patch.object(api.opener, "open", side_effect=URLError("secret-token")) as call, patch("time.sleep"), self.assertRaises(app.Error) as ctx:
                api.request(method, "https://example.org", {} if method == "POST" else None)
            self.assertEqual(call.call_count, expected)
            self.assertNotIn("secret-token", str(ctx.exception))

    def test_http_auth_failure_no_retry(self):
        api = app.API("test")
        exc = HTTPError("https://example.org", 401, "Unauthorized", {}, None)
        with patch.object(api.opener, "open", side_effect=exc) as call, self.assertRaisesRegex(app.Error, "HTTP 401"):
            api.request("GET", "https://example.org")
        self.assertEqual(call.call_count, 1)

    def test_partial_settings_rejected(self):
        with self.assertRaises(app.Error):
            app.sender_fields({"signs": []})

    def test_readback_retries_until_visible_without_second_post(self):
        old_get = self.api.get
        old_set = self.api.set
        calls = []
        def delayed_get(org, uid):
            calls.append(uid)
            return settings() if len(calls) <= 2 else old_get(org, uid)
        self.api.get = delayed_get
        self.assertEqual(self.apply(), 0)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(len(calls), 3)

    def test_inactive_empty_placeholder_does_not_cause_mismatch(self):
        expected = app.desired_settings(settings(), "private signature", "ru")
        expected["signs"].insert(0, {"text": "", "lang": "en", "isDefault": False, "emails": []})
        actual = copy.deepcopy(expected)
        actual["signs"].pop(0)
        self.assertTrue(app.equivalent(actual, expected))
        self.assertEqual(app.settings_difference(actual, expected)["changed_fields"], [])
        actual["signs"][-1]["text"] = "different signature"
        difference = app.settings_difference(actual, expected)
        self.assertEqual(difference["changed_fields"], ["signs"])
        self.assertEqual(difference["matching_texts"][0]["exact_text_matches"], 0)
        self.assertFalse(difference["matching_texts"][-1]["attributes_match"])
        serialized = json.dumps(difference)
        self.assertNotIn("private signature", serialized)
        self.assertNotIn("example.org", serialized)

    def test_default_or_bound_empty_signature_is_not_ignored(self):
        for default, emails in ((True, []), (False, ["one@example.org"])):
            expected = settings()
            actual = copy.deepcopy(expected)
            actual["signs"].append({"text": "", "lang": "en", "isDefault": default, "emails": emails})
            self.assertFalse(app.equivalent(actual, expected))

    def test_new_plan_omits_retired_empty_placeholder(self):
        before = settings()
        before["signs"] = [{"text": "", "lang": "en", "isDefault": True, "emails": []}]
        after = app.desired_settings(before, "new signature", "ru")
        self.assertEqual(len(after["signs"]), 1)

    def test_mismatch_report_includes_exact_reason_and_field(self):
        old_set = self.api.set
        def change_position(*args):
            response = old_set(*args)
            self.api.state["1"]["signPosition"] = "bottom"
            return response
        self.api.set = change_position
        self.assertEqual(self.apply(), 2)
        event = json.loads((self.root / "report.jsonl").read_text().splitlines()[-1])
        self.assertEqual(event["reason"], "settings_differ")
        self.assertEqual(event["difference"]["changed_fields"], ["signPosition"])
        self.assertEqual(event["read_attempts"], 3)

    def test_verify_cli_reads_old_backup_without_post_or_confirmation(self):
        backup = self.root / "backup.json"
        plans = self.plan()
        app.durable_json(backup, {"org_id": "123", "plans": plans})
        self.api.state["1"] = plans[0]["after"]
        with patch.object(app, "API", return_value=self.api), patch.dict("os.environ", {"OAUTH_TOKEN": "test", "ORG_ID": ""}), patch("builtins.input") as confirm, patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(app.main(["--verify", str(backup)]), 0)
        self.assertFalse(self.api.posts)
        confirm.assert_not_called()
        event = json.loads(next(p for p in self.root.glob("verification_*.jsonl") if not p.name.endswith(".state.jsonl")).read_text())
        self.assertEqual(event["status"], "verified")
        snapshot = json.loads(next(self.root.glob("verification_*.state.jsonl")).read_text())
        self.assertEqual(snapshot["current"], plans[0]["after"])

    def test_verify_read_error_is_recorded(self):
        self.api.get = lambda *args: (_ for _ in ()).throw(app.Error("HTTP 403"))
        report = self.root / "verify.jsonl"
        with patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(app.verify_plan(self.api, "123", self.plan(), report), 2)
        event = json.loads(report.read_text())
        self.assertEqual(event["reason"], "readback_error")
        self.assertEqual(event["read_error"], "HTTP 403")
        self.assertFalse(self.api.posts)

    def test_write_error_is_preserved_in_report(self):
        self.api.set = lambda *args: (_ for _ in ()).throw(app.Error("HTTP 403"))
        self.assertEqual(self.apply(), 2)
        event = json.loads((self.root / "report.jsonl").read_text().splitlines()[-1])
        self.assertEqual(event["write_error"], "HTTP 403")
        self.assertEqual(event["reason"], "matches_before")

    def proxy_html(self, url="https://example.org/logo.png", **extra):
        query = urlencode({"url": url, "proxy": "yes", "key": "synthetic-test-key", **extra})
        return '<img src="https://resize.yandex.net/mailservice?' + query.replace("&", "&amp;") + '" height="55" />'

    def test_yandex_image_proxy_is_equivalent(self):
        direct = '<img src="https://example.org/logo.png" height="55" />'
        self.assertTrue(app.html_equivalent(direct, self.proxy_html()))

    def test_proxy_does_not_hide_changed_image(self):
        direct = '<img src="https://example.org/logo.png" height="55" />'
        self.assertFalse(app.html_equivalent(direct, self.proxy_html("https://example.org/other.png")))
        self.assertFalse(app.html_equivalent(direct, self.proxy_html(width="1")))

    def test_spoofed_or_ambiguous_proxy_is_not_unwrapped(self):
        direct = '<img src="https://example.org/logo.png" height="55" />'
        for proxy in (
            self.proxy_html().replace("resize.yandex.net/", "resize.yandex.net.evil.example/"),
            self.proxy_html().replace("resize.yandex.net/", "resize.yandex.net:444/"),
            self.proxy_html().replace("proxy=yes", "proxy=no"),
            self.proxy_html().replace("key=synthetic-test-key", "key=one&amp;key=two"),
        ):
            with self.subTest(proxy=proxy):
                self.assertFalse(app.html_equivalent(direct, proxy))

    def test_proxy_normalization_does_not_apply_to_links(self):
        direct = '<a href="https://example.org/logo.png" height="55">link</a>'
        proxied = self.proxy_html().replace("<img src=", "<a href=").replace(' />', '>link</a>')
        self.assertFalse(app.html_equivalent(direct, proxied))

    def test_html_serialization_only_changes_are_equivalent(self):
        self.assertTrue(app.html_equivalent('<DIV title="A &amp; B"><img height="55" src="x" /></DIV>',
                                            "<div title='A &#38; B'><img src='x' height='55'></div>"))

    def test_text_style_image_size_and_links_are_checked(self):
        source = '<div style="color:red">Test <a href="https://example.org/">link</a><img src="x" height="55"></div>'
        for changed in (source.replace("red", "blue"), source.replace("Test", "Other"),
                        source.replace('height="55"', 'height="1"'), source.replace("example.org", "other.example"),
                        source.replace("Test ", "Test")):
            self.assertFalse(app.html_equivalent(source, changed))

    def test_ambiguous_html_falls_back_to_literal_comparison(self):
        self.assertFalse(app.html_equivalent('<img src="a" src="b">', '<img src="b" src="a">'))
        self.assertFalse(app.html_equivalent('<div/>tail', '<div></div>tail'))

    def test_server_proxy_response_verified_and_resume_has_no_duplicates(self):
        direct = '<img src="https://example.org/logo.png" height="55" />'
        before = settings()
        before["signs"] = [{"text": "", "lang": "en", "isDefault": True, "emails": []}]
        after = app.desired_settings(before, direct, "ru")
        # Старые backup-файлы включают неактивную пустую подпись.
        after["signs"].insert(0, {"text": "", "lang": "en", "isDefault": False, "emails": []})
        self.api.state["1"] = copy.deepcopy(before)
        def server_set(org, uid, data):
            self.api.posts.append((uid, data))
            saved = copy.deepcopy(data)
            saved["signs"] = [s for s in saved["signs"] if s["text"]]
            saved["signs"][0]["text"] = self.proxy_html()
            self.api.state[uid] = saved
            return copy.deepcopy(saved)
        self.api.set = server_set
        plans = [{"user_id": "1", "before": before, "after": after}]
        self.assertEqual(self.apply(plans), 0)
        state = self.api.state["1"]
        new_plan = app.desired_settings(state, direct, "ru")
        self.assertEqual(len(new_plan["signs"]), 1)
        self.assertTrue(app.equivalent(state, new_plan))
        self.assertEqual(self.apply([{"user_id": "1", "before": state, "after": new_plan}]), 0)
        self.assertEqual(len(self.api.posts), 1)


if __name__ == "__main__":
    unittest.main()
