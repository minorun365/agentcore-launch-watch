"""AgentCore と Bedrock のモデルの新しい動きを、定期的に見張って差分をメールで知らせる Lambda。

見るもの（全体）: IAM 権限一覧・SDK の API 定義（PyPI の最新 botocore）・公式ドキュメント（リージョン表と更新履歴）・
                  What's New と News Blog の RSS・GitHub のリリース・PyPI の版
見るもの（リージョンごと）: 公開パラメータ上の提供有無・エンドポイントの DNS・CloudFormation のリソースの種類・
                  最新の API 定義で引数なしの List 系操作を実際に呼んだ結果・
                  Bedrock のモデル（bedrock-runtime の基盤モデルと推論プロファイル、bedrock-mantle の /v1/models）
前回の控えは S3 の state/latest.json。差分があれば Bedrock で日本語に要約し、SES でメールする。
手動の試験: {"test": true} で控えを一部わざと古くして、差分メールが届くかを確かめる。
"""

import datetime
import email.header
import email.utils
import difflib
import gzip
import hashlib
import html
import io
import json
import os
import re
import shutil
import socket
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor

import report

import boto3
import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.exceptions import ClientError, EndpointConnectionError

BUCKET = os.environ["BUCKET"]
MAIL_FROM = os.environ["MAIL_FROM"]
MAIL_TO = os.environ["MAIL_TO"]
MODEL_ID = os.environ.get("MODEL_ID", "global.anthropic.claude-opus-5-5")
REGIONS = os.environ.get("REGIONS", "us-east-1,us-east-2,us-west-1,us-west-2,ap-northeast-1,ap-northeast-3").split(",")
END_DATE = os.environ.get("END_DATE", "")  # YYYY-MM-DD（JST）。空なら止まらない
SES_REGION = os.environ.get("SES_REGION", "us-west-2")
JST = datetime.timezone(datetime.timedelta(hours=9))
SERVICES = ["bedrock-agentcore-control", "bedrock-agentcore"]  # リージョンごとに DNS と List 操作を確かめる対象
# SDK の API 定義は bedrock で始まる全サービス（bedrock・bedrock-runtime・bedrock-agent・bedrock-data-automation など、新設のサービスも含む）を比べる
MODEL_PREFIX = re.compile(r"^botocore/data/(bedrock[a-z0-9-]*)/")
UA = "agentcore-launch-watch/1.0 (+https://github.com/minorun365/agentcore-launch-watch)"
STATE_KEY = "state/latest.json"
FAIL_ALERT_AFTER = 3

s3 = boto3.client("s3")
ses = boto3.client("sesv2", region_name=SES_REGION)
bedrock = boto3.client("bedrock-runtime", region_name="us-west-2")
ssm = boto3.client("ssm", region_name="us-east-1")

PAGES = {
    "docs:regions": "https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-regions.html",
    "docs:history": "https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/doc-history.html",
    "docs:bedrock-history": "https://docs.aws.amazon.com/bedrock/latest/userguide/doc-history.html",
}
FEEDS = {
    "whats-new": "https://aws.amazon.com/about-aws/whats-new/recent/feed/",
    "news-blog": "https://aws.amazon.com/blogs/aws/feed/",
    "ml-blog": "https://aws.amazon.com/blogs/machine-learning/feed/",
}
RELEASE_FEEDS = {
    "github:agentcore-sdk": "https://github.com/aws/bedrock-agentcore-sdk-python/releases.atom",
    "github:starter-toolkit": "https://github.com/aws/bedrock-agentcore-starter-toolkit/releases.atom",
    "github:agentcore-samples": "https://github.com/awslabs/amazon-bedrock-agentcore-samples/commits/main.atom",
    "github:strands": "https://github.com/strands-agents/sdk-python/releases.atom",
}
PYPI = ["bedrock-agentcore", "bedrock-agentcore-starter-toolkit", "strands-agents", "botocore"]
KEYWORD = re.compile(r"agent\s*core|agentcore", re.I)
# Bedrock は本文に出る記事が多すぎるので、題に出たものだけ拾う
TITLE_KEYWORD = re.compile(r"agent\s*core|agentcore|bedrock|\bnova\b", re.I)


def get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def text_of(page_html):
    body = re.sub(r"(?is)<(script|style|nav|header|footer).*?</\1>", " ", page_html)
    m = re.search(r'(?is)<div id="main-col-body".*', body)
    body = m.group(0) if m else body
    body = re.sub(r"(?i)<(br|/p|/tr|/li|/h\d)>", "\n", body)
    body = re.sub(r"<[^>]+>", " ", body)
    lines = [re.sub(r"\s+", " ", html.unescape(x)).strip() for x in body.split("\n")]
    return [x for x in lines if x]


# ---- 全体の情報源 ----

def src_iam():
    page = get("https://docs.aws.amazon.com/service-authorization/latest/reference/list_bedrock-agentcore.html").decode()
    # 操作名と条件キーをまとめて拾う（どちらも新機能の名前が先に出る場所）。リソースの種類は ARN の形から拾う
    actions = sorted(set(re.findall(r"bedrock-agentcore:([A-Z][A-Za-z0-9]+)", page)))
    resources = sorted(set(re.findall(r"bedrock-agentcore:\$\{Region\}:\$\{Account\}:([a-z0-9-]+)", page)))
    if len(actions) < 50:
        raise ValueError(f"IAM ページの読み取りが少なすぎる（{len(actions)} 件）")
    # Bedrock 本体（サービスの接頭辞 bedrock）。モデル・Guardrails・Knowledge Bases・Flows・Data Automation などが同居する
    page = get("https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonbedrock.html").decode()
    b_actions = sorted(set(re.findall(r"bedrock:([A-Z][A-Za-z0-9]+)", page)))
    b_resources = sorted(set(re.findall(r"bedrock:\$\{Region\}:\$\{Account\}:([a-z0-9-]+)", page)))
    if len(b_actions) < 100:
        raise ValueError(f"Bedrock の IAM ページの読み取りが少なすぎる（{len(b_actions)} 件）")
    return {"actions": actions, "resource_types": resources, "bedrock_actions": b_actions, "bedrock_resource_types": b_resources}


def load_models(state_prev):
    """PyPI の最新 botocore から AgentCore の API 定義を取り出し、/tmp に置く。版が同じなら前回の展開を使う。"""
    meta = json.loads(get("https://pypi.org/pypi/botocore/json"))
    ver = meta["info"]["version"]
    root = f"/tmp/botocore-data-v2-{ver}"
    if not os.path.isdir(root):
        wheel = next(u for u in meta["urls"] if u["packagetype"] == "bdist_wheel")
        z = zipfile.ZipFile(io.BytesIO(get(wheel["url"], timeout=60)))
        for name in z.namelist():
            if MODEL_PREFIX.match(name):
                dest = os.path.join(root, name[len("botocore/data/"):])
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                data = z.read(name)
                if dest.endswith(".gz"):
                    data, dest = gzip.decompress(data), dest[:-3]
                with open(dest, "wb") as f:
                    f.write(data)
    models = {}
    for svc in sorted(os.listdir(root)):
        vdir = os.path.join(root, svc)
        if not os.path.isdir(vdir):
            continue
        latest = sorted(os.listdir(vdir))[-1]
        with open(os.path.join(vdir, latest, "service-2.json")) as f:
            models[svc] = json.load(f)
    return ver, root, models


def summarize_model(model):
    ops = {}
    shapes = model.get("shapes", {})
    for name, op in model.get("operations", {}).items():
        inp = shapes.get(op.get("input", {}).get("shape", ""), {})
        ops[name] = {
            "members": sorted(inp.get("members", {}).keys()),
            "required": sorted(inp.get("required", [])),
        }
    enums = {k: sorted(v.get("enum", [])) for k, v in shapes.items() if "enum" in v}
    return {"operations": ops, "enums": enums}


def src_feeds():
    out = {}
    for key, url in FEEDS.items():
        root = ET.fromstring(get(url))
        items = {}
        for it in root.iter("item"):
            title = it.findtext("title") or ""
            desc = it.findtext("description") or ""
            if TITLE_KEYWORD.search(title) or KEYWORD.search(desc):
                link = (it.findtext("link") or "").strip()
                items[link or title] = {"title": title.strip(), "link": link, "date": it.findtext("pubDate")}
        out[key] = items
    return out


def src_releases():
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = {}
    for key, url in RELEASE_FEEDS.items():
        root = ET.fromstring(get(url))
        entries = {}
        for e in root.findall("a:entry", ns)[:10]:
            link = e.find("a:link", ns)
            href = link.get("href") if link is not None else ""
            entries[href] = {"title": (e.findtext("a:title", "", ns) or "").strip(), "updated": e.findtext("a:updated", "", ns)}
        out[key] = entries
    for pkg in PYPI:
        out[f"pypi:{pkg}"] = {"version": json.loads(get(f"https://pypi.org/pypi/{pkg}/json"))["info"]["version"]}
    return out


def src_pages():
    return {k: text_of(get(u).decode("utf-8", "replace")) for k, u in PAGES.items()}


def src_ssm():
    p = ssm.get_paginator("get_parameters_by_path")
    regions = []
    for page in p.paginate(Path="/aws/service/global-infrastructure/services/bedrock-agentcore/regions"):
        regions += [x["Value"] for x in page["Parameters"]]
    services = []
    for page in p.paginate(Path="/aws/service/global-infrastructure/services"):
        services += [x["Value"] for x in page["Parameters"]]
    bedrock_regions = []
    for page in p.paginate(Path="/aws/service/global-infrastructure/services/bedrock/regions"):
        bedrock_regions += [x["Value"] for x in page["Parameters"]]
    return {"agentcore_regions": sorted(regions), "services": sorted(set(s for s in services if KEYWORD.search(s))),
            "bedrock_services": sorted(set(s for s in services if "bedrock" in s.lower())),
            "bedrock_regions": sorted(bedrock_regions)}


# ---- リージョンごと ----

def probe_region(region, data_root, models):
    out = {"dns": {}, "cfn_types": [], "ops": {}}
    for svc in SERVICES:
        host = f"{svc}.{region}.amazonaws.com"
        try:
            socket.getaddrinfo(host, 443)
            out["dns"][svc] = "ok"
        except OSError:
            out["dns"][svc] = "none"
    try:
        # 一覧が数十ページに分かれ、絞り込み（Throttling）に当たりやすいので再試行を手厚くする
        cfn = boto3.client("cloudformation", region_name=region, config=Config(retries={"max_attempts": 10, "mode": "adaptive"}))
        names, token = [], None
        while True:
            kw = {"Visibility": "PUBLIC", "Type": "RESOURCE", "Filters": {"TypeNamePrefix": "AWS::BedrockAgentCore::"}}
            if token:
                kw["NextToken"] = token
            r = cfn.list_types(**kw)
            names += [t["TypeName"] for t in r.get("TypeSummaries", [])]
            token = r.get("NextToken")
            if not token:
                break
        out["cfn_types"] = sorted(names)
    except Exception as e:  # noqa: BLE001
        out["cfn_types"] = f"error:{type(e).__name__}"
    try:
        names, token = [], None
        while True:
            kw = {"Visibility": "PUBLIC", "Type": "RESOURCE", "Filters": {"TypeNamePrefix": "AWS::Bedrock::"}}
            if token:
                kw["NextToken"] = token
            r = cfn.list_types(**kw)
            names += [t["TypeName"] for t in r.get("TypeSummaries", [])]
            token = r.get("NextToken")
            if not token:
                break
        out["cfn_bedrock_types"] = sorted(names)
    except Exception as e:  # noqa: BLE001
        out["cfn_bedrock_types"] = f"error:{getattr(e, 'response', {}).get('Error', {}).get('Code') or type(e).__name__}"
    sess = botocore.session.get_session()
    sess.get_component("data_loader").search_paths.insert(0, data_root)
    cfg = Config(retries={"max_attempts": 1}, connect_timeout=5, read_timeout=10)
    for svc in ("bedrock-agentcore-control",):
        if svc not in models:
            continue
        client = sess.create_client(svc, region_name=region, config=cfg)
        for name, op in models[svc]["operations"].items():
            if not name.startswith("List"):
                continue
            shapes = models[svc]["shapes"]
            inp = shapes.get(op.get("input", {}).get("shape", ""), {})
            if inp.get("required"):
                continue
            method = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
            try:
                getattr(client, method)()
                out["ops"][name] = "ok"
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if "AccessDenied" in code:
                    out["ops"][name] = "ok(denied)"
                elif "UnknownOperation" in code or status == 404:
                    out["ops"][name] = "none"
                else:
                    out["ops"][name] = code or str(status)
            except EndpointConnectionError:
                out["ops"][name] = "no-endpoint"
            except Exception as e:  # noqa: BLE001
                out["ops"][name] = type(e).__name__
    return out


def mantle_models(region):
    """bedrock-mantle（OpenAI 互換の口）のモデル一覧。SigV4 で署名する。エンドポイントが無いリージョンは文字列で返す。"""
    host = f"bedrock-mantle.{region}.api.aws"
    try:
        socket.getaddrinfo(host, 443)
    except OSError:
        return "no-endpoint"
    url = f"https://{host}/v1/models"
    req = AWSRequest(method="GET", url=url)
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), "bedrock-mantle", region).add_auth(req)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=dict(req.headers)), timeout=15) as r:
            return sorted(m["id"] for m in json.loads(r.read()).get("data", []))
    except urllib.error.HTTPError as e:
        return f"error:{e.code}"


def probe_bedrock(region):
    """Converse / InvokeModel で呼べる基盤モデル・システム定義の推論プロファイル・Mantle のモデルを集める。"""
    out = {}
    br = boto3.client("bedrock", region_name=region, config=Config(retries={"max_attempts": 2}, read_timeout=15))
    try:
        out["runtime_models"] = sorted(
            m["modelId"] for m in br.list_foundation_models()["modelSummaries"]
            if m.get("modelLifecycle", {}).get("status", "ACTIVE") == "ACTIVE")
    except Exception as e:  # noqa: BLE001
        out["runtime_models"] = f"error:{type(e).__name__}"
    try:
        ids, token = [], None
        while True:
            kw = {"typeEquals": "SYSTEM_DEFINED", "maxResults": 1000}
            if token:
                kw["nextToken"] = token
            r = br.list_inference_profiles(**kw)
            ids += [x["inferenceProfileId"] for x in r.get("inferenceProfileSummaries", [])]
            token = r.get("nextToken")
            if not token:
                break
        out["profiles"] = sorted(ids)
    except Exception as e:  # noqa: BLE001
        out["profiles"] = f"error:{type(e).__name__}"
    try:
        out["mantle_models"] = mantle_models(region)
    except Exception as e:  # noqa: BLE001
        out["mantle_models"] = f"error:{type(e).__name__}"
    return out


BEDROCK_LABELS = {
    "runtime_models": "Bedrock の基盤モデル（Converse・bedrock-runtime）",
    "profiles": "Bedrock の推論プロファイル（global・us・jp など）",
    "mantle_models": "Bedrock Mantle のモデル（OpenAI 互換・bedrock-mantle）",
}


# ---- 誤検知を外す ----

OK_VALUES = ("ok", "ok(denied)")


def merge_seen(a, b):
    """これまでに一度でも見たものの和集合（high-water mark）。取得の揺れで消えて戻った物を「追加」と見なさないために使う。
    リストは和集合、辞書はキーごとに合わせる。値は「呼べた」「エンドポイントがあった」を優先して残す。"""
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: merge_seen(a.get(k), b.get(k)) if k in a and k in b else (b[k] if k in b else a[k]) for k in a.keys() | b.keys()}
    if isinstance(a, list) and isinstance(b, list):
        return sorted(set(map(str, a)) | set(map(str, b))) if all(isinstance(x, str) for x in a + b) else b
    if isinstance(a, list) and not isinstance(b, list):
        return a  # 前は一覧が取れていて、今回はエラー・エンドポイントなし：一覧を残す
    if a in OK_VALUES and b not in OK_VALUES:
        return a
    return b


def seen_base(old):
    base = {k: old.get(k) for k in ("global", "regions")}
    return merge_seen(base, old.get("seen", {})) if old.get("seen") else base


def is_noise(line, state, now):
    """新機能の兆しと言えない変化か。通知から外すものを判定する。"""
    if " 削除:" in line or "エンドポイントが無くなった" in line:
        return "削除"
    if line.startswith(("pypi:", "github:agentcore-samples")):
        return "版番号・サンプルの更新"
    m = re.match(r"(whats-new|news-blog|ml-blog) 新着: .* (https?://\S+)$", line)
    if m:
        it = state.get("global", {}).get("feeds", {}).get(m.group(1), {}).get(m.group(2), {})
        if pub_info(it.get("date"), now).get("stale"):
            return "公開から24時間を超えた記事"
    m = re.match(r"\[[a-z0-9-]+\] [^\n]*?: (\S+) → (\S+)$", line)
    if m and not (m.group(2) in OK_VALUES and m.group(1) not in OK_VALUES):
        return "呼べるようになった以外の変化（エラーの種類の変化など）"
    return None


# ---- 比較と通知 ----

def diff_state(old, new):
    changes = []

    def setdiff(label, a, b):
        a, b = set(a or []), set(b or [])
        if b - a:
            changes.append(f"{label} 追加: {', '.join(sorted(b - a))}")
        if a - b:
            changes.append(f"{label} 削除: {', '.join(sorted(a - b))}")

    g_old, g_new = old.get("global", {}), new.get("global", {})
    if "iam" in g_new and "iam" in g_old:
        setdiff("IAM の操作名・条件キー",g_old["iam"]["actions"], g_new["iam"]["actions"])
        setdiff("IAM リソースの種類", g_old["iam"]["resource_types"], g_new["iam"]["resource_types"])
        if "bedrock_actions" in g_old["iam"] and "bedrock_actions" in g_new["iam"]:
            setdiff("Bedrock の IAM 操作名・条件キー", g_old["iam"]["bedrock_actions"], g_new["iam"]["bedrock_actions"])
            setdiff("Bedrock の IAM リソースの種類", g_old["iam"]["bedrock_resource_types"], g_new["iam"]["bedrock_resource_types"])
    if "models" in g_new and "models" in g_old:
        for svc, m in g_new["models"].items():
            if svc not in g_old["models"]:
                if g_old.get("model_services_v2"):  # 見張りを広げた後に botocore へ新しく出たサービス
                    changes.append(f"SDK 新しいサービス {svc} 追加: {', '.join(sorted(m['operations']))}")
                continue  # 見張りを広げた直後の初回は控えに無いだけなので通知しない
            o = g_old["models"][svc]
            setdiff(f"SDK {svc} の操作", o["operations"].keys(), m["operations"].keys())
            for op, spec in m["operations"].items():
                if op in o["operations"]:
                    setdiff(f"SDK {svc}.{op} の引数", o["operations"][op]["members"], spec["members"])
            for en, vals in m["enums"].items():
                if en in o["enums"]:
                    setdiff(f"SDK {svc} の選択肢 {en}", o["enums"][en], vals)
                else:
                    changes.append(f"SDK {svc} の選択肢 {en} 新設: {', '.join(vals)}")
    if "ssm" in g_new and "ssm" in g_old:
        setdiff("提供リージョン（公開パラメータ）", g_old["ssm"]["agentcore_regions"], g_new["ssm"]["agentcore_regions"])
        setdiff("AgentCore 系のサービス名", g_old["ssm"]["services"], g_new["ssm"]["services"])
        if "bedrock_services" in g_old["ssm"] and "bedrock_services" in g_new["ssm"]:
            setdiff("Bedrock 系のサービス名（公開パラメータ）", g_old["ssm"]["bedrock_services"], g_new["ssm"]["bedrock_services"])
            setdiff("Bedrock の提供リージョン（公開パラメータ）", g_old["ssm"]["bedrock_regions"], g_new["ssm"]["bedrock_regions"])
    if "feeds" in g_new and "feeds" in g_old:
        for k, items in g_new["feeds"].items():
            for link, it in items.items():
                if link not in g_old["feeds"].get(k, {}):
                    changes.append(f"{k} 新着: {it['title']} {it['link']}")
    if "releases" in g_new and "releases" in g_old:
        for k, v in g_new["releases"].items():
            o = g_old["releases"].get(k)
            if o is None:
                continue
            if k.startswith("pypi:"):
                if o.get("version") != v.get("version"):
                    changes.append(f"{k} {o.get('version')} → {v.get('version')}")
            else:
                for href, e in v.items():
                    if href not in o:
                        changes.append(f"{k} 新着: {e['title']} {href}")
    if "pages" in g_new and "pages" in g_old:
        for k, lines in g_new["pages"].items():
            o = g_old["pages"].get(k)
            if o is not None:
                seen = set(o)
                d = [f"+{x}" for x in lines if x not in seen]
                if d:
                    changes.append(f"{k} 変更（{PAGES[k]}）:\n" + "\n".join(d[:80]))
    r_old, r_new = old.get("regions", {}), new.get("regions", {})
    for region, rn in r_new.items():
        ro = r_old.get(region)
        if not ro:
            continue
        for svc, v in rn["dns"].items():
            if ro["dns"].get(svc) != v:
                changes.append(f"[{region}] {svc} のエンドポイント: {ro['dns'].get(svc)} → {v}")
        if isinstance(rn["cfn_types"], list) and isinstance(ro["cfn_types"], list):
            setdiff(f"[{region}] CloudFormation の種類", ro["cfn_types"], rn["cfn_types"])
        if isinstance(rn.get("cfn_bedrock_types"), list) and isinstance(ro.get("cfn_bedrock_types"), list):
            setdiff(f"[{region}] CloudFormation の Bedrock の種類", ro["cfn_bedrock_types"], rn["cfn_bedrock_types"])
        for op, v in rn["ops"].items():
            prev = ro["ops"].get(op, "（未定義）")
            if prev != v:
                changes.append(f"[{region}] {op}: {prev} → {v}")
        bo, bn = ro.get("bedrock"), rn.get("bedrock")
        if bo and bn:
            for k, label in BEDROCK_LABELS.items():
                a, b = bo.get(k), bn.get(k)
                if isinstance(a, list) and isinstance(b, list):
                    setdiff(f"[{region}] {label}", a, b)
                elif a == "no-endpoint" and isinstance(b, list):
                    changes.append(f"[{region}] {label}: エンドポイントが新しくできた（{len(b)} モデル: {', '.join(b)}）")
                elif isinstance(a, list) and b == "no-endpoint":
                    changes.append(f"[{region}] {label}: エンドポイントが無くなった")
    return changes


def region_matrix(state):
    regions = state.get("regions", {})
    ops = sorted({op for r in regions.values() for op in r.get("ops", {})})
    avail = set(state.get("global", {}).get("ssm", {}).get("agentcore_regions", []))
    head = "".join(f"<th>{r}</th>" for r in REGIONS)
    rows = ["<tr><td>提供（公開パラメータ）</td>" + "".join(f"<td>{'○' if r in avail else '×'}</td>" for r in REGIONS) + "</tr>"]
    rows.append("<tr><td>CloudFormation の種類数</td>" + "".join(
        f"<td>{len(regions.get(r, {}).get('cfn_types', [])) if isinstance(regions.get(r, {}).get('cfn_types'), list) else '?'}</td>" for r in REGIONS) + "</tr>")
    mark = {"ok": "○", "ok(denied)": "○", "none": "×", "no-endpoint": "×"}
    for op in ops:
        rows.append(f"<tr><td>{op}</td>" + "".join(
            f"<td>{mark.get(regions.get(r, {}).get('ops', {}).get(op, '-'), regions.get(r, {}).get('ops', {}).get(op, '-'))}</td>" for r in REGIONS) + "</tr>")
    return f"<table border='1' cellpadding='4' style='border-collapse:collapse;font-size:12px'><tr><th>項目</th>{head}</tr>{''.join(rows)}</table>"


FEED_NAMES = {"whats-new": "What's New", "news-blog": "News Blog", "ml-blog": "ML Blog"}


def jst_text(t):
    return f"{t.month}/{t.day}（{'月火水木金土日'[t.weekday()]}）{t:%H:%M}"


def pub_info(date_str, now):
    """記事の公開日時を JST で返し、24時間より前なら「新着でない可能性」の注記を付ける。"""
    try:
        t = email.utils.parsedate_to_datetime(date_str or "").astimezone(JST)
    except (TypeError, ValueError):
        return {"published": "不明", "stale": ""}
    age = now - t
    stale = f"⚠️ 公開から{age.days}日経過・新着でない可能性" if age > datetime.timedelta(hours=24) else ""
    return {"published": jst_text(t) + " JST", "stale": stale}


def timing_rows(old, new, changes, direct, test):
    """いつの確認と比べた差分か、差分の内訳、試験か本番かを並べる。"""
    try:
        prev = jst_text(datetime.datetime.fromisoformat(old["checked_at"]).astimezone(JST)) + " JST"
    except (KeyError, ValueError):
        prev = "不明"
    cur = jst_text(datetime.datetime.fromisoformat(new["checked_at"]).astimezone(JST)) + " JST"
    feed = sum(1 for c in changes if re.match(r"(whats-new|news-blog|ml-blog) 新着", c))
    region = sum(1 for c in changes if c.startswith("["))
    rows = [("種別", "試験（控えをわざと古くして起こした差分）" if test else "本番の確認"),
            ("比べた確認", f"{prev} → {cur}"),
            ("差分の内訳", f"記事の新着 {feed} 件・リージョン別 {region} 件・その他 {len(changes) - feed - region} 件")]
    stale = [a for a in direct if a.get("stale")]
    if stale:
        rows.append(("注意", f"新着扱いの記事 {len(direct)} 件のうち {len(stale)} 件は公開から24時間を超えています。見張りの条件を変えた直後などの誤報かもしれません"))
    return rows


def official_articles(changes, state, now):
    """公式の発表を2種類集める。direct＝今回の差分で新しく出た記事、recent＝直近7日の記事（要約で関連づける候補）。"""
    direct, recent = [], []
    seen = set()
    for c in changes:
        m = re.match(r"(whats-new|news-blog|ml-blog) 新着: (.*) (https?://\S+)$", c)
        if m and m.group(3) not in seen:
            seen.add(m.group(3))
            it = state.get("global", {}).get("feeds", {}).get(m.group(1), {}).get(m.group(3), {})
            direct.append({"src": FEED_NAMES[m.group(1)], "title": m.group(2), "link": m.group(3), **pub_info(it.get("date"), now)})
    for k, items in state.get("global", {}).get("feeds", {}).items():
        for it in items.values():
            try:
                age = now - email.utils.parsedate_to_datetime(it.get("date") or "")
            except (TypeError, ValueError):
                continue
            if it.get("link") and age <= datetime.timedelta(days=7):
                recent.append({"src": FEED_NAMES.get(k, k), "title": it["title"], "link": it["link"], **pub_info(it.get("date"), now)})
    return direct, recent


def keep_known_urls(text, known):
    """要約に、候補に無い URL（作られた URL）が混ざっていたら、その行ごと落とす。"""
    out = []
    for line in text.splitlines():
        urls = re.findall(r"https?://[^\s）)」]+", line)
        if all(u in known for u in urls):
            out.append(line)
    return "\n".join(out)


def summarize(changes, recent=()):
    cands = "\n".join(f"- [{a['src']}] 公開 {a['published']} {a['title']} {a['link']}" for a in recent)
    prompt = (
        "あなたは AWS の新機能ウォッチャーです。以下は Amazon Bedrock AgentCore と Bedrock 全般（モデル・API・IAM・CloudFormation・ドキュメント）の情報源を前回の確認と比べた差分です。"
        "スマホで読む人向けに、日本語で要約してください。\n"
        "形式：1行目は一番大事な変化を40字以内の見出しにする（句点なし。ページの題とメールの件名になる）。続く行でその要点を1〜2文で説明する。続けて「新機能の兆し」「新しいモデル（Converse 用の bedrock-runtime と OpenAI 互換の Mantle のどちらで、どのリージョンか）」「リージョン別の状況（米国4つと東京・大阪の違いを必ず明記）」"
        "「その他の更新」の見出しで箇条書き（各見出しにつき3項目まで。多ければまとめる）。差分に無いことは推測で書かず、推測は「推測：」と付ける。"
        "差分が版番号の更新だけなど重要度が低ければ1行目でそう言う。メールの本文なので Markdown の記号（** や #）は使わず、箇条書きは「・」で書く。\n"
        "公開から24時間を超えた記事が新着として差分に出ていたら、1行目の見出しで新機能と言い切らず、2行目で「条件変更などによる誤報の可能性」と書く。"
        "最後に「公式の発表」の見出しを置き、差分の内容に関係する記事を下の候補から選んで「・記事の題（日本語の短い言い換え）／公開日時」の行と、その次の行に URL だけを書く。"
        "差分の記事の新着そのものと、モデル追加や API の兆しに対応する発表記事の両方を含める。候補に無い URL は書かない。関係する記事が無ければ「公式の発表はまだ見当たりません」と1行書く。\n\n"
        "公式記事の候補（直近7日）:\n" + (cands or "（なし）")[:8000] + "\n\n差分:\n" + "\n".join(changes)[:30000]
    )
    r = bedrock.converse(modelId=MODEL_ID, messages=[{"role": "user", "content": [{"text": prompt}]}],
                         inferenceConfig={"maxTokens": 4000})
    # 先頭に思考の部分（reasoningContent）が来るので、text の部分だけをつなぐ
    text = "".join(c["text"] for c in r["output"]["message"]["content"] if "text" in c)
    text = re.sub(r"\*\*|^#+\s*", "", text, flags=re.M)
    return keep_known_urls(text, {a["link"] for a in recent})


def sender():
    """差出人の表示名は日本語なので、MIME の encoded-word にして SES へ渡す。"""
    name, addr = email.utils.parseaddr(MAIL_FROM)
    return email.utils.formataddr((str(email.header.Header(name, "utf-8")), addr)) if name else addr


LEAD = "AWS の API 差分を見張り、新機能の兆しを見つけました"


def send(subject, body_text, state, url=None, body_html=None):
    """body_html を渡したときはそれを HTML 本文に使う。無ければ本文テキストから組む。"""
    html_body = body_html or (
        "<div style='font-family:sans-serif;font-size:14px;line-height:1.6'>"
        + report.linkify(body_text).replace("\n", "<br>")
        + ("" if url else "<h3>リージョン別の現況</h3>" + region_matrix(state)) + "</div>"
    )
    ses.send_email(
        FromEmailAddress=sender(),
        Destination={"ToAddresses": [MAIL_TO]},
        Content={"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"},
                            "Body": {"Text": {"Data": body_text, "Charset": "UTF-8"},
                                     "Html": {"Data": html_body, "Charset": "UTF-8"}}}},
    )


def change_mail(summary, timing, direct, url, changes, test):
    """差分メールの本文。冒頭に決まり文句と要約、URL と確認の時刻などのメタ情報は末尾へまとめる。
    スクリーンショットを撮って共有しやすいよう、HTML では詳細ページの URL を文字で出さずリンクにする。"""
    lead = ("[試験] " if test else "") + LEAD
    NO_PAGE = "詳細ページの作成に失敗したため" if report.enabled() else "詳細ページの置き場を設定していないため"
    lines = summary.strip().splitlines() or ["変化あり"]
    arts_text = "".join(f"\n📰 公式の発表（{a['src']}・公開 {a['published']}）：{a['title']}\n"
                        + (f"{a['stale']}\n" if a.get("stale") else "") + f"{a['link']}\n" for a in direct)
    meta_text = "".join(f"{k}：{v}\n" for k, v in timing)
    text = (f"{lead}\n\n{summary.strip()}\n{arts_text}\n----\n{meta_text}"
            + (f"詳細ページ（図とリージョン別の表）：{url}\n" if url
               else f"（{NO_PAGE}、差分の原文を下に付けます）\n\n" + "\n".join(changes)[:20000]))
    esc = html.escape
    arts_html = "".join(
        f"<p style='margin:8px 0'>📰 公式の発表（{esc(a['src'])}・公開 {esc(a['published'])}）：<a href='{esc(a['link'])}'>{esc(a['title'])}</a>"
        + (f"<br>{esc(a['stale'])}" if a.get("stale") else "") + "</p>" for a in direct)
    meta_html = "<br>".join(f"{esc(k)}：{esc(v)}" for k, v in timing)
    link_html = (f"<a href='{esc(url)}'>📊 詳細ページを開く（図とリージョン別の表）</a>" if url
                 else f"{NO_PAGE}、差分の原文を下に付けます。<br>"
                 + esc("\n".join(changes)[:20000]).replace("\n", "<br>"))
    body_html = (
        "<div style='font-family:sans-serif;font-size:14px;line-height:1.6'>"
        f"<p style='margin:0 0 10px;font-weight:bold;font-size:15px'>🔍 {esc(lead)}</p>"
        f"<p style='margin:0 0 4px;font-weight:bold;font-size:16px'>{esc(lines[0])}</p>"
        + report.linkify("\n".join(lines[1:]).strip()).replace("\n", "<br>")
        + arts_html
        + "<hr style='border:none;border-top:1px solid #ddd;margin:16px 0 8px'>"
        f"<p style='margin:0;font-size:12px;color:#666'>{meta_html}<br>{link_html}</p></div>"
    )
    return text, body_html


def load_state():
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=STATE_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        return None


def handler(event, context):
    now = datetime.datetime.now(JST)
    if END_DATE and now.date() > datetime.date.fromisoformat(END_DATE) and not event.get("force"):
        return {"skipped": "終了日を過ぎた"}
    old = load_state()
    test_seen = None
    if event.get("test") and old:
        test_seen = old.pop("seen", None)
        # 試験：控えから IAM の操作名を1つと、最初のリージョンの操作を1つ消して差分を起こす（Bedrock は下）
        if old.get("global", {}).get("iam"):
            old["global"]["iam"]["actions"] = old["global"]["iam"]["actions"][1:]
        first = old.get("regions", {}).get(REGIONS[0], {})
        ops = first.get("ops", {})
        if ops:
            ops.pop(sorted(ops)[0])
        # Bedrock：最初のリージョンの控えから Converse のモデルと Mantle のモデルを1つずつ消す
        bk = first.get("bedrock", {})
        for k in ("runtime_models", "mantle_models"):
            if isinstance(bk.get(k), list) and bk[k]:
                bk[k] = bk[k][1:]
    new = {"checked_at": now.isoformat(), "global": {}, "regions": {}, "errors": {}}
    fails = dict((old or {}).get("fail_counts", {}))

    def run(name, fn):
        try:
            new["global"][name] = fn()
            fails[name] = 0
        except Exception as e:  # noqa: BLE001
            new["errors"][name] = f"{type(e).__name__}: {e}"[:300]
            fails[name] = fails.get(name, 0) + 1
            if old and name in old.get("global", {}):
                new["global"][name] = old["global"][name]  # 取れなかった回は前回の値を引き継ぎ、削除と誤検知しない

    data_root, models = None, {}
    try:
        ver, data_root, models = load_models(old)
        new["global"]["botocore"] = ver
        new["global"]["models"] = {k: summarize_model(v) for k, v in models.items()}
        new["global"]["model_services_v2"] = True
        fails["models"] = 0
    except Exception as e:  # noqa: BLE001
        new["errors"]["models"] = f"{type(e).__name__}: {e}"[:300]
        fails["models"] = fails.get("models", 0) + 1
        if old and "models" in old.get("global", {}):
            new["global"]["models"] = old["global"]["models"]
    for name, fn in [("iam", src_iam), ("ssm", src_ssm), ("feeds", src_feeds), ("releases", src_releases), ("pages", src_pages)]:
        run(name, fn)
    if data_root:
        with ThreadPoolExecutor(max_workers=len(REGIONS)) as ex:
            futs = {r: ex.submit(probe_region, r, data_root, models) for r in REGIONS}
            bfuts = {r: ex.submit(probe_bedrock, r) for r in REGIONS}
            for r, f in futs.items():
                try:
                    new["regions"][r] = f.result()
                    new["regions"][r]["bedrock"] = bfuts[r].result()
                    # 取れなかった項目は前回の値を引き継ぎ、削除と誤検知しない
                    prev_b = (old or {}).get("regions", {}).get(r, {}).get("bedrock", {})
                    for k, v in list(new["regions"][r]["bedrock"].items()):
                        if isinstance(v, str) and v.startswith("error:") and k in prev_b:
                            new["errors"][f"bedrock:{r}:{k}"] = v
                            new["regions"][r]["bedrock"][k] = prev_b[k]
                except Exception as e:  # noqa: BLE001
                    new["errors"][f"region:{r}"] = f"{type(e).__name__}: {e}"[:300]
                    if old and r in old.get("regions", {}):
                        new["regions"][r] = old["regions"][r]
    elif old:
        new["regions"] = old.get("regions", {})
    new["fail_counts"] = fails

    stamp = now.strftime("%Y-%m-%dT%H%M")
    base = seen_base(old) if old else None
    if old:
        prev_seen = test_seen if event.get("test") and old else old.get("seen")
        new["seen"] = merge_seen(merge_seen(base, prev_seen) if prev_seen else base, {k: new.get(k) for k in ("global", "regions")})
    s3.put_object(Bucket=BUCKET, Key=STATE_KEY, Body=json.dumps(new, ensure_ascii=False).encode())
    result = {"errors": new["errors"]}
    if old is None:
        send("見張りを始めました",
             f"見張りを始めました（{now:%m/%d %H:%M} JST）。以後、変化があったときだけ知らせます。\n"
             f"取得できなかった情報源: {', '.join(new['errors']) or 'なし'}", new)
        result["mail"] = "start"
        return result
    raw = diff_state(base, new)
    changes, dropped = [], []
    for line in raw:
        why = is_noise(line, new, now)
        (dropped if why else changes).append(line if not why else f"（外した：{why}）{line}")
    if dropped:  # 外した分も後から確かめられるように残す（通知はしない）
        s3.put_object(Bucket=BUCKET, Key=f"suppressed/{stamp}.json",
                      Body=json.dumps(dropped, ensure_ascii=False, indent=1).encode())
    result["suppressed"] = len(dropped)
    alerts = [k for k, n in fails.items() if n == FAIL_ALERT_AFTER]
    if changes:
        s3.put_object(Bucket=BUCKET, Key=f"changes/{stamp}.json",
                      Body=json.dumps(changes, ensure_ascii=False, indent=1).encode())
        direct, recent = official_articles(changes, new, now)
        timing = timing_rows(old, new, changes, direct, bool(event.get("test")))
        try:
            summary = summarize(changes, recent)
        except Exception as e:  # noqa: BLE001
            summary = f"（要約に失敗: {type(e).__name__}）"
        first = summary.strip().splitlines()[0][:60] if summary.strip() else "変化あり"
        url = None
        try:
            if not report.enabled():
                raise RuntimeError("詳細ページの置き場が未設定")
            page_html = report.build_report(now, summary, changes, old, new, REGIONS, test=bool(event.get("test")), direct=direct, timing=timing)
            url = report.publish(now, page_html, ("[試験] " if event.get("test") else "") + first)
        except Exception as e:  # noqa: BLE001
            new["errors"]["report"] = f"{type(e).__name__}: {e}"[:300]
        body, body_html = change_mail(summary, timing, direct, url, changes, bool(event.get("test")))
        send(f"{'[試験] ' if event.get('test') else ''}{first}", body, new, url, body_html)
        result["url"] = url
        result["mail"] = "changes"
        result["changes"] = len(changes)
    elif alerts:
        send("情報源の取得が続けて失敗しています",
             "\n".join(f"{k}: {new['errors'].get(k, '')}" for k in alerts), new)
        result["mail"] = "alert"
    return result
