import ast
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ap_agent import gmail, correspondence, receipts, offline
from ap_agent.airwallex import Airwallex, ProviderError
from ap_agent.database import Database, WorkflowError
from ap_agent.extraction import OpenAIExtractor, ExtractionError
from demo import build


class OfflineBoundary(TestCase):
    def test_no_external_clients_or_credential_discovery(self):
        source = Path(__file__).resolve().parents[1]
        for folder in ("ap_agent", "demo"):
            for path in (source/folder).glob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                        for name in names:
                            self.assertNotIn(name.split(".")[0], {"http", "requests", "socket", "smtplib",
                                "google", "googleapiclient", "google_auth_oauthlib", "openai", "subprocess"}, path)
                            self.assertNotIn(name, ("urllib.request", "urllib3"), path)
                    if isinstance(node, ast.Attribute):
                        self.assertNotIn(node.attr, ("home", "getenv", "environ"), path)

    def test_injected_environment_cannot_enable_services(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY":"dummy","AIRWALLEX_CLIENT_ID":"dummy",
                                     "AIRWALLEX_API_KEY":"dummy"}):
            with self.assertRaises(ProviderError):
                Airwallex().login()
            with self.assertRaises(ExtractionError):
                OpenAIExtractor().structured_response({})
            for fn in [gmail.connect, correspondence.gmail_sender, receipts.buyer_identity]:
                with self.assertRaises(WorkflowError):
                    fn()
            with self.assertRaises(offline.HTTPException):
                offline.connection("example.invalid")

    def test_replay_and_forbidden_routes(self):
        with TemporaryDirectory() as folder, patch("socket.socket.connect", side_effect=AssertionError("network")):
            app, path = build(Path(folder))
            c = app.test_client()
            for route in ["/", "/?view=activity", "/?view=payments", "/?view=review", "/?view=exceptions",
                          "/invoice/1", "/invoice/2", "/invoice/3", "/invoice/4"]:
                self.assertEqual(c.get(route).status_code, 200)
            with c.session_transaction() as session:
                csrf = session["csrf"]
            for action in ("send", "draft", "authorize-sandbox", "investigate", "correct", "verify-account"):
                self.assertEqual(c.post("/invoice/1/"+action, data=dict(csrf=csrf,confirm="yes")).status_code,403)
            with closing(Database(path)) as db:
                for table in ("payments", "approvals", "sandbox_workspace_jobs", "exception_decisions"):
                    self.assertEqual(db.connection.execute("SELECT count(*) FROM "+table).fetchone()[0], 0)
                self.assertEqual(db.connection.execute("SELECT count(*) FROM invoices").fetchone()[0], 1)
