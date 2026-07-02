# -*- coding: utf-8 -*-
# 国家中小学智慧教育平台 资源下载工具 - Web 版
# 复用主程序的解析/下载逻辑，提供浏览器端批量下载能力：
#   - 设置 Access Token
#   - 输入多个课本页面网址（每行一个）
#   - 批量下载，实时进度，可选写入 PDF 书签目录

import os
import re
import uuid
import threading

import requests
from flask import (
    Flask, request, jsonify, send_from_directory, render_template_string, abort
)

try:
    from pypdf import PdfReader, PdfWriter
except Exception:  # 未安装 pypdf 时仍可下载，只是无法写书签
    PdfReader = PdfWriter = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

app = Flask(__name__)

# 内存中的任务表：job_id -> { "files": [ 文件状态字典, ... ] }
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


def build_headers(token: str | None) -> dict:
    return {"X-ND-AUTH": f'MAC id="{token or "0"}",nonce="0",mac="0"'}


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name or "").strip()
    return name or "download"


def _resolve_source_url(item: dict, token: str | None) -> str | None:
    """从单个 ti_item 中解析出可下载的直链。"""
    resource_url = item.get("ti_storage")
    if resource_url:
        base = "https://r1-ndr-private.ykt.cbern.com.cn" if token else "https://c1.ykt.cbern.com.cn"
        return resource_url.replace("cs_path:${ref-path}", base)
    resource_url = next((u for u in item.get("ti_storages", []) if u), None)
    if resource_url and not token:
        resource_url = re.sub(
            r"^https?://(?:.+).ykt.cbern.com.cn/(.+)$",
            r"https://c1.ykt.cbern.com.cn/\1",
            resource_url,
        )
    return resource_url


def parse(session: requests.Session, url: str, token: str | None, want_bookmarks: bool):
    """解析页面 URL，返回 (资源直链, 标题, 章节列表)。

    解析失败时抛出带明确原因的 ValueError，便于前端展示真实错误。
    """
    qs = dict(
        q.split("=", 1)
        for q in url.split("?", 1)[-1].split("&")
        if "=" in q
    )
    content_id = qs.get("contentId")
    content_type = qs.get("contentType", "assets_document")
    if not content_id:
        raise ValueError("网址中未找到 contentId 参数，请确认是课本“预览页面网址”")

    if re.search(r"^https?://([^/]+)/syncClassroom/basicWork/detail", url):
        api = f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrs/special_edu/resources/details/{content_id}.json"
    elif content_type == "thematic_course":
        api = f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrs/special_edu/resources/details/{content_id}.json"
    else:
        api = f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrv2/resources/tch_material/details/{content_id}.json"

    try:
        resp = session.get(api, timeout=30)
    except requests.RequestException as e:
        raise ValueError(f"请求详情接口失败：{e}") from e
    if not resp.ok:
        raise ValueError(f"详情接口返回 HTTP {resp.status_code}（资源可能不存在或已下架）")
    try:
        data = resp.json()
    except ValueError as e:
        raise ValueError("详情接口返回的内容不是有效 JSON") from e

    title = data.get("title") or "download"

    resource_url = None
    for item in data.get("ti_items", []) or []:
        if item.get("ti_is_source_file"):
            resource_url = _resolve_source_url(item, token)
            if resource_url:
                break

    # 兜底：专题课程需要再取资源列表
    if not resource_url and content_type == "thematic_course":
        try:
            list_resp = session.get(
                f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrs/special_edu/thematic_course/{content_id}/resources/list.json",
                timeout=30,
            )
            for resource in list_resp.json():
                if resource.get("resource_type_code") == "assets_document":
                    for item in resource.get("ti_items", []) or []:
                        if item.get("ti_is_source_file"):
                            resource_url = _resolve_source_url(item, token)
                            if resource_url:
                                break
                if resource_url:
                    break
        except Exception:
            pass

    if not resource_url:
        raise ValueError("未找到可下载的源文件（该资源可能不是可下载的 PDF 课本）")

    chapters: list[dict] = []
    if want_bookmarks and PdfWriter is not None:
        chapters = build_chapters(session, data, token)

    return resource_url, title, chapters


def build_chapters(session: requests.Session, data: dict, token: str | None) -> list[dict]:
    """通过 ebook_mapping + tree 接口拼装章节目录（移植自主程序）。"""
    try:
        mapping_url = None
        for item in data.get("ti_items", []):
            if item.get("ti_file_flag") == "ebook_mapping":
                mapping_url = item.get("ti_storage")
                if mapping_url:
                    mapping_url = mapping_url.replace(
                        "cs_path:${ref-path}", "https://r1-ndr-private.ykt.cbern.com.cn"
                    )
                else:
                    mapping_url = next((u for u in item.get("ti_storages", []) if u), None)
                break
        if not mapping_url:
            return []

        map_data = session.get(mapping_url).json()
        ebook_id = map_data.get("ebook_id")
        page_map = [
            {"node_id": m["node_id"], "page_number": m.get("page_number", 1)}
            for m in map_data.get("mappings", [])
        ]

        chapters: list[dict] = []
        if ebook_id:
            headers = build_headers(token)
            tree_data = session.get(
                f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrv2/national_lesson/trees/{ebook_id}.json",
                headers=headers,
            ).json()

            def process(nodes: list[dict]) -> list[dict]:
                result = []
                for node in nodes:
                    page_num = next(
                        (m["page_number"] for m in page_map if m["node_id"] == node["id"]),
                        None,
                    )
                    ci = {"title": node["title"], "page_index": page_num}
                    if node.get("child_nodes"):
                        ci["children"] = process(node["child_nodes"])
                    result.append(ci)
                return result

            if isinstance(tree_data, list):
                chapters = process(tree_data)
            elif isinstance(tree_data, dict) and tree_data.get("child_nodes"):
                chapters = process(tree_data["child_nodes"])

        if not chapters and page_map:
            page_map.sort(key=lambda x: x["page_number"])
            for i, m in enumerate(page_map):
                chapters.append({"title": f"第 {i+1} 节 (P{m['page_number']})", "page_index": m["page_number"]})
        return chapters
    except Exception:
        return []


def add_bookmarks(pdf_path: str, chapters: list[dict]) -> None:
    if not chapters or PdfWriter is None:
        return
    try:
        reader = PdfReader(pdf_path)
        writer = PdfWriter()
        writer.append_pages_from_reader(reader)

        def walk(items: list[dict], parent=None):
            for ch in items:
                idx = ch.get("page_index")
                if idx is None:
                    continue
                try:
                    page = int(idx) - 1
                except (ValueError, TypeError):
                    continue
                if page < 0 or page >= len(writer.pages):
                    continue
                node = writer.add_outline_item(ch.get("title", "章节"), page, parent=parent)
                if ch.get("children"):
                    walk(ch["children"], node)

        walk(chapters)
        with open(pdf_path, "wb") as f:
            writer.write(f)
    except Exception:
        pass


def worker(job_id: str, urls: list[str], token: str | None, want_bookmarks: bool) -> None:
    session = requests.Session()
    session.proxies = {}
    headers = build_headers(token)
    files = jobs[job_id]["files"]

    for f in files:
        url = f["url"]
        try:
            try:
                link, title, chapters = parse(session, url, token, want_bookmarks)
            except Exception as e:
                hint = "" if token else "（当前未设置 Access Token，若多次失败请设置后重试）"
                f["status"] = "error"
                f["error"] = f"解析失败：{e}{hint}"
                continue

            f["title"] = title
            filename = sanitize_filename(title) + ".pdf"
            # 避免同名覆盖
            candidate, n = filename, 1
            while any(o is not f and o.get("filename") == candidate for o in files) or (
                os.path.exists(os.path.join(DOWNLOAD_DIR, candidate)) and f.get("filename") != candidate
            ):
                candidate = f"{sanitize_filename(title)} ({n}).pdf"
                n += 1
            filename = candidate
            f["filename"] = filename
            save_path = os.path.join(DOWNLOAD_DIR, filename)

            f["status"] = "downloading"
            with session.get(link, headers=headers, stream=True) as r:
                if not r.ok:
                    f["status"] = "error"
                    extra = "，Access Token 可能已过期或无效" if r.status_code in (401, 403) else ""
                    f["error"] = f"服务器返回 HTTP {r.status_code}{extra}"
                    continue
                f["total"] = int(r.headers.get("Content-Length", 0))
                tmp_path = save_path + ".tmp"
                with open(tmp_path, "wb") as fp:
                    for chunk in r.iter_content(chunk_size=262144):
                        fp.write(chunk)
                        f["downloaded"] += len(chunk)
                if f["total"]:
                    f["downloaded"] = f["total"]

                if want_bookmarks and chapters:
                    f["status"] = "bookmarking"
                    add_bookmarks(tmp_path, chapters)

                os.replace(tmp_path, save_path)
            f["status"] = "done"
        except Exception as e:
            f["status"] = "error"
            f["error"] = str(e)

    jobs[job_id]["finished"] = True


@app.post("/api/start")
def api_start():
    payload = request.get_json(force=True, silent=True) or {}
    token = (payload.get("token") or "").strip() or None
    want_bookmarks = bool(payload.get("bookmarks", False))
    raw_urls = payload.get("urls", "")

    if isinstance(raw_urls, str):
        lines = [ln.strip() for ln in raw_urls.splitlines()]
    else:
        lines = [str(u).strip() for u in raw_urls]

    # 去重且保持顺序
    seen = set()
    urls = []
    for ln in lines:
        if ln and ln not in seen:
            seen.add(ln)
            urls.append(ln)

    if not urls:
        return jsonify({"error": "请至少输入一个有效的网址"}), 400

    job_id = uuid.uuid4().hex
    with jobs_lock:
        jobs[job_id] = {
            "finished": False,
            "files": [
                {
                    "url": u,
                    "title": None,
                    "filename": None,
                    "total": 0,
                    "downloaded": 0,
                    "status": "queued",
                    "error": None,
                }
                for u in urls
            ],
        }

    t = threading.Thread(target=worker, args=(job_id, urls, token, want_bookmarks), daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "count": len(urls)})


@app.get("/api/status/<job_id>")
def api_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify(job)


@app.get("/download/<path:filename>")
def download_file(filename: str):
    safe = os.path.basename(filename)
    if not os.path.exists(os.path.join(DOWNLOAD_DIR, safe)):
        abort(404)
    return send_from_directory(DOWNLOAD_DIR, safe, as_attachment=True)


@app.get("/")
def index():
    return render_template_string(PAGE_HTML)


PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>电子课本批量下载工具 · Web 版</title>
<style>
  :root { --accent:#0969da; --bg:#f6f8fa; --card:#fff; --border:#d0d7de; --muted:#656d76;
          --green:#1a7f37; --red:#cf222e; --orange:#9a6700; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
         background:var(--bg); color:#1f2328; line-height:1.6; }
  .wrap { max-width:900px; margin:0 auto; padding:28px 20px 60px; }
  header { background:linear-gradient(135deg,#0969da,#218bff); color:#fff; border-radius:16px;
           padding:26px 28px; margin-bottom:22px; box-shadow:0 8px 24px rgba(27,31,36,.12); }
  header h1 { margin:0 0 6px; font-size:23px; }
  header p { margin:0; opacity:.92; font-size:14px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px 22px;
          margin-bottom:18px; box-shadow:0 1px 3px rgba(27,31,36,.06); }
  label { display:block; font-weight:600; margin-bottom:6px; font-size:14px; }
  .hint { color:var(--muted); font-size:12.5px; font-weight:400; }
  input[type=password], input[type=text], textarea {
    width:100%; border:1px solid var(--border); border-radius:8px; padding:10px 12px;
    font-size:14px; font-family:inherit; resize:vertical; }
  textarea { min-height:130px; line-height:1.5; }
  .pwd { position:relative; }
  .pwd input { padding-right:44px; }
  .eye { position:absolute; top:50%; right:6px; transform:translateY(-50%);
         width:34px; height:34px; padding:0; display:flex; align-items:center; justify-content:center;
         background:transparent; border:none; border-radius:6px; color:var(--muted); cursor:pointer; }
  .eye:hover { background:#eef1f4; color:var(--accent); }
  .row { display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin-top:14px; }
  .checkbox { display:flex; align-items:center; gap:6px; font-size:14px; }
  button { background:var(--accent); color:#fff; border:none; border-radius:8px; padding:10px 22px;
           font-size:15px; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.55; cursor:not-allowed; }
  button.ghost { background:#fff; color:var(--accent); border:1px solid var(--accent); }
  .field + .field { margin-top:16px; }
  .results { display:none; }
  .file { border:1px solid var(--border); border-radius:10px; padding:12px 14px; margin-bottom:10px; }
  .file .top { display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }
  .file .name { font-weight:600; font-size:14px; word-break:break-all; }
  .file .url { color:var(--muted); font-size:12px; word-break:break-all; margin-top:2px; }
  .file .st { font-size:12.5px; white-space:nowrap; padding:2px 10px; border-radius:20px; }
  .st.queued { background:#eef1f4; color:var(--muted); }
  .st.downloading,.st.bookmarking { background:#ddf4ff; color:var(--accent); }
  .st.done { background:#dafbe1; color:var(--green); }
  .st.error { background:#ffebe9; color:var(--red); }
  .bar { height:8px; background:#eef1f4; border-radius:6px; overflow:hidden; margin-top:10px; }
  .bar > i { display:block; height:100%; width:0; background:var(--accent); transition:width .3s; }
  .meta { display:flex; justify-content:space-between; font-size:12px; color:var(--muted); margin-top:6px; }
  .file a.dl { color:var(--accent); font-size:13px; font-weight:600; text-decoration:none; }
  .err { color:var(--red); font-size:12.5px; margin-top:6px; }
  .summary { font-size:14px; margin:6px 0 14px; }
  details { margin-top:10px; font-size:13px; color:var(--muted); }
  code { background:#f6f8fa; border:1px solid var(--border); border-radius:4px; padding:1px 5px; font-size:12px; }
  .codebox { position:relative; }
  .codebox pre { background:#0d1117; color:#e6edf3; border-radius:8px; padding:14px 16px; margin:0;
                 overflow-x:auto; font-family:"SF Mono",Consolas,"Roboto Mono",monospace; font-size:12.5px; line-height:1.55; }
  .copybtn { position:absolute; top:8px; right:8px; padding:4px 12px; font-size:12px; font-weight:600;
             background:rgba(255,255,255,.14); color:#fff; border:1px solid rgba(255,255,255,.3); border-radius:6px; cursor:pointer; }
  .copybtn:hover { background:rgba(255,255,255,.24); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>电子课本批量下载工具</h1>
    <p>国家中小学智慧教育平台 · 设置 Token → 粘贴多个网址 → 一键批量下载</p>
  </header>

  <div class="card">
    <div class="field">
      <label>Access Token <span class="hint">（可选，但更可靠；一般 7 天过期）</span></label>
      <div class="pwd">
        <input id="token" type="password" placeholder="粘贴从浏览器控制台获取的 Access Token（留空则走公开兜底节点）">
        <button type="button" id="toggleToken" class="eye" onclick="toggleToken()" title="显示/隐藏 Access Token" aria-label="显示/隐藏 Access Token">
          <svg id="eyeIcon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"></path>
            <circle cx="12" cy="12" r="3"></circle>
          </svg>
        </button>
      </div>
    </div>
    <div class="field">
      <label>课本页面网址 <span class="hint">（每行一个，支持批量）</span></label>
      <textarea id="urls" placeholder="https://basic.smartedu.cn/tchMaterial/detail?contentType=assets_document&contentId=..."></textarea>
    </div>
    <div class="row">
      <label class="checkbox"><input id="bookmarks" type="checkbox" checked> 添加 PDF 书签目录</label>
      <div style="flex:1"></div>
      <button id="startBtn" onclick="start()">开始下载</button>
    </div>
    <details>
      <summary>如何获取 Access Token？</summary>
      <ol style="margin:8px 0 8px; padding-left:20px;">
        <li>登录 <a href="https://auth.smartedu.cn/uias/login" target="_blank">智慧教育平台</a>。</li>
        <li>按 <b>F12</b> 打开开发者工具 → 切到 <b>控制台 (Console)</b>。</li>
        <li>点下方“复制脚本”，粘贴到控制台后回车，复制输出的 Access Token 填到上面。</li>
      </ol>
      <div class="codebox">
        <button type="button" class="copybtn" onclick="copyScript()">复制脚本</button>
        <pre id="tokenScript">(function () {
  const authKey = Object.keys(localStorage).find((key) =>
    key.startsWith("ND_UC_AUTH"),
  );
  if (!authKey) {
    console.error("未找到 Access Token，请确保已登录！");
    return;
  }
  const tokenData = JSON.parse(localStorage.getItem(authKey));
  const accessToken = JSON.parse(tokenData.value).access_token;
  console.log(
    "%cAccess Token:",
    "color: green; font-weight: bold",
    accessToken,
  );
})();</pre>
      </div>
      <div class="hint" style="margin-top:6px;">提示：若粘贴时浏览器提示风险，请先输入“允许粘贴”再粘贴。</div>
    </details>
  </div>

  <div class="card results" id="results">
    <div class="summary" id="summary"></div>
    <div id="fileList"></div>
    <div class="row">
      <button class="ghost" id="againBtn" onclick="reset()" style="display:none">下载其它</button>
    </div>
  </div>
</div>

<script>
let pollTimer = null;

function fmt(bytes){
  if(!bytes) return "0 B";
  const u=["B","KB","MB","GB"]; let i=0, n=bytes;
  while(n>=1024 && i<u.length-1){ n/=1024; i++; }
  return n.toFixed(1)+" "+u[i];
}

const STATUS_TEXT = { queued:"等待中", downloading:"下载中", bookmarking:"写书签", done:"完成", error:"失败" };

async function start(){
  const token = document.getElementById("token").value;
  const urls = document.getElementById("urls").value;
  const bookmarks = document.getElementById("bookmarks").checked;
  if(!urls.trim()){ alert("请至少输入一个网址"); return; }

  const btn = document.getElementById("startBtn");
  btn.disabled = true; btn.textContent = "正在启动…";

  try{
    const res = await fetch("/api/start", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({ token, urls, bookmarks })
    });
    const data = await res.json();
    if(!res.ok){ alert(data.error || "启动失败"); btn.disabled=false; btn.textContent="开始下载"; return; }
    document.getElementById("results").style.display = "block";
    document.getElementById("againBtn").style.display = "none";
    poll(data.job_id);
  }catch(e){
    alert("请求失败：" + e.message);
    btn.disabled = false; btn.textContent = "开始下载";
  }
}

function poll(jobId){
  const tick = async () => {
    try{
      const res = await fetch("/api/status/" + jobId);
      const job = await res.json();
      render(job);
      if(job.finished){
        clearTimeout(pollTimer);
        const btn = document.getElementById("startBtn");
        btn.disabled = false; btn.textContent = "开始下载";
        document.getElementById("againBtn").style.display = "inline-block";
        return;
      }
    }catch(e){ /* 忽略单次失败，继续轮询 */ }
    pollTimer = setTimeout(tick, 600);
  };
  tick();
}

function render(job){
  const files = job.files || [];
  let done=0, err=0;
  const html = files.map(f => {
    if(f.status==="done") done++;
    if(f.status==="error") err++;
    const pct = f.total ? Math.min(100, (f.downloaded/f.total*100)) : (f.status==="done"?100:0);
    const name = f.title || f.url;
    const dl = f.status==="done" && f.filename
      ? `<a class="dl" href="/download/${encodeURIComponent(f.filename)}">下载 PDF ↓</a>` : "";
    const meta = f.total
      ? `<div class="meta"><span>${fmt(f.downloaded)} / ${fmt(f.total)}</span><span>${pct.toFixed(1)}%</span></div>` : "";
    const errLine = f.error ? `<div class="err">⚠ ${f.error}</div>` : "";
    return `<div class="file">
      <div class="top">
        <div>
          <div class="name">${escapeHtml(name)}</div>
          <div class="url">${escapeHtml(f.url)}</div>
        </div>
        <span class="st ${f.status}">${STATUS_TEXT[f.status]||f.status}</span>
      </div>
      <div class="bar"><i style="width:${pct}%"></i></div>
      ${meta}
      <div class="row" style="margin-top:8px">${dl}</div>
      ${errLine}
    </div>`;
  }).join("");
  document.getElementById("fileList").innerHTML = html;
  const total = files.length;
  document.getElementById("summary").textContent =
    `共 ${total} 个 · 完成 ${done} · 失败 ${err} · 进行中 ${total-done-err}`;
}

function escapeHtml(s){
  return (s||"").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function reset(){
  document.getElementById("results").style.display = "none";
  document.getElementById("fileList").innerHTML = "";
  document.getElementById("urls").value = "";
}

function toggleToken(){
  const input = document.getElementById("token");
  const icon = document.getElementById("eyeIcon");
  const show = input.type === "password";
  input.type = show ? "text" : "password";
  icon.innerHTML = show
    ? '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"></path><line x1="1" y1="1" x2="23" y2="23"></line>'
    : '<path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"></path><circle cx="12" cy="12" r="3"></circle>';
}

function copyScript(){
  const text = document.getElementById("tokenScript").textContent;
  const btn = event.target;
  const done = () => { btn.textContent = "已复制 ✓"; setTimeout(() => btn.textContent = "复制脚本", 1500); };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else { fallback(); }
  function fallback(){
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch(e){ alert("复制失败，请手动选择复制"); }
    document.body.removeChild(ta);
  }
}
</script>
</body>
</html>"""


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    print(f"电子课本批量下载工具已启动： http://127.0.0.1:{port}")
    print(f"下载文件保存目录： {DOWNLOAD_DIR}")
    app.run(host="127.0.0.1", port=port, threaded=True)
