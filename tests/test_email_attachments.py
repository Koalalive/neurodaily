"""Offline checks against the MIME that would be handed to SMTP."""

import tempfile
import unittest
from contextlib import nullcontext
from email import policy
from email.parser import Parser
from pathlib import Path
from unittest.mock import MagicMock, patch

from neurodaily import delivery, mailer
from neurodaily.config import DEFAULT_DIRS
from neurodaily.digest import DigestResult
from neurodaily.workspace_state import workspace_state


REPORT = """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
<div id="top"></div><nav class="toc"><a href="#ai-summary">Missing</a></nav>
<section id="papers"><h2>Paper section</h2><article>Full report text</article></section>
<section id="topic-map"><canvas></canvas></section>
<button id="runNow">Run now</button><script>init()</script>
</body></html>"""


class EmailAttachmentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "report.html"
        self.path.write_text(REPORT, encoding="utf-8")
        self.result = DigestResult(items=[], sections={}, health=[], config_profile="神经科学",
                                   generated_at="2026-11-29T07:45:09")
        self.cfg = {**mailer.DEFAULT_CFG, "to": ["reader@example.test"], "language": "en"}
        self.attachment = mailer.report_attachment(self.result, str(self.path))

    def message(self):
        subject, html, text = mailer.render_email(self.result, self.cfg)
        raw = mailer._build_message(self.cfg, subject, html, text, [self.attachment]).as_string()
        return Parser(policy=policy.default).parsestr(raw)

    def assert_summary_notice(self, message, expected):
        for subtype in ("plain", "html"):
            body = message.get_body(preferencelist=(subtype,)).get_content()
            self.assertIn(expected, body)
            self.assertNotIn("Full report text", body)
            self.assertNotIn("nd-report-attachment:", body)

    def test_normal_delivery_uses_one_safe_html_attachment_and_compact_body(self):
        server = MagicMock()
        server.sendmail.side_effect = [TimeoutError, None]
        with patch.object(mailer, "_smtp_connection", return_value=nullcontext(server)), \
             patch.object(mailer, "_password", return_value="dummy"), \
             patch.object(mailer, "email_safe_html", wraps=mailer.email_safe_html) as convert, \
             patch("time.sleep"):
            delivery._send_email(self.result, self.result, str(self.path), self.cfg,
                                 "reader@example.test", attempts=2, language="en")
        convert.assert_called_once_with(REPORT)
        self.assertEqual(server.sendmail.call_count, 2)
        raw = server.sendmail.call_args.args[2]
        self.assertEqual(raw, server.sendmail.call_args_list[0].args[2])
        message = Parser(policy=policy.default).parsestr(raw)
        self.assert_summary_notice(message, "The full digest is attached as HTML.")
        part, = message.iter_attachments()
        self.assertEqual(part.get_filename(), "2026-11-29_074509_NeuroDaily_神经科学.html")
        self.assertEqual(part.get_content_type(), "text/html")
        self.assertEqual(part.get_content_charset(), "utf-8")
        safe = part.get_content()
        self.assertIn("Full report text", safe)
        self.assertNotIn("<script", safe)
        self.assertNotIn('id="topic-map"', safe)
        self.assertNotIn('id="runNow"', safe)
        self.assertEqual(self.path.read_text(encoding="utf-8"), REPORT)

    def test_report_over_size_can_only_claim_summary(self):
        self.cfg["attach_max_mb"] = (self.path.stat().st_size - 1) / 1024**2
        message = self.message()
        self.assertEqual(list(message.iter_attachments()), [])
        self.assert_summary_notice(message, "exceeds the attachment size limit")

    def test_report_is_checked_against_limit_after_safe_conversion(self):
        self.assertGreater(len(mailer.email_safe_html(REPORT).encode("utf-8")), self.path.stat().st_size)
        self.cfg["attach_max_mb"] = self.path.stat().st_size / 1024**2
        message = self.message()
        self.assertEqual(list(message.iter_attachments()), [])
        self.assert_summary_notice(message, "exceeds the attachment size limit")

    def test_large_source_can_be_attached_when_safe_report_fits(self):
        attachment_size = len(mailer.email_safe_html(REPORT).encode("utf-8"))
        self.cfg["attach_max_mb"] = attachment_size / 1024**2
        source = REPORT.replace("init()", "x" * 8192)
        self.path.write_text(source, encoding="utf-8")
        self.assertGreater(self.path.stat().st_size, attachment_size)

        message = self.message()
        attachment, = message.iter_attachments()
        self.assertEqual(len(attachment.get_payload(decode=True)), attachment_size)
        self.assert_summary_notice(message, "The full digest is attached as HTML.")

    def test_disabled_attachments_skip_read_and_show_disabled_notice(self):
        self.cfg["attach_report"] = False
        with patch.object(mailer, "email_safe_html") as convert:
            message = self.message()
        convert.assert_not_called()
        self.assertEqual(list(message.iter_attachments()), [])
        self.assert_summary_notice(message, "HTML digest attachments are disabled.")

    def test_missing_or_failed_conversion_has_no_attachment_or_raw_fallback(self):
        with patch.object(mailer, "email_safe_html", side_effect=ValueError("conversion failed")):
            failed_conversion = self.message()
        self.path.unlink()
        unreadable = self.message()
        for message in (failed_conversion, unreadable):
            self.assertEqual(list(message.iter_attachments()), [])
            self.assert_summary_notice(message, "The HTML digest attachment could not be prepared.")

    def test_cached_email_notices_and_filename_are_handled(self):
        with patch.object(mailer, "LAST_PATH", str(self.folder / "last_email.json")):
            mailer.save_last(*mailer.render_email(self.result, self.cfg), self.attachment)
            self.assertEqual(mailer.saved_attachment(mailer.load_last()), self.attachment)
        subject, _, text = mailer.render_email(self.result, self.cfg)
        legacy_html = '<div style="margin-top:14px;color:#888;font-size:12px">' \
                      'The complete interactive report is attached as HTML.</div>'
        raw = mailer._build_message(self.cfg, subject, legacy_html, text, ["/missing/old.html"]).as_string()
        message = Parser(policy=policy.default).parsestr(raw)
        self.assert_summary_notice(message, "The HTML digest attachment could not be prepared.")
        self.assertNotIn("The complete interactive report is attached", message.get_body(("html",)).get_content())

    def test_cached_attachments_follow_the_active_workspace(self):
        with patch.object(mailer, "LAST_PATH", str(self.folder / "last_email.json")), \
             patch.dict(DEFAULT_DIRS, output=str(self.folder)):
            mailer.save_last("untitled", "", "", self.attachment)
            with workspace_state(self.folder / "instance-a.json"):
                self.assertIsNone(mailer.load_last())
                mailer.save_last("instance-a", "", "", self.attachment)
                self.assertEqual(mailer.load_last()["subject"], "instance-a")
            with workspace_state(self.folder / "instance-b.json"):
                self.assertIsNone(mailer.load_last())
            self.assertEqual(mailer.load_last()["subject"], "untitled")

    def test_email_safe_toc_has_only_existing_anchors_and_stays_at_bottom(self):
        safe = mailer.email_safe_html(REPORT)
        self.assertEqual(mailer.email_safe_html(safe), safe)
        self.assertEqual(safe.count('id="nd-email-toc"'), 1)
        self.assertEqual(safe.count('id="nd-email-toc-style"'), 1)
        self.assertIn("position:fixed", safe)
        self.assertIn("background:#0e1013", safe)
        self.assertIn('href="#papers"', safe)
        for absent in ("ai-summary", "journals", "source-health"):
            self.assertNotIn(f'href="#{absent}"', safe)
        self.assertLess(safe.index("Full report text"), safe.index('id="nd-email-toc"'))
        self.assertLess(safe.index('id="nd-email-toc"'), safe.index("</body>"))
        fragment = mailer.email_safe_html('<main class="wrap"><section id="papers">Paper</section></main>')
        self.assertGreater(fragment.index('id="nd-email-toc"'), fragment.index("</main>"))
        self.assertEqual(mailer.email_safe_html(fragment), fragment)
