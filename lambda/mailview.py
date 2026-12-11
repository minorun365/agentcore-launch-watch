"""差分メールの見た目。以前のテキスト中心のメールを土台に、変化と公式の発表だけを罫線の細い表にする。

Gmail は <style> や外部 CSS を当てにできないので、インラインの style だけで組む。色付きの帯・ラベル・カードは使わない。
情報量はここで絞る（要約の全文・リージョン別の表・差分の原文は詳細ページに任せる）。
- 箇条書きは各項目の最初の1文だけ。「推測：」と「差分に〜はありません」のような中身の無い項目は載せない
- 「新機能の兆し」「新しいモデル」を主役にし、「リージョン別の状況」「その他の更新」は少しだけ
- 公式の発表は、要約が選んだ記事と今回の新着記事を1つの一覧にまとめる（以前は2回出ていた）
"""

import html
import re

esc = html.escape

# 要約の見出し → (表の左列に出す名前, 未使用, 載せる最大数)。並びがメールでの順番
SECTIONS = {
    "features": ("新機能", "", 3),
    "models": ("モデル", "", 3),
    "regions": ("リージョン", "", 2),
    "other": ("その他", "", 2),
}
HEADINGS = {"新機能の兆し": "features", "新しいモデル": "models", "リージョン別の状況": "regions",
            "その他の更新": "other", "公式の発表": "official"}
MAX_TOTAL = 6      # 箇条書きの総数の上限
MAX_OFFICIAL = 3   # 公式の発表の上限


def sentences(text):
    return [s for s in re.split(r"(?<=。)", text.strip()) if s.strip()]


def is_empty_item(text):
    """「差分に新しいモデルの追加はありません」のような、何も起きていないことを言うだけの項目。"""
    first = sentences(text)[0] if sentences(text) else text
    first = re.sub(r"[（(][^（）()]*[）)]。?$", "", first.strip()).strip()
    return bool(re.search(r"差分", first) and re.search(r"(ありません|読み取れません|わかりません|見当たりません)。?$", first))


def first_sentence(text):
    text = re.sub(r"推測：.*$", "", text).strip()
    ss = sentences(text)
    return (ss[0] if ss else text).strip()


def heading_key(line):
    base = re.sub(r"（.*?）$|\(.*?\)$", "", line).strip()
    for name, key in HEADINGS.items():
        if base.startswith(name) and len(base) <= len(name) + 6:
            return key
    return None


def parse(summary):
    """Claude の要約を、見出し・リード文・節ごとの箇条書き・公式の発表に分ける。"""
    lines = [x.strip() for x in summary.strip().splitlines() if x.strip()] or ["変化あり"]
    out = {"headline": lines[0], "lead": [], "official": [], **{k: [] for k in SECTIONS}}
    cur = None
    for line in lines[1:]:
        key = None if line.startswith(("・", "- ", "• ")) else heading_key(line)
        if key:
            cur = key
            continue
        is_item = line.startswith(("・", "- ", "• "))
        body = line.lstrip("・-• ").strip()
        if cur is None:
            out["lead"].append(body)
        elif cur == "official":
            if re.match(r"https?://", body) and out["official"]:
                out["official"][-1].setdefault("link", body.split()[0])
            elif is_item:
                m = re.match(r"^(.*?)(?:（([^（）]+)）)?\s*／\s*(.+)$", body)
                if m:
                    out["official"].append({"title": m.group(1).strip(), "ja": (m.group(2) or "").strip(), "date": m.group(3).strip()})
                else:
                    out["official"].append({"title": body, "ja": "", "date": ""})
        elif is_item:
            out[cur].append(body)
        else:
            out[cur].append(body)
    return out


def source_of(link):
    if "/whats-new/" in link:
        return "What's New"
    if "/blogs/machine-learning/" in link:
        return "ML Blog"
    if "/blogs/aws/" in link:
        return "News Blog"
    return "AWS"


SOURCE_RANK = {"What's New": 0, "News Blog": 1, "ML Blog": 2}


def official_items(parsed, direct):
    """要約が選んだ記事（関係の深い順）と、今回の差分で新しく出た記事を1つの一覧にする。
    新機能の公式発表にあたる What's New を先に、事例の多い ML Blog を後に並べる。"""
    by_link = {a["link"]: a for a in direct}
    items, seen = [], set()
    for o in parsed["official"]:
        link = o.get("link")
        if not link or link in seen:
            continue
        seen.add(link)
        a = by_link.get(link)
        items.append({"text": o["ja"] or o["title"], "link": link, "src": a["src"] if a else source_of(link),
                      "date": o["date"] or (a or {}).get("published", ""), "new": bool(a), "stale": (a or {}).get("stale", "")})
    for a in direct:  # 要約が拾わなかった新着も落とさない
        if a["link"] not in seen:
            seen.add(a["link"])
            items.append({"text": a["title"], "link": a["link"], "src": a["src"], "date": a["published"],
                          "new": True, "stale": a.get("stale", "")})
    return sorted(items, key=lambda it: SOURCE_RANK.get(it["src"], 3))


def digest(summary, direct):
    """メールに載せる中身を選ぶ。テキスト版と HTML 版で同じものを使う。"""
    p = parse(summary)
    lead_ss = [s for x in p["lead"] for s in sentences(x)]
    warn_ss = [s for s in lead_ss if re.search(r"誤報|24時間を超え", s)]
    rest = [s for s in lead_ss if s not in warn_ss]
    lead = "".join(rest[:2]) if len("".join(rest[:2])) <= 110 else "".join(rest[:1])
    warn = ["公開から24時間を超えた記事が新着に出ています。誤報の可能性があります。"] if warn_ss or any(a.get("stale") for a in direct) else []
    sections, hidden, total = [], 0, 0
    for key, (label, color, limit) in SECTIONS.items():
        items = [first_sentence(x) for x in p[key] if not x.startswith("推測") and not is_empty_item(x)]
        items = [x for x in items if x]
        if direct or p["official"]:  # 記事の新着を言うだけの項目は、公式の発表の表と重なるので外す
            items = [x for x in items if "の新着" not in x]
        room = max(0, min(limit, MAX_TOTAL - total))
        if key == "other" and total >= 4:  # 主役の節で十分に埋まっていれば、その他は詳細ページだけにする
            room = 0
        shown = items[:room]
        hidden += len(items) - len(shown)
        total += len(shown)
        if shown:
            sections.append((label, color, shown))
    officials = official_items(p, direct)
    return {"headline": p["headline"], "lead": lead, "warn": warn, "sections": sections, "hidden": hidden,
            "official": officials[:MAX_OFFICIAL], "official_more": max(0, len(officials) - MAX_OFFICIAL)}


def timing_line(timing):
    t = dict(timing)
    parts = [t.get("比べた確認", ""), t.get("差分の内訳", "")]
    return " ・ ".join(x for x in parts if x)


def checked_at(timing):
    """「比べた確認」の今回の時刻（例 12/11（金）02:48 JST）。"""
    v = dict(timing).get("比べた確認", "")
    return v.split("→")[-1].strip() if "→" in v else ""


# ---- HTML ----
# 見た目は以前のテキスト中心のメールのまま（白地・黒文字・装飾なし）にし、変化と公式の発表だけを罫線の細い表にする。

CELL = "border:1px solid #dddddd;padding:6px 8px;vertical-align:top;text-align:left"
LABEL = CELL + ";background:#f5f5f5;font-weight:bold;white-space:nowrap"


def _table(rows):
    return ('<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;max-width:640px;'
            f'font-size:14px;line-height:1.6;margin:6px 0 0">{"".join(rows)}</table>')


def _wrap(inner):
    return ('<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"></head><body>'
            f"<div style=\"font-family:sans-serif;font-size:14px;line-height:1.6;color:#222222\">{inner}</div></body></html>")


def render(summary, direct, timing, url, changes, test, lead_text, no_page="詳細ページの作成に失敗したため"):
    """差分メールの (テキスト, HTML) を返す。lead_text は冒頭の決まり文句（X で共有するときの見出し）。"""
    d = digest(summary, direct)

    # テキスト版
    t = [("[試験] " if test else "") + lead_text, "", d["headline"]]
    if d["lead"]:
        t += [d["lead"]]
    for w in d["warn"]:
        t += [f"※ {w}"]
    if d["sections"]:
        t += [""] + [f"・{label}：{x}" for label, _, items in d["sections"] for x in items]
    if d["official"]:
        t += ["", "公式の発表"]
        for a in d["official"]:
            t += [f"・{a['text']}（{a['src']}・{a['date']}）", f"  {a['link']}"]
    t += ["", "----"] + [f"{k}：{v}" for k, v in timing]
    t += [f"詳細ページ：{url}"] if url else [f"（{no_page}、差分の原文を下に付けます）", "", "\n".join(changes)[:20000]]
    text = "\n".join(t) + "\n"

    # HTML 版
    h = [f"<p style=\"margin:0 0 10px;font-weight:bold;font-size:15px\">🔍 {esc(('[試験] ' if test else '') + lead_text)}</p>",
         f"<p style=\"margin:0 0 4px;font-weight:bold;font-size:16px\">{esc(d['headline'])}</p>"]
    if d["lead"]:
        h.append(f"<p style=\"margin:0\">{esc(d['lead'])}</p>")
    for w in d["warn"]:
        h.append(f"<p style=\"margin:6px 0 0;color:#b45309\">※ {esc(w)}</p>")
    if d["sections"]:
        rows = []
        for label, _, items in d["sections"]:
            for i, x in enumerate(items):
                head = f'<td rowspan="{len(items)}" style="{LABEL}">{esc(label)}</td>' if i == 0 else ""
                rows.append(f'<tr>{head}<td style="{CELL}">{esc(x)}</td></tr>')
        h.append(f"<div style=\"margin-top:14px\">{_table(rows)}</div>")
    if d["official"]:
        rows = [f'<tr><td style="{CELL}"><a href="{esc(a["link"])}">{esc(a["text"])}</a>'
                f'<br><span style="font-size:12px;color:#666666">{esc(a["src"])}・{esc(a["date"])}{"（新着）" if a["new"] else ""}</span></td></tr>'
                for a in d["official"]]
        h.append(f"<p style=\"margin:16px 0 0;font-weight:bold\">公式の発表</p>{_table(rows)}")
    more = []
    if d["hidden"]:
        more.append(f"ほか {d['hidden']} 項目")
    if d["official_more"]:
        more.append(f"記事 {d['official_more']} 本")
    meta = "<br>".join(f"{esc(k)}：{esc(v)}" for k, v in timing)
    if url:
        link = f"<a href=\"{esc(url)}\">📊 詳細ページを開く（リージョン別の表と差分の原文{'・' + '、'.join(more) if more else ''}）</a>"
    else:
        link = (f"{esc(no_page)}、差分の原文を下に付けます。<br>"
                + esc("\n".join(changes)[:20000]).replace("\n", "<br>"))
    h.append("<hr style=\"border:none;border-top:1px solid #dddddd;margin:16px 0 8px\">"
             f"<p style=\"margin:0;font-size:12px;color:#666666\">{meta}<br>{link}</p>")
    return text, _wrap("".join(h))


def simple(title, body_text):
    """見張りの開始・取得失敗の知らせなど、短いお知らせ用の HTML。"""
    body = esc(body_text).replace("\n", "<br>")
    return _wrap(f"<p style=\"margin:0 0 6px;font-weight:bold;font-size:16px\">{esc(title)}</p><p style=\"margin:0\">{body}</p>")
