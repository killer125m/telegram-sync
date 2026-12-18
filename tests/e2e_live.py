#!/usr/bin/env python3
"""真實端對端驗證（需哥批准後才跑寫入部分）。

用 VM 已登入的 MTProto session（telegram-channel/.credentials）：
1. 查私人頻道「MUSE同步」是否存在（不建、不刪任何東西）
2. --yes 才執行：找不到就建立 → 清掉舊的 e2e 測試訊息 →
   上傳小測試檔（caption 帶 tg_sync 標記）→ scan_remote 讀回 →
   下載比對 sha256 → 刪除測試訊息 → 回報 JSON

不碰「MUSE轉傳」。不印 api_hash / session / 手機號。
用法：
    python3 tests/e2e_live.py          # 只查頻道現況（唯讀）
    python3 tests/e2e_live.py --yes    # 完整驗證（哥批准後）
"""

import asyncio
import hashlib
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SYNC_DIR = os.path.dirname(HERE)
CHANNEL_DIR = os.path.expanduser("~/workspace/telegram-channel")
sys.path.insert(0, SYNC_DIR)
sys.path.insert(0, CHANNEL_DIR)

import mtproto_intake as intake  # noqa: E402
import tg_sync  # noqa: E402

CHANNEL_TITLE = "MUSE同步"
TEST_RELPATH = "e2e-test/驗證檔.txt"
TEST_BODY = "tg_sync e2e 驗證\n".encode("utf-8") * 64


async def find_channel(client):
    async for dialog in client.iter_dialogs():
        if dialog.is_channel and dialog.title == CHANNEL_TITLE:
            return dialog.entity
    return None


async def main():
    do_write = "--yes" in sys.argv[1:]
    client = intake.make_client()
    await intake._connect_authorized(client)
    report = {"channel_title": CHANNEL_TITLE, "write_mode": do_write}
    try:
        channel = await find_channel(client)
        report["channel_exists"] = channel is not None
        if channel is not None:
            msgs = []
            async for msg in client.iter_messages(channel, limit=20):
                parsed = tg_sync.parse_caption(msg.message or "")
                msgs.append({
                    "id": msg.id,
                    "relpath": parsed[0] if parsed else None,
                    "file": getattr(getattr(msg, "file", None), "name", None),
                    "size": getattr(getattr(msg, "file", None), "size", None),
                })
            report["recent_messages"] = msgs
        if not do_write:
            print(json.dumps(report, ensure_ascii=False))
            return

        if channel is None:
            from telethon.tl.functions.channels import CreateChannelRequest
            result = await client(CreateChannelRequest(
                title=CHANNEL_TITLE,
                about="電腦資料夾雙向同步倉庫（tg_sync）",
                megagroup=False))
            channel = result.chats[0]
            report["channel_created"] = True

        # 清掉舊 e2e 測試訊息（只刪 caption 路徑為 TEST_RELPATH 的）
        cleaned = []
        async for msg in client.iter_messages(channel):
            parsed = tg_sync.parse_caption(msg.message or "")
            if parsed and parsed[0] == TEST_RELPATH:
                await msg.delete()
                cleaned.append(msg.id)
        report["cleaned_old_test_ids"] = cleaned

        sha = hashlib.sha256(TEST_BODY).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "驗證檔.txt")
            with open(src, "wb") as fh:
                fh.write(TEST_BODY)
            sent = await client.send_file(
                channel, src, caption=tg_sync.make_caption(TEST_RELPATH, sha))
            report["uploaded_message_id"] = sent.id

            remote = await tg_sync.scan_remote(client, channel)
            entry = remote.get(TEST_RELPATH)
            report["scan_remote_found"] = entry is not None
            report["caption_sha_match"] = bool(entry and entry["sha256"] == sha)

            dst = os.path.join(tmp, "downloaded.txt")
            await client.download_media(entry["message"], file=dst)
            with open(dst, "rb") as fh:
                got = fh.read()
            report["download_sha_match"] = (
                hashlib.sha256(got).hexdigest() == sha)

            await sent.delete()
            report["test_message_deleted"] = True
        report["ok"] = bool(report.get("scan_remote_found")
                            and report.get("caption_sha_match")
                            and report.get("download_sha_match"))
        print(json.dumps(report, ensure_ascii=False))
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
