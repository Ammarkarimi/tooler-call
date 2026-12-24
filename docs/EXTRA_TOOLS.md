# Extra tools

Tooler's 18 core tools follow the OctoTools paper. The extra tools in `tooler/tools/extra/` add 108 more in
36 modules of three tools each. Each module was built by its own agent, working in parallel.
This page records what each agent delivered, what was checked, and what is known to be limited.

**How they load.** Every public module in `tooler/tools/extra/` is imported at start-up, and each `*_Tool` class it
defines becomes a built-in tool (`tooler/tools/extra/__init__.py`). A module that fails to import is skipped and
listed in `LOAD_ERRORS`. Modules named in `PENDING` are not loaded yet, and their tests are skipped
(`tests/conftest.py`). All extra tools are opt-in (`load_with_all = False`). A run uses them when they are picked in
the app, set as the admin's defaults, or named explicitly. Each tool has a `tool_category`, which the apps use to
group the tool picker. When more than 16 tools are picked, the tool router (`tooler/router.py`) shortlists the
ones that fit each query.

**Shared helpers** (`tooler/tools/extra/_common.py`):
- `http_get` and `http_post` cache GET responses, return a `ToolError` with a readable message, and keep each
  request inside the run's time budget.
- `fetch_public_url` is for any URL a user gives. It refuses non-public addresses on every redirect, caps the body
  size, and keeps no cookies.
- `ask_llm` makes structured model calls.
- `error_result` and `clip` keep results small.

**Rules every tool follows:**
- A precise card.
- Keyword arguments that tolerate strings.
- Never raises; returns `{"error": ...}` instead.
- Compact JSON results that name their source.
- No API key required; an optional key is read from an environment variable.
- About 20 s or less per call.
- Dependencies: the standard library, requests, BeautifulSoup (html.parser), pydantic and PyYAML.
- No `eval`.
- No subprocess, except the Ruff formatter.

**Tests.** Each module has `tests/test_extra_<module>.py`. These tests use no network and no API key: HTTP calls
are replaced in each module, and LLM calls use the `fake_engine` fixture.

## Status

Done: 36 modules, 108 tools, all with passing tests. In progress: none.

| Module | Tools | Status | Tests | Live check (from this sandbox) |
|---|---|---|---|---|
| `se_text_utils` | Regex_Tester, Text_Diff, Hash_Encode | done | 33 | no network |
| `se_formats` | JSON_Query, Config_Validator, Data_Format_Converter | done | 38 | no network |
| `se_versions` | Semver, Conventional_Commit, Changelog_Generator | done | 124 | GitHub compare API refused by the sandbox proxy (403); tested with fakes |
| `se_time` | Cron_Expression, Timezone_Converter, Date_Calculator | done | 35 | no network |
| `se_identity` | JWT_Decoder, UUID, Password_Strength | done | 25 | HIBP range API worked |
| `se_python_analysis` | Python_Complexity, Docstring_Coverage, Python_Import_Graph | done | 15 | no network |
| `se_ci_api_lint` | GitHub_Actions_Linter, OpenAPI_Spec_Linter, Env_File_Checker | done | 13 | no network |
| `se_llm_code` | Unit_Test_Generator, Code_Explainer, Code_Snippet_Review | done | 28 | worked (gpt-4o-mini) |
| `se_llm_process` | Commit_Message_Writer, User_Story_Writer, Test_Case_Designer | done | 15 | worked (gpt-4o-mini) |
| `se_llm_docs` | API_Docs_Writer, Regex_Writer, Code_Translator | done | 32 | worked (gpt-4o-mini) |
| `se_design` | UML_Class_Extractor, Graph_Algorithms, Code_Formatter | done | 22 | Ruff formatting ran |
| `pkg_js` | NPM_Registry, Bundle_Size, JSDelivr_Stats | done | 14 | worked |
| `pkg_py_rust_go` | PyPI_Downloads, Crates_Registry, Go_Module | done | 21 | worked |
| `sec_vulns` | CVE_Lookup, CISA_KEV, EPSS_Score | done | 12 | worked (NVD, CIRCL fallback, CISA, FIRST) |
| `sec_web` | Security_Headers, TLS_Certificate, Certificate_Transparency | done | 25 | headers worked; from the Vercel server, TLS_Certificate verified github.com, but crt.sh still answered 404 and 502 |
| `sec_dns` | DNS_Lookup, Email_Security, RDAP_Lookup | done | 21 | worked |
| `web_http` | HTTP_Request, Link_Checker, Page_Metadata | done | 13 | worked |
| `web_communities` | Hacker_News, Dev_To, GitLab | done | 45 | worked |
| `research_more` | DBLP, Europe_PMC, Zenodo | done | 32 | Europe PMC and Zenodo worked; dblp and both of its mirrors answer with a bot check, here and from the Vercel server |
| `world_data` | Country_Info, Public_Holidays, World_Bank_Indicator | done | 15 | worked |
| `finance` | Currency_Exchange, Crypto_Price, Financial_Calculator | done | 18 | worked (CoinGecko rate-limits at times) |
| `geo_weather` | Weather_Forecast, Air_Quality, Geocoding | done | 15 | worked |
| `math_stats` | Statistics, Probability, Matrix | done | 42 | no network |
| `text_lang_api` | Grammar_Checker, Dictionary, Datamuse_Word | done | 58 | worked; Wiktionary rate-limited (429) |
| `text_llm` | Translator, Summarizer, Entity_Extractor | done | 35 | worked (gpt-4o-mini) |
| `se_network_calc` | CIDR_Calculator, HTTP_Status_Reference, URL_Parser | done | 16 | no network |
| `se_infra_lint` | Dockerfile_Linter, Kubernetes_Manifest_Linter, Docker_Compose_Linter | done | 16 | no network |
| `se_sql` | SQL_Runner, SQL_Query_Linter, SQL_Query_Writer | done | 26 | no network for runner and linter; writer worked (gpt-4o-mini) |
| `se_debugging` | Log_Analyzer, Stack_Trace_Parser, Secret_Scanner | done | 18 | no network |
| `pkg_meta` | License_Info, Gitignore_Template, Manifest_Parser | done | 34 | worked (SPDX list and github/gitignore on raw.githubusercontent.com); manifest parser has no network |
| `sec_reference` | CWE_Lookup, OWASP_Top10, Security_Advisory_Search | done | 15 | worked (CWE API, GitHub advisories); OWASP is embedded |
| `web_archive` | Wayback_Machine, Robots_Sitemap, RSS_Feed_Reader | done | 28 | robots, sitemap and feeds worked; Wayback availability API worked but is slow at times; CDX (web.archive.org) cut off by the sandbox proxy, tested with fakes |
| `research_scholarly` | Crossref, OpenAlex, Semantic_Scholar | done | 18 | Crossref and OpenAlex worked; Semantic Scholar answered 429 (shared public limit) after the retry, tested with fakes |
| `math_calc` | Scientific_Calculator, Unit_Converter, Number_Theory | done | 36 | no network |
| `text_local` | Text_Statistics, Keyword_Extractor, Markdown_HTML_Converter | done | 16 | no network |
| `data_tools` | CSV_Analyzer, Chart_Generator, ICS_Calendar | done | 24 | Kroki SVG render worked; CSV from a public URL worked; ICS has no network |

All tool names end in `_Tool` (for example `Regex_Tester_Tool`).

## Notes from the agents

Design choices and limits worth knowing, as each agent reported them:

- **Regex timeouts (`se_text_utils`, `se_llm_docs`).** CPython's `re` holds the GIL while it backtracks, so a
  thread timeout cannot stop a runaway match. Regex_Tester_Tool therefore matches in a forked child process
  (`os.fork`, a pipe, no external command), which is killed after 2 s per string. Regex_Writer_Tool tests its
  examples through the same runner. Where fork is unavailable, both fall back to a thread and refuse patterns that
  look prone to catastrophic backtracking.
- **`se_versions`:** semver and PEP 440 are implemented without the `packaging` library.
  Changelog_Generator_Tool can read GitHub's compare API and sends `GITHUB_TOKEN` only if that variable is set.
- **`se_identity`:**
  - UUID_Tool also makes v6 UUIDs.
  - The breach check sends only the first 5 hex characters of the SHA-1 hash, with padding.
  - A breached password scores 0; the score before that is kept in `pattern_score`.
- **`se_llm_process`:** Test_Case_Designer_Tool does not check the expected results it writes. In the live check
  one expected value was wrong (12.50 instead of 5.00), so review the cases before use.
- **`se_design`:** Code_Formatter_Tool runs Ruff with `--isolated`. On hosts without the Ruff binary, Python
  formatting returns an error; the other formats still work.
- **`se_ci_api_lint`:** it imports the regexes and `mask` from `tooler/tools/github_audit.py`, so those public
  names must stay as they are.
- **`pkg_js`:**
  - Release dates come from deps.dev, so the large npm packument is never downloaded.
  - Bundle_Size_Tool falls back to the npm `unpackedSize`, clearly labelled, when Bundlephobia fails.
  - SRI is refused for files that jsDelivr generates on the fly.
- **`pkg_py_rust_go`:** crates.io requests are spaced at least 1 s apart. Go module paths use the proxy's
  `!`-lowercase encoding.
- **`sec_vulns`:**
  - The NVD API key (`NVD_API_KEY`) is optional, and lookups by id fall back to CIRCL.
  - The CISA KEV feed is cached for 6 hours.
  - The EPSS API currently ignores `order=!epss`, so the tool sorts the results itself.
- **`sec_web`:**
  - TLS_Certificate_Tool decodes certificates with the standard library only.
  - Inside this sandbox, raw TLS is intercepted; from the Vercel server the tool verified github.com's certificate.
  - crt.sh is often down (404 and 502 from the server too); the tool returns a retry message.
- **`sec_dns`:** Google's DKIM uses a selector outside the common list; pass `selectors` to check others.
- **`web_http`:**
  - Every URL goes through `fetch_public_url`.
  - Link_Checker_Tool checks up to 60 links on 8 threads within 18 s.
  - Checks still running at that limit finish in the background.
- **`web_communities`:**
  - Hacker News comments are ranked using HN's own order from hacker-news.firebaseio.com.
  - DEV's public API has no full-text search.
  - GitLab sends `PRIVATE-TOKEN` only if `GITLAB_TOKEN` is set.
- **`research_more`:** dblp.org and its mirrors (dblp.uni-trier.de, dblp.dagstuhl.de) answer with an Anubis bot
  check (HTTP 202), both here and from the Vercel server, so DBLP_Tool returns an error for now. Its parsing was
  tested on canned data only.
- **`world_data`:**
  - REST Countries v3.1 is retired, and v5 needs a key. Country_Info_Tool loads the same v3.1 dataset from the
    University of Helsinki course mirror, falling back to the mledoze/countries data, which lacks population.
  - Nager.Date does not cover India.
- **`finance`:**
  - Frankfurter's working base URL is `https://api.frankfurter.dev/v1`.
  - CoinGecko's free API rate-limits (429); the tool says so and caches for 60 s.
  - Not financial advice.
- **`geo_weather`:** Nominatim is limited to 1 request per second and cached for a day, with OpenStreetMap
  attribution in the results.
- **`math_stats`:** pure Python. The special functions are checked against known values, for example a two-sided
  t p-value of 0.07338803 for t = 2 and df = 10.
- **`text_lang_api`:** LanguageTool's free API takes about 20 KB per request; longer text is checked up to a
  sentence break, and the result says where it stopped.
- **`text_llm`:**
  - Long texts are summarized in parallel chunks.
  - Placeholders and code are checked after translation.
  - Values the model returns that are not in the text are flagged.

- **Finishing the last 11 modules.** The single agent found three tools missing, Unit_Converter, Number_Theory and
  Markdown_HTML_Converter, and wrote them. It also fixed:
  - Wayback lookups could cache a "timeout" answer.
  - URL_Parser_Tool echoed URL passwords; they are now masked.
  - Two inputs could hang a call: a slow regex on large text in `text_local`, and a column-renaming loop on a CSV
    with 500,000 columns. CSVs are now capped at 1,000 columns.
  - The Gradle manifest parser crashed on a wrong regex group index.
  - The secret scanner's summary undercounted when its list was cut.
  - ICS reminders written as "15 minutes before" were not read.
  - OWASP keyword search dropped valid hits.
- **`web_archive`:** this sandbox's proxy cut off the Wayback CDX API, so CDX was tested with fakes. The
  availability API is slow at times.
- **`research_scholarly`:** Semantic Scholar's shared free limit answered 429 here, so it was tested with fakes.
  Crossref and OpenAlex worked.

## Catalog

Generated from the tool cards: the first sentence of each description. "LLM" marks tools that call the run's model.

### Software engineering (38)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| API_Docs_Writer_Tool | `se_llm_docs` | Writes API documentation from source code: HTTP endpoints (FastAPI, Flask, Django REST, Starlette, Express, Spring, Go) or a library's functions and classes, w… | yes |
| CIDR_Calculator_Tool | `se_network_calc` | Offline IPv4/IPv6 subnet calculator: network/broadcast/netmask/wildcard, usable host range and counts, private/public/reserved type and reverse DNS zone of a C… |  |
| Changelog_Generator_Tool | `se_versions` | Turns commit messages into a Keep a Changelog release section in Markdown (Added, Changed, Deprecated, Removed, Fixed, Security), using Conventional Commit typ… |  |
| Code_Explainer_Tool | `se_llm_code` | Explains a piece of code for a beginner, intermediate or expert reader: a summary, a step-by-step walkthrough by line ranges, the key concepts it uses, its tim… | yes |
| Code_Formatter_Tool | `se_design` | Formats code and returns it with a changed flag and a unified diff: Python with Ruff's formatter (Black-compatible), JSON (indent, sorted keys, or minified), Y… |  |
| Code_Snippet_Review_Tool | `se_llm_code` | Reviews a code snippet or a unified diff (any language) like a senior engineer: findings with severity (critical/high/medium/low), category (bug, security, per… | yes |
| Code_Translator_Tool | `se_llm_docs` | Translates code from one programming language to another (python, javascript, typescript, java, go, csharp, rust, kotlin, ruby, php, c, cpp), preserving behavi… | yes |
| Commit_Message_Writer_Tool | `se_llm_process` | Writes a Conventional Commits 1.0.0 commit message (type(scope)!: subject, a body wrapped at 72 columns explaining what and why, a BREAKING CHANGE footer when… | yes |
| Config_Validator_Tool | `se_formats` | Validates and parses a configuration file's text as YAML (multi-document), TOML, INI, JSON or .env, auto-detecting the format, and reports errors and warnings… |  |
| Conventional_Commit_Tool | `se_versions` | Validates commit messages against Conventional Commits 1.0.0 (type(scope)!: description, blank line, body, footers such as BREAKING CHANGE) and lists each prob… |  |
| Cron_Expression_Tool | `se_time` | Explains, validates and previews cron schedules: 5-field crontab expressions (minute hour day-of-month month day-of-week), 6 fields with seconds first, and @da… |  |
| Data_Format_Converter_Tool | `se_formats` | Converts structured data text between JSON, YAML, TOML, CSV/TSV, XML and URL query strings (auto-detecting the source format), and lists what the conversion lo… |  |
| Docker_Compose_Linter_Tool | `se_infra_lint` | Lints a docker-compose.yml / compose.yaml offline, per service: privileged, host network/PID, mounted docker.sock or host system paths, database and cache port… |  |
| Dockerfile_Linter_Tool | `se_infra_lint` | Lints a Dockerfile's text for security, reproducibility and image-size problems, offline: unpinned or :latest base images, running as root, secrets in ENV/ARG,… |  |
| Docstring_Coverage_Tool | `se_python_analysis` | Checks Python documentation quality without running the code: the percentage of modules, classes, functions and methods that have docstrings (like interrogate)… |  |
| GitHub_Actions_Linter_Tool | `se_ci_api_lint` | Lints ONE pasted GitHub Actions workflow file (YAML text) offline for security and reliability problems: third-party actions not pinned to a commit SHA, pull_r… |  |
| GitLab_Tool | `web_communities` | Reads public GitLab.com projects through the GitLab REST API v4 without a token: search projects, project overview (description, stars, forks, languages, licen… |  |
| Gitignore_Template_Tool | `pkg_meta` | Builds .gitignore files from GitHub's official templates (github/gitignore): give names such as 'python, node, macos, vscode' (case-insensitive, with aliases)… |  |
| Graph_Algorithms_Tool | `se_design` | Runs graph algorithms on an edge list you give (dependencies, build targets, task plans, service calls, routes): topological sort/build order with cycle report… |  |
| HTTP_Status_Reference_Tool | `se_network_calc` | Offline HTTP reference: every IANA status code plus common vendor codes (nginx 444/499, Laravel 419, IIS, AWS ELB, Cloudflare 520-530, 598/599) with meaning, t… |  |
| Hash_Encode_Tool | `se_text_utils` | Hashes, HMACs, encodes or decodes a string locally: md5/sha1/sha2/sha3/blake2 digests and crc32/adler32 checksums, HMAC with a key, base64/base64url/base32/hex… |  |
| JSON_Query_Tool | `se_formats` | Validates, pretty-prints, minifies and summarizes JSON text (also JSON Lines), and extracts values with a JSONPath subset: $.a.b, ['key'], [0], [-1], [*], ..ke… |  |
| Kubernetes_Manifest_Linter_Tool | `se_infra_lint` | Lints Kubernetes YAML (one or many documents, or a List) offline against the Pod Security Standards and common best practice: privileged containers, privilege… |  |
| Log_Analyzer_Tool | `se_debugging` | Analyzes pasted log text (up to 1 MB) offline: detects the format (JSON lines, Docker/Kubernetes, Apache/nginx access logs, syslog RFC 3164/5424, Python loggin… |  |
| OpenAPI_Spec_Linter_Tool | `se_ci_api_lint` | Validates a pasted OpenAPI 3.0/3.1 or Swagger 2.0 document (YAML or JSON) offline and lists its endpoints: required fields, paths starting with '/', path param… |  |
| Python_Complexity_Tool | `se_python_analysis` | Measures how complex Python code is, per function and method (nested and async included), from pasted code or several files, without running it: McCabe cycloma… |  |
| Python_Import_Graph_Tool | `se_python_analysis` | Analyses the imports of Python code or of several files without running it: lists each file's imports as standard library, third-party or local (absolute and r… |  |
| Regex_Tester_Tool | `se_text_utils` | Tests a Python regular expression on sample strings locally: every match with its span, groups and named groups, an optional re.sub preview, compile errors wit… |  |
| Regex_Writer_Tool | `se_llm_docs` | Writes a regular expression for Python, JavaScript, PCRE (PHP), Java or Go from a description and example strings that should and should not match, explains ea… | yes |
| Semver_Tool | `se_versions` | Parses, compares, sorts and bumps version numbers and checks them against ranges, offline: SemVer 2.0.0 with npm range syntax (^, ~, 1.x, *, hyphen ranges, \|\|,… |  |
| Stack_Trace_Parser_Tool | `se_debugging` | Parses a pasted stack trace offline (Python with chained exceptions, Java/Kotlin/Scala with 'Caused by', JavaScript from Node and browsers, Go panics, .NET wit… |  |
| Test_Case_Designer_Tool | `se_llm_process` | Designs black-box test cases from a specification, function signature with its rules, or requirements, using equivalence partitioning, boundary value analysis,… | yes |
| Text_Diff_Tool | `se_text_utils` | Compares two texts or code snippets locally: a unified diff (like git diff), a similarity ratio, counts of added, removed and changed lines, and a word-level d… |  |
| UML_Class_Extractor_Tool | `se_design` | Extracts a UML class diagram from Python source (a snippet or several files), parsed with ast and never executed: classes, inheritance, attributes with types (… |  |
| URL_Parser_Tool | `se_network_calc` | Offline URL toolkit: parses a URL into scheme, userinfo (password masked), host, port, path segments, decoded query parameters (repeats kept) and fragment; nor… |  |
| UUID_Tool | `se_identity` | Generates UUIDs (versions 1, 3, 4, 5, 6, 7; v7 per RFC 9562 is time-sortable) and ULIDs, and inspects existing UUIDs/ULIDs: version, variant, embedded creation… |  |
| Unit_Test_Generator_Tool | `se_llm_code` | Writes a complete unit test file for given code: happy paths, edge cases and error handling, in Python (pytest), JavaScript/TypeScript (Jest), Java (JUnit 5),… | yes |
| User_Story_Writer_Tool | `se_llm_process` | Turns requirements text (a problem statement, feature request or specification, e.g. | yes |

### Packages (8)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Bundle_Size_Tool | `pkg_js` | How much an npm package adds to a front-end bundle, from Bundlephobia: minified and gzip size, dependency count, ES module support (tree-shaking) and side effe… |  |
| Crates_Registry_Tool | `pkg_py_rust_go` | Facts about a Rust crate from the crates.io API: description, latest stable and highest version, total and recent (90-day) downloads, license, MSRV (rust_versi… |  |
| Go_Module_Tool | `pkg_py_rust_go` | Facts about a Go module from the Go module proxy (proxy.golang.org): latest version and its date, all tagged versions (semver-sorted), retracted versions with… |  |
| JSDelivr_Stats_Tool | `pkg_js` | jsDelivr CDN data for an npm package: CDN popularity (hits, bandwidth, rank, trend, most-used versions), versions and tags, the files of a version with ready C… |  |
| License_Info_Tool | `pkg_meta` | Explains open-source licenses and SPDX expressions ('MIT OR Apache-2.0', 'GPL-2.0-or-later WITH Classpath-exception-2.0', 'GPLv3'): permissions, conditions, li… |  |
| Manifest_Parser_Tool | `pkg_meta` | Parses dependency manifests offline into one normalized list (ecosystem, name, version spec, pinned, scope runtime/dev/optional/peer/build, source file) and re… |  |
| NPM_Registry_Tool | `pkg_js` | Facts about an npm (JavaScript/TypeScript) package from the npm registry: description, latest version and dist-tags, versions count and recent release dates, l… |  |
| PyPI_Downloads_Tool | `pkg_py_rust_go` | Facts and download statistics for a Python package from PyPI's JSON API and pypistats.org: summary, latest version and its date, recent release dates, yanked r… |  |

### Security (14)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| CISA_KEV_Tool | `sec_vulns` | Checks CISA's Known Exploited Vulnerabilities (KEV) catalog: whether CVEs are known to be exploited in the wild, with date added, remediation due date, require… |  |
| CVE_Lookup_Tool | `sec_vulns` | Looks up CVE ids (e.g. |  |
| CWE_Lookup_Tool | `sec_reference` | Looks up MITRE CWE weakness entries by id (e.g. |  |
| Certificate_Transparency_Tool | `sec_web` | Searches Certificate Transparency logs (crt.sh, no key) for TLS certificates issued for a domain and its subdomains: unique subdomains discovered (wildcards li… |  |
| EPSS_Score_Tool | `sec_vulns` | Gets FIRST EPSS scores for CVEs: the probability that a vulnerability is exploited in the wild in the next 30 days and its percentile among all CVEs, explained… |  |
| Email_Security_Tool | `sec_dns` | Audits a domain's e-mail authentication and transport security from public DNS: MX, SPF (syntax, qualifiers, recursive DNS-lookup count against the limit of 10… |  |
| Env_File_Checker_Tool | `se_ci_api_lint` | Checks a pasted .env file offline, optionally against its .env.example: missing and extra keys, syntax problems (spaces around '=', unquoted spaces or '#', dup… |  |
| JWT_Decoder_Tool | `se_identity` | Decodes a JSON Web Token (JWT/JWS, or recognises an encrypted JWE) locally: header (alg, typ, kid), payload and standard claims (iss, sub, aud, exp, nbf, iat,… |  |
| OWASP_Top10_Tool | `sec_reference` | Offline reference of the OWASP Top 10 2021 and 2025 (web), API Security Top 10 2023 and Top 10 for LLM Applications 2025: description, example attack, preventi… |  |
| Password_Strength_Tool | `se_identity` | Estimates how hard a password is to guess, zxcvbn-style: finds common passwords, dictionary words, names, sequences (abcd, 1234), repeats, keyboard walks (qwer… |  |
| Secret_Scanner_Tool | `se_debugging` | Scans pasted text, code, logs or config (.env, YAML, JSON) for leaked secrets offline: API keys and tokens (GitHub, OpenAI, Anthropic, AWS, Google, Stripe, Sla… |  |
| Security_Advisory_Search_Tool | `sec_reference` | Searches the GitHub Advisory Database (reviewed security advisories for open-source packages) by GHSA id, CVE id, package (optionally at a version), ecosystem,… |  |
| Security_Headers_Tool | `sec_web` | Fetches a web page and grades its HTTP security headers A+ to F: HSTS, Content-Security-Policy (unsafe-inline, unsafe-eval, wildcards, missing directives), X-F… |  |
| TLS_Certificate_Tool | `sec_web` | Connects to a public host over TLS and reports its certificate: subject, issuer, subjectAltNames, serial, validity and days until expiry, hostname match, key a… |  |

### Web (10)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| DNS_Lookup_Tool | `sec_dns` | Looks up a domain's DNS records (A, AAAA, CNAME, MX, TXT, NS, SOA, CAA, SRV, PTR, DS, DNSKEY, HTTPS, SVCB, TLSA, NAPTR) or an IP address's reverse (PTR) name t… |  |
| Dev_To_Tool | `web_communities` | Lists DEV Community (dev.to) articles by tag, author or popularity (top of the last N days) and reads one article's Markdown body, through the free public Fore… |  |
| HTTP_Request_Tool | `web_http` | Makes one GET or HEAD request to a public URL for API or website debugging and reports the status, redirect chain, timing, response headers, a caching and comp… |  |
| Hacker_News_Tool | `web_communities` | Searches Hacker News (news.ycombinator.com) stories and comments through the free Algolia HN Search API, lists the current front page, or reads one item with i… |  |
| Link_Checker_Tool | `web_http` | Fetches a public HTML page, extracts its links and resources (a, img, script, link, iframe, source), and checks up to 60 of them concurrently, reporting broken… |  |
| Page_Metadata_Tool | `web_http` | Fetches a public HTML page and extracts its SEO, social and accessibility metadata: title and meta description (with lengths), canonical, robots meta and X-Rob… |  |
| RDAP_Lookup_Tool | `sec_dns` | Looks up registration data via RDAP (the successor of WHOIS) through rdap.org, which redirects to the authoritative registry. |  |
| RSS_Feed_Reader_Tool | `web_archive` | Reads the latest entries of an RSS 2.0, RSS 1.0 (RDF), Atom or JSON Feed: title, link, date, author, categories and a plain-text summary, newest first, with ke… |  |
| Robots_Sitemap_Tool | `web_archive` | Reads a site's robots.txt and answers whether given paths may be crawled by a user agent (Googlebot, GPTBot, '*' ...), showing the rule that decides as Google… |  |
| Wayback_Machine_Tool | `web_archive` | Finds archived copies of a web page in the Internet Archive's Wayback Machine: the capture closest to a date (action='closest'), or a capture history (action='… |  |

### Research (6)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Crossref_Tool | `research_scholarly` | Looks up scholarly works in Crossref, the DOI registry of most journals, publishers and conferences: full metadata for a DOI (title, authors, journal, publishe… |  |
| DBLP_Tool | `research_more` | Searches dblp, the computer science bibliography: publications (title, authors, venue, year, type journal/conference/preprint, DOI, links) with venue, year-ran… |  |
| Europe_PMC_Tool | `research_more` | Searches Europe PMC (PubMed, PubMed Central, bioRxiv/medRxiv preprints, patents and more) and returns life-science articles with title, authors, journal, year,… |  |
| OpenAlex_Tool | `research_scholarly` | Searches OpenAlex, an open index of 250M+ scholarly works, authors and institutions: works by keyword with year/open-access/type filters, sorted by relevance,… |  |
| Semantic_Scholar_Tool | `research_scholarly` | Queries the Semantic Scholar Graph API: paper search with one-sentence TLDR summaries, citation and influential-citation counts and open-access PDF links; deta… |  |
| Zenodo_Tool | `research_more` | Searches Zenodo, CERN's open research repository, for datasets, software releases (e.g. |  |

### Knowledge (3)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Country_Info_Tool | `world_data` | Facts about countries from the REST Countries dataset: official and common names, ISO codes, capital, region, population, area, density, currencies, languages,… |  |
| Public_Holidays_Tool | `world_data` | Public holidays from Nager.Date for about 120 countries: a year's holidays (date, local and English name, nationwide or regional, types), the next holidays, ho… |  |
| World_Bank_Indicator_Tool | `world_data` | Yearly development statistics from the World Bank Indicators API: GDP, GDP per capita, growth, population, inflation, unemployment, life expectancy, internet u… |  |

### Data (5)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| CSV_Analyzer_Tool | `data_tools` | Profiles and queries CSV/TSV text (up to 5 MB) or a public CSV URL with exact computation, no LLM: detects delimiter and header, infers column types (integer,… |  |
| Chart_Generator_Tool | `data_tools` | Makes a chart image (SVG, or PNG) from data: bar, horizontal_bar, grouped_bar, stacked_bar, line, area, scatter, pie, donut or histogram. |  |
| SQL_Query_Linter_Tool | `se_sql` | Static review of SQL text or of application code that builds SQL (nothing is run): flags SELECT *, UPDATE/DELETE without WHERE, '= NULL', NOT IN (subquery), le… |  |
| SQL_Query_Writer_Tool | `se_sql` | Writes a SQL query that answers a plain-English question over a given schema (CREATE TABLE statements or a description) for SQLite, PostgreSQL or MySQL, with a… | yes |
| SQL_Runner_Tool | `se_sql` | Runs SQL on a fresh, sandboxed in-memory SQLite database: optional setup_sql (CREATE TABLE / INSERT script) then one or more query statements, returning column… |  |

### Math (6)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Matrix_Tool | `math_stats` | Exact linear algebra on matrices up to 12x12 given as nested lists or text rows ('1 2; 3 4'). |  |
| Number_Theory_Tool | `math_calc` | Exact integer number theory: primality (deterministic Miller-Rabin below ~3.3e24, probabilistic above, saying which), factorization (trial division plus Pollar… |  |
| Probability_Tool | `math_stats` | Probability calculator. |  |
| Scientific_Calculator_Tool | `math_calc` | Evaluates math expressions and formulas safely (no code is run): arithmetic, powers, comparisons, trig/log/exp/roots, factorial/comb/perm/gcd/lcm, min/max/sum/… |  |
| Statistics_Tool | `math_stats` | Computes statistics on numeric data given as lists or comma/space-separated strings: descriptive summary (mean, median, modes, sample/population std and varian… |  |
| Unit_Converter_Tool | `math_calc` | Converts quantities between units, from free text ('100 km/h to mph', '5 ft 3 in to cm', '72 F in C', '3.5 GiB to MB') or value/from_unit/to_unit: length, area… |  |

### Text (9)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Datamuse_Word_Tool | `text_lang_api` | Finds words by relation with the Datamuse API: synonyms, antonyms, rhymes, near rhymes, words with a similar meaning (also from a description), sound-alikes, s… |  |
| Dictionary_Tool | `text_lang_api` | Looks up a single word's definitions grouped by part of speech, with examples, synonyms, antonyms and pronunciation (IPA and audio URL), from the Free Dictiona… |  |
| Entity_Extractor_Tool | `text_llm` | Extracts structured JSON from text with the solver's model: by default named entities (people, organizations, locations, dates, money, products, emails, URLs,… | yes |
| Grammar_Checker_Tool | `text_lang_api` | Checks a text for grammar, spelling, punctuation and style problems with LanguageTool (30+ languages, language auto-detected by default) and returns each probl… |  |
| Keyword_Extractor_Tool | `text_local` | Extracts ranked keywords and keyphrases from text locally: RAKE phrases, TF-IDF across several documents (term frequency without stopwords for one), top 1-3 wo… |  |
| Markdown_HTML_Converter_Tool | `text_local` | Converts Markdown to safe HTML (CommonMark/GitHub-flavored subset: headings with GitHub anchors, lists and task lists, code blocks, tables, links, images, emph… |  |
| Summarizer_Tool | `text_llm` | Summarizes a text of up to 150,000 characters with the solver's model in a chosen style: bullets, executive (short paragraphs), tldr (one or two sentences), ou… | yes |
| Text_Statistics_Tool | `text_local` | Measures an English text locally: character/word/sentence/paragraph/syllable counts, reading and speaking time, readability scores (Flesch Reading Ease, Flesch… |  |
| Translator_Tool | `text_llm` | Translates text, Markdown or a JSON object of UI strings (keys kept, values translated) into a target language with the solver's model, with a chosen formality… | yes |

### Geo & weather (3)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Air_Quality_Tool | `geo_weather` | Air quality now and for the next 1-5 days at a place name or coordinates, from the Open-Meteo air-quality API (CAMS models): US AQI and European AQI with categ… |  |
| Geocoding_Tool | `geo_weather` | Places and coordinates: 'search' turns a place name into candidates with latitude, longitude, country, admin areas, time zone, population and elevation (Open-M… |  |
| Weather_Forecast_Tool | `geo_weather` | Current weather and a 1-16 day daily forecast (optionally the next 1-48 hours) for a place name or coordinates, from Open-Meteo: temperature, feels-like, humid… |  |

### Finance (3)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Crypto_Price_Tool | `finance` | Current cryptocurrency prices with market cap, 24 h volume and 24 h change, price history over N days (summarized: start, end, min, max, % change), the top coi… |  |
| Currency_Exchange_Tool | `finance` | Converts amounts between fiat currencies and looks up exchange rates (latest, on a past date, or a time series with min/max/% change) from the European Central… |  |
| Financial_Calculator_Tool | `finance` | Exact personal-finance and corporate-finance calculations, done locally with decimal arithmetic and returned with the formula used: loan/mortgage payments and… |  |

### General (3)

| Tool | Module | What it does | LLM |
|---|---|---|---|
| Date_Calculator_Tool | `se_time` | Offline date arithmetic: the difference between two dates (days, weeks, years/months/days, business days excluding weekends and given holidays), adding or subt… |  |
| ICS_Calendar_Tool | `data_tools` | Creates iCalendar (.ics, RFC 5545) files that calendar apps import: timed events in IANA time zones (TZID + VTIMEZONE), all-day events, recurrence in plain wor… |  |
| Timezone_Converter_Tool | `se_time` | Converts a time between time zones (IANA names like 'Europe/Berlin', abbreviations like PST/IST/CET with an ambiguity note, city names, or offsets like 'UTC+05… |  |


## Specs of the last 11 modules

These are the specs the last 11 modules were built from. A first round of agents wrote most of the code before a
usage limit stopped them, and a single agent then finished all 11 one at a time.

### `se_network_calc`: category "Software engineering", no network
1. **CIDR_Calculator_Tool**: IPv4 and IPv6 with the `ipaddress` module.
   - Actions:
     - `info`: network, broadcast, netmask, wildcard, first and last usable host, host counts, private/public/reserved, reverse DNS zone.
     - `contains`: whether an address is in a network.
     - `split`: subnets of `new_prefix`, listing at most 256.
     - `summarize`: merges a list of networks with `collapse_addresses`.
     - `overlaps`: overlapping pairs, for VPC and subnet planning.
     - `range_to_cidr`: the fewest CIDRs that cover a range.
   - Accepts "10.0.0.0/8", "10.0.0.0 255.0.0.0", and host addresses with a prefix (`strict=False`, noted).
2. **HTTP_Status_Reference_Tool**: an embedded reference.
   - Status codes: every IANA-registered code from 1xx to 5xx, plus common non-standard ones (418, 419, 420, 429,
     444, 449, 451, 499, 509, Cloudflare's 520–527, 598, 599). Each has its meaning, typical causes, whether the
     client or the server is at fault, whether to retry, what to check, and the RFC section.
   - Headers: about 60 common ones, covering CORS, caching, auth and security headers.
   - Look up by code, name or keyword, or by header name. Also explains a raw header block.
3. **URL_Parser_Tool**: parses a URL into scheme, userinfo (passwords masked), host, port (and default port), path
   segments, decoded query parameters (repeated keys kept) and fragment.
   - Actions:
     - `normalize`: lowercase scheme and host, default port dropped, dot-segments resolved, parameters sorted, and
       optionally utm_*, fbclid, gclid and other tracking parameters removed.
     - `build`: a URL from parts.
     - Encode and decode components.
     - `idn`: Unicode ↔ punycode.
   - Safety hints: an IP-address host, '@' in the authority, a very long URL, mixed-script or confusable host
     characters, data: and javascript: schemes, and open-redirect-looking parameters.

### `se_infra_lint`: category "Software engineering", no network
Every finding has a rule id, a severity (high, medium, low or info), a line where possible, a message and a fix.
Each result includes counts by severity.
1. **Dockerfile_Linter_Tool**: parses continuations, comments, parser directives, multi-stage builds and ARG before
   FROM. Rules:
   - Base images and users:
     - FROM untagged or `:latest` with no digest.
     - No USER, or USER root, in the final stage.
   - Package managers:
     - apt-get install without `-y`, without `--no-install-recommends`, or without `rm -rf /var/lib/apt/lists/*`
       in the same RUN.
     - apt-get upgrade.
     - apk add without `--no-cache`.
     - pip install without `--no-cache-dir`.
   - Files and downloads:
     - ADD for local files or remote URLs.
     - curl or wget piped to sh.
   - Secrets in ENV or ARG names (PASSWORD, SECRET, TOKEN, API_KEY, PRIVATE_KEY).
   - Instructions to avoid:
     - EXPOSE 22.
     - sudo.
     - chmod 777.
     - Several CMD or ENTRYPOINT instructions.
     - Shell-form CMD or ENTRYPOINT.
     - A relative WORKDIR.
     - `cd` in RUN.
   - Build cache: COPY . . before installing dependencies.
   - Housekeeping:
     - No HEALTHCHECK (info).
     - MAINTAINER (deprecated).
2. **Kubernetes_Manifest_Linter_Tool**: reads multi-document YAML and checks the pod specs in Pod, Deployment,
   StatefulSet, DaemonSet, ReplicaSet, Job and CronJob. Each finding names the object's kind and name. Checks:
   - Security context:
     - `privileged`.
     - `allowPrivilegeEscalation` not set to false.
     - `runAsNonRoot` missing, or `runAsUser` 0.
     - `readOnlyRootFilesystem`.
     - Added capabilities (SYS_ADMIN, NET_ADMIN, ALL), or ALL not dropped.
   - Host access:
     - `hostNetwork`, `hostPID`, `hostIPC`.
     - hostPath volumes.
   - Images:
     - Untagged or `:latest`.
     - `imagePullPolicy`.
   - Reliability:
     - No resource requests or limits.
     - No liveness or readiness probe.
   - Secrets and accounts:
     - Plain-text secrets in env values.
     - `automountServiceAccountToken`.
   - Placement:
     - Notes on LoadBalancer and NodePort services.
     - The default namespace.
   - Deprecated apiVersions: extensions/v1beta1, apps/v1beta1 and v1beta2, PodSecurityPolicy, batch/v1beta1 CronJob.
3. **Docker_Compose_Linter_Tool**: findings per service. Checks:
   - Container access:
     - `privileged`.
     - `network_mode: host`, `pid: host`.
     - docker.sock mounted.
     - `cap_add`.
   - Exposed ports: database and cache ports (5432, 3306, 6379, 27017, 9200…) published on all interfaces;
     suggest binding to 127.0.0.1.
   - Images: untagged or `:latest`.
   - Secrets in `environment` values.
   - Reliability:
     - No restart policy.
     - No healthcheck.
     - `depends_on` without `condition: service_healthy`.
   - File structure:
     - The obsolete top-level `version` key.
     - Unknown top-level keys.

### `se_sql`: category "Data"
1. **SQL_Runner_Tool**: runs SQL on a fresh in-memory SQLite database.
   - Inputs: `setup_sql` (run with executescript), then `query`, which returns each SELECT's results.
     Optional `explain` gives EXPLAIN QUERY PLAN.
   - Output: columns and rows (`max_rows` 50 by default, 500 at most), rows affected and elapsed time.
   - Safety:
     - An authorizer denies ATTACH, DETACH and file-touching pragmas.
     - Extensions are not loaded.
     - A progress handler aborts after about 5 s.
     - Setup SQL is capped at 1 MB.
   - The card notes how SQLite differs from PostgreSQL and MySQL.
2. **SQL_Query_Linter_Tool**: static, dialect-agnostic checks that skip string literals and comments:
   - Data changes: UPDATE or DELETE without WHERE.
   - Query shape:
     - SELECT *.
     - LIKE '%x' with a leading wildcard.
     - Functions on columns in WHERE or JOIN (not sargable).
     - Comma joins with no join condition.
     - DISTINCT hiding join duplicates.
     - Subqueries that could be joins or EXISTS.
     - No LIMIT on an exploratory query (info).
   - NULL handling:
     - NOT IN (subquery) and its NULL pitfall.
     - `= NULL`, `<> NULL`.
   - Performance:
     - ORDER BY RAND() or RANDOM().
     - Large OFFSET pagination.
   - Injection: SQL built by concatenation, f-strings or format() in pasted application code; suggest parameters.
   - Also a simple formatter.
3. **SQL_Query_Writer_Tool**: an LLM tool.
   - Inputs: `schema`, `question`, `dialect` (sqlite, postgresql or mysql) and optional `sample_data`.
   - The model returns sql, an explanation and its assumptions.
   - Verification: when the schema parses in SQLite, EXPLAIN runs, and the query runs on the sample data if given.
     On failure the model gets one retry with the error.
   - Returns the sql, explanation, a verified flag, any error and a result preview.

### `se_debugging`: Log_Analyzer and Stack_Trace_Parser "Software engineering", Secret_Scanner "Security", no network
1. **Log_Analyzer_Tool**: reads pasted logs up to 1 MB.
   - Detects the format: JSON lines, Apache and nginx common or combined, syslog RFC 3164 and 5424, Python
     logging, generic "LEVEL message" lines, and Kubernetes or docker JSON.
   - Counts lines by level.
   - Groups errors and warnings into signatures (numbers, hex ids, UUIDs, IPs, paths and quoted values
     normalized). For the top signatures it gives counts, first and last timestamps and an example.
   - For access logs: the status distribution, top paths and IPs, and the slowest requests.
   - Bursts: the busiest minutes.
2. **Stack_Trace_Parser_Tool**: reads traces from:
   - Python, including chained exceptions.
   - Java, Kotlin and Scala ("Caused by:", "... N more").
   - JavaScript, in Node, browser and Firefox formats.
   - Go panics.
   - .NET, Ruby and PHP.

   It returns:
   - The language.
   - Each exception's type and message.
   - Frames with file, line, function and column.
   - The most relevant frame: the deepest one in user code. site-packages, node_modules, java.*, jdk.internal,
     <frozen> and runtime paths count as library code.
   - A cleaned search query for StackOverflow_Search_Tool.
3. **Secret_Scanner_Tool**: scans pasted text.
   - Reuses `SECRET_RULES`, `GENERIC_SECRET`, `PLACEHOLDER` and `mask` from `tooler/tools/github_audit.py`,
     without modifying that file.
   - Adds a check for high-entropy tokens.
   - Reports the line, rule, severity and the masked value only, plus how to fix it.

### `pkg_meta`: License_Info and Manifest_Parser "Packages", Gitignore_Template "Software engineering"
1. **License_Info_Tool**: an embedded table of about 40 licenses. Each has its permissions, conditions and
   limitations, copyleft strength, whether OSI approved it, and whether it grants patents.
   - It can add names from SPDX's licenses.json (cached a day), and works offline if that fails.
   - Parses SPDX expressions (AND, OR, WITH, parentheses, -or-later and +).
   - `compatibility` flags conflicts between a project's license and its dependencies' licenses, with a "not
     legal advice" note.
2. **Gitignore_Template_Tool**: fetches github/gitignore templates from raw.githubusercontent.com, including the
   Global ones, with case-insensitive aliases. Combines several templates with headers and removes duplicate lines.
   - `check`: says whether given paths are ignored and by which rule. It implements gitignore semantics:
     - `!` negation.
     - A trailing `/` (directories only).
     - A leading `/` (anchored).
     - `**` segments.
     - Escapes.
     - The last matching rule wins.
     - Parent-directory exclusion.
3. **Manifest_Parser_Tool**: parses dependency manifests into one list. Each entry has the ecosystem, name,
   version spec, whether it is pinned, scope and source.
   - Python:
     - requirements.txt, with includes, extras, markers and URLs.
     - pyproject.toml, both PEP 621 and Poetry.
     - Pipfile.
   - JavaScript:
     - package.json.
     - package-lock.json v2 and v3.
     - yarn.lock v1.
   - Go: go.mod.
   - Rust: Cargo.toml.
   - Ruby: Gemfile.
   - PHP: composer.json.
   - Java:
     - pom.xml, with properties filled in and guarded XML parsing.
     - build.gradle and .kts.

   It also reports duplicates and how many dependencies are unpinned. Its output feeds
   Package_Intelligence_Tool.

### `sec_reference`: category "Security"
1. **CWE_Lookup_Tool**: the MITRE CWE REST API (cwe-api.mitre.org), for weaknesses and their parents and children.
   - Gives each weakness's name, description, likelihood of exploit, consequences, mitigations, related
     weaknesses, platforms and examples.
   - The API cannot search text, so `search` uses an embedded index of the 2024 CWE Top 25 plus about 40 other
     common CWEs.
2. **OWASP_Top10_Tool**: an embedded reference covering:
   - OWASP Top 10 2021.
   - OWASP Top 10 2025.
   - API Security Top 10 2023.
   - Top 10 for LLM Applications 2025.

   For each entry: id, name, description, an example attack, prevention, and the main CWEs.
   - Actions: get, list, search by keyword or CWE.
   - `classify`: maps a finding to its most likely categories by keyword, showing the matched keywords.
3. **Security_Advisory_Search_Tool**: the GitHub Advisory Database REST API (api.github.com/advisories).
   - Filters: ghsa_id, cve_id, ecosystem, severity, affects, published.
   - For a single id it falls back to OSV.
   - Sends `GITHUB_TOKEN` only if that variable is set.

### `web_archive`: category "Web"
1. **Wayback_Machine_Tool**: the Internet Archive.
   - The availability API gives the closest snapshot.
   - The CDX API gives:
     - The first and last capture.
     - Captures per year.
     - Snapshot URLs.
     - match_type: exact, prefix, host or domain.
   - The card points to URL_Text_Extractor_Tool for reading a snapshot.
2. **Robots_Sitemap_Tool**: reads robots.txt groups and says whether paths are allowed for a user agent.
   - Uses Google's longest-match rule: Allow wins ties, and `*` and `$` are supported. Shows the rule that decided.
   - Lists the sitemaps.
   - Reads a sitemap, sitemap index or .xml.gz with guarded XML, returning URLs with lastmod (at most 200) and counts.
3. **RSS_Feed_Reader_Tool**: reads RSS 2.0, RSS 1.0/RDF or Atom, and discovers feeds from an HTML page.
   - Feed info: title, link and updated.
   - Entries: title, link, published and updated in ISO, author, categories, and a plain-text summary. Newest first.
   - Filters: `keyword`, `since`, `limit`.
   - XML guarded against DOCTYPE and ENTITY.

### `research_scholarly`: category "Research", no email sent to the services
1. **Crossref_Tool**: looks up works by DOI and searches them.
   - For each work: title, authors, journal, publisher, date, type, DOI, reference and citation counts, license,
     funders and abstract.
   - `cite` formats APA 7, MLA 9, Chicago author-date, IEEE or BibTeX.
2. **OpenAlex_Tool**: searches and looks up works, authors and institutions, and lists citing works.
   - Gives open-access status, topics, and the abstract rebuilt from the inverted index.
   - Sends `api_key` only if `OPENALEX_API_KEY` is set.
3. **Semantic_Scholar_Tool**: the Graph API, for search, paper by id (DOI:, ARXIV:, PMID:, URL:), citations and
   references, author search and recommendations.
   - Returns TLDRs and influential citation counts.
   - On 429 it retries once and then gives a friendly message.
   - Sends `x-api-key` only if `S2_API_KEY` is set.

### `math_calc`: category "Math", no network
1. **Scientific_Calculator_Tool**: evaluates expressions safely by walking a whitelisted AST.
   - Supports trigonometry, logarithms, roots, factorial, comb, perm, gcd, lcm, rounding, min, max, sum and
     hypot, plus the constants pi, e, tau and inf.
   - Options: degrees or radians, exact fractions, a precision setting, and several expressions with variables.
   - Guards against huge exponents, factorials over 5,000, input over 2,000 characters, and nesting over 100.
   - Prefer it over Python_Code_Generator_Tool for plain arithmetic.
2. **Unit_Converter_Tool**: converts values, including free text such as "100 km/h to mph" or "5 ft 3 in to cm".
   - Dimensions:
     - length, area, volume, mass
     - temperature (affine)
     - time, speed, acceleration
     - data size (SI and IEC, bits and bytes), data rate
     - pressure, energy, power, force
     - angle, frequency, density
     - fuel economy (inverse)
     - cooking measures
   - Knows aliases and plurals, and reports dimension mismatches.
   - `list_units` lists the units for a dimension.
3. **Number_Theory_Tool**:
   - Primes:
     - `is_prime`: deterministic Miller–Rabin, and probabilistic beyond that, saying which.
     - `factorize`: trial division plus Pollard's rho, with a time cap.
     - Next, previous and nth prime.
   - Divisibility and modular arithmetic:
     - gcd and lcm.
     - modinv, modpow.
     - totient.
     - divisors.
     - perfect, abundant or deficient.
   - Number forms:
     - Base conversion (2–36).
     - Roman numerals.
     - Digit sum.
   - Sequences:
     - fibonacci, by fast doubling.
     - collatz.
   - Inputs are bounded.

### `text_local`: category "Text", no network
1. **Text_Statistics_Tool**: counts of characters, words, sentences, paragraphs and syllables, and reading and
   speaking time.
   - Readability: Flesch, Flesch–Kincaid, Gunning Fog, SMOG, Coleman–Liau and ARI, with interpretations.
   - Lexical diversity.
   - The longest sentences.
   - Hints for passive voice and adverbs.
   - The most frequent words, without stopwords.
2. **Keyword_Extractor_Tool**: RAKE; TF-IDF across `documents` when several are given; top 1–3-grams; optional
   stemming. `compare` measures keyword overlap between two texts.
3. **Markdown_HTML_Converter_Tool**:
   - `md_to_html`: a solid CommonMark/GFM subset, with raw HTML escaped.
   - `html_to_md`.
   - `toc`: a table of contents with GitHub-style anchors.
   - `check`: duplicate anchors, broken #anchors, images without alt text, and inconsistent list markers.
   - Safe output: no script, style or iframe tags, no on* attributes and no javascript: URLs.

### `data_tools`: CSV_Analyzer and Chart_Generator "Data", ICS_Calendar "General"
1. **CSV_Analyzer_Tool**: reads CSV or TSV up to 5 MB.
   - Detects the delimiter and header.
   - For each column: inferred type, nulls, unique count, numeric summaries and top values.
   - Data-quality issues.
   - `operations` applied in order: filter, select, sort, group_by with aggregates, and top N.
   - Returns a Markdown preview and capped JSON rows.
2. **Chart_Generator_Tool**: builds a Vega-Lite v5 spec from data and a chart type, then renders it to SVG with
   Kroki the way `diagram.py` does, and saves it under the output dir. It returns the spec, and returns the spec
   with the error if Kroki fails.
3. **ICS_Calendar_Tool**:
   - `create`: writes RFC 5545 events with TZID, RRULE from plain words, VALARM reminders, escaping, CRLF line
     endings, line folding, UID and DTSTAMP.
   - `parse`: reads .ics into events, explaining each RRULE in words.
