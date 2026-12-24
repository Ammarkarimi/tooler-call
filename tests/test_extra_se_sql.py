import json

import pytest

from tooler.tools.extra import se_sql
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.se_sql import (SQL_Query_Linter_Tool, SQL_Query_Writer_Tool, SQL_Runner_Tool, mask_sql,
                                       pretty_sql, split_statements, sqlite_schema)

SETUP = ("CREATE TABLE emp(id INTEGER PRIMARY KEY, name TEXT, dept TEXT, salary REAL);"
         "INSERT INTO emp(name, dept, salary) VALUES ('Ann','IT',5200),('Bob','IT',4100),('Cy','HR',3900);")
SCHEMA = ("CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT);"
          "CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL);")
SAMPLE = "INSERT INTO customers VALUES (1,'Ann'),(2,'Bob'); INSERT INTO orders VALUES (1,1,20),(2,1,10),(3,2,7);"


@pytest.mark.parametrize("cls", [SQL_Runner_Tool, SQL_Query_Linter_Tool, SQL_Query_Writer_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Data" and tool.tool_category in CATEGORIES
    assert tool.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert cls.require_llm_engine is (cls is SQL_Query_Writer_Tool)


# Runner ----------------------------------------------------------------------
def test_runner_select_update_and_plan():
    out = SQL_Runner_Tool().execute(
        setup_sql=SETUP + "CREATE INDEX ix_dept ON emp(dept);",
        query="SELECT dept, AVG(salary) AS a FROM emp GROUP BY dept ORDER BY a DESC; "
              "UPDATE emp SET salary = salary + 100 WHERE dept = 'IT'; SELECT name FROM emp WHERE dept = 'IT'",
        explain="true", max_rows="10")
    first, update, last = out["results"]
    assert first["columns"] == ["dept", "a"] and first["rows"] == [["IT", 4650.0], ["HR", 3900.0]]
    assert update["type"] == "UPDATE" and update["rows_affected"] == 2
    assert "ix_dept" in " ".join(last["plan"])
    assert out["tables"] == [{"name": "emp", "type": "table", "rows": 3}]
    assert out["sqlite_version"]


def test_runner_truncates_and_counts():
    out = SQL_Runner_Tool().execute(
        query="WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 300) SELECT n FROM r",
        max_rows=5)
    entry = out["results"][0]
    assert entry["rows"] == [[1], [2], [3], [4], [5]] and entry["truncated"] and entry["row_count"] == 300
    big = SQL_Runner_Tool().execute(query="WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE "
                                          "n < 2000) SELECT n, hex(randomblob(30)) FROM r", max_rows=999)
    assert len(json.dumps(big)) < 9000 and "note" in big


def test_runner_statement_split_handles_strings_and_triggers():
    script = ("CREATE TABLE t(a); CREATE TABLE log(m); CREATE TRIGGER tr AFTER INSERT ON t BEGIN "
              "INSERT INTO log VALUES ('x;y'); END; INSERT INTO t VALUES (1); SELECT m FROM log -- done;")
    assert len(split_statements(script)) == 5
    out = SQL_Runner_Tool().execute(query=script)
    assert out["results"][-1]["rows"] == [["x;y"]]


@pytest.mark.parametrize("query, expected", [
    ("ATTACH 'x.db' AS x", "ATTACH"),
    ("VACUUM INTO 'copy.db'", "VACUUM INTO"),
    ("PRAGMA max_page_count = 99999999", "not allowed"),
    ("PRAGMA journal_mode = OFF", "not allowed"),
    ("SELECT load_extension('evil')", "disabled"),
])
def test_runner_sandbox_refusals(query, expected):
    out = SQL_Runner_Tool().execute(query=query)
    assert expected in out["error"]


def test_runner_allows_read_pragmas():
    out = SQL_Runner_Tool().execute(setup_sql="CREATE TABLE t(a INT)", query="PRAGMA table_info(t); "
                                    "PRAGMA foreign_keys = ON; PRAGMA foreign_keys")
    assert out["results"][0]["rows"][0][1] == "a" and out["results"][2]["rows"] == [[1]]


def test_runner_time_limit(monkeypatch):
    monkeypatch.setattr(se_sql, "TIME_BUDGET_S", 0.5)
    out = SQL_Runner_Tool().execute(query="WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) "
                                          "SELECT count(*) FROM r")
    assert "time limit" in out["error"]


def test_runner_errors_and_hints():
    out = SQL_Runner_Tool().execute(setup_sql=SETUP, query="SELECT 1; SELECT salary::int FROM emp")
    assert out["error"].startswith("Statement 2 failed") and out["results"][0]["rows"] == [[1]]
    assert any("CAST" in h for h in out["hints"])
    assert "setup_sql failed" in SQL_Runner_Tool().execute(setup_sql="CREATE TABLE (", query="SELECT 1")["error"]
    assert "error" in SQL_Runner_Tool().execute()
    assert "1 MB" in SQL_Runner_Tool().execute(setup_sql="-" * 1_000_001, query="SELECT 1")["error"]


def test_runner_size_cap():
    out = SQL_Runner_Tool().execute(query="CREATE TABLE b(x); WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT "
                                          "n + 1 FROM r WHERE n < 100) INSERT INTO b SELECT randomblob(1000000) FROM r")
    assert "64 MB" in out["error"]


# Linter ----------------------------------------------------------------------
def _rules(out):
    return {f["rule"] for f in out["findings"]}


def test_linter_finds_common_problems():
    sql = ("SELECT * FROM orders o, customers c WHERE UPPER(c.email) = 'A@B.COM' AND o.note = NULL "
           "AND c.name LIKE '%smith' ORDER BY RAND();\nupdate users set active = NULL;\nDELETE FROM logs;\n"
           "SELECT DISTINCT a.id FROM a JOIN b ON a.id = b.a_id WHERE a.x NOT IN (SELECT y FROM z) "
           "AND a.k IN (SELECT k FROM w) LIMIT 10 OFFSET 50000;\n"
           "SELECT name, (SELECT COUNT(*) FROM orders o WHERE o.cid = c.id) AS n FROM customers c;\n"
           "SELECT a FROM t1 JOIN t2 WHERE t1.x = 1")
    out = SQL_Query_Linter_Tool().execute(sql=sql)
    assert {"select-star", "implicit-cross-join", "non-sargable", "null-comparison", "leading-wildcard-like",
            "order-by-random", "update-without-where", "delete-without-where", "not-in-subquery", "in-subquery",
            "large-offset", "distinct-with-join", "correlated-scalar-subquery", "join-without-condition",
            "missing-limit"} <= _rules(out)
    assert out["statements"] == 6 and out["counts"]["error"] == 3
    null = [f for f in out["findings"] if f["rule"] == "null-comparison"]
    assert len(null) == 1 and null[0]["line"] == 1  # 'SET active = NULL' is an assignment
    assert "\nFROM orders o, customers c\nWHERE UPPER(c.email)" in out["formatted"]


def test_linter_ignores_strings_comments_and_clean_sql():
    sql = ("-- SELECT * FROM x WHERE a = NULL\nSELECT id, name FROM users u JOIN teams t ON t.id = u.team_id "
           "WHERE u.note = 'x = NULL ; DELETE FROM y' AND u.created_at >= '2024-01-01' LIMIT 20")
    out = SQL_Query_Linter_Tool().execute(sql=sql, format_sql=False)
    assert out["findings"] == [] and "formatted" not in out and out["statements"] == 1


def test_linter_comma_join_with_condition_is_info_and_exists_star_ok():
    out = SQL_Query_Linter_Tool().execute(sql="SELECT a.x FROM a, b WHERE a.id = b.a_id AND EXISTS "
                                              "(SELECT * FROM c WHERE c.id = a.id) LIMIT 5")
    assert _rules(out) == {"comma-join"} and out["findings"][0]["severity"] == "info"


def test_linter_code_mode_injection():
    code = ("def find(name, uid):\n"
            "    cur.execute(f\"SELECT * FROM users WHERE name = '{name}'\")\n"
            "    q = \"SELECT id FROM t WHERE uid = \" + uid\n"
            "    cur.execute(\"SELECT id FROM t WHERE a = %s\" % uid)\n"
            "    cur.execute(\"SELECT id FROM t WHERE a = {}\".format(uid))\n"
            "    cur.execute(\"SELECT id FROM t WHERE a = ?\", (uid,))\n")
    out = SQL_Query_Linter_Tool().execute(sql=code)
    assert out["mode"] == "code" and out["embedded_sql_statements"] == 5
    inj = [f for f in out["findings"] if f["rule"] == "sql-injection-risk"]
    assert [f["line"] for f in inj] == [2, 3, 4, 5]
    assert "cursor.execute" in inj[0]["suggestion"]
    assert any(f["rule"] == "select-star" and f.get("in") == "embedded SQL" and f["line"] == 2
               for f in out["findings"])
    js = SQL_Query_Linter_Tool().execute(sql="const q = `SELECT id FROM users WHERE id = ${req.params.id}`;",
                                         mode="code")
    assert "template literal" in js["findings"][0]["message"]


def test_linter_errors():
    assert "error" in SQL_Query_Linter_Tool().execute(sql="  ")
    assert "error" in SQL_Query_Linter_Tool().execute(sql="SELECT 1", mode="bogus")
    assert "error" in SQL_Query_Linter_Tool().execute(sql="x" * 100_001)


def test_mask_and_formatter():
    masked, literals = mask_sql("SELECT 'a;b' -- c\n, \"x\" FROM t /* d */")
    assert len(masked) == len("SELECT 'a;b' -- c\n, \"x\" FROM t /* d */") and ";" not in masked
    assert list(literals.values()) == ["a;b"]
    formatted = pretty_sql("create table t (id integer primary key, price numeric(10,2)); select a, count(*) from t "
                           "where a between 1 and 2 and b in (select b from u) group by a")
    assert "CREATE TABLE t (\n  id INTEGER PRIMARY KEY,\n  price NUMERIC(10, 2)\n);" in formatted
    assert "WHERE a BETWEEN 1 AND 2\n  AND b IN (\n  SELECT b\n  FROM u\n)\nGROUP BY a" in formatted


# Writer ----------------------------------------------------------------------
def _draft(sql, explanation="Sums order amounts per customer.", assumptions=()):
    return lambda text, response_format, has_image: response_format(sql=sql, explanation=explanation,
                                                                    assumptions=list(assumptions))


def test_writer_verifies_on_sample_data(fake_engine):
    engine = fake_engine(_draft("```sql\nSELECT c.name, SUM(o.amount) AS total FROM customers c JOIN orders o ON "
                                "o.customer_id = c.id GROUP BY c.name ORDER BY total DESC\n```"))
    out = SQL_Query_Writer_Tool(model_string="gpt-4o-mini").execute(
        question="Total per customer", schema=SCHEMA, sample_data=SAMPLE, preview_rows="5")
    assert out["verified"] is True and out["attempts"] == 1 and not out["sql"].startswith("```")
    assert out["result_preview"]["rows"] == [["Ann", 30.0], ["Bob", 7.0]]
    assert "sample data" in out["verification"]
    assert "Total per customer" in engine.calls[0]["text"] and "CREATE TABLE customers" in engine.calls[0]["text"]


def test_writer_retries_once_with_error(fake_engine):
    answers = iter(["SELECT nam FROM customers", "SELECT name FROM customers ORDER BY name"])
    engine = fake_engine(lambda text, fmt, img: fmt(sql=next(answers), explanation="Names.", assumptions=[]))
    out = SQL_Query_Writer_Tool().execute(question="customer names", schema=SCHEMA, sample_data=SAMPLE)
    assert out["verified"] and out["attempts"] == 2 and out["sql"].endswith("ORDER BY name")
    assert "no such column: nam" in engine.calls[1]["text"]


def test_writer_postgres_specific_syntax_not_retried(fake_engine):
    engine = fake_engine(_draft("SELECT name FROM customers WHERE name ILIKE 'a%'"))
    pg_schema = "CREATE TABLE customers(id SERIAL PRIMARY KEY, name TEXT, created TIMESTAMPTZ DEFAULT now());"
    out = SQL_Query_Writer_Tool().execute(question="names starting with a", schema=pg_schema, dialect="postgres")
    assert out["dialect"] == "postgresql" and out["verified"] is False and len(engine.calls) == 1
    assert "PostgreSQL-specific" in out["verification"] and out["verification_error"]


def test_writer_described_schema_and_errors(fake_engine):
    fake_engine(_draft("SELECT * FROM users", assumptions=["users has an id"]))
    out = SQL_Query_Writer_Tool().execute(question="all users", schema="users(id, email)")
    assert out["verified"] is False and "description" in out["verification"]
    assert out["assumptions"] == ["users has an id"] and any("SELECT *" in x for x in out["lint"])
    assert "error" in SQL_Query_Writer_Tool().execute(question="", schema=SCHEMA)
    assert "error" in SQL_Query_Writer_Tool().execute(question="q", schema=SCHEMA, dialect="oracle")
    fake_engine(lambda text, fmt, img: "I cannot help with that.")
    assert "did not return a query" in SQL_Query_Writer_Tool().execute(question="q", schema=SCHEMA)["error"]


def test_sqlite_schema_rewrite_loads():
    mysql = ("CREATE TABLE t (\n  id INT UNSIGNED NOT NULL AUTO_INCREMENT,\n  kind ENUM('a','b') COMMENT 'k',\n"
             "  PRIMARY KEY (id),\n  KEY idx_kind (kind)\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;")
    pg = "CREATE TYPE mood AS ENUM ('x');\nCREATE TABLE p (id BIGINT GENERATED ALWAYS AS IDENTITY, at TIMESTAMP " \
         "WITH TIME ZONE DEFAULT now(), tags TEXT[], u UUID DEFAULT gen_random_uuid());"
    for ddl in (mysql, pg):
        out = SQL_Runner_Tool().execute(setup_sql=sqlite_schema(ddl), query="SELECT 1")
        assert "error" not in out, out
