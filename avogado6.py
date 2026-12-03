# -*- coding: utf-8 -*-
"""
下载 avogado6 网站上的图片，并用网站上的原始名称（作品名）命名文件。

用法：直接运行  python avogado6.py

说明：
1. 旧版脚本把图片地址拼成了 static.wixstatic.com（Wix 时代的域名），
   网站早已迁移到 WordPress，那个域名现在返回 403，所以旧脚本下不动图。
2. 现在的图片地址形如：
   https://www.avogado6.com/wp-content/uploads/sites/20168/2026/03/なんか調子悪い_2.avif
   但服务器把日文文件名存成了「UTF-8 字节被当成 Shift_JIS」的乱码，
   所以网页里看到的是 縺ｪ繧薙°隱ｿ蟄先が縺Ю2.avif，
   脚本会自动把它还原成 なんか調子悪い_2.avif（见 restore_name）。
3. 有的图片服务器文件名就是 1.avif / 6.avif 这种纯数字（没有意义），
   这时改用页面上的 title（作品名），例如 なんか調子悪い.avif。
4. 网站用的是 avif 格式，很多看图软件/手机相册打不开。
   脚本默认下载后转成 png 保存（OUT_FORMAT = "png"，无损、保留透明通道），
   png 体积会比 avif 大不少，介意体积可以改成 "jpg"。
"""

import os
import re
import ssl
import html
import sys
import time
import shutil
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- 配置区 ---

# 默认年份（运行时直接回车时用这个），对应 https://www.avogado6.com/diary{年份}
# 平时不用改这里，运行脚本时会提示你输入年份。
YEARS = range(2019, 2025)

# 网站现有的年份范围
MIN_YEAR = 2017
MAX_YEAR = 2026

# 保存根目录，每年一个子文件夹（2025 -> avogado6_named/2025/）
SAVE_ROOT = "avogado6_named"

# 文件名来源：
#   "title" -> 页面上的作品名（推荐，纯数字文件名也能拿到有意义的名字）
#   "url"   -> 网站上的原始文件名（还原乱码后），纯数字的仍然是 1、6、7 这种
NAME_FROM = "title"

# 是否在文件名前加上页面里的月份，如 2025.12_なんか調子悪い.avif（方便按时间排序）
PREFIX_DATE = False

# 输出格式：
#   "png"      -> 转成 png（无损，保留透明通道，推荐）
#   "jpg"      -> 转成 jpg（体积小，但会有一次有损压缩，透明区域垫白底）
#   "original" -> 保留网站原始格式（avif，很多软件打不开）
OUT_FORMAT = "png"

PNG_COMPRESS_LEVEL = 6    # 0~9，越大压得越小但越慢；6 是速度和体积的平衡点
JPG_QUALITY = 95          # 仅 OUT_FORMAT = "jpg" 时有效
JPG_SUBSAMPLING = 0       # 0 = 不做色度抽样，边缘最干净（画稿类建议 0）
KEEP_SOURCE = False       # True 则同时保留网站原始文件（avif）

# 已存在同名文件时跳过（断点续传）。改成 False 则覆盖重下
SKIP_EXISTING = True

# 调试用：只下前 N 张，0 表示不限
MAX_IMAGES = 0

# 下载间隔（秒），对网站友好一点
DELAY = 0.2

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "ja,en;q=0.9,zh;q=0.8",
    # 网站前面是 istio-envoy，复用长连接时偶发被中途掐断，
    # 强制每次用新连接，能消掉一部分 SSL: UNEXPECTED_EOF 报错
    "Connection": "close",
}

# ------------------------------------------------------------------ 工具 ---

ILLEGAL = '<>:"/\\|?*'

# 分段下载的块大小。网站支持 Range 请求，
# 整段下载被掐断时改用小块续传，能绕开 SSL: UNEXPECTED_EOF_WHILE_READING。
CHUNK_SIZE = 1024 * 1024


def _ssl_context(ignore_eof=False):
    ctx = ssl.create_default_context()
    if ignore_eof and hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
        # 服务器不发 close_notify 就断连时，别再把它当致命错误
        ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
    return ctx


def _open(url, extra_headers=None, timeout=60, ignore_eof=False):
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(ignore_eof))


def encode_url(url):
    """把 URL 里的日文等非 ASCII 字符转成 %XX（已编码的 % 保持不动）。"""
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")


def fetch(url, timeout=60, retries=4):
    """带重试的 GET，返回 bytes，并校验长度是否被截断。"""
    url = encode_url(url)
    last = None
    for i in range(retries):
        try:
            with _open(url, timeout=timeout, ignore_eof=i > 0) as r:
                expected = r.headers.get("Content-Length")
                data = r.read()
            if expected and int(expected) != len(data):
                raise IOError("数据不完整：收到 %d / %s 字节" % (len(data), expected))
            return data
        except Exception as e:      # noqa: BLE001
            last = e
            time.sleep(min(2 ** i, 8))
    raise last


def _download_ranged(url, path, retries=6):
    """按 Range 分块下载，断哪块就从哪块续。返回文件大小。"""
    try:
        with _open(url, timeout=30) as r:
            total = int(r.headers.get("Content-Length") or 0)
    except Exception:      # noqa: BLE001
        total = 0
    if not total:
        raise IOError("无法获取文件长度，无法分段下载")

    with open(path, "wb") as f:
        pos = 0
        while pos < total:
            end = min(pos + CHUNK_SIZE, total) - 1
            last = None
            for i in range(retries):
                try:
                    with _open(url, {"Range": "bytes=%d-%d" % (pos, end)},
                               timeout=60, ignore_eof=i > 0) as r:
                        if r.status != 206:
                            raise IOError("服务器没有返回分段内容 (HTTP %d)" % r.status)
                        buf = r.read()
                    if len(buf) != end - pos + 1:
                        raise IOError("分块长度不符：%d / %d" % (len(buf), end - pos + 1))
                    f.write(buf)
                    f.flush()
                    pos = end + 1
                    break
                except Exception as e:      # noqa: BLE001
                    last = e
                    time.sleep(min(2 ** i, 8))
            else:
                raise last
    return total


def download_to_file(url, path, retries=2):
    """把图片下载到 path。先整段下，被掐断就自动转成分块续传。

    整段下载超时给 40 秒、只重试 2 次，卡住时尽快转成分段模式，
    避免个别图片把一个 90 秒的超时重试四遍。
    """
    url = encode_url(url)
    last = None
    for i in range(retries):
        try:
            with _open(url, timeout=40, ignore_eof=i > 0) as r:
                expected = r.headers.get("Content-Length")
                data = r.read()
            if expected and int(expected) != len(data):
                raise IOError("数据不完整：收到 %d / %s 字节" % (len(data), expected))
            with open(path, "wb") as f:
                f.write(data)
            return len(data)
        except Exception as e:      # noqa: BLE001
            last = e
            time.sleep(min(2 ** i, 8))

    # 整段怎么都下不来，改用分段续传
    print("  ↳ 整段下载被中断(%s)，改用分段续传" % last)
    try:
        return _download_ranged(url, path)
    except Exception as e:      # noqa: BLE001
        raise IOError("%s（分段下载也失败：%s）" % (last, e))

def restore_name(name):
    """把服务器上的乱码文件名还原成原本的日文名。

    网站的原始文件名是 UTF-8，被当成 Shift_JIS(CP932) 读了一遍，
    再以 UTF-8 存下来 —— 反向操作即可恢复。
    """
    try:
        return name.encode("cp932").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def sanitize(name):
    """去掉 Windows 文件名里不允许的字符。"""
    for ch in ILLEGAL:
        name = name.replace(ch, "_")
    name = "".join(c for c in name if ord(c) >= 32)
    name = re.sub(r"\s+", " ", name).strip().strip(".").strip()
    return name or "image"


def unique_path(stem, ext, folder, used):
    """同名的自动加 _2、_3……，并避免与磁盘上已有文件冲突。"""
    cand = stem + ext
    i = 2
    while cand in used or (SKIP_EXISTING and os.path.exists(os.path.join(folder, cand))):
        cand = "%s_%d%s" % (stem, i, ext)
        i += 1
    used.add(cand)
    return cand


# ------------------------------------------------------------ 格式转换 ---

# 需要转换的源格式（gif 不转，转成静态图会丢动画）
CONVERTIBLE = {".avif", ".webp", ".heic", ".heif"}


def convert_image(src_path, dst_path, fmt):
    """把 avif/webp 等转成 png 或 jpg。

    png：无损，原样保留透明通道。
    jpg：不支持透明，带 alpha 的先垫白底，避免出现黑块。
    """
    from PIL import Image

    with Image.open(src_path) as im:
        im.load()
        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)

        if fmt == "png":
            if has_alpha:
                rgba = im.convert("RGBA")
                # 整张图完全不透明时丢掉 alpha 通道，体积能小 20% 左右
                out = rgba.convert("RGB") if rgba.getchannel("A").getextrema() == (255, 255) else rgba
            else:
                out = im
            out.save(dst_path, "PNG", compress_level=PNG_COMPRESS_LEVEL, optimize=True)
        elif fmt == "jpg":
            if has_alpha:
                rgba = im.convert("RGBA")
                out = Image.new("RGB", rgba.size, (255, 255, 255))
                out.paste(rgba, mask=rgba.split()[-1])
            else:
                out = im.convert("RGB")
            out.save(dst_path, "JPEG", quality=JPG_QUALITY,
                     subsampling=JPG_SUBSAMPLING, optimize=True)
        else:
            raise ValueError("未知输出格式: %r" % fmt)



# -------------------------------------------------------------- 解析页面 ---

IMG_TAG = re.compile(r"<img\b[^>]*>", re.I | re.S)
SRC_ATTR = re.compile(r'\bsrc\s*=\s*["\']([^"\']+)["\']', re.I)
TITLE_ATTR = re.compile(r'\btitle\s*=\s*["\']([^"\']*)["\']', re.I)
DATE_ATTR = re.compile(r'class\s*=\s*["\'][^"\']*diary-entry-date[^"\']*["\'][^>]*>\s*([\d.\-/]+)', re.I)


def parse_items(page_html):
    """返回 [(img_url, title, date)]，按页面顺序，只保留正文图片。"""
    items, seen = [], set()

    # 按 <article> 切块，好让每张图知道自己的月份
    chunks = re.split(r"(?=<article\b)", page_html, flags=re.I)
    for chunk in chunks:
        m = DATE_ATTR.search(chunk)
        date = m.group(1).strip() if m else ""
        for tag in IMG_TAG.findall(chunk):
            s = SRC_ATTR.search(tag)
            if not s:
                continue
            src = html.unescape(s.group(1)).strip()
            if not src.lower().startswith("http"):
                continue
            if "/wp-content/uploads/" not in src:   # 过滤 favicon、主题小图标
                continue
            if src in seen:
                continue
            seen.add(src)
            t = TITLE_ATTR.search(tag)
            title = html.unescape(t.group(1)).strip() if t else ""
            items.append((src, title, date))
    return items


# ---------------------------------------------------------------- 主流程 ---

def download_year(year):
    page_url = "https://www.avogado6.com/diary%d" % year
    print("\n=== %d  %s" % (year, page_url))
    page = fetch(page_url).decode("utf-8", "ignore")
    items = parse_items(page)
    print("找到 %d 张图片" % len(items))
    if MAX_IMAGES:
        items = items[:MAX_IMAGES]

    folder = os.path.join(SAVE_ROOT, str(year))
    os.makedirs(folder, exist_ok=True)

    used, ok, skip, fail = set(), 0, 0, 0
    failed = []
    for idx, (src, title, date) in enumerate(items, 1):
        raw_base = urllib.parse.unquote(src.rsplit("/", 1)[-1])
        stem, ext = os.path.splitext(raw_base)
        ext = ext.lower() or ".jpg"
        original = restore_name(stem)

        if NAME_FROM == "title" and title:
            stem = title
        else:
            stem = original
        stem = sanitize(stem)
        if PREFIX_DATE and date:
            stem = sanitize(date) + "_" + stem

        will_convert = OUT_FORMAT in ("png", "jpg") and ext in CONVERTIBLE
        out_ext = "." + OUT_FORMAT if will_convert else ext
        name = unique_path(stem, out_ext, folder, used)
        path = os.path.join(folder, name)

        if SKIP_EXISTING and os.path.exists(path):
            skip += 1
            print("[%d/%d] 已存在 %s" % (idx, len(items), name))
            continue

        tmp = path + ".part"
        try:
            size = download_to_file(src, tmp)

            if will_convert:
                try:
                    convert_image(tmp, path, OUT_FORMAT)
                    if KEEP_SOURCE:
                        shutil.copyfile(tmp, os.path.splitext(path)[0] + ext)
                    os.remove(tmp)
                except Exception as ce:      # noqa: BLE001
                    fallback = os.path.join(folder, unique_path(stem, ext, folder, used))
                    os.replace(tmp, fallback)
                    path = fallback
                    print("[%d/%d] %s 转换失败(%s)，已保留原格式"
                          % (idx, len(items), os.path.basename(path), ce))
            else:
                os.replace(tmp, path)

            ok += 1
            print("[%d/%d] %s  (%.0f KB)" % (idx, len(items), os.path.basename(path),
                                             os.path.getsize(path) / 1024))
        except Exception as e:      # noqa: BLE001
            fail += 1
            failed.append((name, src))
            if os.path.exists(tmp):
                os.remove(tmp)
            print("[%d/%d] 失败 %s -> %s" % (idx, len(items), name, e))
        time.sleep(DELAY)

    print("--- %d 完成：成功 %d，跳过 %d，失败 %d -> %s"
          % (year, ok, skip, fail, os.path.abspath(folder)))
    return ok, skip, fail, failed


def parse_years(text):
    """把 '2021' / '2021,2022' / '2021-2023' / 'all' 解析成年份列表。"""
    text = (text or "").strip()
    if not text:
        return [int(y) for y in YEARS]

    out = []
    for part in re.split(r"[,，、;；\s]+", text):
        if not part:
            continue
        if part.lower() in ("all", "全部", "所有", "全量"):
            out.extend(range(MIN_YEAR, MAX_YEAR + 1))
            continue
        m = re.fullmatch(r"(\d{4})\s*[-~—–至到]\s*(\d{4})", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            out.extend(range(a, b + 1))
            continue
        if re.fullmatch(r"\d{4}", part):
            out.append(int(part))
            continue
        raise ValueError(part)

    years = []
    for y in out:                     # 去重且保持输入顺序
        if y not in years:
            years.append(y)
    return years


def ask_years():
    """交互式询问要下载的年份。"""
    default = "、".join(str(y) for y in YEARS)
    print("网站现有年份：%d - %d（每个年份一个子文件夹）" % (MIN_YEAR, MAX_YEAR))
    while True:
        try:
            text = input("要下载哪些年份？可写 2021 / 2021,2022 / 2021-2023 / all，"
                         "直接回车 = %s\n> " % default)
        except (EOFError, KeyboardInterrupt):
            print("\n已取消，改用默认年份：%s" % default)
            return [int(y) for y in YEARS]

        try:
            years = parse_years(text)
        except ValueError as e:
            print("  没看懂 “%s”，试试 2021 或 2021-2023。\n" % e)
            continue

        bad = [y for y in years if not MIN_YEAR <= y <= MAX_YEAR]
        if bad:
            print("  %s 超出网站范围（%d - %d）。\n"
                  % ("、".join(map(str, bad)), MIN_YEAR, MAX_YEAR))
            continue
        if not years:
            print("  没读到年份，请重新输入。\n")
            continue
        return years


def main():
    years = None

    args = [x for x in sys.argv[1:] if x.strip()]
    if args:                          # 支持 python avogado6.py 2021 2022
        try:
            years = parse_years(" ".join(args))
        except ValueError as e:
            print("命令行参数里的年份没看懂：%s" % e)
            return 1
        bad = [y for y in years if not MIN_YEAR <= y <= MAX_YEAR]
        if bad:
            print("这些年份网站没有：%s（范围 %d - %d）"
                  % ("、".join(map(str, bad)), MIN_YEAR, MAX_YEAR))
            return 1
    else:
        years = ask_years()

    print("\n保存目录：%s" % os.path.abspath(SAVE_ROOT))
    print("输出格式：%s" % OUT_FORMAT)
    print("待下载年份：%s\n" % "、".join(map(str, years)))

    total_ok = total_skip = total_fail = 0
    failed = []
    for y in years:
        try:
            ok, skip, fail, bad = download_year(y)
            total_ok += ok
            total_skip += skip
            total_fail += fail
            failed.extend(bad)
        except Exception as e:      # noqa: BLE001
            total_fail += 1
            print("%d 出错：%s" % (y, e))

    print("\n" + "=" * 62)
    print("全部结束：成功 %d，跳过 %d，失败 %d" % (total_ok, total_skip, total_fail))
    if failed:
        print("失败清单（直接重跑一次通常会补上，已下好的会自动跳过）：")
        for name, src in failed[:30]:
            print("  %s\n    %s" % (name, src))
    return 0


if __name__ == "__main__":
    # 文件名是日文，确保控制台不会因为编码问题报错中断
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:      # noqa: BLE001
            pass
    sys.exit(main())
