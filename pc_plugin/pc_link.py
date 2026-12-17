"""DSH 页面链接：探测 + 公网隧道（纯逻辑，不 import astrbot）。"""
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit
GATEWAY_PATH = "~/.dsh/phone-gateway.json"
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
def _cloudflared_candidates():
    """C 自带的 cloudflared 优先（路径唯一实现在 core/companion.data_paths），再接系统两个。"""
    first = []
    try:
        from . import paths
        first.append(str(paths.tools_bin_dir() / "cloudflared"))
    except Exception:  # noqa: BLE001 - 路径层异常不影响系统级探测
        pass
    return first + ["/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared"]
CLOUDFLARED_CANDIDATES = _cloudflared_candidates()
ALIVE_STATUS = (200, 301, 302, 401, 429)  # 401/429 = 服务在（需令牌或探测触发限流）
def find_cloudflared(candidates=None):
    for p in (candidates or CLOUDFLARED_CANDIDATES):
        q = os.path.expanduser(p)
        if os.path.isfile(q) and os.access(q, os.X_OK):
            return q
    return shutil.which("cloudflared")
def read_gateway(path=None):
    p = os.path.expanduser(path or GATEWAY_PATH)
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    d.setdefault("port", 8765)
    d.setdefault("upstreamPort", 58091)
    return d
def build_direct_opener():
    """建一个显式「不走任何代理」的 opener：探测必须直连。
    防御性修复：urllib 默认会读 http_proxy/https_proxy；将来机器上设了系统代理时，
    隧道地址经代理访问不到 ⇒ probe_http 恒 0 ⇒ 自检把「其实通」误判成不通。
    本机当前没有这些环境变量，这里只是把判据钉死；返回契约不变（状态码 int / 0）。
    """
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))
#: 探测专用（模块级复用）：ProxyHandler({}) 显式清空代理表，不受环境变量影响。
_PROBE_OPENER = build_direct_opener()
def probe_http(url, timeout=2.0):
    """返回 HTTP 状态码；连不上返回 0。显式直连，不走系统代理。"""
    try:
        with _PROBE_OPENER.open(url, timeout=timeout) as r:
            return int(r.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:  # noqa: BLE001 - 探测失败只等于「没通」
        return 0
def is_alive(status):
    return int(status or 0) in ALIVE_STATUS
def probe_gateway(port=None, timeout=2.0):
    p = int(port or 8765)
    url = "http://127.0.0.1:" + str(p) + "/"
    code = probe_http(url, timeout)
    return {"url": url, "status": code, "alive": is_alive(code)}
def compose_code_url(tunnel_url, code):
    """公网链接只带一次性口令 /p/<code>，不带配对令牌。"""
    return (tunnel_url or "").rstrip("/") + "/p/" + str(code)
def normalize_public_base_url(raw):
    """校验并规范化「外部隧道」公网基址：返回 (base_url, error)。
    合法 = http(s) + 有主机名 + 不带用户信息/查询串/片段 + 路径只能是站点根；
    尾部 '/' 去掉后作为链接前缀（链接 = <base_url>/p/<一次性口令>）。
    非法时 base_url 为空、error 是用户可读原因 —— 调用方必须走失败回执，不得静默回落
    到临时端口 + cloudflared（那会让链接与外部隧道指向的域名/端口永久对不上）。
    """
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if any(ch.isspace() for ch in text):
        return "", "不能包含空白字符"
    try:
        parts = urlsplit(text)
        port = parts.port  # 端口非法（:abc / :99999）在这里抛 ValueError
    except ValueError as exc:
        return "", "URL 解析失败：%s" % (exc,)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return "", "必须以 http:// 或 https:// 开头（当前是 %r）" % (parts.scheme or "")
    if not parts.netloc:
        return "", "缺少主机名"
    if "@" in parts.netloc:
        return "", "不能包含用户信息（user:pass@）"
    if not (parts.hostname or ""):
        return "", "缺少主机名"
    if port is not None and not 0 < port < 65536:
        return "", "端口非法"
    if parts.query:
        return "", "不能带查询串（?…）"
    if parts.fragment:
        return "", "不能带片段（#…）"
    path = parts.path or ""
    if path not in ("", "/"):
        return "", "只能指向站点根，不能带路径（当前 path=%r）" % (path,)
    return urlunsplit((scheme, parts.netloc, "", "", "")), ""
def parse_proxy_ready(line):
    """解析代理 ready 行：{"ready": true, "listen_port": 8770, "code": "<hex>"}。"""
    try:
        d = json.loads(str(line or "").strip())
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("ready") is not True:
        return None
    port = d.get("listen_port")
    code = d.get("code")
    if not isinstance(port, int) or not 0 < port < 65536:
        return None
    if not isinstance(code, str) or len(code) < 16:
        return None
    lan_port = d.get("lan_listen_port")
    if not isinstance(lan_port, int) or not 0 < lan_port < 65536:
        lan_port = None
    return {"listen_port": port, "code": code, "lan_listen_port": lan_port}
def find_free_port(host="127.0.0.1"):
    """要一个当前空闲的本机端口（口令代理只 bind 回环）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        return int(s.getsockname()[1])
    finally:
        s.close()
def parse_tunnel_url(text):
    m = TUNNEL_URL_RE.search(text or "")
    return m.group(0) if m else None
# ---------------------------------------------------------------------------
# 公网隧道自检判据（纯函数，离线可单测；不碰进程/网络）
# ---------------------------------------------------------------------------
# cloudflared 的日志级别是整词（INF/WRN/ERR）；"ERR" 只认大写整词，避免把
# trycloudflare 主机名/URL 里的 "err"（例如 https://error-prone…）误判成错误。
# 2026-12-10 真机（cloudflared 2026.10.7）：quick tunnel 被 Cloudflare 限流时只打
#   quick tunnel provisioning failed with status 429
# 这一行**不带 ERR 前缀**，必须独立成规则（并不放宽上面「只认大写整词 ERR」的约定）。
_PROVISION_STATUS_RE = re.compile(r"provisioning failed with status (\d{3})",
                                  re.IGNORECASE)
_TUNNEL_FATAL_RES = (
    re.compile(r"\bERR\b"),
    _PROVISION_STATUS_RE,
    re.compile(r"failed to connect to edge", re.IGNORECASE),
    re.compile(r"failed to serve tunnel", re.IGNORECASE),
    re.compile(r"failed to start tunnel", re.IGNORECASE),
    re.compile(r"unable to establish connection", re.IGNORECASE),
    re.compile(r"context canceled", re.IGNORECASE),
    re.compile(r'"level"\s*:\s*"error"', re.IGNORECASE),
)
#: 一次性口令码出现在 cloudflared 的请求行里时只留前 8 位（与日志其他处同口径）。
_TUNNEL_CODE_RE = re.compile(r"/p/([0-9a-f]{8})[0-9a-f]{8,}")
def classify_tunnel_output(lines):
    """从 cloudflared 输出里挑出第一条「明确致命」的行；没有返回 None。
    自检的每一轮先用它看一眼环形缓冲：隧道进程已经报错就不必把 90s 预算白等满。
    判据刻意收窄 —— 宁可漏判（继续等，最终由 /healthz 判）也不误判，误判会把
    其实能连上的隧道提前掐掉。
    """
    for raw in lines or ():
        line = str(raw).strip()
        if not line:
            continue
        for pat in _TUNNEL_FATAL_RES:
            if pat.search(line):
                return line
    return None
#: 429 限流后的进程内冷却（秒）：冷却期内不再拉起 cloudflared 去 provisioning。
#: Cloudflare 对 trycloudflare quick tunnel 的 provisioning 限流在重试时会往后推恢复时间，
#: 所以 10 分钟内一律不再申请（上层 pc_main._public_link 用这个常量）。
RATE_LIMIT_COOLDOWN_SECONDS = 600
def provision_status_code(line):
    """取 quick tunnel provisioning 被拒时的 HTTP 状态码；不是这类行返回 0。"""
    m = _PROVISION_STATUS_RE.search(str(line or ""))
    return int(m.group(1)) if m else 0
def is_rate_limited(reason):
    """该失败原因是否 = Cloudflare quick tunnel provisioning 被限流（HTTP 429）。"""
    return provision_status_code(reason) == 429
def health_check_backoff():
    """自检退避表（秒）：进程健康时按 5/10/20/30 各探一次 /healthz，累计 65s。
    加上前面最多 25s 等 tunnel 地址，整条公网自检的预算约 90s（旧实现是 6s 预热
    + 40s 硬预算，且拿不到 cloudflared 的任何输出）。
    """
    return [5, 10, 20, 30]
def redact_tunnel_lines(lines):
    """cloudflared 输出脱敏：一次性口令码只留前 8 位；主机名与其他状态照打。"""
    return [_TUNNEL_CODE_RE.sub(r"/p/\1…", str(ln)) for ln in (lines or [])]
def build_tunnel_argv(target_url, cloudflared=None):
    cf = cloudflared or find_cloudflared()
    if not cf:
        raise RuntimeError("找不到 cloudflared")
    return [cf, "tunnel", "--no-autoupdate", "--url", str(target_url)]
def lan_ip(timeout=0.3):
    """取本机局域网出口地址（只让内核选网卡，不发包）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(timeout)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()
def redact(token):
    t = str(token or "")
    return (t[:4] + "…" + t[-2:]) if len(t) > 8 else "…"
def fingerprint(url):
    return hashlib.sha256(str(url).encode("utf-8")).hexdigest()[:12]
# DSH 桌面 Web GUI 的上游发现与调起（手机网关的上游就是它；网关自己也是 ps+lsof 找端口）。
DSH_APP_NAME = "DeepSeek Harness"          # /Applications/DeepSeek Harness.app（CFBundleName）
_DSH_HOST_MARK = "dsh-desktop-host/lib/index.js"  # 与 dsh-phone-proxy 同判据
def _run_quiet(argv, timeout=5.0):
    """跑一条只读系统命令取 stdout；失败一律返回空串（探测失败只等于「没找到」，不抛）。"""
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return out.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""
def dsh_web_port():
    """现场发现 DSH 桌面 Web GUI 的监听端口（ps + lsof，与 dsh-phone-proxy 同算法）。
    为什么不能只看 ~/.dsh/phone-gateway.json 的 upstreamPort：桌面实例每次启动端口随机，
    那个值只代表上一次。拿旧端口去探，会把「真的起来了」误判成没起来，于是白等 30 秒。
    找不到返回 0。
    """
    for line in _run_quiet(["/bin/ps", "-axo", "pid=,command="]).splitlines():
        if _DSH_HOST_MARK not in line:
            continue
        pid = line.strip().split(None, 1)[0]
        if not pid.isdigit():
            continue
        info = _run_quiet(["/usr/sbin/lsof", "-nP", "-a", "-p", pid,
                           "-iTCP", "-sTCP:LISTEN"])
        ports = [int(p) for p in re.findall(r"TCP 127\.0\.0\.1:(\d+) \(LISTEN\)", info)]
        if not ports:
            continue
        for cand in ports:
            if is_alive(probe_http("http://127.0.0.1:%d/" % cand, 1.0)):
                return cand
        return ports[0]
    return 0
def start_dsh_app(timeout=10.0):
    """调起本机 DSH 桌面 App —— 它的 Web GUI 就是手机网关的上游。
    返回 (是否已提交启动, 失败原因)。open 只负责把 App 拉起来就返回，服务真正可点开
    还要等几秒到二十几秒，由调用方轮询（main.py 的 _wait_dsh）。
    """
    try:
        r = subprocess.run(["/usr/bin/open", "-a", DSH_APP_NAME],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode == 0:
        return True, ""
    reason = (r.stderr or r.stdout or "").strip()
    return False, reason or "open 返回 " + str(r.returncode)