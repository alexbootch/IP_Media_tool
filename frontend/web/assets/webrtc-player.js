import { api } from "/assets/api.js";

const nodeId = location.pathname.split("/").at(-1);
const endpoint = `/api/nodes/${encodeURIComponent(nodeId)}/webrtc`;
const video = document.querySelector("#stream");
const status = document.querySelector("#connection-status");
let active = null;
let retry = null;
let leaving = false;

/** Wait for the browser's answer to include its automatically gathered ICE candidates. */
function gatherCandidates(connection, signal) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => finish(new Error("Не вдалося отримати локальні ICE-кандидати.")), 7000);

    /** Always remove listeners and cancel the deadline when gathering ends. */
    function finish(error) {
      clearTimeout(timer);
      connection.removeEventListener("icegatheringstatechange", onState);
      signal.removeEventListener("abort", onAbort);
      if (error) reject(error);
      else resolve();
    }

    /** Resolve as soon as the completed answer can be sent in one request. */
    function onState() {
      if (connection.iceGatheringState === "complete") finish();
    }

    /** Release the gathering waiter when the current playback attempt closes. */
    function onAbort() {
      finish(new Error("З’єднання закрито."));
    }

    connection.addEventListener("icegatheringstatechange", onState);
    signal.addEventListener("abort", onAbort);
    if (signal.aborted) onAbort();
    else onState();
  });
}

/** End only the current viewer connection and its server-side lease. */
function disconnect() {
  if (!active) return;
  const attempt = active;
  active = null;
  attempt.abort.abort();
  clearTimeout(attempt.deadline);
  clearTimeout(attempt.heartbeat);
  attempt.connection.close();
  video.srcObject = null;
  if (attempt.peerId) {
    void api(endpoint, { method: "POST", body: { operation: "close", peer_id: attempt.peerId },
      csrf: attempt.csrf, redirect: false, keepalive: true }).catch(() => {});
  }
}

/** Return to the same viewer page after signing in again. */
function signIn() {
  location.assign(`/login?next=${encodeURIComponent(location.pathname)}`);
}

/** Recover a viewer after a source restart or a failed peer without resetting the stream node. */
function reconnect(attempt, error) {
  if (active !== attempt || leaving) return;
  disconnect();
  if (error?.status === 401) {
    signIn();
    return;
  }
  status.textContent = error?.message ?? "З’єднання перервано. Повторне підключення…";
  clearTimeout(retry);
  retry = setTimeout(connect, error?.status === 429 ? 5000 : 2000);
}

/** Open a send-only offer from the server and render both tracks on one player timeline. */
async function connect() {
  if (leaving || active) return;
  if (!window.RTCPeerConnection) {
    status.textContent = "Цей браузер не підтримує WebRTC за цією адресою.";
    return;
  }
  const connection = new RTCPeerConnection({ iceServers: [], bundlePolicy: "max-bundle" });
  const attempt = { connection, abort: new AbortController(), peerId: null };
  active = attempt;
  const { signal } = attempt.abort;
  const stream = new MediaStream();
  status.textContent = "Підключення…";

  /** Attach tracks without renegotiation and request a short browser jitter buffer where supported. */
  function onTrack(event) {
    if (active !== attempt) return;
    if ("jitterBufferTarget" in event.receiver) event.receiver.jitterBufferTarget = 20;
    stream.addTrack(event.track);
    if (video.srcObject !== stream) video.srcObject = stream;
  }

  /** Reflect the ICE/DTLS connection state and recover failures. */
  function onConnection() {
    if (active !== attempt) return;
    if (connection.connectionState === "connected") {
      clearTimeout(attempt.deadline);
      status.textContent = "Наживо";
    } else if (connection.connectionState === "disconnected" || connection.connectionState === "failed") {
      reconnect(attempt);
    }
  }

  /** Keep this transport open only while its authenticated viewer page remains active. */
  async function renew() {
    try {
      await api(endpoint, { method: "POST", body: { operation: "keepalive", peer_id: attempt.peerId },
        csrf: attempt.csrf, signal, redirect: false });
      if (active === attempt) attempt.heartbeat = setTimeout(renew, 10000);
    } catch (error) {
      reconnect(attempt, error);
    }
  }

  connection.addEventListener("track", onTrack);
  connection.addEventListener("connectionstatechange", onConnection);
  attempt.deadline = setTimeout(() => reconnect(attempt, new Error("WebRTC не підключився вчасно.")), 20000);
  try {
    const session = await api("/api/session", { signal, redirect: false });
    attempt.csrf = session.csrf;
    const offer = await api(endpoint, { method: "POST", body: { operation: "offer" },
      csrf: attempt.csrf, signal, redirect: false });
    attempt.peerId = offer.peer_id;
    await connection.setRemoteDescription({ type: "offer", sdp: offer.sdp });
    await connection.setLocalDescription(await connection.createAnswer());
    await gatherCandidates(connection, signal);
    await api(endpoint, { method: "POST", body: { operation: "answer", peer_id: attempt.peerId,
      sdp: connection.localDescription.sdp }, csrf: attempt.csrf, signal, redirect: false });
    if (active === attempt) attempt.heartbeat = setTimeout(renew, 10000);
  } catch (error) {
    reconnect(attempt, error);
  }
}

/** Stop signalling and release the peer when leaving or entering the browser page cache. */
function closePlayer() {
  leaving = true;
  clearTimeout(retry);
  disconnect();
}

/** Restore the viewer when the browser revives this page from its history cache. */
function restorePlayer(event) {
  if (!event.persisted) return;
  leaving = false;
  void connect();
}

window.addEventListener("pagehide", closePlayer);
window.addEventListener("pageshow", restorePlayer);
void api(`/api/nodes/${encodeURIComponent(nodeId)}`, { redirect: false })
  .then((config) => { document.querySelector("#stream-name").textContent = config.name; })
  .catch(() => {});
void connect();
