import json

import pytest

from tooler.tools.extra import se_debugging as dbg
from tooler.tools.extra._common import CATEGORIES

TOOLS = [(dbg.Log_Analyzer_Tool, "Software engineering"), (dbg.Stack_Trace_Parser_Tool, "Software engineering"),
         (dbg.Secret_Scanner_Tool, "Security")]


@pytest.mark.parametrize("cls, category", TOOLS)
def test_cards(cls, category):
    card = cls().get_metadata()
    assert card["tool_name"] == cls.__name__
    assert cls.tool_category == category and category in CATEGORIES
    assert cls.load_with_all is False and not getattr(cls, "require_llm_engine", False)
    assert card["demo_commands"] and all("tool.execute(" in d["command"] for d in card["demo_commands"])


# ----------------------------------------------------------------------------- Log_Analyzer_Tool
ACCESS = "\n".join([
    '203.0.113.5 - - [10/Oct/2026:13:55:36 +0000] "GET /api/users/123 HTTP/1.1" 200 512 "-" "curl/8" 0.120',
    '203.0.113.5 - - [10/Oct/2026:13:55:37 +0000] "GET /api/users/456 HTTP/1.1" 500 12 "-" "curl/8" 2.500',
    '198.51.100.7 - - [10/Oct/2026:13:56:01 +0000] "POST /login HTTP/1.1" 401 0 "-" "Mozilla" 0.010',
    '198.51.100.7 - - [10/Oct/2026:13:56:02 +0000] "GET /static/app.js HTTP/1.1" 304 0 "-" "Mozilla" 0.001',
])
PYLOG = """2026-10-10 13:55:36,123 INFO app.main Starting server on port 8080
2026-10-10 13:55:37,001 ERROR app.db Connection to 10.0.0.12:5432 failed after 3 retries
2026-10-10 13:55:38,500 ERROR app.db Connection to 10.0.0.13:5432 failed after 5 retries
Traceback (most recent call last):
  File "/app/db.py", line 10, in connect
ConnectionError: refused
2026-10-10 13:56:00,000 WARNING app.cache Cache miss for key 'user:42'
2026-10-10 13:56:01,000 WARNING app.cache Cache miss for key 'user:77'
"""


def test_log_access_format():
    out = dbg.Log_Analyzer_Tool().execute(log_text=ACCESS)
    assert out["format"] == "apache_combined" and out["levels"] == {"ERROR": 1, "WARNING": 1, "INFO": 2}
    access = out["access"]
    assert access["status_classes"] == {"2xx": 1, "3xx": 1, "4xx": 1, "5xx": 1}
    assert access["top_paths"][0] == {"path": "/api/users/{n}", "count": 2, "errors": 1}
    assert access["slowest"][0]["duration_ms"] == 2500.0 and access["slowest"][0]["status"] == 500
    assert {ip["ip"] for ip in access["top_ips"]} == {"203.0.113.5", "198.51.100.7"}
    assert out["bursts"]["busiest_minutes"][0]["minute"] == "2026-10-10 13:55"


def test_log_python_signatures_and_continuations():
    out = dbg.Log_Analyzer_Tool().execute(log_text=PYLOG)
    assert out["format"] == "python_logging" and out["entries"] == 5
    top = out["top_signatures"][0]
    assert top["signature"] == "app.db Connection to <ip> failed after <n> retries" and top["count"] == 2
    assert (top["first"], top["last"]) == ("2026-10-10 13:55:37", "2026-10-10 13:55:38")
    cache = [s for s in out["top_signatures"] if s["level"] == "WARNING"][0]
    assert cache["signature"] == "app.cache Cache miss for key '<str>'" and cache["count"] == 2
    only_errors = dbg.Log_Analyzer_Tool().execute(text=PYLOG, min_level="error", top="1")
    assert len(only_errors["top_signatures"]) == 1 and only_errors["top_signatures"][0]["level"] == "ERROR"


def test_log_json_and_syslog():
    lines = [{"time": "2026-10-10T13:55:36Z", "level": "info", "msg": "request done"},
             {"time": "2026-10-10T13:55:37Z", "level": "error", "msg": "payment 8f14e45f-ceea-467f-a0e8-3c2c2c3a1b2d "
              "failed", "error": "timeout"},
             {"time": "2026-10-10T13:55:38Z", "level": "error", "msg": "payment 1c2d3e4f-ceea-467f-a0e8-3c2c2c3a1b2d "
              "failed", "error": "timeout"}]
    out = dbg.Log_Analyzer_Tool().execute(log_text="\n".join(json.dumps(x) for x in lines))
    assert out["format"] == "json_lines" and out["top_signatures"][0]["signature"] == \
        "payment <uuid> failed (error: timeout)"
    syslog = ("<34>Oct 11 22:14:15 mymachine su: 'su root' failed for lonvick on /dev/pts/8\n"
              "Oct 11 22:14:16 host sshd[1234]: Failed password for invalid user admin from 192.0.2.4 port 2222 ssh2")
    out = dbg.Log_Analyzer_Tool().execute(log_text=syslog)
    assert out["format"] == "syslog_rfc3164" and out["levels"]["CRITICAL"] == 1  # <34> = auth.crit
    assert any("from <ip> port <n>" in s["signature"] for s in out["top_signatures"])


def test_log_helpers_and_errors():
    assert dbg.normalize_message("user 42 at 0xdeadbeef from 10.1.2.3 in /var/log/x.log") == \
        "user <n> at <hex> from <ip> in <path>"
    tool = dbg.Log_Analyzer_Tool()
    assert "Give the log text" in tool.execute(log_text="")["error"]
    assert "Unknown format" in tool.execute(log_text="x", format="weird")["error"]


# ----------------------------------------------------------------------------- Stack_Trace_Parser_Tool
PY_TRACE = '''Traceback (most recent call last):
  File "/app/main.py", line 12, in <module>
    run()
  File "/usr/lib/python3.11/site-packages/requests/api.py", line 59, in get
    return request("get", url)
KeyError: 'user_id'

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/app/handlers.py", line 33, in handle
    raise ValueError("bad user 42")
ValueError: bad user 42'''

JAVA_TRACE = '''Exception in thread "main" java.lang.IllegalStateException: Failed to load config /etc/app.yml
\tat com.example.app.Config.load(Config.java:42)
\tat com.example.app.Main.main(Main.java:10)
Caused by: java.io.FileNotFoundException: /etc/app.yml (No such file or directory)
\tat java.base/java.io.FileInputStream.open0(Native Method)
\tat com.example.app.Config.read(Config.java:57)
\t... 2 more'''


def test_trace_python_chain():
    out = dbg.Stack_Trace_Parser_Tool().execute(trace=PY_TRACE)
    assert out["language"] == "python" and [e["type"] for e in out["exceptions"]] == ["KeyError", "ValueError"]
    assert out["exceptions"][1]["relation"] == "during_handling"
    frames = out["exceptions"][0]["frames"]
    assert frames[1]["library"] is True and frames[0] == {"file": "/app/main.py", "line": 12, "function": "<module>",
                                                         "library": False, "code": "run()"}
    assert out["final_exception"] == {"type": "ValueError", "message": "bad user 42"}
    assert out["root_cause"]["type"] == "KeyError" and out["relevant_frame"]["library"] is False
    assert out["search_query_final"] == "ValueError: bad user 42"


def test_trace_java_caused_by():
    out = dbg.Stack_Trace_Parser_Tool().execute(trace=JAVA_TRACE)
    assert out["language"] == "java" and out["root_cause"]["type"] == "java.io.FileNotFoundException"
    cause = out["exceptions"][1]
    assert cause["omitted_frames"] == 2 and cause["frames"][0]["library"] is True
    assert (out["relevant_frame"]["file"], out["relevant_frame"]["line"]) == ("Config.java", 57)


@pytest.mark.parametrize("trace, language, exc_type, frame", [
    ("TypeError: Cannot read properties of undefined (reading 'map')\n    at renderList (/srv/app/src/list.js:14:22)\n"
     "    at Object.<anonymous> (/srv/app/node_modules/express/lib/router.js:5:3)\n"
     "    at processTicksAndRejections (node:internal/process/task_queues:95:5)",
     "javascript", "TypeError", ("/srv/app/src/list.js", 14)),
    ("TypeError: x is undefined\nrender@https://example.com/static/app.js:10:15\n@https://example.com/static/app.js:20:3",
     "javascript", "TypeError", ("https://example.com/static/app.js", 10)),
    ("panic: runtime error: index out of range [5] with length 3\n\ngoroutine 1 [running]:\nmain.process(...)\n"
     "\t/home/user/app/main.go:21 +0x1d\nmain.main()\n\t/home/user/app/main.go:9 +0x25\nexit status 2",
     "go", "runtime error", ("/home/user/app/main.go", 21)),
    ("System.NullReferenceException: Object reference not set to an instance of an object.\n"
     "   at MyApp.Services.UserService.GetName(Int32 id) in C:\\src\\MyApp\\Services\\UserService.cs:line 42\n"
     "   at MyApp.Program.Main(String[] args) in C:\\src\\MyApp\\Program.cs:line 10",
     "dotnet", "System.NullReferenceException", ("C:\\src\\MyApp\\Services\\UserService.cs", 42)),
    ("app/models/user.rb:10:in `full_name': undefined method `upcase' for nil:NilClass (NoMethodError)\n"
     "\tfrom app/controllers/users_controller.rb:5:in `show'\n"
     "\tfrom /usr/lib/ruby/gems/3.2.0/gems/actionpack-7.0/lib/abstract_controller/base.rb:215:in `process_action'",
     "ruby", "NoMethodError", ("app/models/user.rb", 10)),
    ("PHP Fatal error:  Uncaught Exception: Division by zero in /var/www/html/calc.php:7\nStack trace:\n"
     "#0 /var/www/html/index.php(12): divide(1, 0)\n#1 {main}\n  thrown in /var/www/html/calc.php on line 7",
     "php", "Exception", ("/var/www/html/calc.php", 7)),
])
def test_trace_other_languages(trace, language, exc_type, frame):
    out = dbg.Stack_Trace_Parser_Tool().execute(trace=trace)
    assert out["language"] == language and out["exceptions"][0]["type"] == exc_type
    assert (out["relevant_frame"]["file"], out["relevant_frame"]["line"]) == frame
    assert out["search_query"]


def test_trace_errors():
    tool = dbg.Stack_Trace_Parser_Tool()
    assert "Give the stack trace" in tool.execute(trace="")["error"]
    assert "No stack trace" in tool.execute(trace="hello world, nothing here")["error"]
    assert dbg.clean_search_query("OSError", "cannot open /home/x/data/file.txt (id 123456)") == "OSError: cannot open (id )"


# ----------------------------------------------------------------------------- Secret_Scanner_Tool
AWS = "AKIA" + "Z7QW" * 4
GH = "ghp" + "_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
STRIPE = "sk" + "\x5flive_" + "4eC39HqLyjWDarjtT1zdp7dc"
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END " + "RSA PRIVATE KEY-----"
SECRETS = f"""AWS_ACCESS_KEY_ID={AWS}
token = "{GH}"
STRIPE_KEY={STRIPE}
password = "hunter2hunter2"
db_url = "postgres://admin:S3cretP4ss@db.internal:5432/app"
example_key = "your-api-key-here"
random = "q8Zx3Lp0Vb7Nm2Kd9Rt5Yw1Hs6Jf4Ga"
{PEM}
"""


def test_secret_scanner_rules_and_masking():
    out = dbg.Secret_Scanner_Tool().execute(text=SECRETS)
    rules = {(f["line"], f["rule"], f["severity"]) for f in out["findings"]}
    assert {(2, "GitHub token", "critical"), (3, "Stripe live key", "critical"), (8, "Private key", "critical"),
            (1, "AWS access key ID", "high"), (5, "Database URL with a password", "high")} <= rules
    assert any(f["rule"] == "High-entropy string" and f["line"] == 7 for f in out["findings"])
    assert not any(f["line"] == 6 for f in out["findings"])  # a placeholder
    dumped = json.dumps(out)
    for secret in (AWS, GH, STRIPE, "hunter2hunter2", "S3cretP4ss", "MIIEowIBAAKCAQEA"):
        assert secret not in dumped
    assert all("value" not in f and f["remediation"] for f in out["findings"])
    assert out["counts"]["critical"] == 3


def test_secret_scanner_options_and_errors():
    tool = dbg.Secret_Scanner_Tool()
    no_entropy = tool.execute(text=SECRETS, entropy="false")
    assert not any(f["rule"] == "High-entropy string" for f in no_entropy["findings"])
    capped = tool.execute(content=SECRETS, entropy=False, max_findings="2")
    assert len(capped["findings"]) == 2 and capped["more_findings_not_shown"] == 4
    assert capped["summary"].startswith("6 possible secret(s)") and "first 2" in capped["summary"]
    assert tool.execute(text="nothing to see here\nx = 1")["findings"] == []
    assert "Give the text" in tool.execute(text="")["error"]
    assert dbg.shannon_entropy("aaaa") == 0 and dbg.shannon_entropy("abcd") == 2
