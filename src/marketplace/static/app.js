"use strict";

const byId = (id) => document.getElementById(id);
const salesList = byId("sales");
const messageInput = byId("message");
const photoInput = byId("photo");
const chatScroll = byId("chat-scroll");
const proposalBox = byId("proposal");
const timeFormat = new Intl.DateTimeFormat("es-AR", {
  timeStyle: "short",
  timeZone: "America/Argentina/Buenos_Aires",
});
const amountFormat = new Intl.NumberFormat("es-AR", { maximumFractionDigits: 2 });
const statusLabels = {
  ACTIVA: ["Compra activa", "active"],
  CANCELADA: ["Compra cancelada", "cancelled"],
};
const proposalLabels = {
  confirm_return: ["Confirmar devolución", "No devolver", "Sí, confirmo la devolución.", "No quiero devolver la compra."],
  accept_coupon: ["Aceptar cupón de $5", "Rechazar cupón", "Sí, acepto el cupón de $5.", "No quiero el cupón."],
  accept_handoff: ["Hablar con un operador", "No derivar", "Sí, quiero hablar con un operador.", "No quiero derivar el caso."],
};
const storedChats = new Map();
const state = {
  sales: [],
  session: null,
  stream: null,
  snapshotRequest: 0,
  photo: null,
  saleListSignature: "",
  agentReady: null,
};

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function storageGet(key) {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key, value) {
  try {
    sessionStorage.setItem(key, value);
  } catch {
    // The current page still works when browser storage is disabled.
  }
}

function newId() {
  return globalThis.crypto.randomUUID?.() ?? Array.from(
    globalThis.crypto.getRandomValues(new Uint8Array(16)),
    (byte) => byte.toString(16).padStart(2, "0"),
  ).join("");
}

function chatFor(saleId) {
  if (storedChats.has(saleId)) return storedChats.get(saleId);
  const key = `mengano:chat:${saleId}`;
  const chatId = storageGet(key) || newId();
  storedChats.set(saleId, chatId);
  storageSet(key, chatId);
  return chatId;
}

async function request(path, options) {
  let response;
  try {
    response = await fetch(path, { cache: "no-store", ...options });
  } catch {
    throw new Error("Se interrumpió la conexión. Volvé a intentar.");
  }
  let body;
  try {
    body = await response.json();
  } catch {
    throw new Error("No pudimos leer la respuesta del servicio.");
  }
  if (!response.ok) {
    const message = typeof body.detail === "string" ? body.detail : "No pudimos completar la consulta.";
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return body;
}

function describeTime(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : timeFormat.format(date);
}

function showError(message = "", canReload = false) {
  byId("chat-error-message").textContent = message;
  byId("chat-error").hidden = !message;
  byId("reload").hidden = !canReload;
}

function renderSales() {
  const activeId = state.session?.saleId;
  const signature = JSON.stringify([activeId, state.sales]);
  if (state.saleListSignature === signature) return;
  state.saleListSignature = signature;
  salesList.replaceChildren(...state.sales.map((sale) => {
    const button = element("button", "sale-button");
    button.type = "button";
    button.dataset.saleId = sale.sale_id;
    if (sale.sale_id === activeId) button.setAttribute("aria-current", "true");
    const icon = element("span", "package-icon");
    icon.setAttribute("aria-hidden", "true");
    const labels = element("span");
    labels.append(
      element("span", "sale-product", sale.product),
      element("span", "sale-secondary", sale.status === "CANCELADA" ? `${sale.sale_id} · Cancelada` : sale.sale_id),
    );
    button.append(icon, labels);
    button.addEventListener("click", () => {
      selectSale(sale.sale_id);
      salesList.querySelector('[aria-current="true"]')?.focus({ preventScroll: true });
    });
    return button;
  }));
  if (!state.sales.length) salesList.append(element("p", "sales-empty", "No hay compras de prueba disponibles."));
}

function renderMessages(session, snapshot) {
  const messages = byId("messages");
  const entries = snapshot.messages ?? [];
  const pending = Boolean(snapshot.pending);
  const signature = JSON.stringify([entries, pending]);
  if (session.messageSignature === signature) return;
  const distanceFromBottom = chatScroll.scrollHeight - chatScroll.scrollTop - chatScroll.clientHeight;
  const stayAtBottom = !session.messageSignature || distanceFromBottom < 72;
  session.messageSignature = signature;
  byId("empty-chat").hidden = Boolean(entries.length || pending);
  renderProcessing(pending);
  messages.replaceChildren(...entries.map((message) => {
    const buyer = message.role === "buyer";
    const item = element("li", buyer ? "bubble buyer" : "bubble");
    if (message.text) item.append(element("p", "", message.text));
    if (message.has_image) item.append(element("span", "bubble-file", "Foto adjunta"));
    const meta = element("div", "bubble-meta");
    meta.append(element("span", "", buyer ? "Vos" : "Asistente del vendedor"));
    const time = describeTime(message.created_at);
    if (time) {
      const stamp = element("time", "", time);
      stamp.dateTime = message.created_at;
      meta.append(stamp);
    }
    item.append(meta);
    return item;
  }));
  if (stayAtBottom) chatScroll.scrollTop = chatScroll.scrollHeight;
}

function renderProcessing(pending) {
  const status = byId("processing-text");
  const message = state.agentReady === false
    ? "Tu mensaje quedó en cola."
    : "El asistente está procesando tu mensaje…";
  if (status.textContent !== message) status.textContent = message;
  byId("processing").hidden = !pending;
}

function renderDetails(sale, coupons = [], ticketNumber = null) {
  const details = byId("sale-details");
  const [status, statusClass] = statusLabels[sale.status] ?? ["Sin estado", ""];
  const item = element("div", "purchase-item");
  const icon = element("span", "package-icon");
  icon.setAttribute("aria-hidden", "true");
  const labels = element("div");
  labels.append(element("p", "sale-title", sale.product), element("p", "order-number", sale.sale_id));
  item.append(icon, labels);
  details.replaceChildren(item, element("span", `status ${statusClass}`, status));

  const couponBox = byId("coupons");
  if (coupons.length) {
    const list = element("ul", "coupon-list");
    for (const coupon of coupons) {
      const item = element("li", "coupon");
      item.append(element("code", "", coupon.code), element("span", "", `$${amountFormat.format(coupon.amount)}`));
      list.append(item);
    }
    couponBox.replaceChildren(list);
  } else {
    couponBox.replaceChildren(element("p", "muted", "Sin cupones emitidos"));
  }

  const ticket = byId("ticket");
  byId("ticket-card").hidden = !ticketNumber;
  if (ticketNumber) {
    ticket.replaceChildren(
      element("code", "ticket-number", ticketNumber),
      element("p", "muted", "Un operador va a continuar tu caso."),
    );
  } else {
    ticket.replaceChildren();
  }
}

function renderComposer() {
  const session = state.session;
  const disabled = !session?.snapshot || session.posting;
  messageInput.disabled = disabled;
  byId("attach").disabled = disabled;
  byId("detach").disabled = disabled;
  byId("send").disabled = disabled || (!messageInput.value.trim() && !state.photo);
  const suggestions = byId("suggestions");
  suggestions.hidden = disabled || Boolean(session.snapshot.messages?.length || session.snapshot.pending);

  const proposal = session?.snapshot?.active_proposal;
  const labels = proposalLabels[proposal?.kind];
  const signature = `${proposal?.id ?? ""}:${disabled}:${Boolean(session?.snapshot?.pending)}`;
  if (proposalBox.dataset.signature === signature) return;
  proposalBox.dataset.signature = signature;
  proposalBox.hidden = !labels;
  proposalBox.replaceChildren();
  if (!labels) return;
  for (const action of ["confirm", "decline"]) {
    const index = action === "confirm" ? 0 : 1;
    const button = element("button", "", labels[index]);
    button.type = "button";
    button.disabled = disabled || Boolean(session.snapshot.pending);
    button.addEventListener("click", () => sendMessage(labels[index + 2], null, action, proposal.id));
    proposalBox.append(button);
  }
}

function setPhoto(file) {
  state.photo = file;
  byId("attachment").hidden = !file;
  byId("attachment-name").textContent = file?.name ?? "";
  if (!file) photoInput.value = "";
  renderComposer();
}

async function refreshSnapshot(session, silent = false) {
  if (state.session !== session) return;
  const requestNumber = ++state.snapshotRequest;
  try {
    const cid = encodeURIComponent(session.chatId);
    const query = new URLSearchParams({ sale_id: session.saleId });
    const snapshot = await request(`/api/chats/${cid}?${query}`);
    if (state.session !== session || state.snapshotRequest !== requestNumber) return;
    session.snapshot = snapshot;
    state.sales = state.sales.map((sale) => sale.sale_id === snapshot.sale.sale_id ? snapshot.sale : sale);
    renderSales();
    renderMessages(session, snapshot);
    renderDetails(snapshot.sale, snapshot.coupons, snapshot.ticket_number);
    renderComposer();
    if (!silent || !byId("reload").hidden) showError();
  } catch (error) {
    if (state.session === session && state.snapshotRequest === requestNumber && (!silent || !session.snapshot)) {
      showError(error.message, true);
    }
  }
}

function selectSale(saleId) {
  if (state.session?.saleId === saleId) return;
  const session = { saleId, chatId: chatFor(saleId), snapshot: null, posting: false, messageSignature: "" };
  state.session = session;
  storageSet("mengano:sale", saleId);
  state.stream?.close();
  messageInput.value = "";
  setPhoto(null);
  showError();
  byId("chat-sale").textContent = saleId;
  byId("chat-sale").hidden = false;
  byId("empty-chat").hidden = false;
  byId("empty-chat").querySelector("p").textContent = "Preguntá por tu paquete o pedí ayuda con esta compra.";
  byId("messages").replaceChildren();
  byId("processing").hidden = true;
  renderSales();
  renderDetails(state.sales.find((sale) => sale.sale_id === saleId));
  renderComposer();
  refreshSnapshot(session);
  if (typeof EventSource === "function") {
    state.stream = new EventSource(`/api/live/${encodeURIComponent(session.chatId)}`);
    state.stream.addEventListener("sync", () => refreshSnapshot(session, true));
  }
}

function encodePhoto(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.onerror = () => reject(new Error("No pudimos leer la foto. Elegí el archivo de nuevo."));
    reader.readAsDataURL(file);
  });
}

async function sendMessage(message, file, action, proposalId) {
  const session = state.session;
  if (!session?.snapshot || session.posting || (!message && !file)) return;
  session.posting = true;
  renderComposer();
  showError();

  const retry = session.lastAttempt;
  const sameAttempt = retry?.message === message && retry.file === file && retry.action === action && retry.proposalId === proposalId;
  const eventId = sameAttempt ? retry.eventId : newId();
  session.lastAttempt = { eventId, message, file, action, proposalId };
  try {
    const body = {
      event_id: eventId,
      chat_id: session.chatId,
      sale_id: session.saleId,
      kind: "message",
      message,
    };
    if (file) body.image_base64 = await encodePhoto(file);
    if (action) {
      body.action = action;
      body.proposal_id = proposalId;
    }
    await request("/api/events", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    session.lastAttempt = null;
    if (state.session === session && !action) {
      messageInput.value = "";
      setPhoto(null);
    }
  } catch (error) {
    if (state.session === session) showError(error.message);
  } finally {
    session.posting = false;
    if (state.session === session) {
      renderComposer();
      refreshSnapshot(session, true);
      if (!action) messageInput.focus();
    }
  }
}

async function start() {
  try {
    const data = await request("/api/sales");
    state.sales = data.sales;
    renderSales();
    if (!state.sales.length) return;
    const previousSale = storageGet("mengano:sale");
    const preferred = state.sales.find((sale) => sale.sale_id === previousSale) ?? state.sales[0];
    selectSale(preferred.sale_id);
  } catch (error) {
    salesList.replaceChildren(element("p", "sales-empty", "No pudimos cargar las compras."));
    showError(error.message, true);
  }
}

async function refreshReadiness() {
  let ready = false;
  try {
    const status = await request("/api/status");
    ready = status.agent_ready;
  } catch {
    // A status request failure also means we cannot reach the service.
  }
  const indicator = byId("service-status");
  indicator.textContent = ready ? "" : "Asistente fuera de línea";
  indicator.hidden = ready;
  state.agentReady = ready;
  renderProcessing(state.session?.snapshot?.pending);
}

byId("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage(messageInput.value.trim(), state.photo);
});

messageInput.addEventListener("input", renderComposer);
messageInput.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  if (!byId("send").disabled) byId("composer").requestSubmit();
});

byId("attach").addEventListener("click", () => photoInput.click());
byId("detach").addEventListener("click", () => {
  setPhoto(null);
  messageInput.focus();
});

photoInput.addEventListener("change", () => {
  const file = photoInput.files?.[0];
  if (!file) return;
  if (!/^image\/(png|jpeg)$/.test(file.type) || file.size > 5 * 1024 * 1024 || !file.size) {
    setPhoto(null);
    showError("Adjuntá una foto JPG o PNG de hasta 5 MB.");
    return;
  }
  showError();
  setPhoto(file);
  messageInput.focus();
});

byId("suggestions").addEventListener("click", (event) => {
  if (!event.target.dataset.suggest) return;
  messageInput.value = event.target.dataset.suggest;
  renderComposer();
  messageInput.focus();
});

byId("reload").addEventListener("click", () => {
  if (state.session) refreshSnapshot(state.session);
  else start();
});

setInterval(() => {
  if (state.session && !document.hidden) refreshSnapshot(state.session, true);
}, 5_000);
setInterval(() => {
  if (!document.hidden) refreshReadiness();
}, 12_000);

start();
refreshReadiness();
