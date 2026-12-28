#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Liu auto token — Telegram SMS Relay Bot (multi-user, inline menus)
Part 4 of 4: channel polling loop, SMS dispatch, main loop, entry point
All emojis are premium <tg-emoji> tags.
Incoming SMS monitor polls Firebase messages/{deviceId} for only the user's
selected device and relays today's new incoming messages (Asia/Kolkata timezone)
to the user's channel in the requested format.
"""

import os
import time
import re
import html
import json
import threading
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from tg_bot_part1 import (
    BotConfig, TelegramClient, SMSParser, FirebaseClient, pe, pg,
    BOT_OWNER_ID, ADMIN_ID, BOT_TOKEN,
    secure_read_json, secure_write_json, LOG_FILE,
)
from tg_bot_part2 import UserSession, handle_setup_text
from tg_bot_part3 import handle_callback, verify_admin

KOLKATA_TZ = timezone(timedelta(hours=5, minutes=30))


def log_event(event: str, chat_id: Optional[str] = None, data: Optional[Dict[str, Any]] = None):
    """Append a structured log entry to encrypted logs file."""
    entry = {
        "time": datetime.now(KOLKATA_TZ).isoformat(),
        "event": event,
    }
    if chat_id is not None:
        entry["chat_id"] = str(chat_id)
    if data:
        entry["data"] = data
    try:
        logs = secure_read_json(LOG_FILE, [])
        if not isinstance(logs, list):
            logs = []
        logs.append(entry)
        if len(logs) > 5000:
            logs = logs[-5000:]
        secure_write_json(LOG_FILE, logs)
    except Exception as e:
        print(f"[LOG WRITE ERROR] {e}")


class SMSRelayBot:
    def __init__(self, token: str):
        self.token = token
        self.cfg = BotConfig()
        self.tg = TelegramClient(token)
        self.session = UserSession(self.cfg)
        # load persisted processed message ids, keyed per USER+DEVICE ("cid:device")
        # so each user's baseline is fully isolated from every other user
        saved = self.cfg.get("processed_ids", {})
        # saved format: {"cid:deviceId": ["id1", "id2", ...]}
        self.processed_ids: Dict[str, set] = {}
        for k, ids in saved.items():
            if ":" in k:  # only new per-user keys; drop legacy device-only keys
                self.processed_ids[k] = set(ids)
        self.polling_prev: Dict[str, bool] = {}  # state_key ("cid:device") -> baseline done
        # load persisted polling state so it survives restarts
        saved_polling = self.cfg.get("polling_state", {})
        self.session.polling = {k: bool(v) for k, v in saved_polling.items()}
        # pending outgoing SMS requests: chat_id -> {"text":..., "time":..., "channel":...}
        # tracks requests that came into a channel but haven't been confirmed sent
        self.pending_requests: Dict[str, Dict] = {}
        self._pending_lock = threading.Lock()
        self.monitor_thread: Optional[threading.Thread] = None

    def save_processed_ids(self):
        self.cfg.set("processed_ids", {k: list(v) for k, v in self.processed_ids.items()})

    # ------------------------------------------------------------------ #
    # admin helper (force-join removed)
    # ------------------------------------------------------------------ #
    def is_bot_admin(self, chat_id: str) -> bool:
        """True if user is the configured admin."""
        return str(chat_id) == str(ADMIN_ID)

    def check_force_join(self, chat_id: str) -> bool:
        """Force-join disabled; always allow."""
        return True

    # ------------------------------------------------------------------ #

    def handle_text(self, chat_id: str, text: str, msg_id: int, from_user: Optional[Dict[str, Any]] = None):
        st = self.session.ensure_state(chat_id)
        if from_user:
            ud = self.session.user_data(chat_id)
            uname = from_user.get("username")
            if uname and ud.get("username") != uname:
                ud["username"] = uname
                self.session.save_user(chat_id, ud)
        log_event("message", chat_id, {"text": text[:100]})
        if text.startswith("/"):
            self.handle_command(chat_id, text, msg_id, st)
        else:
            handle_setup_text(self.session, self.tg, chat_id, text, msg_id)

    def handle_command(self, chat_id: str, text: str, msg_id: int, st: Dict[str, Any]):
        print(f"[CMD] chat={chat_id} cmd={text[:50]}")
        parts = text.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd == "/start":
            print(f"[CMD] calling handle_start for chat={chat_id}")
            from tg_bot_part2 import handle_start
            try:
                handle_start(self.session, self.tg, chat_id, msg_id)
                print(f"[CMD] handle_start returned OK for chat={chat_id}")
            except Exception as e:
                print(f"[CMD] handle_start ERROR for chat={chat_id}: {e}")
                import traceback
                traceback.print_exc()
            return

        if cmd == "/status":
            from tg_bot_part2 import handle_status
            handle_status(self.session, self.tg, chat_id, msg_id)
            return

        if cmd == "/sims":
            ud = self.session.user_data(chat_id)
            sims = ud.get("sims", {})
            if sims:
                txt = f"{pe('phone')} <b>Parsed sim numbers:</b>\n" + "\n".join(
                    f"  • SIM <b>{k}</b>: <code>{v}</code>" for k, v in sims.items()
                )
            else:
                txt = f"{pe('warning')} <b>No sim numbers parsed yet.</b>"
            self.tg.send_message(chat_id, txt, reply_to=msg_id)
            return

        if cmd == "/addsim":
            ud = self.session.user_data(chat_id)
            if len(args) < 2 or args[0] not in ("1", "2"):
                self.tg.send_message(
                    chat_id,
                    f"<b>Usage:</b> /addsim 1 <number>  or  /addsim 2 <number>",
                    reply_to=msg_id,
                )
                return
            num = re.sub(r"[\s\-]", "", args[1])
            ud.setdefault("sims", {})[int(args[0])] = num
            self.session.save_user(chat_id, ud)
            self.tg.send_message(
                chat_id, f"{pe('check')} <b>SIM {args[0]} registered: {num}.</b>", reply_to=msg_id
            )
            return

        if cmd == "/reset":
            from tg_bot_part2 import reset_state
            reset_state(self.session.states, chat_id)
            self.session.set_polling(chat_id, False)
            self.session.set_admin_verified(chat_id, False)
            self.tg.send_message(
                chat_id, f"{pe('repeat')} <b>Setup reset.</b> /start to begin again.", reply_to=msg_id
            )
            return

        if cmd == "/testsend":
            ud = self.session.user_data(chat_id)
            url = ud.get("url")
            key = ud.get("key")
            device = ud.get("device")
            sim = int(ud.get("sim", 1))
            if not (url and key is not None and device):
                self.tg.send_message(
                    chat_id, f"{pe('warning')} <b>Not configured yet.</b> Set Firebase URL, device and channel first.", reply_to=msg_id
                )
                return
            fb = FirebaseClient(url, key)
            ok, resp = fb.send_sms(device, sim, "+916306578462", "hii")
            if ok:
                self.tg.send_message(
                    chat_id, f"{pe('check')} <b>Test SMS sent successfully.</b>\nTo: +916306578462\nSim: {sim}", reply_to=msg_id
                )
            else:
                self.tg.send_message(
                    chat_id, f"{pe('cross')} <b>Test send failed:</b> {resp}", reply_to=msg_id
                )
            return

        if cmd == "/health":
            ud = self.session.user_data(chat_id)
            url = ud.get("url")
            key = ud.get("key")
            fb = FirebaseClient(url, "") if url else None
            fb_ok = fb.test_open() if fb else False
            self.tg.send_message(
                chat_id,
                f"{pe('clock')} <b>🏥 Health check.</b>\n"
                f"Firebase open: <b>{fb_ok}</b>\n"
                f"Telegram: <b>ok</b>\n"
                f"Polling: <b>{self.session.polling.get(chat_id, False)}</b>\n"
                f"Sents: <b>{self.session.stats_for(chat_id).get('sents',0)}</b>  "
                f"Fails: <b>{self.session.stats_for(chat_id).get('fails',0)}</b>",
                reply_to=msg_id,
            )
            return

        if cmd == "/broadcast":
            if not self.is_bot_admin(chat_id):
                self.tg.send_message(
                    chat_id,
                    f"{pe('ban')} <b>Admin only.</b> You are not a bot admin.",
                    reply_to=msg_id,
                )
                return
            parts = text.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                self.tg.send_message(
                    chat_id,
                    f"{pe('keyboard')} <b>Usage:</b> <code>/broadcast your message here</code>",
                    reply_to=msg_id,
                )
                return
            broadcast_text = parts[1].strip()
            self._do_broadcast(chat_id, broadcast_text, reply_to=msg_id)
            return

        if cmd == "/pending":
            with self._pending_lock:
                pr = self.pending_requests.get(chat_id)
            if not pr:
                self.tg.send_message(
                    chat_id,
                    f"{pe('check')} <b>No pending requests.</b> All your channel SMS requests have been picked up.",
                    reply_to=msg_id,
                )
                return
            age = int(time.time() - pr["time"])
            self.tg.send_message(
                chat_id,
                f"{pe('clock')} <b>Pending Request</b>\n"
                f"To: <code>{pr['to']}</code>\n"
                f"Channel: <code>{pr['channel']}</code>\n"
                f"Body: <code>{pr['body']}</code>\n"
                f"Age: <b>{age}s</b>\n\n"
                f"Hit {pe('power')} Start Polling to fire it out.",
                reply_to=msg_id,
            )
            return

        self.tg.send_message(
            chat_id,
            f"{pe('bulb')} <b>Use the menu buttons.</b> /start /status /sims /addsim /reset /health /testsend /broadcast /pending",
            reply_to=msg_id,
        )

    def _do_broadcast(self, from_chat_id: str, text: str, reply_to: Optional[int] = None):
        """Admin-only broadcast to all users + force channel. Reports results."""
        users = self.cfg.get("users", {})
        targets = [str(cid) for cid in users]
        # deduplicate
        targets = list(dict.fromkeys(targets))
        log_event("broadcast", from_chat_id, {
            "targets": len(targets),
            "text": text[:200],
        })

        sent = 0
        failed = 0
        for tid in targets:
            ok, resp = self.tg.send_message(tid, text)
            if ok:
                sent += 1
            else:
                failed += 1
                print(f"[BCAST FAIL] {tid}: {resp}")
            time.sleep(0.05)

        self.tg.send_message(
            from_chat_id,
            f"{pe('glow')} <b>Broadcast complete.</b>\n"
            f"Sent: <b>{sent}</b> | Failed: <b>{failed}</b> | Total: <b>{len(targets)}</b>",
            reply_to=reply_to,
        )
        log_event("broadcast_done", from_chat_id, {"sent": sent, "failed": failed, "total": len(targets)})
        print(f"[BROADCAST] sent={sent} failed={failed} total={len(targets)}")

    def handle_channel_post(self, post: Dict[str, Any]):
        chat = post.get("chat", {})
        channel_id = str(chat.get("id"))
        text = post.get("text") or post.get("caption") or ""
        msg_id = post.get("message_id")

        print(f"[CHANNEL_POST] channel={channel_id} text_len={len(text)}")

        parsed = SMSParser.parse(text)
        print(f"[CHANNEL_POST] parsed={parsed}")
        if not parsed:
            return

        users = self.cfg.get("users", {})
        owner_chat_id = None
        for cid, ud in users.items():
            if str(ud.get("channel", "")) == channel_id:
                owner_chat_id = cid
                break
        print(f"[CHANNEL_POST] owner_chat_id={owner_chat_id} polling={self.session.polling.get(owner_chat_id, False) if owner_chat_id else None}")
        if not owner_chat_id:
            return

        # Register this as a pending request (tracks if it gets picked up)
        with self._pending_lock:
            self.pending_requests[owner_chat_id] = {
                "channel": channel_id,
                "to": parsed["to"],
                "body": parsed["body"][:120],
                "time": time.time(),
                "msg_id": msg_id,
            }

        if not self.session.polling.get(owner_chat_id, False):
            # Polling is OFF — request was NOT picked up
            self.tg.send_message(
                owner_chat_id,
                f"{pe('cross')} <b>Request not picked up.</b>\n"
                f"Your 📱 Intercepted Outgoing SMS in channel <code>{channel_id}</code> "
                f"was received but <b>polling is OFF</b>.\n"
                f"Hit {pe('power')} Start Polling to fire it out.",
            )
            return

        ud = self.session.user_data(owner_chat_id)
        url = ud.get("url")
        key = ud.get("key")
        device = ud.get("device")
        sim = int(ud.get("sim", 1))
        print(f"[CHANNEL_POST] url={'yes' if url else 'no'} key={'yes' if key is not None else 'no'} device={device} sim={sim}")
        if not (url and key is not None and device):
            return

        self.session.increment_stat(owner_chat_id, "parsed")
        log_event("sms_received", owner_chat_id, {
            "channel": channel_id,
            "to": parsed["to"],
            "body": parsed["body"][:120],
        })

        def _send():
            fb = FirebaseClient(url, key)
            ok, resp = fb.send_sms(device, sim, parsed["to"], parsed["body"])
            with self.session.stats_lock:
                if ok:
                    self.session.stats_for(owner_chat_id)["sents"] += 1
                else:
                    self.session.stats_for(owner_chat_id)["fails"] += 1
            # Remove from pending once processed (success or fail = picked up)
            with self._pending_lock:
                self.pending_requests.pop(owner_chat_id, None)
            if ok:
                log_event("sms_sent", owner_chat_id, {
                    "to": parsed["to"],
                    "sim": sim,
                    "channel": channel_id,
                })
                self.tg.send_message(
                    channel_id,
                    f"{pe('check')} <b>Sent successfully.</b> {pe('check2')}\n"
                    f"To: <code>{parsed['to']}</code>\n"
                    f"Sim: <b>{sim}</b>\n"
                    f"Body: <code>{parsed['body'][:120]}</code>",
                    reply_to=msg_id,
                )
            else:
                log_event("sms_send_fail", owner_chat_id, {
                    "to": parsed["to"],
                    "sim": sim,
                    "channel": channel_id,
                    "error": resp[:200],
                })
                self.tg.send_message(
                    channel_id,
                    f"{pe('cross')} <b>Send failed to {parsed['to']} (sim {sim}).</b>\n{resp}",
                    reply_to=msg_id,
                )

        self.session.executor.submit(_send)

    def monitor_incoming_sms(self):
        """Background thread: polls Firebase messages/{deviceId} for each user
        in parallel and relays NEW incoming SMS to that user's own channel.
        State is keyed per-user ("cid:device") so baselines never collide.
        Only sends NEW messages (never re-sends old ones) using a persisted
        processed-ids set. When polling starts (or restarts), marks all existing
        messages as processed (baseline) without sending anything. Stopping
        polling clears the baseline so a later start re-baselines."""
        print("[SMS MONITOR] thread started.")
        from concurrent.futures import ThreadPoolExecutor
        executor = ThreadPoolExecutor(max_workers=8)
        while True:
            try:
                users = self.cfg.get("users", {})
                # Build a fetch job per fully-configured user
                jobs = []  # (state_key, cid, device, channel, url, key)
                for cid, ud in users.items():
                    channel = ud.get("channel")
                    device = ud.get("device")
                    url = ud.get("url")
                    key = ud.get("key")
                    if not (url and key is not None and device and channel):
                        continue
                    polling_now = self.session.polling.get(cid, False)
                    state_key = f"{cid}:{device}"
                    if not polling_now:
                        # polling stopped: clear baseline so a future start re-baselines
                        if state_key in self.processed_ids:
                            del self.processed_ids[state_key]
                            self.save_processed_ids()
                            print(f"[SMS MONITOR] {state_key}: polling stopped, baseline cleared")
                        self.polling_prev.pop(state_key, None)
                        continue
                    jobs.append((state_key, cid, device, channel, url, key))

                if jobs:
                    def _fetch(job):
                        state_key, cid, device, channel, url, key = job
                        # short timeout + single retry so one slow/hanging
                        # Firebase can't stall the whole cycle for other users
                        fb = FirebaseClient(url, key, timeout=6)
                        ok, messages = fb.get(f"messages/{device}", retries=1)
                        return (state_key, cid, device, channel, ok, messages)

                    # Process each user as its fetch completes (not all-at-once),
                    # so one slow/hanging Firebase never delays other users.
                    from concurrent.futures import as_completed, TimeoutError as FuturesTimeoutError
                    futures = [executor.submit(_fetch, job) for job in jobs]
                    try:
                        completed = as_completed(futures, timeout=12)
                        for fut in completed:
                            try:
                                state_key, cid, device, channel, ok, messages = fut.result()
                            except Exception:
                                continue
                            self._process_device_result(state_key, channel, ok, messages)
                    except FuturesTimeoutError:
                        # some fetches still hanging; process any that finished
                        for fut in futures:
                            if fut.done() and not fut.cancelled():
                                try:
                                    state_key, cid, device, channel, ok, messages = fut.result()
                                except Exception:
                                    continue
                                self._process_device_result(state_key, channel, ok, messages)
                        for fut in futures:
                            fut.cancel()
            except Exception as e:
                print(f"[sms monitor error] {e}")
                import traceback
                traceback.print_exc()
            time.sleep(3)

    def _process_device_result(self, state_key: str, channel: str, ok: bool, messages):
        """Process one user's fetched messages: baseline on first poll after
        start, otherwise detect NEW ids, mark processed, and relay to channel."""
        prev = self.polling_prev.get(state_key, False)

        # First successful fetch after a (re)start
        if not prev:
            if not ok:
                return  # retry next cycle, don't mark prev
            if state_key in self.processed_ids:
                # Restart with an existing baseline: keep it and fall through,
                # so messages that arrived while the bot was down are relayed
                # (safe — processed ids prevent any duplicate send).
                self.polling_prev[state_key] = True
                print(f"[SMS MONITOR] {state_key}: resumed with existing baseline")
            else:
                # Brand-new device, or after Stop: baseline all existing,
                # send nothing.
                processed = self.processed_ids.setdefault(state_key, set())
                if messages and isinstance(messages, dict):
                    for msg_id in messages.keys():
                        processed.add(str(msg_id))
                self.save_processed_ids()
                self.polling_prev[state_key] = True
                print(f"[SMS MONITOR] {state_key}: baseline set, {len(processed)} existing messages marked processed")
                return

        if not ok or not messages or not isinstance(messages, dict):
            return

        processed = self.processed_ids.setdefault(state_key, set())

        # Find new messages not in processed set
        new_items = []
        for msg_id, msg in messages.items():
            if str(msg_id) in processed:
                continue
            new_items.append((str(msg_id), msg))

        if not new_items:
            return

        # Sort by id ascending (oldest first)
        new_items.sort(key=lambda x: int(x[0]) if x[0].isdigit() else 0)

        # Mark as processed BEFORE sending so no message is ever re-sent
        for msg_id, msg in new_items:
            processed.add(str(msg_id))
        self.save_processed_ids()

        print(f"[SMS MONITOR] {state_key}: {len(new_items)} new incoming SMS detected")

        # Send each new message to THIS user's channel
        for msg_id, msg in new_items:
            if not isinstance(msg, dict):
                continue
            # only incoming
            mtype = str(msg.get("type", msg.get("direction", ""))).lower()
            if mtype and mtype not in ("incoming", "in", "1", "received", "rx"):
                continue

            sender = msg.get("sender", msg.get("from", msg.get("address", "Unknown")))
            body = msg.get("text", msg.get("message", msg.get("body", "")))
            sim = msg.get("sim", msg.get("sim_slot", "1"))

            if not sender and not body:
                continue

            relay_text = (
                f"{pe('sms')} <b>New Incoming SMS</b>\n"
                f"SENDER ID = {html.escape(str(sender))}\n"
                f"SIM = {sim}\n"
                f"MESSAGE = <code>{html.escape(str(body))}</code>"
            )
            print(f"[SMS MONITOR] {state_key}: RELAYING SMS to channel {channel}: from={sender}")
            # state_key = "cid:device"
            _cid = state_key.split(":", 1)[0] if ":" in state_key else state_key
            log_event("sms_relayed", _cid, {
                "channel": channel,
                "sender": sender,
                "sim": sim,
                "body": str(body)[:120],
            })
            self.tg.send_message(channel, relay_text)

    def run(self):
        print("Liu auto token is live. polling…")
        log_event("bot_start")
        # start incoming SMS monitor thread
        self.monitor_thread = threading.Thread(
            target=self.monitor_incoming_sms, daemon=True, name="sms-monitor"
        )
        self.monitor_thread.start()
        offset = 0
        while True:
            try:
                updates = self.tg.get_updates(offset)
                if updates:
                    print(f"[UPDATES] got {len(updates)} update(s)")
                for upd in updates:
                    offset = upd["update_id"] + 1
                    cq = upd.get("callback_query")
                    if cq:
                        print(f"[CALLBACK] {cq.get('data')} from {cq['message']['chat']['id']}")
                        fu = cq.get("from")
                        if fu:
                            _cid_cb = str(cq["message"]["chat"]["id"])
                            _ud_cb = self.session.user_data(_cid_cb)
                            if fu.get("username") and _ud_cb.get("username") != fu["username"]:
                                _ud_cb["username"] = fu["username"]
                                self.session.save_user(_cid_cb, _ud_cb)
                        handle_callback(self.session, self.tg, cq)
                        continue
                    post = upd.get("channel_post")
                    if post:
                        print(f"[CHANNEL_POST] chat={post.get('chat',{}).get('id')} text={post.get('text','')[:80]}")
                        self.handle_channel_post(post)
                        continue
                    join_req = upd.get("chat_join_request")
                    if join_req:
                        user = join_req.get("from", {})
                        user_id = str(user.get("id"))
                        chat = join_req.get("chat", {})
                        chat_id = str(chat.get("id"))
                        print(f"[JOIN REQUEST] user={user_id} chat={chat_id}")
                        # force-join removed; ignore join requests
                        continue
                    msg = upd.get("message")
                    if not msg:
                        continue
                    chat = msg.get("chat", {})
                    chat_id = str(chat.get("id"))
                    text = msg.get("text") or ""
                    print(f"[MSG] chat={chat_id} text={text[:80]}")
                    self.handle_text(chat_id, text, msg.get("message_id", 0), msg.get("from"))
            except KeyboardInterrupt:
                print("shutting down.")
                break
            except Exception as e:
                print("loop error:", e)
                time.sleep(2)


def main():
    token = os.environ.get("BOT_TOKEN", BOT_TOKEN)
    if not token:
        print("set BOT_TOKEN env var first.")
        return
    bot = SMSRelayBot(token)
    bot.run()


if __name__ == "__main__":
    main()
