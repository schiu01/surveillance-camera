"use strict";

const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const QRCode = require("qrcode");
const Pino = require("pino");

const HOST = "127.0.0.1";
const PORT = 8765;
const SESSION_DIR = process.env.WHATSAPP_SESSION_DIR ||
  path.join(__dirname, "session");
const MAX_BODY_BYTES = 96 * 1024;
const MAX_THUMBNAIL_BYTES = 48 * 1024;
const status = { ready: false, state: "starting", qr_data_url: null };
const logger = Pino({ level: "silent" });

fs.mkdirSync(SESSION_DIR, { recursive: true, mode: 0o700 });

let socket;
let connecting = false;
let stopping = false;
let reconnectTimer;

async function connectWhatsApp() {
  if (connecting || stopping) return;
  connecting = true;
  status.ready = false;
  status.state = "connecting";

  try {
    const baileys = await import("@whiskeysockets/baileys");
    const { state, saveCreds } = await baileys.useMultiFileAuthState(SESSION_DIR);
    const { version } = await baileys.fetchLatestBaileysVersion();
    const thisSocket = baileys.default({
      version,
      auth: state,
      logger,
      printQRInTerminal: false,
      markOnlineOnConnect: false,
      syncFullHistory: false,
    });
    socket = thisSocket;
    thisSocket.ev.on("creds.update", saveCreds);
    thisSocket.ev.on("connection.update", update => {
      // Ignore late events from a socket that has been replaced.
      if (socket !== thisSocket) return;
      if (update.qr) {
        QRCode.toDataURL(update.qr, { width: 240, margin: 1 })
          .then(qr => {
            status.qr_data_url = qr;
            status.ready = false;
            status.state = "qr";
          })
          .catch(error => {
            status.qr_data_url = null;
            status.state = "error";
            console.error("Unable to generate WhatsApp pairing QR:", error.message);
          });
      }

      if (update.connection === "open") {
        status.ready = true;
        status.state = "ready";
        status.qr_data_url = null;
        console.info("WhatsApp bridge is ready.");
      } else if (update.connection === "close") {
        status.ready = false;
        status.qr_data_url = null;
        const statusCode = update.lastDisconnect?.error?.output?.statusCode;
        if (statusCode === baileys.DisconnectReason.loggedOut) {
          status.state = "logged_out";
          console.error(
            "WhatsApp linked device logged out; clearing session and requesting a new pairing QR."
          );
          clearSessionAndReconnect();
        } else {
          status.state = "disconnected";
          scheduleReconnect();
        }
      }
    });
  } catch (error) {
    status.ready = false;
    status.state = "error";
    console.error("Unable to initialize WhatsApp client:", error.message);
    scheduleReconnect();
  } finally {
    connecting = false;
  }
}

async function clearSessionAndReconnect() {
  try {
    // Remove the revoked credentials but keep the directory itself, which
    // systemd owns via StateDirectory.
    const entries = await fs.promises.readdir(SESSION_DIR);
    await Promise.all(entries.map(entry =>
      fs.promises.rm(path.join(SESSION_DIR, entry), { recursive: true, force: true })
    ));
  } catch (error) {
    status.state = "error";
    console.error("Unable to clear the logged-out WhatsApp session:", error.message);
    return;
  }
  scheduleReconnect();
}

function scheduleReconnect() {
  if (stopping || reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = undefined;
    connectWhatsApp();
  }, 5000);
  reconnectTimer.unref();
}

function respond(response, statusCode, body) {
  response.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
  });
  response.end(JSON.stringify(body));
}

function readJson(request) {
  return new Promise((resolve, reject) => {
    let body = "";
    let exceededLimit = false;
    request.setEncoding("utf8");
    request.on("data", chunk => {
      body += chunk;
      if (Buffer.byteLength(body, "utf8") > MAX_BODY_BYTES) {
        exceededLimit = true;
        reject(new Error("Request body is too large."));
        request.destroy();
      }
    });
    request.on("end", () => {
      if (exceededLimit) return;
      try {
        resolve(JSON.parse(body));
      } catch {
        reject(new Error("Request body must be valid JSON."));
      }
    });
    request.on("error", reject);
  });
}

const server = http.createServer(async (request, response) => {
  const remoteAddress = request.socket.remoteAddress;
  if (remoteAddress !== "127.0.0.1" && remoteAddress !== "::ffff:127.0.0.1") {
    respond(response, 403, { description: "Loopback requests only." });
    return;
  }

  if (request.method === "GET" && request.url === "/status") {
    respond(response, 200, status);
    return;
  }

  if (request.method !== "POST" || request.url !== "/send") {
    respond(response, 404, { description: "Not found." });
    return;
  }

  let payload;
  try {
    payload = await readJson(request);
  } catch (error) {
    respond(response, 400, { description: error.message });
    return;
  }

  if (
    !payload ||
    typeof payload.phone_number !== "string" ||
    !/^\+[1-9]\d{7,14}$/.test(payload.phone_number) ||
    typeof payload.message !== "string" ||
    payload.message.length < 1 ||
    payload.message.length > 2000
  ) {
    respond(response, 400, { description: "Invalid WhatsApp message details." });
    return;
  }
  let thumbnail;
  if (payload.thumbnail_jpeg !== undefined) {
    if (
      typeof payload.thumbnail_jpeg !== "string" ||
      payload.thumbnail_jpeg.length === 0 ||
      payload.thumbnail_jpeg.length > Math.ceil(MAX_THUMBNAIL_BYTES / 3) * 4 ||
      !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(
        payload.thumbnail_jpeg
      )
    ) {
      respond(response, 400, { description: "Invalid WhatsApp thumbnail." });
      return;
    }
    thumbnail = Buffer.from(payload.thumbnail_jpeg, "base64");
    if (
      thumbnail.length > MAX_THUMBNAIL_BYTES ||
      thumbnail.toString("base64") !== payload.thumbnail_jpeg ||
      !thumbnail.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]))
    ) {
      respond(response, 400, { description: "Invalid WhatsApp thumbnail." });
      return;
    }
  }
  if (!status.ready) {
    respond(response, 503, { description: "WhatsApp Web is not connected." });
    return;
  }

  try {
    const recipient = `${payload.phone_number.slice(1)}@s.whatsapp.net`;
    const content = thumbnail
      ? {
          image: thumbnail,
          caption: payload.message,
          mimetype: "image/jpeg",
        }
      : { text: payload.message };
    await socket.sendMessage(recipient, content);
    console.info(
      `WhatsApp message sent with ${thumbnail ? `image attachment (${thumbnail.length} bytes)` : "text only"}.`
    );
    respond(response, 200, {
      sent: true,
      thumbnail_attached: Boolean(thumbnail),
    });
  } catch (error) {
    console.error("Unable to send WhatsApp alert:", error.message);
    respond(response, 502, { description: "WhatsApp message delivery failed." });
  }
});

server.listen(PORT, HOST, () => {
  console.info(`WhatsApp bridge listening on ${HOST}:${PORT}.`);
});

connectWhatsApp();

function shutdown() {
  stopping = true;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  server.close(() => process.exit(0));
  if (socket) socket.end(new Error("Bridge is shutting down."));
  setTimeout(() => process.exit(0), 10000).unref();
}

process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);
