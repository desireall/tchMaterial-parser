# download_cli.py —— 放在项目根目录，用法：python download_cli.py "<页面URL>" [输出目录]
import sys, os, re, requests

ACCESS_TOKEN = os.environ.get("SMARTEDU_TOKEN")  # 可选：export SMARTEDU_TOKEN=xxx
session = requests.Session()
session.proxies = {}
headers = {"X-ND-AUTH": f'MAC id="{ACCESS_TOKEN or "0"}",nonce="0",mac="0"'}

def parse(url):
    # 1) 从 URL 中取 contentId / contentType
    qs = dict(q.split("=", 1) for q in url.split("?", 1)[-1].split("&") if "=" in q)
    content_id = qs.get("contentId")
    content_type = qs.get("contentType", "assets_document")
    if not content_id:
        return None, None

    # 2) 选择详情接口
    if content_type == "thematic_course":
        api = f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrs/special_edu/resources/details/{content_id}.json"
    else:
        api = f"https://s-file-1.ykt.cbern.com.cn/zxx/ndrv2/resources/tch_material/details/{content_id}.json"
    data = session.get(api).json()
    title = data.get("title") or "download"

    # 3) 取源文件直链
    resource_url = None
    for item in data.get("ti_items", []):
        if item.get("ti_is_source_file"):
            resource_url = item.get("ti_storage")
            if resource_url:
                base = "https://r1-ndr-private.ykt.cbern.com.cn" if ACCESS_TOKEN else "https://c1.ykt.cbern.com.cn"
                resource_url = resource_url.replace("cs_path:${ref-path}", base)
            else:
                resource_url = next((u for u in item.get("ti_storages", []) if u), None)
                if resource_url and not ACCESS_TOKEN:
                    resource_url = re.sub(r"^https?://(?:.+).ykt.cbern.com.cn/(.+)$",
                                          r"https://c1.ykt.cbern.com.cn/\1", resource_url)
            break
    return resource_url, title

def download(resource_url, save_path):
    with session.get(resource_url, headers=headers, stream=True) as r:
        r.raise_for_status()
        with open(save_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=262144):
                f.write(chunk)

if __name__ == "__main__":
    url = sys.argv[1]
    out_dir = sys.argv[2] if len(sys.argv) > 2 else "."
    link, title = parse(url)
    if not link:
        print("解析失败：请检查 URL 或 Token"); sys.exit(1)
    path = os.path.join(out_dir, f"{title}.pdf")
    print(f"下载：{title}\n直链：{link}")
    download(link, path)
    print(f"完成：{path}")