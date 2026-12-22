import { myCache } from "../lib/cache.js";
import express from "express";
import path from "path";
import { fileURLToPath } from "url";
const router = express.Router();

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

import * as controllers from "../controllers/index.js";
import { initialize, sock } from "../whatsapp.js";
import { sendBlastMessage } from "../controllers/blast.js";
import { clearChatSession } from "../controllers/incomingMessage.js";
import {
  checkDestination,
  checkConnectionBeforeBlast,
} from "../lib/middleware.js";

router.get("/", (req, res) => {
  res.sendFile(path.join(__dirname, "../../public/index.html"));
});

router.post("/backend-logout", controllers.deleteCredentials);

router.post("/backend-generate-qr", controllers.createInstance);

router.post("/backend-initialize", initialize);

router.post(
  "/backend-send-list",
  checkDestination,
  controllers.sendListMessage
);

router.post(
  "/backend-send-button",
  checkDestination,
  controllers.sendButtonMessage
);
router.post("/backend-send-media", checkDestination, controllers.sendMedia);

router.post("/backend-send-sticker", checkDestination, controllers.sendSticker);

router.post("/backend-send-text", checkDestination, controllers.sendText);
router.post("/backend-read", async (req, res) => {
  try {
    const src = Object.assign({}, req.query || {}, req.body || {});
    const token = src.token;
    const chatId = src.chatId;
    const msgId = src.msgId;
    if (!token) return res.status(403).json({ status: false, message: "Token needed" });
    const wa = await import("../whatsapp.js");
    const mod = wa.default || wa;
    let sock = mod.sock && mod.sock[token];
    if (!sock && mod.sock) {
      const keys = Object.keys(mod.sock);
      if (keys.length === 1) sock = mod.sock[keys[0]];
    }
    if (!sock) return res.status(404).json({ status: false, message: "Device offline" });
    let jid = chatId ? String(chatId).replace("@c.us", "@s.whatsapp.net") : undefined;
    if (jid && /^[0-9]+@s\.whatsapp\.net$/.test(jid)) {
      try {
        const pn2lid = sock && sock.signalRepository ? sock.signalRepository.lidMapping : null;
        if (pn2lid && pn2lid.getLIDForPN) {
          try {
            const lid = await pn2lid.getLIDForPN(jid);
            if (lid) jid = lid;
          } catch (e2) {}
        }
      } catch (ee) {}
    }
    if (!jid) return res.status(400).json({ status: false, message: "chatId needed" });
    const key = { remoteJid: jid, fromMe: false, id: msgId || undefined, participant: undefined };
    try { await sock.readMessages([key]); } catch (ee) { return res.status(500).json({ status: false, message: String(ee && ee.message || ee).slice(0, 120) }); }
    return res.json({ status: true, read: true });
  } catch (e) {
    return res.status(500).json({ status: false, message: String(e && e.message || e).slice(0, 150) });
  }
});


router.post("/backend-send-text-channel", controllers.sendTextChannel);

router.post("/backend-send-location", checkDestination, controllers.sendLocation);

router.post("/backend-send-product", checkDestination, controllers.sendProduct);

router.post("/backend-send-vcard", checkDestination, controllers.sendVcard);

router.post("/backend-send-poll", checkDestination, controllers.sendPoll);

router.post("/backend-getgroups", controllers.fetchGroups);

router.post("/backend-getchannel", controllers.fetchChannel);

router.post("/backend-blast", checkConnectionBeforeBlast, sendBlastMessage);
router.post("/backend-logout-device", controllers.logoutDevice);

router.post("/backend-check-number", controllers.checkNumber);

router.post("/backend-presence", async (req, res) => {
  try {
    const src = Object.assign({}, req.query || {}, req.body || {});
    const { token, presence, chatId } = src;
    if (!token) return res.status(403).json({ status: false, message: "Token needed" });
    const wa = await import("../whatsapp.js");
    const mod = wa.default || wa;
    let sock = mod.sock && mod.sock[token];
    if (!sock && mod.sock) {
      const keys = Object.keys(mod.sock);
      if (keys.length === 1) sock = mod.sock[keys[0]];
    }
    if (!sock) return res.status(404).json({ status: false, message: "Device offline" });
    if (presence === "composing" || presence === "recording" || presence === "paused") {
      let jid = chatId ? String(chatId).replace("@c.us", "@s.whatsapp.net") : undefined;
      if (jid && /^[0-9]+@s\.whatsapp\.net$/.test(jid)) {
        try {
          const pn2lid = sock && sock.signalRepository ? sock.signalRepository.lidMapping : null;
          if (pn2lid && pn2lid.getLIDForPN) {
            try {
              const lid = await pn2lid.getLIDForPN(jid);
              if (lid) jid = lid;
            } catch (e2) {}
          }
        } catch {}
      }
      if (jid && jid.includes("@lid")) {
        try {
          const wa2 = await import("../whatsapp.js");
          const mod2 = wa2.default || wa2;
          const store = mod2.getStore ? mod2.getStore(token) : null;
          const contact = store && store.contacts ? store.contacts[jid] : null;
          if (contact && contact.jid) jid = contact.jid;
          else { const alt = Object.values(store && store.contacts ? store.contacts : {}).find((c) => c && c.lid === jid);
            if (alt && alt.jid) jid = alt.jid; }
        } catch {}
      }
      if (jid) { try { await sock.presenceSubscribe(jid); } catch {} }
      await sock.sendPresenceUpdate(presence, jid);
      return res.json({ status: true, presence });
    }
    await sock.sendPresenceUpdate(presence === "offline" ? "unavailable" : "available");
    return res.json({ status: true, presence: presence === "offline" ? "unavailable" : "available" });
  } catch (e) {
    return res.status(500).json({ status: false, message: String(e && e.message || e).slice(0, 150) });
  }
});

router.post("/backend-clearCache", async (req, res) => {
  clearChatSession();
  await controllers.sendAvailable(req, res);
  await myCache.flushAll();
  console.log("Cache cleared");
  return res.json({ status: "success" });
});


// Heartbeat soket WA (2026-10-02, rev2): watchdog memanggil tiap 5 mnt.
// Uji AKTIF via fetchStatus (pola checkConnectionStatus di whatsapp.js),
// bukan ws.readyState (Baileys pakai WS custom — readyState tidak akurat).
// - open: fetchStatus berhasil -> soket benar-benar hidup
// - closed: fetchStatus gagal -> watchdog restart mpwa-node (sesi tersimpan, tanpa QR ulang)
router.get("/backend-heartbeat", async (req, res) => {
  try {
    const out = [];
    for (const token of Object.keys(sock)) {
      const s = sock[token];
      let st = "closed";
      try {
        if (s && s.user && s.user.id) {
          const jid = String(s.user.id).split(":")[0] + "@s.whatsapp.net";
          await Promise.race([
            s.fetchStatus(jid),
            new Promise((_, rej) => setTimeout(() => rej(new Error("hb-timeout")), 12000)),
          ]);
          st = "open";
        }
      } catch {}
      out.push({ session: token, state: st, ts: Date.now() });
    }
    const anyOpen = out.some((r) => r.state === "open");
    return res.json({ status: "success", anyOpen, count: out.length, sessions: out });
  } catch (e) {
    return res.status(500).json({ status: "error", message: String(e && e.message || e) });
  }
});

export default router;
