import json

import pytest

from tooler.tools.extra import pkg_meta as pm
from tooler.tools.extra._common import CATEGORIES, ToolError

TOOLS = [(pm.License_Info_Tool, "Packages"), (pm.Gitignore_Template_Tool, "Software engineering"),
         (pm.Manifest_Parser_Tool, "Packages")]


@pytest.mark.parametrize("cls, category", TOOLS)
def test_cards(cls, category):
    card = cls().get_metadata()
    assert card["tool_name"] == cls.__name__
    assert cls.tool_category == category and category in CATEGORIES
    assert cls.load_with_all is False and not getattr(cls, "require_llm_engine", False)
    assert card["demo_commands"] and all("tool.execute(" in d["command"] for d in card["demo_commands"])


@pytest.fixture
def offline(monkeypatch):
    calls = []

    def fake(url, params=None, **kw):
        calls.append(url)
        raise ToolError("Could not reach raw.githubusercontent.com: ConnectionError.")

    monkeypatch.setattr(pm, "http_get", fake)
    return calls


# ----------------------------------------------------------------------------- License_Info_Tool
def test_license_info_and_expressions(offline):
    tool = pm.License_Info_Tool()
    mit = tool.execute(license="MIT")["licenses"][0]
    assert mit["kind"] == "permissive" and mit["osi_approved"] is True and mit["patent_grant"] is False
    assert "Commercial use" in mit["permissions"] and mit["conditions"]
    plus = tool.execute(license="GPL-3.0+")
    assert plus["expression"] == "GPL-3.0-or-later" and plus["licenses"][0]["patent_grant"] is True
    choice = tool.execute(license="(MIT OR Apache-2.0) AND BSD-3-Clause")
    assert choice["options"] == ["MIT AND BSD-3-Clause", "Apache-2.0 AND BSD-3-Clause"]
    assert choice["most_permissive_option"] == "MIT AND BSD-3-Clause"
    exc = tool.execute(license="GPL-2.0-or-later WITH Classpath-exception-2.0")
    assert exc["licenses"][0]["id"] == "GPL-2.0-or-later" and "Classpath" in json.dumps(exc)
    assert "Not legal advice" in exc["disclaimer"]
    assert tool.execute(action="list")["count"] >= 40


def test_license_unknown_offline_and_spdx(monkeypatch, offline):
    tool = pm.License_Info_Tool()
    out = tool.execute(license="Beerware")
    assert out["licenses"][0]["id"] is None and offline  # SPDX was tried and failed; no crash
    spdx = {"licenses": [{"licenseId": "Beerware", "name": "Beerware License", "isOsiApproved": False,
                          "reference": "https://spdx.org/licenses/Beerware.html"}]}
    monkeypatch.setattr(pm, "http_get", lambda url, params=None, **kw: spdx)
    found = tool.execute(license="beerware")["licenses"][0]
    assert found["id"] == "Beerware" and found["name"] == "Beerware License" and "SPDX" in found["summary"]
    assert "error" in tool.execute(license="MIT AND (")


def test_license_compatibility(offline):
    out = pm.License_Info_Tool().execute(action="compatibility", project_license="MIT",
                                         dependencies=["GPL-3.0-only", "Apache-2.0", "LGPL-2.1", "AGPL-3.0"])
    assert out["verdict"] == "conflict" and out["conflicts"] == 2
    verdicts = {row["license"]: row["verdict"] for row in out["by_license"]}
    assert verdicts["GPL-3.0-only"] == verdicts["AGPL-3.0-only"] == "conflict"
    fine = pm.License_Info_Tool().execute(action="compat", project_license="Apache-2.0",
                                          dependencies="MIT, BSD-3-Clause, ISC")
    assert fine["conflicts"] == 0 and fine["verdict"] != "conflict"


# ----------------------------------------------------------------------------- Gitignore_Template_Tool
GI = """# build
/build/
*.log
!important.log
**/temp/**
docs/**/*.pdf
\\#notcomment
node_modules/
"""


@pytest.mark.parametrize("path, ignored, rule", [
    ("build/out.o", True, "/build/"),
    ("src/build/x", False, None),
    ("debug.log", True, "*.log"),
    ("important.log", False, "!important.log"),
    ("a/temp/b/c.txt", True, "**/temp/**"),
    ("docs/x/y/z.pdf", True, "docs/**/*.pdf"),
    ("#notcomment", True, "\\#notcomment"),
    ("web/node_modules/x.js", True, "node_modules/"),
    ("README.md", False, None),
])
def test_gitignore_check_semantics(path, ignored, rule):
    out = pm.Gitignore_Template_Tool().execute(action="check", gitignore=GI, paths=[path])
    result = out["results"][0]
    assert result["ignored"] is ignored and result["rule"] == rule


def test_gitignore_check_parent_exclusion_cannot_be_reincluded():
    out = pm.Gitignore_Template_Tool().execute(action="check", gitignore="logs/\n!logs/keep.txt\n",
                                               paths="logs/keep.txt, other.txt")
    assert out["results"][0]["ignored"] is True and "parent directory" in out["results"][0]["reason"]
    assert out["ignored"] == 1 and out["not_ignored"] == 1


def test_gitignore_get_combines_templates(monkeypatch, tmp_path):
    bodies = {"Python.gitignore": "# Byte-compiled\n__pycache__/\n*.py[cod]\n.DS_Store\n",
              "Global/macOS.gitignore": "# General\n.DS_Store\n.AppleDouble\n"}
    seen = []

    def fake(url, params=None, **kw):
        seen.append(url)
        assert kw.get("as_json") is False
        key = url.replace(pm.GITIGNORE_RAW, "").replace("%2F", "/")
        if key not in bodies:
            raise ToolError("Not found (raw.githubusercontent.com answered 404).")
        return bodies[key]

    monkeypatch.setattr(pm, "http_get", fake)
    tool = pm.Gitignore_Template_Tool()
    monkeypatch.setattr(tool, "ensure_output_dir", lambda: str(tmp_path))
    out = tool.execute(names="python, MacOS")
    assert [t["name"] for t in out["templates"]] == ["Python", "macOS"]
    assert out["duplicates_removed"] == 1 and out["content"].count(".DS_Store") == 1
    assert "### Python ###" in out["content"] and "### macOS ###" in out["content"]
    assert len(seen) == 2
    assert "error" in tool.execute(names="pythn")
    assert "Python" in tool.execute(action="list")["templates"]["languages_and_frameworks"]


def test_gitignore_get_offline(offline):
    out = pm.Gitignore_Template_Tool().execute(names="Python")
    assert "error" in out


# ----------------------------------------------------------------------------- Manifest_Parser_Tool
MANIFESTS = {
    "requirements.txt": ("requests==2.31.0\nflask>=2.0  # web\nnumpy[extra]~=1.26; python_version>'3.8'\n"
                         "-r other.txt\ngit+https://github.com/u/r.git#egg=pkg\nDjango\nrequests==2.31.0\n"),
    "pyproject.toml": ('[project]\nname="x"\ndependencies=["httpx>=0.27", "pydantic==2.7.1"]\n'
                       '[project.optional-dependencies]\ndev=["pytest"]\n[tool.poetry.dependencies]\n'
                       'python="^3.11"\nrich="^13.0"\n'),
    "Pipfile": '[packages]\nrequests = "*"\n[dev-packages]\npytest = "==8.0"\n',
    "package.json": json.dumps({"dependencies": {"react": "^18.2.0", "lodash": "4.17.21"},
                                "devDependencies": {"jest": "~29.0.0"}}),
    "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {
        "": {"dependencies": {"react": "^18.2.0"}}, "node_modules/react": {"version": "18.2.0"},
        "node_modules/loose-envify": {"version": "1.4.0"}}}),
    "yarn.lock": ('# yarn lockfile v1\n\n"react@^18.2.0":\n  version "18.2.0"\n\n'
                  'lodash@4.17.21, lodash@^4.17.0:\n  version "4.17.21"\n'),
    "go.mod": "module example.com/app\n\ngo 1.22\n\nrequire (\n\tgithub.com/gin-gonic/gin v1.9.1\n"
              "\tgolang.org/x/net v0.20.0 // indirect\n)\n",
    "Cargo.toml": ('[package]\nname="x"\n[dependencies]\nserde = { version = "1.0", features = ["derive"] }\n'
                   'tokio = "1"\n[dev-dependencies]\ncriterion = "0.5"\n'),
    "Gemfile": "source 'https://rubygems.org'\ngem 'rails', '~> 7.1'\ngem 'pg'\ngroup :test do\n  gem 'rspec', "
               "'3.12.0'\nend\n",
    "composer.json": json.dumps({"require": {"php": ">=8.1", "laravel/framework": "^10.0"},
                                 "require-dev": {"phpunit/phpunit": "10.5.0"}}),
    "pom.xml": ("<project><properties><spring.version>6.1.2</spring.version></properties><dependencies>"
                "<dependency><groupId>org.springframework</groupId><artifactId>spring-core</artifactId>"
                "<version>${spring.version}</version></dependency><dependency><groupId>junit</groupId>"
                "<artifactId>junit</artifactId><version>4.13.2</version><scope>test</scope></dependency>"
                "</dependencies></project>"),
    "build.gradle": "dependencies {\n  implementation 'com.google.guava:guava:33.0.0-jre'\n"
                    "  testImplementation \"junit:junit:4.13.2\" // tests\n}\n",
    "build.gradle.kts": ('dependencies {\n  implementation("org.jetbrains.kotlinx:kotlinx-coroutines-core:1.8.0")\n'
                         "  api(libs.foo)\n}\n"),
}
EXPECTED = {
    "requirements.txt": [("requests", "==2.31.0", True, "runtime"), ("flask", ">=2.0", False, "runtime"),
                         ("numpy", "~=1.26", False, "runtime"), ("pkg", "", False, "runtime"),
                         ("Django", "", False, "runtime"), ("requests", "==2.31.0", True, "runtime")],
    "pyproject.toml": [("httpx", ">=0.27", False, "runtime"), ("pydantic", "==2.7.1", True, "runtime"),
                       ("pytest", "", False, "optional"), ("rich", "^13.0", False, "runtime")],
    "Pipfile": [("requests", "", False, "runtime"), ("pytest", "==8.0", True, "dev")],
    "package.json": [("react", "^18.2.0", False, "runtime"), ("lodash", "4.17.21", True, "runtime"),
                     ("jest", "~29.0.0", False, "dev")],
    "package-lock.json": [("react", "18.2.0", True, "runtime"), ("loose-envify", "1.4.0", True, "runtime")],
    "yarn.lock": [("react", "^18.2.0", True, "runtime"), ("lodash", "4.17.21, ^4.17.0", True, "runtime")],
    "go.mod": [("github.com/gin-gonic/gin", "v1.9.1", True, "runtime"),
               ("golang.org/x/net", "v0.20.0", True, "runtime")],
    "Cargo.toml": [("serde", "1.0", False, "runtime"), ("tokio", "1", False, "runtime"),
                   ("criterion", "0.5", False, "dev")],
    "Gemfile": [("rails", "~> 7.1", False, "runtime"), ("pg", "", False, "runtime"), ("rspec", "3.12.0", True, "dev")],
    "composer.json": [("laravel/framework", "^10.0", False, "runtime"), ("phpunit/phpunit", "10.5.0", True, "dev")],
    "pom.xml": [("org.springframework:spring-core", "6.1.2", True, "runtime"), ("junit:junit", "4.13.2", True, "dev")],
    "build.gradle": [("com.google.guava:guava", "33.0.0-jre", True, "runtime"), ("junit:junit", "4.13.2", True, "dev")],
    "build.gradle.kts": [("org.jetbrains.kotlinx:kotlinx-coroutines-core", "1.8.0", True, "runtime"),
                         ("libs.foo", "", False, "runtime")],
}


@pytest.mark.parametrize("filename", list(MANIFESTS))
def test_manifest_formats(filename):
    out = pm.Manifest_Parser_Tool().execute(content=MANIFESTS[filename], filename=filename)
    assert "error" not in out, out
    assert [(d["name"], d["spec"], d["pinned"], d["scope"]) for d in out["dependencies"]] == EXPECTED[filename]


def test_manifest_summary_duplicates_and_query():
    out = pm.Manifest_Parser_Tool().execute(content=MANIFESTS["requirements.txt"], filename="requirements.txt")
    assert out["summary"]["unpinned"] == 4 and out["duplicates"][0]["name"] == "requests"
    assert out["files"][0]["includes"] == ["other.txt"]
    assert out["package_intelligence_query"].startswith("pypi:requests==2.31.0")
    assert "Package_Intelligence_Tool" in out["next_step"]


def test_manifest_several_files_and_filters():
    files = [{"filename": "package.json", "content": MANIFESTS["package.json"]},
             {"filename": "go.mod", "content": MANIFESTS["go.mod"]}]
    out = pm.Manifest_Parser_Tool().execute(files=files)
    assert out["summary"]["total"] == 5 and out["summary"]["by_ecosystem"] == {"npm": 3, "go": 2}
    dev = pm.Manifest_Parser_Tool().execute(content=MANIFESTS["package.json"], filename="package.json", scope="dev")
    assert [d["name"] for d in dev["dependencies"]] == ["jest"]
    assert pm.Manifest_Parser_Tool().execute(content=MANIFESTS["go.mod"])["files"][0]["format"] == "go.mod"


def test_manifest_errors_and_guards():
    tool = pm.Manifest_Parser_Tool()
    assert "Give the manifest" in tool.execute(content="")["error"]
    xxe = tool.execute(content='<!DOCTYPE x [<!ENTITY a "b">]><project/>', filename="pom.xml")
    assert "DOCTYPE" in xxe["error"]
    assert "error" in tool.execute(content="{not json", filename="package.json")
    assert "scope must be" in tool.execute(content="x==1", filename="requirements.txt", scope="weird")["error"]
