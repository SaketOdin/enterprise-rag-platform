// Text from documents, answers and users is only ever added as text, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const PAGES = ["sign-in", "ask", "documents", "admin"];
const state = { me: null, turns: [], refresh: 0, oldest: null, busy: null };

function el(tag, text, props = {}) {
  const node = Object.assign(document.createElement(tag), props);
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function say(text) {
  $("message").textContent = text || "";
  $("message").hidden = !text;
}

const when = (value) => new Date(value).toLocaleString();
const usd = (value) => "$" + value.toFixed(value && value < 1 ? 4 : 2);

// ---------------------------------------------------------------- API

// Kept for this browser tab only, and gone when it closes.
const credentials = () => JSON.parse(sessionStorage.getItem("credentials") || "null");

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch("/v1" + path, { ...options, headers: { ...credentials(), ...options.headers } });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error("The server can't be reached. Check your connection and try again.");
  }
  if (response.ok) return response;
  const body = await response.json().catch(() => ({}));
  const detail = Array.isArray(body.detail) ? body.detail.map((d) => d.msg).join(". ") : body.detail;
  if (response.status === 401 && state.me) {
    signOut();
    throw new Error("Your sign-in has ended. Please sign in again.");
  }
  throw new Error(detail || `Something went wrong (${response.status})`);
}

const getJson = async (path) => (await api(path)).json();
const sendJson = (method, path, body) =>
  api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

/** Runs an action and shows its error. */
const guard = (action) => async (event) => {
  say("");
  try {
    await action(event);
  } catch (error) {
    if (error.name !== "AbortError") say(error.message);
  }
};

// ---------------------------------------------------------------- sign-in

const randomText = () => base64url(crypto.getRandomValues(new Uint8Array(32)));
const base64url = (bytes) =>
  btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

async function provider(config) {
  const response = await fetch(config.issuer.replace(/\/$/, "") + "/.well-known/openid-configuration");
  if (!response.ok) throw new Error("The company sign-in service can't be reached.");
  return response.json();
}

async function startCompanySignIn(config) {
  const verifier = randomText();
  const pending = { verifier, state: randomText() };
  sessionStorage.setItem("pending", JSON.stringify(pending));
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  const url = new URL((await provider(config)).authorization_endpoint);
  url.search = new URLSearchParams({
    client_id: config.client_id, response_type: "code", scope: "openid profile email",
    redirect_uri: location.origin + "/", state: pending.state,
    code_challenge: base64url(hash), code_challenge_method: "S256",
  });
  location.assign(url);
}

async function finishCompanySignIn(config, params) {
  const pending = JSON.parse(sessionStorage.getItem("pending") || "null");
  sessionStorage.removeItem("pending");
  history.replaceState(null, "", "/");
  if (params.get("error")) throw new Error("Sign-in was cancelled or refused.");
  if (!pending || pending.state !== params.get("state")) throw new Error("Please start the sign-in again.");
  const response = await fetch((await provider(config)).token_endpoint, {
    method: "POST",
    body: new URLSearchParams({
      grant_type: "authorization_code", code: params.get("code"), client_id: config.client_id,
      redirect_uri: location.origin + "/", code_verifier: pending.verifier,
    }),
  });
  if (!response.ok) throw new Error("Sign-in failed. Please try again.");
  const token = (await response.json()).id_token;
  sessionStorage.setItem("credentials", JSON.stringify({ Authorization: "Bearer " + token }));
}

function signOut() {
  sessionStorage.clear();
  state.me = null;
  if (state.busy) state.busy.abort();
  newChat();
  for (const id of ["document-rows", "usage-rows", "feedback-rows", "audit-rows"]) $(id).replaceChildren();
  $("tabs").hidden = $("account").hidden = true;
  show("sign-in");
}

async function enter() {
  state.me = await getJson("/me");
  const { me } = state;
  $("who").textContent = `${me.user_id} · ${me.tenant_id}`;
  $("tabs").hidden = $("account").hidden = false;
  $("admin-tab").hidden = !me.is_admin;
  $("upload-form").hidden = !me.can_edit;
  // No choice is made in advance: a confidential file must not become public by accident.
  const choices = [["", "Choose…"], ["everyone", "Everyone in the company"]];
  for (const group of me.groups) choices.push([group, `Only the group ${group}`]);
  if (me.is_admin) choices.push(["*", "Other groups…"]);
  choices.push(["keep", "Same as the current version"]);
  $("visible").replaceChildren(...choices.map(([value, text]) => el("option", text, { value })));
  $("other-groups").hidden = true;
  show("ask");
}

function show(page) {
  for (const id of PAGES) $(id).hidden = id !== page;
  for (const button of $("tabs").children) {
    if (button.dataset.tab === page) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  clearTimeout(state.refresh);
  if (page === "documents") return loadDocuments();
  if (page === "admin") return loadAdmin();
}

// ---------------------------------------------------------------- asking

function newChat() {
  if (state.busy) state.busy.abort();
  state.turns = [];
  $("conversation").replaceChildren($("empty"));
  $("empty").hidden = false;
  $("source").hidden = true;
}

async function* serverEvents(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    buffer += value;
    const events = buffer.split("\n\n");
    buffer = events.pop();
    for (const event of events) {
      const [name, data] = event.split("\n");
      yield [name.slice("event: ".length), JSON.parse(data.slice("data: ".length))];
    }
  }
}

async function ask() {
  const question = $("question").value.trim();
  if (question.length < 3 || state.busy) return;
  const abort = (state.busy = new AbortController());
  $("send").disabled = true;
  $("empty").hidden = true;
  const answer = el("div", "Searching…", { className: "answer" });
  const sources = el("div", null, { className: "sources" });
  $("conversation").append(el("p", question, { className: "asked" }), answer, sources);
  $("question").value = "";
  answer.scrollIntoView({ block: "nearest" });
  let text = "";
  let citations = [];
  let finished = null;
  try {
    const response = await api("/query", {
      method: "POST", signal: abort.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, stream: true, history: state.turns.slice(-5) }),
    });
    for await (const [name, data] of serverEvents(response)) {
      if (name === "citations") citations = data;
      else if (name === "token") answer.textContent = text += data;
      else if (name === "error") throw new Error(data);
      else if (name === "done") finished = data;
    }
    if (!finished) throw new Error("The connection was lost before the answer was complete.");
    showAnswer(answer, text, citations);
    if (finished.searched_for) sources.before(el("p", `Searched for: ${finished.searched_for}`, { className: "hint" }));
    sources.append(...citations.map((c) => sourceButton(c, `${c.index}. ${c.filename}${c.location ? `, ${c.location}` : ""}`)));
    sources.after(rating(finished.query_id));
    state.turns.push({ question, answer: text.slice(0, 20000) });
  } catch (error) {
    if (!text) answer.textContent = "No answer.";
    if (error.name !== "AbortError") $("question").value ||= question;
    throw error;
  } finally {
    if (state.busy === abort) state.busy = null;
    $("send").disabled = false;
  }
}

/** Turns [1] and [2] in the answer into buttons that open the source. */
function showAnswer(node, text, citations) {
  node.replaceChildren(...text.split(/(\[\d+\])/).map((part) => {
    const cited = /^\[\d+\]$/.test(part) && citations.find((c) => `[${c.index}]` === part);
    if (!cited) return document.createTextNode(part);
    const button = sourceButton(cited, String(cited.index));
    button.className = "cite";
    button.setAttribute("aria-label", `Source ${cited.index}: ${cited.filename}`);
    return button;
  }));
}

function sourceButton(citation, label) {
  const button = el("button", label, { type: "button" });
  button.onclick = guard(() => openText(citation.document_id, citation));
  return button;
}

async function openText(documentId, citation) {
  const { document: doc, chunks } = await getJson(`/documents/${encodeURIComponent(documentId)}/text`);
  $("source-name").textContent = doc.filename;
  $("source-info").textContent = `Version ${doc.version}${citation?.location ? ` · ${citation.location}` : ""}`;
  const parts = chunks.map((chunk) => el("p", chunk));
  $("source-text").replaceChildren(...parts);
  if ($("ask").hidden) show("ask");
  $("source").hidden = false;
  const found = citation && parts[chunks.findIndex((chunk) => chunk.startsWith(citation.snippet))];
  if (found) {
    found.className = "found";
    $("source").scrollTop = found.offsetTop - $("source").offsetTop - 20;
  } else $("source").scrollTop = 0;
}

function rating(queryId) {
  const row = el("div", "Was this helpful?", { className: "rate" });
  const send = (helpful) => guard(async () => {
    let comment = null;
    if (!helpful) {
      comment = await prompt("What was wrong?", "This helps to improve the answers (optional)");
      if (comment === null) return;
    }
    await sendJson("POST", `/queries/${queryId}/feedback`, { helpful, comment: comment || null });
    row.replaceChildren("Thank you for your feedback.");
  });
  row.append(
    el("button", "👍 Yes", { type: "button", onclick: send(true) }),
    el("button", "👎 No", { type: "button", onclick: send(false) }),
  );
  return row;
}

// ---------------------------------------------------------------- dialog

/** Resolves to true/false, or to the typed text (null when cancelled) if there is an input. */
function dialog(title, body, okText, input) {
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(...body);
  $("dialog-ok").textContent = okText;
  $("dialog").returnValue = "";
  $("dialog").showModal();
  return new Promise((resolve) => {
    $("dialog").onclose = () => {
      const ok = $("dialog").returnValue === "ok";
      resolve(input ? (ok ? input.value.trim() : null) : ok);
    };
  });
}

function prompt(title, label, value = "", required = false) {
  const input = el("input", null, { id: "dialog-input", value, required, maxLength: 2000 });
  return dialog(title, [el("label", label, { htmlFor: "dialog-input" }), input], "Save", input);
}

// ---------------------------------------------------------------- documents

async function loadDocuments() {
  clearTimeout(state.refresh);
  const docs = await getJson("/documents?limit=500");
  $("document-rows").replaceChildren(...docs.map(documentRow));
  $("no-documents").hidden = docs.length > 0;
  if (docs.some((d) => d.status === "queued" || d.status === "processing")) {
    state.refresh = setTimeout(guard(loadDocuments), 2000);
  }
}

function status(doc) {
  if (doc.status === "failed") return el("td", `Failed: ${doc.error}`, { className: "bad" });
  if (doc.status !== "ready") return el("td", "Reading…");
  return el("td", doc.warning ? `Ready. ${doc.warning}` : "Ready");
}

function documentRow(doc) {
  const row = el("tr");
  const actions = el("td");
  const button = (text, action) => actions.append(el("button", text, { type: "button", onclick: guard(action) }));
  if (doc.status === "ready") button("Read", () => openText(doc.id));
  button("History", () => showHistory(doc));
  if (state.me.is_admin) {
    button("Readers", async () => {
      const text = await prompt(
        "Who can read this document?", 'Group names separated by commas, or "everyone". This includes older versions.',
        doc.allowed_groups.join(", "), true,
      );
      if (!text) return;
      await sendJson("PUT", `/documents/${doc.id}/access`, { allowed_groups: text.split(",") });
      await loadDocuments();
    });
  }
  if (state.me.can_edit) {
    button("Delete", async () => {
      const what = doc.is_current
        ? `“${doc.filename}” and all its versions will be deleted. This can't be undone.`
        : `Version ${doc.version} of “${doc.filename}” will be deleted. This can't be undone.`;
      if (!(await dialog("Delete?", [el("p", what)], "Delete"))) return;
      await api(`/documents/${doc.id}`, { method: "DELETE" });
      await loadDocuments();
    });
  }
  row.append(
    el("td", doc.filename), el("td", doc.version), status(doc),
    el("td", doc.allowed_groups.join(", ")), el("td", when(doc.created_at)), actions,
  );
  return row;
}

async function showHistory(doc) {
  const versions = await getJson(`/documents/${doc.id}/versions`);
  const list = el("ul");
  for (const v of versions) {
    const item = el("li", `Version ${v.version} · ${when(v.created_at)} · ${v.is_current ? "in use" : v.status} `);
    if (v.status === "ready") {
      const open = guard(() => { $("dialog").close(); return openText(v.id); });
      item.append(el("button", "Read", { type: "button", onclick: open }));
    }
    list.append(item);
  }
  await dialog(doc.filename, [list], "Close");
}

async function upload(event) {
  const form = event.target;
  const button = form.querySelector("button");
  const choice = $("visible").value;
  const docs = await getJson("/documents?limit=500");
  if (choice === "keep" && !docs.some((d) => d.filename === $("file").files[0].name)) {
    // A new document would be shared with everyone.
    throw new Error("There is no document with this name yet. Please choose who can read it.");
  }
  const body = new FormData();
  body.append("file", $("file").files[0]);
  if (choice !== "keep") body.append("allowed_groups", choice === "*" ? $("groups").value : choice);
  button.disabled = true;
  try {
    const result = await (await api("/documents", { method: "POST", body })).json();
    form.reset();
    $("other-groups").hidden = true;
    await loadDocuments();
    if (result.duplicate) say("This file is already there and has not changed.");
  } finally {
    button.disabled = false;
  }
}

// ---------------------------------------------------------------- admin

const row = (...cells) => {
  const tr = el("tr");
  tr.append(...cells.map((c) => el("td", c)));
  return tr;
};

async function loadAdmin() {
  const [usage, bad] = await Promise.all([getJson("/usage"), getJson("/queries?helpful=false")]);
  const limit = usage.budget_usd === null ? "no limit set" : `limit ${usd(usage.budget_usd)}`;
  $("cost").textContent = `${usd(usage.cost_usd)} in ${usage.month} (${limit})`;
  $("usage-rows").replaceChildren(
    ...usage.users.map((u) => row(u.user_id, u.questions, u.from_cache, usd(u.cost_usd))));
  $("feedback-rows").replaceChildren(
    ...bad.map((q) => row(when(q.at), q.user_id, q.question, q.answer.slice(0, 300), q.comment)));
  $("audit-rows").replaceChildren();
  state.oldest = null;
  await moreAudit();
}

async function moreAudit() {
  const page = 50;
  const events = await getJson(`/audit?limit=${page}` + (state.oldest ? `&before=${state.oldest}` : ""));
  $("audit-rows").append(...events.map((e) => row(when(e.at), e.user_id, e.action.replace(/_/g, " "),
    Object.entries(e.detail).filter(([k]) => !k.endsWith("_id") && !k.endsWith("_ids"))
      .map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`).join(" · "))));
  if (events.length) state.oldest = events.at(-1).id;
  $("more-audit").hidden = events.length < page;
}

// ---------------------------------------------------------------- start

$("tabs").onclick = guard((event) => event.target.dataset.tab && show(event.target.dataset.tab));
$("sign-out").onclick = () => { say(""); signOut(); };
$("new-chat").onclick = () => { say(""); newChat(); $("question").focus(); };
$("close-source").onclick = () => { $("source").hidden = true; };
$("more-audit").onclick = guard(moreAudit);
$("visible").onchange = () => {
  $("other-groups").hidden = $("visible").value !== "*";
  $("groups").required = $("visible").value === "*";
};
$("visible").required = true;
$("question").onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("ask-form").requestSubmit();
  }
};
const onSubmit = (id, action) => {
  const run = guard(action);
  $(id).onsubmit = (event) => { event.preventDefault(); return run(event); };
};
onSubmit("ask-form", ask);
onSubmit("upload-form", upload);
onSubmit("key-form", async () => {
  sessionStorage.setItem("credentials", JSON.stringify({ "X-API-Key": $("key").value.trim() }));
  try {
    await enter();
    $("key").value = "";
  } catch (error) {
    sessionStorage.clear();
    throw error;
  }
});

guard(async () => {
  try {
    const config = await (await fetch("/ui-config")).json();
    if (config.issuer) {
      $("company-sign-in").hidden = false;
      $("company-sign-in").onclick = guard(() => startCompanySignIn(config));
      const params = new URLSearchParams(location.search);
      if (params.has("state")) await finishCompanySignIn(config, params);
    }
    if (credentials()) return await enter();
  } catch (error) {
    sessionStorage.clear();
    show("sign-in");
    throw error;
  }
  show("sign-in");
})();
