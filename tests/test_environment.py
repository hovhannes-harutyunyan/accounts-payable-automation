import sqlite3
import unittest
from contextlib import closing


class EnvironmentTests(unittest.TestCase):
    def test_package_imports(self):
        import ap_agent

        self.assertEqual(ap_agent.__name__, "ap_agent")

    def test_sqlite_can_write_and_read(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE TABLE smoke_test (value INTEGER NOT NULL)")
            connection.execute("INSERT INTO smoke_test VALUES (?)", (42,))
            row = connection.execute("SELECT value FROM smoke_test").fetchone()

        self.assertEqual(row, (42,))
