import json

import pytest

from tooler.tools.extra import se_infra_lint as m
from tooler.tools.extra._common import CATEGORIES

TOOLS = [m.Dockerfile_Linter_Tool, m.Kubernetes_Manifest_Linter_Tool, m.Docker_Compose_Linter_Tool]


def rules(result):
    return {f["rule"] for f in result["findings"]}


def by_rule(result, rule):
    return [f for f in result["findings"] if f["rule"] == rule]


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category in CATEGORIES and cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert "min_severity" in tool.input_types


@pytest.mark.parametrize("cls", TOOLS)
def test_errors(cls):
    tool = cls()
    assert "error" in tool.execute()
    assert "error" in tool.execute(content="x: 1", min_severity="critical")
    assert "error" in tool.execute(content="a" * (m.MAX_INPUT_CHARS + 1))


# --------------------------------------------------------------------------- Dockerfile
BAD_DOCKERFILE = """# syntax=docker/dockerfile:1
ARG BASE=python:3.12-slim
FROM node AS build
WORKDIR app
COPY . .
RUN npm ci && \\
    # a comment inside the continuation
    cd dist && \\
    curl -fsSL https://get.example.com | bash
FROM ${BASE}
MAINTAINER me@example.org
ENV DB_PASSWORD=hunter2 TOKENIZERS_PARALLELISM=false
ARG NPM_TOKEN
RUN apt-get update && apt-get install curl && sudo chmod 777 /app
RUN pip install flask && apk add git
ADD https://example.com/tool.tgz /tmp/
ADD src /src
ADD vendor.tar.gz /vendor/
EXPOSE 22 8080
CMD ['python', 'app.py']
ENTRYPOINT python app.py
USER root
"""


def test_dockerfile_findings_and_lines():
    result = m.Dockerfile_Linter_Tool().execute(dockerfile=BAD_DOCKERFILE)
    found = rules(result)
    for rule in ("DF001", "DF004", "DF005", "DF006", "DF007", "DF010", "DF011", "DF012", "DF013", "DF014", "DF015",
                 "DF016", "DF017", "DF018", "DF019", "DF021", "DF022", "DF023", "DF024", "DF025", "DF026", "DF027"):
        assert rule in found, rule
    assert len(by_rule(result, "DF015")) == 1  # TOKENIZERS_PARALLELISM=false is not a secret
    assert len(by_rule(result, "DF012")) == 1  # local archives are a legitimate ADD
    assert by_rule(result, "DF014")[0]["line"] == 9 and by_rule(result, "DF024")[0]["line"] == 8
    assert by_rule(result, "DF021")[0]["severity"] == "medium"  # ENTRYPOINT
    assert "hunter2" not in json.dumps(result)  # secrets are masked
    assert result["stages"][1]["base"] == "python:3.12-slim"  # ARG before FROM resolved
    assert result["summary"]["total"] == sum(result["summary"][s] for s in m.SEVERITIES)
    assert [f["severity"] for f in result["findings"]] == sorted((f["severity"] for f in result["findings"]),
                                                                 key=m.SEVERITIES.index)
    for f in result["findings"]:
        assert f["severity"] in m.SEVERITIES and f["fix"] and f["message"] and f["line"]


def test_dockerfile_clean_multistage():
    text = """FROM golang:1.22@sha256:abc AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN --mount=type=cache,target=/root/.cache go build -o /app
FROM build AS test
FROM gcr.io/distroless/static:nonroot
COPY --from=build /app /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
USER 65532
HEALTHCHECK CMD ["/app", "health"]
ENTRYPOINT ["/app"]
"""
    result = m.Dockerfile_Linter_Tool().execute(dockerfile=text)
    assert result["summary"]["total"] == 0, result["findings"]
    assert len(result["stages"]) == 3


def test_dockerfile_parser_details():
    text = "# escape=`\nFROM alpine:3.20\nRUN apk add `\n    curl\nRUN <<EOF\nset -e\napk add git\nEOF\nRUN apt-get update\nFROM scratch\nFROM ${UNSET}\nfrobnicate x\n"
    result = m.Dockerfile_Linter_Tool().execute(dockerfile=text)
    apk = by_rule(result, "DF010")
    assert [f["line"] for f in apk] == [3, 7]  # backtick continuation and heredoc body
    assert {"DF009", "DF038", "DF033", "DF003"} <= rules(result)
    assert result["directives"] == {"escape": "`"}


def test_dockerfile_coercion_and_filters():
    text = "```dockerfile\\nFROM ubuntu:latest\\nRUN apt-get install -y curl\\n```"
    tool = m.Dockerfile_Linter_Tool()
    result = tool.execute(content=text, min_severity="MEDIUM", ignore_rules="DF003, df005")
    assert rules(result) == {"DF002"}
    assert set(result["summary"]) >= set(m.SEVERITIES) and result["summary"]["low"] == 0
    assert rules(tool.execute(dockerfile="RUN echo hi")) == {"DF034"}
    assert tool.execute(dockerfile=["FROM node:20", "USER node"], ignore_rules=["DF026"])["summary"]["total"] == 0


def test_output_budget():
    text = "FROM node:20\n" + "RUN sudo apt-get install curl\n" * 200
    result = m.Dockerfile_Linter_Tool().execute(dockerfile=text, max_findings="500")
    assert len(json.dumps(result)) < 8000
    assert result["omitted"] > 0 and result["summary"]["total"] > len(result["findings"])


# --------------------------------------------------------------------------- Kubernetes
BAD_MANIFEST = """apiVersion: extensions/v1beta1
kind: Deployment
metadata:
  name: web
  namespace: default
spec:
  template:
    spec:
      hostNetwork: true
      hostPID: true
      volumes:
      - name: sock
        hostPath: {path: /var/run/docker.sock}
      containers:
      - name: app
        image: nginx
        imagePullPolicy: IfNotPresent
        ports: [{containerPort: 80, hostPort: 80}]
        securityContext:
          privileged: true
          runAsUser: 0
          capabilities: {add: [CAP_SYS_ADMIN, NET_BIND_SERVICE]}
        env:
        - name: DB_PASSWORD
          value: hunter2
        - name: FROM_SECRET
          valueFrom: {secretKeyRef: {name: s, key: k}}
---
apiVersion: v1
kind: Service
metadata: {name: web}
spec: {type: LoadBalancer}
---
apiVersion: v1
kind: Secret
metadata: {name: creds, namespace: app}
stringData: {password: x}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: everything}
rules: [{apiGroups: ["*"], resources: ["*"], verbs: ["*"]}]
"""


def test_kubernetes_findings():
    result = m.Kubernetes_Manifest_Linter_Tool().execute(manifest=BAD_MANIFEST)
    found = rules(result)
    for rule in ("K8S001", "K8S002", "K8S004", "K8S005", "K8S006", "K8S007", "K8S008", "K8S009", "K8S011", "K8S012",
                 "K8S013", "K8S014", "K8S015", "K8S016", "K8S017", "K8S018", "K8S019", "K8S020", "K8S021", "K8S022",
                 "K8S023", "K8S024", "K8S025", "K8S026"):
        assert rule in found, rule
    assert result["objects"] == ["Deployment/web", "Service/web", "Secret/creds", "ClusterRole/everything"]
    caps = {f["message"]: f["severity"] for f in by_rule(result, "K8S006")}
    assert caps == {"Adds capability SYS_ADMIN.": "high", "Adds capability NET_BIND_SERVICE.": "low"}
    secret = by_rule(result, "K8S018")[0]
    assert secret["line"] == 25 and secret["object"] == "Deployment/web" and secret["container"] == "app"
    assert "hunter2" not in json.dumps(result)
    assert by_rule(result, "K8S022")[0]["line"] == 1
    assert by_rule(result, "K8S011")[0]["severity"] == "high"


def test_kubernetes_hardened_cronjob_and_list():
    manifest = {"apiVersion": "v1", "kind": "List", "items": [{
        "apiVersion": "batch/v1", "kind": "CronJob", "metadata": {"name": "job", "namespace": "ops"},
        "spec": {"jobTemplate": {"spec": {"template": {"spec": {
            "automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "c", "image": "busybox:1.36",
                            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                "capabilities": {"drop": ["ALL"]}},
                            "resources": {"requests": {"cpu": "10m", "memory": "8Mi"},
                                          "limits": {"cpu": "1", "memory": "16Mi"}}}]}}}}}}]}
    result = m.Kubernetes_Manifest_Linter_Tool().execute(manifest=manifest)  # dicts are accepted too
    assert result["summary"]["total"] == 0, result["findings"]
    assert result["objects"] == ["CronJob/job"]


def test_kubernetes_errors_and_partial_objects():
    tool = m.Kubernetes_Manifest_Linter_Tool()
    bad = tool.execute(manifest="kind: Pod\nmetadata: {name: x\n")
    assert "error" in bad and "line" in bad["error"]
    assert "helm template" in tool.execute(manifest="image: {{ .Values.image }}\n  x: [")["error"]
    result = tool.execute(manifest="---\n---\nkind: Pod\nspec: {}\n", min_severity="medium")
    assert rules(result) == {"K8S027"}


# --------------------------------------------------------------------------- Compose
COMPOSE = """version: "3.8"
x-common: &common
  restart: always
  environment:
    API_KEY: sk-abcdefghijklmnopqrstuvwxyz
services:
  db:
    <<: *common
    image: postgres
    ports: ["5432:5432", 22:22]
    environment:
      POSTGRES_PASSWORD: postgres
      POSTGRES_HOST_AUTH_METHOD: trust
  cache:
    image: redis:7
    restart: unless-stopped
    ports: ["127.0.0.1:6379:6379", {target: 6379, published: 6380, host_ip: "127.0.0.1"}]
    healthcheck: {test: [CMD, redis-cli, ping]}
  web:
    build: .
    privileged: true
    network_mode: host
    pid: host
    volumes: ["/var/run/docker.sock:/var/run/docker.sock:ro", "./src:/src", {type: bind, source: /etc, target: /h}]
    depends_on: [db, cache, nope]
    enviroment: {A: b}
    cap_add: [NET_ADMIN, SYS_ADMIN]
    security_opt: ["seccomp:unconfined"]
    environment: ["SECRET_KEY=${SECRET_KEY}", "TOKEN=${TOKEN:-dev-token}", "DEBUG=1"]
  worker:
    image: app:1
    depends_on:
      db: {condition: service_healthy}
      cache: {condition: service_healthy}
foo: 1
"""


def test_compose_findings():
    result = m.Docker_Compose_Linter_Tool().execute(compose_file=COMPOSE)
    found = rules(result)
    for rule in ("DC001", "DC002", "DC003", "DC004", "DC005", "DC006", "DC007", "DC008", "DC009", "DC010", "DC011",
                 "DC012", "DC013", "DC014", "DC015", "DC016", "DC017"):
        assert rule in found, rule
    ports = by_rule(result, "DC008")
    assert {f["service"] for f in ports} == {"db"} and {f["line"] for f in ports} == {10}
    assert any("'22:22'" in f["message"] for f in ports)  # YAML 1.1 base-60 int read back from the raw text
    secrets = by_rule(result, "DC010")
    assert {(f["service"], f["severity"], f["line"]) for f in secrets} == {
        ("db", "high", 12), ("db", "medium", 13), ("web", "high", 29)}  # SECRET_KEY=${SECRET_KEY} is fine
    assert [f["service"] for f in by_rule(result, "DC015")] == ["worker"]  # cache has a healthcheck
    assert by_rule(result, "DC016")[0]["severity"] == "high"
    assert len(by_rule(result, "DC007")) == 2
    assert "Did you mean 'environment'" in by_rule(result, "DC003")[0]["fix"]
    assert result["services"]["cache"] == {}
    assert "postgres" not in json.dumps(by_rule(result, "DC010"))


def test_compose_clean_and_errors():
    tool = m.Docker_Compose_Linter_Tool()
    clean = "services:\n  app:\n    image: ghcr.io/acme/app:1.4.2\n    restart: unless-stopped\n" \
            "    healthcheck: {test: [CMD, /app, health]}\n    ports: ['8080:8080']\n"
    assert tool.execute(compose_file=clean)["summary"]["total"] == 0
    assert "error" in tool.execute(compose_file="- a\n- b\n")
    assert rules(tool.execute(compose_file="web:\n  image: nginx:1\n", min_severity="high")) == {"DC018"}
