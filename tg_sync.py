#!/usr/bin/env python3
"""Telegram 雙向同步：Windows 資料夾 ⇄ Telegram 私人頻道「MUSE同步」。

自己寫的精簡版，不依賴 Teldrive 等第三方專案；傳輸層用 Telethon (MTProto)。

規則（v1）：
- 本機新檔/改檔（sha256 比對）自動上傳頻道；頻道新檔自動下載回資料夾。
- 刪除不跟著刪：本機刪檔只記 tombstone，不刪頻道訊息；
  頻道刪訊息不刪本機檔案。防誤刪整包。
- 衝突（同路徑兩邊都改過）：頻道版下載成「檔名 (衝突 日期).副檔名」
  副本，不覆蓋本機版；本機版照常上傳成新版本。
- 單檔上限 2GB（Telegram 免費帳號限制），超過跳過並警告，v1 不切片。
- 跳過暫存檔：*.tmp、~$*、*.part、desktop.ini、Thumbs.db。

憑證規則：
- api_id / api_hash 第一次跑由使用者在自己電腦輸入，存 exe 同目錄
  config.json；session 存同目錄 tg_sync.session，等同帳號鑰匙。
- 兩步驟密碼只在登入當下輸入（getpass 不回顯），不存檔。
- 不要把 exe 所在資料夾分享給任何人（裡面有 config 與 session）。
"""

import argparse
import asyncio
import fnmatch
import getpass
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime

# Windows 主控台預設 cp1252/cp950，印中文與 emoji 會 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CHANNEL_TITLE = "MUSE同步"
CAPTION_MARKER = "MUSESYNC1"
MAX_FILE_SIZE = 2 * 1024 * 1024 * 1024  # 2GB
DEFAULT_INTERVAL = 30
SKIP_PATTERNS = ["*.tmp", "~$*", "*.part", "desktop.ini", "Thumbs.db",
                 ".DS_Store", "*.crdownload"]


def base_dir():
    """exe（PyInstaller frozen）或腳本所在目錄；TG_SYNC_HOME 可覆寫（測試用）。"""
    override = os.environ.get("TG_SYNC_HOME")
    if override:
        return os.path.abspath(override)
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_skipped(name):
    return any(fnmatch.fnmatch(name, pat) for pat in SKIP_PATTERNS)


def make_caption(relpath, sha256):
    return (f"{CAPTION_MARKER}\n"
            f"path={urllib.parse.quote(relpath)}\n"
            f"sha256={sha256}")


def parse_caption(text):
    """回 (relpath, sha256) 或 None（不是本程式上傳的訊息）。"""
    if not text or not text.startswith(CAPTION_MARKER):
        return None
    relpath = sha256 = None
    for line in text.splitlines()[1:]:
        if line.startswith("path="):
            relpath = urllib.parse.unquote(line[5:])
        elif line.startswith("sha256="):
            sha256 = line[7:].strip()
    if relpath and sha256:
        return relpath, sha256
    return None


def safe_relpath(relpath):
    """防路徑穿越：拒絕 ..、絕對路徑、磁碟機代號。回正規化相對路徑或 None。"""
    relpath = relpath.replace("\\", "/").strip("/")
    parts = [p for p in relpath.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if ":" in parts[0]:
        return None
    return "/".join(parts)


# ------------------------------------------------------------------ 索引
class Index:
    def __init__(self, db_path):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS files (
                   relpath TEXT PRIMARY KEY,
                   sha256 TEXT, size INTEGER, message_id INTEGER,
                   mtime REAL, direction TEXT,
                   tombstone INTEGER DEFAULT 0, updated_at REAL)""")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self.conn.commit()

    def get(self, relpath):
        row = self.conn.execute(
            "SELECT * FROM files WHERE relpath=?", (relpath,)).fetchone()
        return dict(row) if row else None

    def all(self):
        return {r["relpath"]: dict(r) for r in
                self.conn.execute("SELECT * FROM files")}

    def upsert(self, relpath, sha256, size, message_id, mtime, direction,
               tombstone=0):
        self.conn.execute(
            """INSERT INTO files VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(relpath) DO UPDATE SET
                 sha256=excluded.sha256, size=excluded.size,
                 message_id=excluded.message_id, mtime=excluded.mtime,
                 direction=excluded.direction, tombstone=excluded.tombstone,
                 updated_at=excluded.updated_at""",
            (relpath, sha256, size, message_id, mtime, direction,
             tombstone, time.time()))
        self.conn.commit()

    def mark_tombstone(self, relpath):
        self.conn.execute(
            "UPDATE files SET tombstone=1, updated_at=? WHERE relpath=?",
            (time.time(), relpath))
        self.conn.commit()

    def close(self):
        self.conn.close()


# ------------------------------------------------------------------ 掃描
def scan_local(sync_dir, index):
    """回 {relpath: {path,size,mtime,sha256}}；sha 用索引快取（size+mtime 未變）。"""
    found = {}
    oversize = []
    for root, dirs, names in os.walk(sync_dir):
        dirs[:] = [d for d in dirs if not is_skipped(d)]
        for name in names:
            if is_skipped(name):
                continue
            path = os.path.join(root, name)
            relpath = os.path.relpath(path, sync_dir).replace(os.sep, "/")
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size > MAX_FILE_SIZE:
                oversize.append(relpath)
                continue
            rec = index.get(relpath)
            # sha 快取只認 size + mtime 完全相同；放寬容差會漏掉
            # 同大小、快速連改的檔案（衝突判斷會誤判成本機沒改）
            if (rec and rec["size"] == st.st_size
                    and rec["mtime"] == st.st_mtime
                    and rec["sha256"]):
                sha = rec["sha256"]
            else:
                sha = sha256_file(path)
            found[relpath] = {"path": path, "size": st.st_size,
                              "mtime": st.st_mtime, "sha256": sha}
    return found, oversize


async def scan_remote(client, channel):
    """回 {relpath: {message_id, sha256, size, message}}，同路徑取最新訊息。

    本程式上傳的（caption 有標記）用標記路徑；手機手動傳進頻道的檔案
    用檔名當路徑、sha256 未知（下載後計算）。
    """
    remote = {}
    async for msg in client.iter_messages(channel):
        if not getattr(msg, "media", None):
            continue
        parsed = parse_caption(getattr(msg, "message", "") or "")
        if parsed:
            relpath, sha = parsed
        else:
            fname = getattr(getattr(msg, "file", None), "name", None)
            if not fname:
                continue
            relpath, sha = fname, None
        relpath = safe_relpath(relpath)
        if not relpath:
            continue
        old = remote.get(relpath)
        if old and old["message_id"] > msg.id:
            continue
        size = getattr(getattr(msg, "file", None), "size", None)
        remote[relpath] = {"message_id": msg.id, "sha256": sha,
                           "size": size, "message": msg}
    return remote


# ------------------------------------------------------------------ 同步一輪
async def _with_flood_retry(coro_factory, what):
    from telethon.errors import FloodWaitError
    for attempt in range(4):
        try:
            return await coro_factory()
        except FloodWaitError as e:
            wait = e.seconds + 1
            log(f"⚠️ {what} 觸發 flood wait，等 {wait} 秒再試")
            await asyncio.sleep(wait)
    raise RuntimeError(f"{what} flood wait 重試次數用完")


def conflict_path(sync_dir, relpath):
    folder, name = os.path.split(relpath)
    stem, ext = os.path.splitext(name)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    new_name = f"{stem} (衝突 {stamp}){ext}"
    return os.path.join(sync_dir, folder, new_name)


async def sync_once(client, channel, sync_dir, index):
    """跑一輪雙向同步。回統計 dict。"""
    os.makedirs(sync_dir, exist_ok=True)
    stats = {"uploaded": 0, "downloaded": 0, "conflicts": 0,
             "tombstones": 0, "skipped_oversize": 0}
    local, oversize = scan_local(sync_dir, index)
    for relpath in oversize:
        log(f"⚠️ 跳過超過 2GB 的檔案：{relpath}")
        stats["skipped_oversize"] += 1
    remote = await scan_remote(client, channel)

    # ---- 下載：頻道有、本機沒有或頻道較新
    for relpath, r in sorted(remote.items()):
        rec = index.get(relpath)
        loc = local.get(relpath)
        if loc and r["sha256"] and loc["sha256"] == r["sha256"]:
            # 兩邊相同，只補索引
            if not rec or rec["message_id"] != r["message_id"] or rec["tombstone"]:
                index.upsert(relpath, loc["sha256"], loc["size"],
                             r["message_id"], loc["mtime"], "sync")
            continue
        if rec and rec["message_id"] == r["message_id"] and loc:
            continue  # 已同步過這則訊息
        if rec and rec["tombstone"] and rec["message_id"] == r["message_id"]:
            continue  # 本機刪過、頻道沒新版：不復活
        if rec and not loc and rec["message_id"] == r["message_id"]:
            continue  # 本機剛刪（tombstone 待記）、頻道沒新版：不復活
        if r["size"] and r["size"] > MAX_FILE_SIZE:
            log(f"⚠️ 跳過頻道超過 2GB 的檔案：{relpath}")
            stats["skipped_oversize"] += 1
            continue
        local_changed = bool(loc and rec and loc["sha256"] != rec["sha256"])
        remote_changed = bool(rec and r["sha256"] and r["sha256"] != rec["sha256"])
        is_conflict = local_changed and remote_changed
        dest = (conflict_path(sync_dir, relpath) if is_conflict
                else os.path.join(sync_dir, *relpath.split("/")))
        os.makedirs(os.path.dirname(dest) or sync_dir, exist_ok=True)
        tmp = dest + ".part"
        log(f"⬇️ 下載 {relpath}" + ("（衝突副本）" if is_conflict else ""))
        await _with_flood_retry(
            lambda: client.download_media(r["message"], file=tmp),
            f"下載 {relpath}")
        got_sha = sha256_file(tmp)
        if r["sha256"] and got_sha != r["sha256"]:
            os.remove(tmp)
            log(f"❌ 下載驗證失敗（sha256 不符），已丟棄：{relpath}")
            continue
        os.replace(tmp, dest)
        stats["conflicts" if is_conflict else "downloaded"] += 1
        if not is_conflict:
            st = os.stat(dest)
            index.upsert(relpath, got_sha, st.st_size, r["message_id"],
                         st.st_mtime, "download")
            local[relpath] = {"path": dest, "size": st.st_size,
                              "mtime": st.st_mtime, "sha256": got_sha}

    # ---- 上傳：本機有、頻道沒有或本機較新
    for relpath, loc in sorted(local.items()):
        rec = index.get(relpath)
        r = remote.get(relpath)
        if r and r["sha256"] == loc["sha256"]:
            continue
        if rec and rec["sha256"] == loc["sha256"] and not rec["tombstone"]:
            continue  # 已上傳過且未改
        log(f"⬆️ 上傳 {relpath}（{loc['size'] / 1024:.0f} KB）")
        msg = await _with_flood_retry(
            lambda: client.send_file(
                channel, loc["path"], force_document=True,
                caption=make_caption(relpath, loc["sha256"])),
            f"上傳 {relpath}")
        index.upsert(relpath, loc["sha256"], loc["size"], msg.id,
                     loc["mtime"], "upload")
        stats["uploaded"] += 1

    # ---- tombstone：索引有、本機已刪 → 只記號，不刪頻道
    for relpath, rec in index.all().items():
        if relpath not in local and not rec["tombstone"]:
            index.mark_tombstone(relpath)
            stats["tombstones"] += 1
            log(f"🗑 本機已刪（頻道保留，不跟著刪）：{relpath}")
    return stats


# ------------------------------------------------------------------ 設定/登入
def config_path():
    return os.path.join(base_dir(), "config.json")


def load_config():
    path = config_path()
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return None


def save_config(cfg):
    with open(config_path(), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def interactive_setup():
    print("=== 第一次設定 ===")
    print("api_id / api_hash 在 my.telegram.org → API development tools")
    print("（就是之前建 muse-intake app 那頁的值）")
    api_id = int(input("api_id（數字）：").strip())
    api_hash = getpass.getpass("api_hash（輸入不顯示）：").strip()
    default_dir = os.path.join(base_dir(), "sync")
    sync_dir = input(f"同步資料夾路徑（Enter 用預設 {default_dir}）：").strip()
    cfg = {"api_id": api_id, "api_hash": api_hash,
           "sync_dir": sync_dir or default_dir,
           "channel_title": CHANNEL_TITLE,
           "interval_seconds": DEFAULT_INTERVAL}
    save_config(cfg)
    print("設定已存 config.json（不要把這個資料夾分享給任何人）")
    return cfg


def proxy_from_env():
    """環境有 HTTP proxy 才用（VM 測試需要；哥電腦直連回 None）。"""
    import urllib.parse
    raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    if not raw:
        return None
    u = urllib.parse.urlparse(raw)
    if not u.hostname or not u.port:
        return None
    try:
        from python_socks import ProxyType
    except ImportError:
        return None
    return (ProxyType.HTTP, u.hostname, u.port, True,
            urllib.parse.unquote(u.username or ""),
            urllib.parse.unquote(u.password or ""))


def make_client(cfg):
    from telethon import TelegramClient
    session = os.path.join(base_dir(), "tg_sync")
    return TelegramClient(session, cfg["api_id"], cfg["api_hash"],
                          proxy=proxy_from_env())


async def ensure_login(client):
    from telethon.errors import SessionPasswordNeededError
    await client.connect()
    if await client.is_user_authorized():
        return
    phone = input("手機號（含國碼，例如 +8869xxxxxxxx）：").strip()
    await client.send_code_request(phone)
    code = input("登入碼（Telegram App 收到的）：").strip()
    try:
        await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        password = getpass.getpass("兩步驟驗證密碼（輸入不顯示）：")
        await client.sign_in(password=password)
    log("✅ 登入成功，之後不用再登入")


async def ensure_channel(client, cfg):
    """找或建私人頻道「MUSE同步」。"""
    title = cfg.get("channel_title", CHANNEL_TITLE)
    if cfg.get("channel_id"):
        try:
            return await client.get_entity(cfg["channel_id"])
        except Exception:
            pass
    async for dialog in client.iter_dialogs():
        if dialog.is_channel and dialog.title == title:
            cfg["channel_id"] = dialog.id
            save_config(cfg)
            log(f"找到同步頻道「{title}」")
            return dialog.entity
    from telethon.tl.functions.channels import CreateChannelRequest
    result = await client(CreateChannelRequest(
        title=title, about="電腦資料夾雙向同步倉庫（tg_sync）",
        megagroup=False))
    channel = result.chats[0]
    cfg["channel_id"] = int(f"-100{channel.id}")
    save_config(cfg)
    log(f"已建立私人同步頻道「{title}」")
    return channel


# ------------------------------------------------------------------ 主程式
async def run(cfg, once=False):
    client = make_client(cfg)
    index = Index(os.path.join(base_dir(), "sync_index.db"))
    sync_dir = cfg["sync_dir"]
    os.makedirs(sync_dir, exist_ok=True)
    await ensure_login(client)
    channel = await ensure_channel(client, cfg)
    log(f"同步資料夾：{sync_dir}")
    log(f"同步頻道：「{cfg.get('channel_title', CHANNEL_TITLE)}」"
        f"（每 {cfg.get('interval_seconds', DEFAULT_INTERVAL)} 秒掃一次，"
        "Ctrl+C 結束）")
    try:
        while True:
            try:
                if not client.is_connected():
                    await client.connect()
                stats = await sync_once(client, channel, sync_dir, index)
                if any(stats.values()):
                    log(f"本輪完成：上傳 {stats['uploaded']}、"
                        f"下載 {stats['downloaded']}、衝突 {stats['conflicts']}、"
                        f"本機刪除記號 {stats['tombstones']}")
            except (ConnectionError, OSError) as e:
                log(f"⚠️ 連線中斷（{type(e).__name__}），稍後重連")
                try:
                    await client.disconnect()
                except Exception:
                    pass
            if once:
                break
            await asyncio.sleep(cfg.get("interval_seconds", DEFAULT_INTERVAL))
    except KeyboardInterrupt:
        log("收到 Ctrl+C，結束同步")
    finally:
        index.close()
        await client.disconnect()


def show_status():
    cfg = load_config()
    if not cfg:
        print("尚未設定，先直接執行程式完成第一次設定。")
        return
    print(f"同步資料夾：{cfg['sync_dir']}")
    print(f"同步頻道：{cfg.get('channel_title', CHANNEL_TITLE)}")
    db = os.path.join(base_dir(), "sync_index.db")
    if not os.path.isfile(db):
        print("索引尚不存在（還沒同步過）。")
        return
    index = Index(db)
    rows = index.all()
    print(f"索引共 {len(rows)} 個檔案：")
    for relpath, rec in sorted(rows.items()):
        mark = "（本機已刪，頻道保留）" if rec["tombstone"] else ""
        print(f"  {relpath}  {rec['size']} bytes  方向={rec['direction']}{mark}")
    index.close()


def main():
    parser = argparse.ArgumentParser(description="Telegram 資料夾雙向同步")
    parser.add_argument("--once", action="store_true", help="跑一輪同步就結束")
    parser.add_argument("--status", action="store_true", help="看索引狀態")
    parser.add_argument("--setup", action="store_true", help="重新跑第一次設定")
    args = parser.parse_args()
    if args.status:
        show_status()
        return
    cfg = None if args.setup else load_config()
    if not cfg:
        cfg = interactive_setup()
    try:
        asyncio.run(run(cfg, once=args.once))
    except KeyboardInterrupt:
        log("結束")


if __name__ == "__main__":
    main()
