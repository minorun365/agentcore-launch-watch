"""差分ごとの詳細ページを、指定のバケット（REPORT_BUCKET）の REPORT_PREFIX へ書き込む。

バケットの配信（CloudFront など）と閲覧の制限は、このリポジトリの外で用意する。
REPORT_BUCKET が空なら詳細ページは作らず、メールに差分の原文を入れる。
"""

import html
import json
import os
import re

import boto3

SITE_BUCKET = os.environ.get("REPORT_BUCKET", "")
SITE_URL = os.environ.get("REPORT_URL", "").rstrip("/")
PREFIX = os.environ.get("REPORT_PREFIX", "agentcore-watch/")
INDEX_KEY = PREFIX + "index.html"
LIST_KEY = PREFIX + "reports.json"
HEAD = open(os.path.join(os.path.dirname(__file__), "page_head.html"), encoding="utf-8").read()
WEEK = "月火水木金土日"

s3 = boto3.client("s3")
esc = html.escape


def enabled():
    return bool(SITE_BUCKET and SITE_URL)


def jst_label(now):
    return f"{now.month}/{now.day}（{WEEK[now.weekday()]}）{now:%H:%M}"


def summary_html(text):
    """Claude の要約（見出し行と「・」の箇条書き）を HTML に組む。"""
    out, items = [], []

    def flush():
        if items:
            out.append("<ul>" + "".join(f"<li>{linkify(x)}</li>" for x in items) + "</ul>")
            items.clear()

    lines = [x.strip() for x in text.strip().splitlines() if x.strip()]
    for i, line in enumerate(lines):
        if line.startswith(("・", "- ", "• ")):
            items.append(line.lstrip("・-• ").strip())
            continue
        flush()
        if i == 0:
            continue
        elif len(line) <= 30 and not line.endswith("。"):
            out.append(f"<h3>{esc(line)}</h3>")
        else:
            out.append(f"<p>{linkify(line)}</p>")
    flush()
    return "\n".join(out)


def matrix_html(old, new, regions):
    r_old, r_new = (old or {}).get("regions", {}), new.get("regions", {})
    avail_new = set(new.get("global", {}).get("ssm", {}).get("agentcore_regions", []))
    avail_old = set((old or {}).get("global", {}).get("ssm", {}).get("agentcore_regions", [])) if old else avail_new

    def cell(ok, changed, label=None):
        cls = "ok" if ok else "ng"
        mark = label or ("○" if ok else "×")
        if changed:
            return f'<td class="{cls}"><mark>{mark}</mark></td>'
        return f'<td class="{cls}">{mark}</td>'

    rows = []
    rows.append("<tr><td>提供（公開パラメータ）</td>" + "".join(
        cell(r in avail_new, (r in avail_new) != (r in avail_old)) for r in regions) + "</tr>")
    rows.append("<tr><td>エンドポイント</td>" + "".join(
        cell(r_new.get(r, {}).get("dns", {}).get("bedrock-agentcore-control") == "ok",
             r_old.get(r, {}).get("dns") != r_new.get(r, {}).get("dns") and r in r_old) for r in regions) + "</tr>")

    def cfn_count(st, r):
        v = st.get(r, {}).get("cfn_types")
        return len(v) if isinstance(v, list) else None

    rows.append("<tr><td>CFn の種類数</td>" + "".join(
        cell((cfn_count(r_new, r) or 0) > 0, r in r_old and cfn_count(r_old, r) != cfn_count(r_new, r),
             str(cfn_count(r_new, r)) if cfn_count(r_new, r) is not None else "?") for r in regions) + "</tr>")
    # Bedrock のモデル数（bedrock-runtime の基盤モデル・推論プロファイル・Mantle）。エンドポイントが無ければ ×
    for k, label in (("runtime_models", "Bedrock モデル（Converse）"), ("profiles", "推論プロファイル"),
                     ("mantle_models", "Mantle モデル（OpenAI 互換）")):
        def val(st, r):
            return st.get(r, {}).get("bedrock", {}).get(k)
        cells = []
        for r in regions:
            v = val(r_new, r)
            changed = r in r_old and val(r_old, r) is not None and val(r_old, r) != v
            if isinstance(v, list):
                cells.append(cell(bool(v), changed, str(len(v))))
            else:
                cells.append(cell(False, changed, "×" if v == "no-endpoint" else "?"))
        rows.append(f"<tr><td>{label}</td>" + "".join(cells) + "</tr>")
    ops = sorted({op for r in r_new.values() for op in r.get("ops", {})})
    changed_ops = {op for r in regions for op in ops
                   if r in r_old and r_old[r].get("ops", {}).get(op) != r_new.get(r, {}).get("ops", {}).get(op)}
    # 変化した操作を上に、地域差のある操作をその次に並べる
    # エンドポイントの無いリージョン（全部 ×）は比べる相手から外す。そこは「エンドポイント」の行で分かる
    live = [r for r in regions if r_new.get(r, {}).get("dns", {}).get("bedrock-agentcore-control") == "ok"]

    def uneven(op):
        return len({r_new.get(r, {}).get("ops", {}).get(op, "none") in ("ok", "ok(denied)") for r in live}) > 1

    ops.sort(key=lambda op: (op not in changed_ops, not uneven(op), op))
    same = [op for op in ops if op not in changed_ops and not uneven(op)]
    for op in [op for op in ops if op not in same]:
        name = op[4:] if op.startswith("List") else op
        rows.append(f"<tr><td>{esc(name)}</td>" + "".join(
            cell(r_new.get(r, {}).get("ops", {}).get(op, "none") in ("ok", "ok(denied)"),
                 r in r_old and r_old[r].get("ops", {}).get(op) != r_new.get(r, {}).get("ops", {}).get(op))
            for r in regions) + "</tr>")
    rest = ""
    if same:
        names = " ".join(f"<code>{esc(op[4:] if op.startswith('List') else op)}</code>" for op in same)
        rest = (f"<details><summary>エンドポイントのあるリージョンすべてで呼べる操作 {len(same)} 個</summary>"
                f"<div style='line-height:2'>{names}</div></details>")
    head = "".join(f"<th>{esc(short(r))}</th>" for r in regions)
    return (f'<div class="table-wrap"><table class="matrix"><thead><tr><th>項目</th>{head}</tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div>{rest}"), len(changed_ops)


def short(region):
    return {"us-east-1": "バージニア", "us-east-2": "オハイオ", "us-west-1": "北カリフォルニア", "us-west-2": "オレゴン",
            "ap-northeast-1": "東京", "ap-northeast-3": "大阪"}.get(region, region)


def region_figure(new, regions):
    """リージョンごとに、呼べる List 操作の数を横棒で並べる。"""
    r_new = new.get("regions", {})
    total = max([len(r_new.get(r, {}).get("ops", {})) for r in regions] + [1])
    bars = []
    for i, r in enumerate(regions):
        n = sum(v in ("ok", "ok(denied)") for v in r_new.get(r, {}).get("ops", {}).values())
        y = 14 + i * 46
        w = int(380 * n / total)
        cls = "s-deep" if n == total else ("s-2" if n else "s-tile")
        bars.append(
            f'<text class="on-light" x="150" y="{y + 25}" font-size="20" font-weight="700" text-anchor="end">{esc(short(r))}</text>'
            f'<rect class="s-tile" x="162" y="{y}" width="380" height="34" rx="8"/>'
            + (f'<rect class="{cls}" x="162" y="{y}" width="{max(w, 6)}" height="34" rx="8"/>' if n else "")
            + f'<text class="on-light" x="552" y="{y + 25}" font-size="20" font-weight="700">{n}/{total}</text>')
    h = 14 + len(regions) * 46
    return (f'<figure class="fig"><svg viewBox="0 0 640 {h}" role="img" aria-label="リージョンごとに呼べる操作の数">'
            + "".join(bars) + "</svg><figcaption>リージョンごとに呼べる AgentCore の List 系の操作の数</figcaption></figure>")


def changes_html(changes):
    glob, reg = [], {}
    for c in changes:
        m = re.match(r"\[([a-z0-9-]+)\] (.*)", c, re.S)
        if m:
            reg.setdefault(m.group(1), []).append(m.group(2))
        else:
            glob.append(c)
    out = []
    if glob:
        out.append("<h3>全体</h3><ul>")
        for c in glob:
            if "\n" in c:
                first, rest = c.split("\n", 1)
                out.append(f"<li>{linkify(first)}<pre>{esc(rest)}</pre></li>")
            else:
                out.append(f"<li>{linkify(c)}</li>")
        out.append("</ul>")
    for r, items in reg.items():
        out.append(f"<h3>{esc(short(r))}</h3><ul>" + "".join(f"<li>{esc(x)}</li>" for x in items) + "</ul>")
    return "\n".join(out)


def linkify(text):
    parts = re.split(r"(https?://\S+?)(?=[\s）)]|$)", text)
    return "".join(f'<a href="{esc(p)}">{esc(p)}</a>' if p.startswith("http") else esc(p) for p in parts)


def page(title, kicker, sub, now, body):
    return (HEAD.replace("__TITLE__", esc(title))
            + f'<div class="hero"><div class="hero-in"><span class="kicker">{esc(kicker)}</span>'
            + f"<h1>{esc(title)}</h1><p class=\"sub\">{esc(sub)}</p>"
            + f'<div class="meta">確認：{jst_label(now)} JST</div></div></div>\n<div class="wrap">\n{body}\n</div>\n'
            + '<style>.matrix td:not(:first-child),.matrix th{text-align:center}.matrix mark{padding:0 .3em;border-radius:4px}'
            + "@media (max-width:640px){.matrix th,.matrix td{padding:8px 3px!important;font-size:11px!important;white-space:normal!important}.matrix td:first-child{word-break:break-all;min-width:6em}}"
            + ".wrap pre{white-space:pre-wrap;font-size:12px;max-height:22em;overflow:auto}</style></body></html>")


def official_html(direct):
    """今回の差分で新しく出た公式記事を、ページの冒頭に大きめのリンクで並べる。"""
    if not direct:
        return ""
    items = "".join(f'<li><span class="tag">{esc(a["src"])}</span> <a href="{esc(a["link"])}">{esc(a["title"])}</a>'
                    f'<br><small>公開：{esc(a["published"])}{("　" + esc(a["stale"])) if a.get("stale") else ""}</small></li>'
                    for a in direct)
    return f'<div class="callout"><p><b>公式の発表</b></p><ul>{items}</ul></div>'


def timing_html(timing):
    """前回と今回の確認時刻、差分の内訳。誤報かどうかをすぐ判断できるように冒頭に置く。"""
    if not timing:
        return ""
    rows = "".join(f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in timing)
    return f'<div class="table-wrap"><table><tbody>{rows}</tbody></table></div>'


def build_report(now, summary, changes, old, new, regions, test=False, direct=(), timing=()):
    matrix, n_changed_ops = matrix_html(old, new, regions)
    first = (summary.strip().splitlines() or ["変化あり"])[0]
    body = f'''<div class="callout blue context"><p><b>このページについて</b></p>
<p>AgentCore と Bedrock のモデルの新しい動きを定期的に見張っている見張り役が、{jst_label(now)} の確認で前回との違いを見つけたときの詳細です。{"これは仕組みの試験で、控えをわざと古くして起こした差分です。" if test else ""}最初に要約、続いてリージョンごとの現況、最後に差分の原文を置いています。</p></div>
{timing_html(timing)}
{official_html(direct)}
<section id="s1"><span class="eyebrow">01</span><h2>要約</h2>{summary_html(summary)}</section>
<section id="s2"><span class="eyebrow">02</span><h2>リージョン別の現況</h2>
<p class="lead">米国4つと東京・大阪で、いま呼べる AgentCore の操作と Bedrock のモデル数を比べました。</p>
{region_figure(new, regions)}
<p>横棒が短いリージョンほど、まだ届いていない機能が多いことを示します。下の表では、今回の確認で変わったマスに色を付け、変わった操作と地域差のある操作を上に並べています（今回変わった操作は {n_changed_ops} 個）。</p>
{matrix}</section>
<section id="s3"><span class="eyebrow">03</span><h2>差分の原文</h2>{changes_html(changes)}</section>
<footer><p><a href="{SITE_URL}/{INDEX_KEY}">これまでの差分の一覧</a></p></footer>'''
    return page(("[試験] " if test else "") + first[:60], "AWS 新機能の見張り ／ 差分レポート", f"差分 {len(changes)} 件", now, body)


def publish(now, html_text, title):
    """ページと一覧を書き込み、ページの URL を返す。"""
    key = f"{PREFIX}{now:%Y%m%d-%H%M}.html"
    s3.put_object(Bucket=SITE_BUCKET, Key=key, Body=html_text.encode("utf-8"),
                  ContentType="text/html; charset=utf-8", CacheControl="no-store")
    try:
        reports = json.loads(s3.get_object(Bucket=SITE_BUCKET, Key=LIST_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        reports = []
    reports.insert(0, {"key": key, "title": title, "at": jst_label(now)})
    s3.put_object(Bucket=SITE_BUCKET, Key=LIST_KEY, Body=json.dumps(reports, ensure_ascii=False).encode(),
                  ContentType="application/json", CacheControl="no-store")
    rows = "".join(f'<tr><td>{esc(r["at"])}</td><td><a href="{SITE_URL}/{esc(r["key"])}">{esc(r["title"])}</a></td></tr>'
                   for r in reports)
    index = page("AWS 新機能の見張りの差分一覧", "AWS 新機能の見張り ／ 一覧", "新しい順に並んでいます", now,
                 '<div class="callout blue context"><p><b>このページについて</b></p><p>AgentCore と Bedrock のモデルの新しい動きを定期的に見張り、'
                 '差分が出たたびに作った詳細ページの一覧です。</p></div>'
                 f'<section><h2>差分の一覧</h2><div class="table-wrap"><table><thead><tr><th>確認時刻</th><th>要約</th></tr></thead><tbody>{rows}</tbody></table></div></section>')
    s3.put_object(Bucket=SITE_BUCKET, Key=INDEX_KEY, Body=index.encode("utf-8"),
                  ContentType="text/html; charset=utf-8", CacheControl="no-store")
    return f"{SITE_URL}/{key}"
