"""Manage one explicitly configured Workers + D1 address directory. No npm login required."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import sys
import tomllib
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent / "worker"
SOURCE = Path(__file__).resolve().parents[3]
NAME = "benchthread-mobile"
MARK = "benchthread-directory-v1"
TOKEN_TIP = ("请在 ~/.config/benchthread/cloudflare.token 更新当前账户的有效令牌"
             "（仅一行，文件仅自己可读写），或更新显式设置的 CLOUDFLARE_API_TOKEN。"
             "需要 Workers Scripts Edit 和 D1 Edit。")


class Failure(Exception):
    """Deliberately contains only non-secret, locally generated messages."""


class NoSubdomain(Failure):
    """Only a confirmed unconfigured account may opt in to a first subdomain."""


def private(path, info):
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if os.name != "nt":
        return info.st_uid == os.getuid() and not info.st_mode & 0o077
    try:
        if __package__:
            from .windows_acl import windows_private
        else:
            # Direct -I invocation: use only the adjacent trusted file. Never
            # search the working directory or depend on an installed server.
            import runpy
            windows_private = runpy.run_path(str(ROOT.parent / "windows_acl.py"))["windows_private"]
        return windows_private(path)
    except ImportError:
        raise Failure("Windows 上请在当前 Python 环境安装 pywin32。") from None


def token():
    explicit = os.environ.get("CLOUDFLARE_API_TOKEN")
    if explicit is not None:
        value = explicit.strip()
    else:
        path = Path.home() / ".config/benchthread/cloudflare.token"
        try:
            if path.is_symlink():
                raise Failure("不读取令牌符号链接。" + TOKEN_TIP)
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_size > 4096 or not private(path, info)):
                    raise Failure("请检查令牌文件类型和权限。" + TOKEN_TIP)
                value = f.read(4097).decode("ascii").strip()
        except (OSError, UnicodeError):
            raise Failure("未找到或无法读取令牌。" + TOKEN_TIP) from None
    if not re.fullmatch(r"[!-~]{16,4096}", value):
        raise Failure("令牌为空或格式不正确。" + TOKEN_TIP)
    return value


def setting(value, expression, hint):
    if not isinstance(value, str) or not re.fullmatch(expression, value):
        raise Failure(hint)
    return value


def configuration(opts):
    data = {}
    path = opts.config or (Path.home() / ".config/benchthread/worker.json")
    if opts.config or path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Failure("请检查 worker.json 的路径和 JSON 格式。") from exc
        if not isinstance(data, dict) or data.keys() - {"account", "name", "subdomain"}:
            raise Failure("配置仅允许 account、name 和 subdomain，令牌请单独保存。")
    account = opts.account or os.getenv("CLOUDFLARE_ACCOUNT_ID") or data.get("account")
    site = opts.subdomain or data.get("subdomain")
    name = opts.name or data.get("name", NAME)
    label = r"[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?"
    return (setting(account, r"[a-f0-9]{32}", "请用 --account 或 CLOUDFLARE_ACCOUNT_ID 指定账户 ID。"),
            setting(name, label, "请检查 Worker 名称。"),
            setting(site, label, "请检查 workers.dev 子域名（仅填写账户名部分）。") if site else "")


class Api:
    def __init__(self, client, account, name, site, *, credential=None):
        self.client = client
        self.base = "https://api.cloudflare.com/client/v4/accounts/" + account
        self.headers = {"Authorization": "Bearer " + (token() if credential is None else credential)}
        self.script = "workers/scripts/" + name
        self.name, self.site = name, site

    def request(self, method, path, *, absent=False, **kwargs):
        # No environment proxy, redirects, CLI tokens, subprocesses or raw provider diagnostics.
        response = self.client.request(method, self.base + "/" + path, headers=self.headers, **kwargs)
        if response.status_code in (401, 403):
            raise Failure("认证失败、令牌过期或账户权限不足。" + TOKEN_TIP)
        try:
            body = response.json()
        except ValueError:
            raise Failure(f"Cloudflare 返回 HTTP {response.status_code}，请检查网络后重试。") from None
        if absent and response.status_code == 404:
            return None
        if not response.is_success or not body.get("success"):
            codes = [str(e["code"]) for e in body.get("errors") or [] if type(e.get("code")) is int]
            if method == "GET" and path == "workers/subdomain" and "10007" in codes:
                raise NoSubdomain("此账户尚未开通 workers.dev，请在 Cloudflare 控制台完成首次设置后重试。")
            if set(codes) & {"9109", "10000", "10001", "10002", "6003", "6111"}:
                raise Failure("Cloudflare 拒绝认证。" + TOKEN_TIP)
            raise Failure(f"Cloudflare 操作失败，HTTP {response.status_code}，错误码 {','.join(codes) or '未知'}。")
        return body["result"]

    def address(self, *, register=None):
        if not getattr(self, "_verified_site", False):
            try:
                site = self.request("GET", "workers/subdomain")
            except NoSubdomain:
                if register is None:
                    raise
                # Account-wide setting, never rename a pre-existing subdomain.
                name = setting(register, r"bt-[a-f0-9]{16}", "请重新确认子域名。")
                self.request("PUT", "workers/subdomain", json={"subdomain": name})
                site = self.request("GET", "workers/subdomain")
            actual = setting(site.get("subdomain"), r"[a-z0-9-]{1,63}",
                             "请先在 Cloudflare 设置免费 workers.dev 子域名。")
            if self.site and self.site != actual:
                raise Failure("配置中的 workers.dev 子域名与账户不一致，未更改。")
            self.site = actual
            self._verified_site = True
        return f"https://{self.name}.{self.site}.workers.dev"

    def settings(self):
        info = self.request("GET", self.script + "/settings", absent=True)
        if info is None:
            return None
        names = {b["name"]: b for b in info.get("bindings", [])}
        if names.get("DIRECTORY_VERSION", {}).get("text") != MARK:
            raise Failure("存在同名的其他 Worker，已停止。请更换 --name。")
        return names.get("DB", {}).get("id") or ""

    def database(self, *, create=False):
        db_name = self.name + "-routes"
        found = [d for d in self.request("GET", "d1/database", params={"name": db_name})
                 if d["name"] == db_name]
        fresh = not found
        if len(found) > 1 or (fresh and not create):
            raise Failure("尚未找到唯一匹配的 D1 数据库。请先执行 deploy。")
        item = (self.request("POST", "d1/database", json={"name": db_name}) if fresh else found[0])
        self.db = setting(item["uuid"], r"[a-f0-9-]{36}", "数据库标识异常。")
        if not fresh:
            tables = self.query("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%'")
            if any(t["name"] != "bt_routes_v1" for t in tables):
                raise Failure("同名 D1 含其他业务数据，请更换 --name。")
        if create:
            self.query((ROOT / "schema.sql").read_text(encoding="utf-8"))
        self.query("SELECT token_hash,route_id,last_ms,expires_ms,origin,measured_publish_ms,measured_lookup_ms FROM bt_routes_v1 LIMIT 0")

    def query(self, sql, *params):
        result = self.request("POST", f"d1/database/{self.db}/query", json={"sql": sql, "params": list(params)})
        if len(result) != 1 or not result[0]["success"]:
            raise Failure("D1 操作未确认，请先执行 status。")
        return result[0]["results"]

    def deploy(self, *, quiet=False):
        origin = self.address()
        old = self.settings()
        self.database(create=old is None)
        if old is not None and old != self.db:
            raise Failure("已绑定其他数据库，停止发布。")
        source = (ROOT / "worker.mjs").read_bytes()
        meta = {
            "main_module": "worker.mjs", "compatibility_date": "2026-01-01",
            "bindings": [{"type": "d1", "name": "DB", "id": self.db},
                         {"type": "plain_text", "name": "DIRECTORY_VERSION", "text": MARK},
                         {"type": "ratelimit", "name": "LIMIT", "namespace_id": str(int(
                             hashlib.sha256(self.name.encode()).hexdigest()[:7], 16) + 1),
                          "simple": {"limit": 60, "period": 60}}],
            "observability": {"enabled": False},
        }
        result = self.request("PUT", self.script, files={
            "metadata": (None, json.dumps(meta), "application/json"),
            "worker.mjs": ("worker.mjs", source, "application/javascript+module")})
        self.request("POST", self.script + "/subdomain", json={"enabled": True, "previews_enabled": False})
        if self.settings() != self.db:
            raise Failure("请检查本次部署的 D1 绑定。")
        if quiet:
            return origin
        print("已发布", origin, "源码 SHA256", hashlib.sha256(source).hexdigest())
        version = result.get("deployment_id", "")
        if re.fullmatch("[0-9a-f-]{36}", version or ""):
            print("部署版本", version)

    def status(self):
        print("寻址服务", self.address(), "已发布" if self.settings() else "尚未发布")
        if not hasattr(self, "db"):
            return
        rows = self.query("SELECT substr(token_hash,1,16) publisher, origin IS NOT NULL AND expires_ms>unixepoch()*1000 active, "
                          "measured_publish_ms,measured_lookup_ms FROM bt_routes_v1")
        print("登记数量", len(rows))
        for row in rows:
            print(json.dumps(row, sort_keys=True))


def issue(api, folder, timing):
    # Only the one-computer publisher secret goes into this private, out-of-repo file.
    folder = folder.expanduser().absolute()
    if folder.resolve().is_relative_to(SOURCE):
        raise Failure("不能把发布凭据写入项目。请指定用户私有的配置目录。")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or not private(folder, info):
        raise Failure("请指定仅当前用户可访问的配置目录。")
    path = folder / "route.json"
    if os.path.lexists(path):
        raise Failure("route.json 已存在，未覆盖。轮换请使用单独的私有目录。")
    origin = api.address()
    token_value = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token_value.encode()).hexdigest()
    config = {"directory": origin, "token": token_value, "protocol": "worker-v1"}
    # Reserve the path exclusively. A partial failure leaves no usable publisher on disk.
    print("单机登记编号", digest[:16], flush=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
        try:
            if not private(path, os.fstat(out.fileno())):
                raise Failure("请检查单机配置目录的权限继承。")
            api.query("INSERT INTO bt_routes_v1(token_hash,measured_publish_ms) VALUES (?,?)",
                      digest, 0 if timing else None)
            json.dump(config, out)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            path.unlink(missing_ok=True)
            raise
    print("已生成单机配置", path, "请勿发送到聊天或提交到仓库。")


def oauth_credential():
    # Wrangler runs in its own private HOME. Never try the administrator's file
    # or inherited token when a browser login was cancelled or timed out.
    folder = Path.home()
    file = folder / ".wrangler/config/default.toml"
    if (not folder.name.startswith("bt-wrangler-") or file.resolve() != file
            or not private(folder, folder.lstat()) or not file.is_file()
            or file.stat().st_nlink != 1 or file.stat().st_size > 32_768):
        raise Failure("登录未完成，请重新授权。")
    data = tomllib.loads(file.read_text(encoding="utf-8"))
    return setting(data.get("oauth_token"), r"[!-~]{16,16384}", "未取得本次登录授权，请重新登录。")


def accounts(client, credential):
    result = []
    for page in range(1, 21):
        reply = client.get("https://api.cloudflare.com/client/v4/accounts",
                           params={"page": page, "per_page": 50},
                           headers={"Authorization": "Bearer " + credential})
        if not reply.is_success or not reply.json().get("success"):
            raise Failure("无法列出 Cloudflare 账户，请核对账户读取权限。")
        data = reply.json()
        for item in data["result"]:
            if re.fullmatch("[0-9a-f]{32}", item["id"]):
                result.append(dict(id=item["id"], name=str(item.get("name") or "Cloudflare")[:80]))
        if page >= data.get("result_info", {}).get("total_pages", 1):
            break
    if not result:
        raise Failure("没有找到可用的 Cloudflare 账户。")
    return result


def desktop():
    """Fixed operation over a private pipe. Only a digest crosses into the deployer."""
    logging.disable(logging.CRITICAL)
    oauth = False
    try:
        data = json.loads(sys.stdin.buffer.read(2048))
        oauth = data.get("oauth") is True
        with httpx.Client(follow_redirects=False, timeout=25, trust_env=False) as client:
            bearer = oauth_credential() if oauth else token()
            if oauth and data.get("accounts"):
                print(json.dumps({"accounts": accounts(client, bearer)}))
                return
            digest = setting(data.get("digest"), r"[a-f0-9]{64}", "请重新打开移动访问。")
            if oauth:
                account = setting(data.get("account"), r"[a-f0-9]{32}", "请选择账户。")
                name = NAME
            else:
                account, name, _ = configuration(argparse.Namespace(
                    config=None, name=None, account=data.get("account"), subdomain=None))
            api = Api(client, account, name, "", credential=bearer)
            if data.get("discard"):
                api.database()
                api.query("DELETE FROM bt_routes_v1 WHERE token_hash=? AND route_id IS NULL", digest)
                print("{}")
                return
            if not data.get("current"):
                try:
                    api.address(register=data.get("register"))
                except NoSubdomain:
                    if data.get("register") is not None:
                        raise
                    print(json.dumps({"needsSubdomain": True}))
                    return
            if data.get("current") and data.get("current") != api.address():
                raise Failure("当前账号与原寻址服务不匹配，请核对账号或先停用原设置。")
            address = api.deploy(quiet=True)
            if not data.get("current"):
                api.query("INSERT INTO bt_routes_v1(token_hash) VALUES (?)", digest)
        print(json.dumps({"directory": address}))
    except Failure as exc:
        error = str(exc)
        if oauth and TOKEN_TIP in error:
            error = "请重新登录 Cloudflare，允许管理 Workers 脚本和 D1。"
        elif not oauth and "请用 --account" in error:
            error = "请填写 32 位 Cloudflare 账户 ID。"
        print(json.dumps({"error": error}))
    except Exception:
        print(json.dumps({"error": "部署结果尚未确认，请检查网络后重试。"}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--account")
    parser.add_argument("--subdomain")
    parser.add_argument("--name")
    sub = parser.add_subparsers(dest="command", required=True)
    for op in ("status", "deploy", "disable"):
        sub.add_parser(op)
    enroll = sub.add_parser("enroll")
    enroll.add_argument("--config-dir", type=Path, required=True)
    enroll.add_argument("--measure", action="store_true", help="仅合成验收，记录新地址发布和首次查询毫秒数")
    sub.add_parser("revoke").add_argument("publisher", help="单机登记编号（16 位）")
    opts = parser.parse_args(argv)
    settings = configuration(opts)
    with httpx.Client(follow_redirects=False, timeout=35, trust_env=False) as client:
        api = Api(client, *settings)
        if opts.command == "deploy":
            api.deploy()
            return
        existing = api.settings()
        if existing is None and opts.command == "status":
            return api.status()
        if not existing:
            raise Failure("请先执行 deploy。")
        if opts.command == "disable":
            api.request("POST", api.script + "/subdomain", json={"enabled": False, "previews_enabled": False})
            print("已关闭该 Worker 的 workers.dev 和预览入口，保留 D1。")
            return
        api.database()
        if existing != api.db:
            raise Failure("请核对目标脚本的 D1 绑定。")
        if opts.command == "status":
            api.status()
        elif opts.command == "enroll":
            issue(api, opts.config_dir, opts.measure)
        elif opts.command == "revoke":
            publisher = setting(opts.publisher, r"[0-9a-f]{16}", "登记编号错误。")
            rows = api.query("DELETE FROM bt_routes_v1 WHERE substr(token_hash,1,16)=? "
                             "AND (SELECT count(*) FROM bt_routes_v1 WHERE substr(token_hash,1,16)=?)=1 RETURNING 1",
                             publisher, publisher)
            print("已撤销此发布者并清除地址" if rows else "没有唯一匹配的登记，本次未改动。")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        if sys.argv[1:] == ["--mobile-directory-deploy"]:
            desktop()
        else:
            main()
    except Failure as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError, httpx.HTTPError):
        sys.exit("操作未确认。请检查网络、配置与权限，再用 status 核实。")
