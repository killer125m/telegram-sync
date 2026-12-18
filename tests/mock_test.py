#!/usr/bin/env python3
"""mock 測試同步邏輯：上傳/下載判斷、衝突、tombstone、跳過暫存檔。"""
import asyncio
import hashlib
import os
import sys
import tempfile
from types import SimpleNamespace

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.expanduser("~/workspace/telegram-channel/vendor"))
import tg_sync


class FakeClient:
    """假頻道：messages 存 (id, caption, filename, content)。"""

    def __init__(self):
        self.messages = []
        self.next_id = 1
        self.sent = []

    def add_remote(self, caption, filename, content):
        msg = SimpleNamespace(
            id=self.next_id, message=caption, media=True,
            file=SimpleNamespace(name=filename, size=len(content)),
            _content=content)
        self.next_id += 1
        self.messages.append(msg)
        return msg

    async def iter_messages(self, channel):
        for msg in reversed(self.messages):
            yield msg

    async def send_file(self, channel, path, force_document=True, caption=None):
        with open(path, "rb") as f:
            content = f.read()
        msg = self.add_remote(caption, os.path.basename(path), content)
        self.sent.append(os.path.basename(path))
        return msg

    async def download_media(self, msg, file=None):
        with open(file, "wb") as f:
            f.write(msg._content)
        return file


def sha(b):
    return hashlib.sha256(b).hexdigest()


def write(sync_dir, relpath, content):
    path = os.path.join(sync_dir, *relpath.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)
    return path


def run_sync(client, sync_dir, index):
    return asyncio.run(tg_sync.sync_once(client, object(), sync_dir, index))


passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name}")


with tempfile.TemporaryDirectory() as td:
    sync_dir = os.path.join(td, "sync")
    os.makedirs(sync_dir)
    index = tg_sync.Index(os.path.join(td, "idx.db"))
    client = FakeClient()

    # 1. 本機新檔（含子資料夾）上傳，暫存檔跳過
    write(sync_dir, "a.txt", b"hello")
    write(sync_dir, "sub/b.bin", b"\x00\x01\x02")
    write(sync_dir, "x.tmp", b"tmp")
    write(sync_dir, "~$doc.docx", b"lock")
    write(sync_dir, "desktop.ini", b"ini")
    stats = run_sync(client, sync_dir, index)
    check("上傳 2 個新檔", stats["uploaded"] == 2)
    check("暫存檔沒上傳", not any(
        n in client.sent for n in ("x.tmp", "~$doc.docx", "desktop.ini")))
    check("caption 帶路徑與 sha", tg_sync.parse_caption(
        client.messages[0].message) is not None)

    # 2. 再跑一輪不重複上傳/下載
    stats = run_sync(client, sync_dir, index)
    check("第二輪無動作", stats["uploaded"] == 0 and stats["downloaded"] == 0)

    # 3. 頻道新檔下載回本機（含手動傳的無標記檔）
    client.add_remote(tg_sync.make_caption("c/d.txt", sha(b"remote")),
                      "d.txt", b"remote")
    client.add_remote("", "phone.jpg", b"jpgdata")
    stats = run_sync(client, sync_dir, index)
    check("下載 2 個頻道新檔", stats["downloaded"] == 2)
    check("子資料夾路徑正確", open(os.path.join(
        sync_dir, "c", "d.txt"), "rb").read() == b"remote")
    check("手動傳的檔也下載", os.path.isfile(
        os.path.join(sync_dir, "phone.jpg")))

    # 4. 本機改檔重新上傳
    write(sync_dir, "a.txt", b"hello v2")
    stats = run_sync(client, sync_dir, index)
    check("改檔重新上傳", stats["uploaded"] == 1)

    # 5. 本機刪檔：tombstone，不刪頻道、不復活
    os.remove(os.path.join(sync_dir, "sub", "b.bin"))
    before = len(client.messages)
    stats = run_sync(client, sync_dir, index)
    check("刪檔記 tombstone", stats["tombstones"] == 1)
    check("頻道訊息沒被刪", len(client.messages) == before)
    stats = run_sync(client, sync_dir, index)
    check("刪掉的檔不復活", stats["downloaded"] == 0 and not os.path.exists(
        os.path.join(sync_dir, "sub", "b.bin")))

    # 6. 衝突：兩邊都改 → 頻道版變衝突副本，本機版上傳
    write(sync_dir, "a.txt", b"local v3")
    client.add_remote(tg_sync.make_caption("a.txt", sha(b"remote v3")),
                      "a.txt", b"remote v3")
    stats = run_sync(client, sync_dir, index)
    conflicts = [n for n in os.listdir(sync_dir) if "衝突" in n]
    check("衝突產生副本", stats["conflicts"] == 1 and len(conflicts) == 1)
    check("本機版沒被覆蓋", open(os.path.join(
        sync_dir, "a.txt"), "rb").read() == b"local v3")
    check("衝突副本是頻道版", open(os.path.join(
        sync_dir, conflicts[0]), "rb").read() == b"remote v3")
    check("本機版照常上傳", stats["uploaded"] >= 1)

    # 7. 路徑穿越防護
    check("拒絕 .. 路徑", tg_sync.safe_relpath("../evil.txt") is None)
    check("拒絕絕對路徑穿越", tg_sync.safe_relpath("a/../../evil") is None)
    check("正常路徑通過", tg_sync.safe_relpath("a/b.txt") == "a/b.txt")

    # 8. 下載 sha 不符丟棄
    client.add_remote(tg_sync.make_caption("bad.txt", sha(b"expected")),
                      "bad.txt", b"tampered")
    run_sync(client, sync_dir, index)
    check("sha 不符不落地", not os.path.exists(
        os.path.join(sync_dir, "bad.txt")))

    index.close()

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
