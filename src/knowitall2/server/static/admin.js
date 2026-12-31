// The KnowItAll2 server's admin page: set up, sign in, add and remove agents, and keep the server healthy.
// Plain JavaScript with no build step. Text from the server is only ever set as text, never as HTML.
"use strict";

const main = document.getElementById("main");
const state = { form: null, refresh: null };
const AGENT_NAMES = { "claude-code": "Claude Code", codex: "Codex" };

// --- Helpers ---

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === undefined || value === null || value === false) continue;
    if (name === "class") node.className = value;
    else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value === true) node.setAttribute(name, "");
    else node.setAttribute(name, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(method, path, body) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (state.form) headers["X-KnowItAll2-Form"] = state.form;
  const response = await fetch(`/admin/api/${path}`, {
    method, headers, credentials: "same-origin", body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = {};
  try { data = await response.json(); } catch (_) { /* not JSON */ }
  if (!response.ok) {
    const error = new Error(data.error || `The server answered ${response.status}.`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function toast(message) {
  const node = document.getElementById("toast");
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.hidden = true; }, 3500);
}

function show(...nodes) {
  stopRefresh();
  main.replaceChildren(...nodes);
  const first = main.querySelector("input");
  (first || main).focus();
}

function sentence(text) {
  const value = String(text || "").trim();
  if (!value) return "";
  return value.charAt(0).toUpperCase() + value.slice(1) + (/[.!?]$/.test(value) ? "" : ".");
}

function errorBox() {
  return el("p", { class: "error", role: "alert", hidden: true });
}

function fail(box, error) {
  if (error.status === 401 && state.form) { start(); return; }
  box.textContent = sentence(error.message);
  box.hidden = false;
}

function field(label, name, type = "text", extra = {}) {
  return el("label", {}, label, el("input", { type, name, required: true, ...extra }));
}

function values(form) {
  return Object.fromEntries(new FormData(form).entries());
}

function when(iso) {
  if (!iso) return "never";
  const moment = new Date(iso);
  const seconds = Math.round((Date.now() - moment.getTime()) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
  return moment.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function clock(iso) {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

function size(bytes) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function codeBox(code, fresh = false) {
  const input = el("input", { type: "text", readonly: true, value: code, "aria-label": "Code",
                              class: fresh ? "fresh" : null, onclick: (event) => event.target.select() });
  const copy = el("button", { type: "button", class: "button quiet", onclick: async () => {
    input.select();
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(code); toast("Copied."); return; } catch (_) { /* fall through */ }
    }
    toast("Selected. Press Ctrl+C to copy.");
  } }, "Copy");
  return el("div", { class: "code-box" }, input, copy);
}

function samePassword(form) {
  const data = values(form);
  if (data.password !== data.confirm) throw new Error("the two passwords are not the same");
  return data;
}

// --- Signing in ---

function setupView() {
  const box = errorBox();
  const form = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    try {
      const data = samePassword(form);
      const answer = await api("POST", "setup", {
        setup_code: data.setup_code, username: data.username, new_password: data.password });
      state.form = answer.form;
      recoveryView(answer.recovery_code, "Your admin account is ready.");
    } catch (error) { fail(box, error); }
  } },
  field("Setup code", "setup_code", "text", { autocomplete: "off", spellcheck: "false" }),
  el("p", { class: "hint" }, "The server printed it in its log when it started. With Docker: ",
    el("code", {}, "docker compose -f deploy/compose.yaml logs knowitall2")),
  field("Username", "username", "text", { autocomplete: "username", maxlength: 64 }),
  field("Password", "password", "password", { autocomplete: "new-password", minlength: 10 }),
  field("Password again", "confirm", "password", { autocomplete: "new-password", minlength: 10 }),
  el("p", { class: "hint" }, "At least 10 characters. A password manager can make one for you."),
  box,
  el("button", { class: "button", type: "submit" }, "Create admin account"));
  show(el("section", { class: "card narrow" },
    el("header", {}, el("h1", {}, "Set up your server"),
      el("p", { class: "lead" }, "This server has no admin account yet, so you'll create one. "
        + "Only this account can connect agents and look after the server.")),
    form));
}

function recoveryView(code, heading) {
  const done = el("button", { class: "button", type: "button", disabled: true, onclick: () => start() }, "Continue");
  const check = el("input", { type: "checkbox", onchange: (event) => { done.disabled = !event.target.checked; } });
  show(el("section", { class: "card narrow" },
    el("header", {}, el("h1", {}, "Save your recovery code"),
      el("p", { class: "lead" }, `${heading} If you ever forget your password, this code lets you set a new one. `
        + "It is shown only now, and it works once.")),
    codeBox(code, true),
    el("p", { class: "hint" }, "Keep it somewhere safe, such as your password manager."),
    el("label", { class: "check" }, check, "I've saved my recovery code"),
    done));
}

function signInView() {
  const box = errorBox();
  const form = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    try {
      const answer = await api("POST", "sign-in", values(form));
      state.form = answer.form;
      start();
    } catch (error) { fail(box, error); }
  } },
  field("Username", "username", "text", { autocomplete: "username" }),
  field("Password", "password", "password", { autocomplete: "current-password" }),
  box,
  el("button", { class: "button", type: "submit" }, "Sign in"));
  show(el("section", { class: "card narrow" },
    el("header", {}, el("h1", {}, "Sign in")),
    form,
    el("p", {}, el("button", { type: "button", class: "link", onclick: recoverView }, "Forgot your password?"))));
}

function recoverView() {
  const box = errorBox();
  const form = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    try {
      const data = samePassword(form);
      const answer = await api("POST", "recover", {
        username: data.username, recovery_code: data.code, new_password: data.password });
      state.form = answer.form;
      recoveryView(answer.recovery_code, "Your new password is set, and your old recovery code no longer works.");
    } catch (error) { fail(box, error); }
  } },
  field("Username", "username", "text", { autocomplete: "username" }),
  field("Recovery code", "code", "text", { autocomplete: "off", spellcheck: "false" }),
  field("New password", "password", "password", { autocomplete: "new-password", minlength: 10 }),
  field("New password again", "confirm", "password", { autocomplete: "new-password", minlength: 10 }),
  box,
  el("button", { class: "button", type: "submit" }, "Set new password"));
  show(el("section", { class: "card narrow" },
    el("header", {}, el("h1", {}, "Set a new password"),
      el("p", { class: "lead" }, "Use the recovery code you saved when you set up the server.")),
    form,
    el("p", { class: "hint" }, "Lost the code too? Add KNOWITALL2_RESET_ADMIN to the server's compose file and "
      + "restart it; the server's guide explains how. Memories and connected agents are kept."),
    el("p", {}, el("button", { type: "button", class: "link", onclick: signInView }, "Back to sign in"))));
}

// --- The server ---

function agentsCard(data) {
  const box = errorBox();
  const fresh = el("div", { hidden: true });
  const form = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    box.hidden = true;
    try {
      const made = await api("POST", "agents/add", values(form));
      form.reset();
      fresh.replaceChildren(
        el("p", {}, `Join code for ${made.name}:`),
        codeBox(made.code, true),
        el("p", { class: "hint" }, `Give it to the agent that is installing KnowItAll2. It works once, until `
          + `${clock(made.expires_at)} (15 minutes).`));
      fresh.hidden = false;
      refresh(false);
    } catch (error) { fail(box, error); }
  } },
  el("div", { class: "row" },
    field("Name", "name", "text", { placeholder: "For example: Workstation - Codex", maxlength: 80 }),
    el("button", { class: "button", type: "submit" }, "Add an agent")),
  box);

  const codes = data.codes.length ? el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, el("th", {}, "Waiting to be used"), el("th", {}, "Works until"), el("th", {}))),
    el("tbody", {}, data.codes.map((code) => el("tr", {},
      el("td", {}, code.name), el("td", {}, clock(code.expires_at)),
      el("td", { class: "actions" }, el("button", { type: "button", class: "button danger", onclick: async () => {
        try { await api("POST", "codes/cancel", { id: code.id }); toast("Code cancelled."); refresh(false); }
        catch (error) { fail(box, error); }
      } }, "Cancel"))))))) : null;

  const agents = data.agents.length ? el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Name", "Agent", "Computer", "Version", "Last checked in", ""].map(
      (title) => el("th", {}, title)))),
    el("tbody", {}, data.agents.map((agent) => el("tr", {},
      el("td", {}, agent.name),
      el("td", {}, AGENT_NAMES[agent.agent] || agent.agent || "—"),
      el("td", {}, agent.computer || "—"),
      el("td", {}, agent.version || "—"),
      el("td", { title: agent.last_seen_at || "" }, when(agent.last_seen_at)),
      el("td", { class: "actions" }, el("button", { type: "button", class: "button danger", onclick: async () => {
        if (!confirm(`Remove ${agent.name}? Its key stops working at once. The memories it saved stay.`)) return;
        try { await api("POST", "agents/remove", { id: agent.id }); toast(`${agent.name} was removed.`); refresh(false); }
        catch (error) { fail(box, error); }
      } }, "Remove"))))))) : el("p", { class: "empty" }, "No agents are connected yet.");

  return el("section", { class: "card" },
    el("header", {}, el("h2", {}, "Agents"),
      el("p", { class: "lead" }, "Each coding agent connects with its own one-time code. Claude Code and Codex on "
        + "the same computer each need one.")),
    form, fresh, el("div", { id: "codes" }, codes), el("div", { id: "agents" }, agents));
}

// --- Other programs ---

const PROGRAM_RIGHTS = [
  ["shared", "Search what you shared", "Only memories shared with this program or with all programs."],
  ["add", "Add lessons", "Saved as the program's own, never as your words. Only this program sees new lessons in shared search, unless marked private."],
  ["everything", "Search everything", "Every memory. Choose this only for a program that keeps the answers to you."],
];

function rightsBoxes(chosen, onchange) {
  return PROGRAM_RIGHTS.map(([right, label, hint]) => el("label", { class: "check", title: hint },
    el("input", { type: "checkbox", name: `right-${right}`, value: right, checked: chosen.includes(right), onchange }),
    label));
}

const ticked = (node) => [...node.querySelectorAll("input[type=checkbox]:checked")].map((box) => box.value);

function sharingRow(item, programs, stop) {
  const memory = item.now ?? item;
  const error = errorBox();
  const text = el("td", {},
    item.found === false ? el("p", { class: "hint" }, item.now
      ? "The words changed. Review the new text before sharing again." : "No longer in use.") : null,
    memory.text, item.shared_by ? el("p", { class: "hint" }, "From ", item.shared_by) : null, error);
  const choices = el("td", {});
  const actions = el("td", { class: "actions" });
  const row = el("tr", { "data-memory": item.id }, text, choices, actions);
  if (item.found !== false || item.now) {
    const save = el("button", { class: "button quiet", type: "button", disabled: true, onclick: async () => {
      const ids = ticked(choices);
      save.disabled = true;
      error.hidden = true;
      try {
        await api("POST", "shared/set", { id: memory.id, text: memory.text, audience: ids.includes("all") ? "all" : ids });
        if (stop) row.removeAttribute("data-edited");
        else row.remove();
        toast("Sharing saved.");
        refresh(false);
      } catch (err) { save.disabled = false; fail(error, err); }
    } }, item.found ? "Save" : "Share");
    function change({ target }) {
      const boxes = [...choices.querySelectorAll("input")];
      if (target.checked) {
        for (const box of boxes) {
          if (box !== target && (box.value === "all" || target.value === "all")) box.checked = false;
        }
      }
      const edited = boxes.some((box) => box.checked !== box.defaultChecked);
      row.toggleAttribute("data-edited", edited);
      save.disabled = !edited || !ticked(choices).length;
    }
    const selected = item.found ? [item.audience].flat() : [];
    for (const { id, name } of [{ id: "all", name: "All programs" }, ...programs]) {
      const duplicate = id !== "all" && (name === "All programs" || programs.some((p) => p.name === name && p.id !== id));
      choices.append(el("label", { class: "check" },
        el("input", { type: "checkbox", value: id, checked: selected.includes(id), onchange: change }),
        duplicate ? `${name} (${id})` : name));
    }
    actions.append(save);
  }
  if (stop) actions.append(el("div", {}, el("button", { type: "button", class: "link",
    onclick: () => { row.removeAttribute("data-edited"); stop(item.id); } }, "Stop sharing")));
  return row;
}

function programsCard(data) {
  const box = errorBox();
  box.id = "programs-error";
  const fresh = el("div", { hidden: true });
  const act = async (path, body, message) => {
    // A refresh replaces the lists but not this form, so the box on the page is the one that is seen.
    const seen = document.getElementById("programs-error") ?? box;
    seen.hidden = true;
    try { await api("POST", path, body); if (message) toast(message); } catch (error) { fail(seen, error); }
    refresh(false);
  };
  const form = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    box.hidden = true;
    try {
      const made = await api("POST", "programs/add", { name: form.elements.name.value, rights: ticked(form) });
      form.reset();
      fresh.replaceChildren(
        el("p", {}, `Code for ${made.name}:`),
        codeBox(made.code, true),
        el("p", { class: "hint" }, `Enter it in the program's own settings. It works once, until ${clock(made.expires_at)} (15 minutes).`));
      fresh.hidden = false;
      refresh(false);
    } catch (error) { fail(box, error); }
  } },
  el("div", { class: "row" },
    field("Name", "name", "text", { placeholder: "For example: Console", maxlength: 80 }),
    el("button", { class: "button", type: "submit" }, "Add a program")),
  el("div", { class: "row" }, rightsBoxes(["shared", "add"])),
  el("p", { class: "hint" }, "Search everything shows the program every memory, private ones too. Tick it only for a program "
    + "that keeps such answers to you."),
  box);

  const codes = data.program_codes.map((code) => el("tr", {},
    el("td", {}, code.name), el("td", {}, `Code works until ${clock(code.expires_at)}`), el("td", {}, "—"),
    el("td", { class: "actions" }, el("button", { type: "button", class: "button danger",
      onclick: () => act("programs/cancel", { id: code.id }, "Code cancelled.") }, "Cancel"))));
  const rows = data.programs.map((program) => {
    const row = el("tr", {},
      el("td", {}, program.name),
      el("td", {}, rightsBoxes(program.rights, () => act("programs/rights", { id: program.id, rights: ticked(row) }, "Saved.")),
        program.rights.length ? null : el("p", { class: "hint" }, "It can do nothing until you tick something. That is also so after "
          + "a backup was put back: look first whether both lists here are still right.")),
      el("td", { title: program.last_seen_at || "" }, when(program.last_seen_at)),
      el("td", { class: "actions" }, el("button", { type: "button", class: "button danger", onclick: () => {
        if (confirm(`Remove ${program.name}? Its key stops working at once. The lessons it added stay.`)) {
          act("programs/remove", { id: program.id }, `${program.name} was removed.`);
        }
      } }, "Remove")));
    return row;
  });
  const programs = rows.length + codes.length ? el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Name", "May", "Last used", ""].map((title) => el("th", {}, title)))),
    el("tbody", {}, codes, rows))) : el("p", { class: "empty" }, "No other programs are connected.");

  const stop = (id) => act("shared/end", { id }, "Sharing stopped.");
  const shared = data.shared.length ? el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Shared memory", "Shared with", ""].map((title) => el("th", {}, title)))),
    el("tbody", {}, data.shared.map((item) => sharingRow(item, data.programs, stop)))))
    : el("p", { class: "empty" }, "Nothing is shared yet.");

  const results = el("div", {});
  const find = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    box.hidden = true;
    try {
      const { found } = await api("POST", "shared/find", { query: find.elements.query.value });
      const current = await api("GET", "overview");
      const sharedIds = new Set(current.shared.filter((item) => item.found || item.now).map((item) => item.now?.id ?? item.id));
      results.replaceChildren(found.length ? el("div", { class: "table-wrap" }, el("table", {}, el("tbody", {},
        found.map((item) => sharedIds.has(item.id)
          ? el("tr", {}, el("td", {}, item.text), el("td", { class: "hint" }, "See the list below."))
          : sharingRow(item, current.programs))))) : el("p", { class: "empty" }, "Nothing found."));
    } catch (error) { fail(box, error); }
  } },
  el("div", { class: "row" },
    field("Find a memory to share", "query", "text", { maxlength: 400 }),
    el("button", { class: "button quiet", type: "submit" }, "Find")));

  return el("section", { class: "card" },
    el("header", {}, el("h2", {}, "Other programs"),
      el("p", { class: "lead" }, "A program that is not a coding agent, such as a console for computers, gets only what you "
        + "tick here. It never gets a copy of the memory and cannot change what is in it.")),
    form, fresh, el("div", { id: "programs" }, programs),
    el("h3", {}, "Shared with programs"),
    el("p", { class: "hint" }, "Choose which programs can find each memory in shared search. “All programs” includes future connections. "
      + "Anyone using a selected program may see it. Earlier answers can remain after you stop sharing."),
    find, results, el("div", { id: "shared" }, shared));
}

function serverCard(data) {
  const server = data.server;
  const backup = server.last_backup ? when(server.last_backup)
    : "Not yet; the first is made a few minutes after the server starts";
  return el("section", { class: "card" },
    el("header", {}, el("h2", {}, "Server")),
    el("div", { class: "facts" },
      el("div", { class: "fact" }, el("span", {}, "Memories"), el("strong", {}, server.memories.toLocaleString())),
      el("div", { class: "fact" }, el("span", {}, "Database"), el("strong", {}, size(server.database_bytes))),
      el("div", { class: "fact" }, el("span", {}, "Last daily backup"), el("strong", {}, backup)),
      el("div", { class: "fact" }, el("span", {}, "Version"), el("strong", {}, server.version))),
    el("p", { class: "hint" }, "The server keeps a backup from each of the last seven days in its data folder. Copy them off "
      + "the server as part of your own backups, or download one now."),
    el("p", {}, el("a", { class: "button quiet", href: "/admin/api/backup", download: "" }, "Download a backup")));
}

const RIGHTS = {
  read_only: ["ok", "Read-only"],
  can_change: ["bad", "Can change things"],
  unknown: ["warn", "Not known yet"],
};

function sourcesCard(data) {
  const links = data.sources || [];
  const list = links.length ? links.map((link) => {
    const [tone, label] = RIGHTS[link.rights.status] || RIGHTS.unknown;
    const poll = !link.linked ? "Not linked yet"
      : link.last_poll ? `${link.ok ? "Worked" : "Failed"} ${when(link.last_poll)}` : "Not yet";
    const settle = link.rights.status === "unknown" ? el("p", { class: "hint" }, link.rights.checks_itself
      ? (link.enabled && link.linked ? "KnowItAll2 asks this system within the hour."
        : "KnowItAll2 asks this system once it is linked and its polling is on.")
      : "This system cannot say what its account may do: an agent checks the account on the system itself and "
        + "records what it saw.") : null;
    const changes = link.changes.length ? el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, ["When", "Who", "What"].map((title) => el("th", {}, title)))),
      el("tbody", {}, link.changes.map((change) => el("tr", {},
        el("td", { title: change.at }, when(change.at)), el("td", {}, change.by), el("td", {}, change.what))))))
      : el("p", { class: "empty" }, "No changes recorded yet.");
    return el("div", { class: "source" },
      el("h3", {}, `${link.name} `, el("span", { class: "hint" }, `${link.label} · ${link.url}`)),
      el("div", { class: "facts" },
        el("div", { class: "fact" }, el("span", {}, "Last poll"), el("strong", { title: link.error || "" }, poll)),
        el("div", { class: "fact" }, el("span", {}, "Polled"),
          el("strong", {}, !link.enabled ? "Paused" : link.interval_minutes ? `Every ${link.interval_minutes} min` : "—")),
        el("div", { class: "fact" }, el("span", {}, "Its account"), el("strong", {},
          el("span", { class: `pill ${tone}` }, label)))),
      el("p", { class: "hint" }, sentence(link.rights.words)),
      settle,
      el("h4", {}, "What agents can ask it live"),
      lookupsTable(link),
      el("h4", {}, "Machines noted as normally off"),
      expectedTable(link),
      el("h4", {}, "Live reads"),
      readsTable(link),
      el("h4", {}, "Recent changes"),
      changes);
  }) : [el("p", { class: "empty" }, "No systems are linked to this server.")];
  return el("section", { class: "card" },
    el("header", {}, el("h2", {}, "Linked systems"),
      el("p", { class: "lead" }, "Systems this server reads for every agent. Agents set them up. Live questions "
        + "will be asked only of a system whose account is read-only, unless you allow a specific one.")),
    el("div", { id: "sources" }, ...list));
}

// Notes that a machine is normally off: context shown beside live answers, never hiding an outage. Agents add them
// with their evidence; the owner adds one here, and withdraws any.
function expectedTable(link) {
  const box = errorBox();
  const send = async (body, done) => {
    box.hidden = true;
    try {
      await api("POST", "sources/expected", body);
      toast(done);
      refresh(false);
    } catch (error) { fail(box, error); }
  };
  const notes = link.expected || [];
  if (link.expected_error) {
    return el("p", { class: "error" }, `${sentence(link.expected_error)} The notes file on the server needs `
      + "repairing; nothing is shown or changed until then.");
  }
  const table = notes.length ? el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Machine", "Note", "Who and when", ""].map((title) => el("th", {}, title)))),
    el("tbody", {}, notes.map((note) => el("tr", {},
      el("td", {}, note.record || "—"),
      el("td", {}, el("span", { class: `pill ${note.until ? "warn" : "ok"}` },
        note.until ? "Withdrawn" : sentence(note.state).replace(/\.$/, "")),
        el("div", { class: "hint" }, sentence(note.reason || "")),
        note.evidence ? el("div", { class: "hint" }, `Evidence: ${note.evidence}`) : null),
      el("td", {}, `${note.by || "someone"} (${note.entered_by}), ${when(note.since)}`,
        note.until ? el("div", { class: "hint" }, `Withdrawn by ${note.withdrawn_by || "someone"}, ${when(note.until)}`
          + (note.withdrawn_reason ? `: ${note.withdrawn_reason}` : "")) : null),
      el("td", { class: "actions" }, note.until ? null : el("button", { type: "button", class: "button quiet",
        onclick: () => {
          if (window.confirm(`Withdraw the note that ${note.record} is ${note.state}? Its dates are kept.`)) {
            send({ action: "unexpect", note: note.note }, "Note withdrawn.");
          }
        } }, "Withdraw"))))))) : el("p", { class: "empty" }, "None.");
  const form = el("form", { class: "row", onsubmit: (event) => {
    event.preventDefault();
    const data = values(form);
    send({ action: "expect", link: link.id, name: data.machine, reason: data.reason }, "Note recorded.");
  } },
  el("label", {}, "Machine", el("input", { type: "text", name: "machine", required: true, maxlength: 120,
    placeholder: "its name in this system" })),
  el("label", {}, "Why it is normally off", el("input", { type: "text", name: "reason", required: true,
    minlength: 8, maxlength: 400, placeholder: "what it is for" })),
  el("button", { class: "button quiet", type: "submit" }, "Note as normally off"));
  return el("div", {}, table, form, box,
    el("p", { class: "hint" }, "A note is shown beside live answers about the machine. It hides no outage, and "
      + "holds only from when it is recorded."));
}

function lookupsTable(link) {
  const box = errorBox();
  const act = async (lookup, action) => {
    box.hidden = true;
    if (action === "remove" && !window.confirm(`Remove the question ${lookup.lookup}? Agents can add it again.`)) return;
    try {
      // An added question's revision as shown here: a question changed since is not what was allowed or removed.
      await api("POST", "sources/lookup", { link: link.id, lookup: lookup.lookup, action, rev: lookup.rev ?? null });
      toast(`${lookup.lookup}: done.`);
      refresh(false);
    } catch (error) { fail(box, error); }
  };
  if (!link.lookups || !link.lookups.length) return el("p", { class: "empty" }, "Nothing yet.");
  const readOnly = link.rights.status === "read_only";
  return el("div", {}, el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ["Question", "What it reads", "Now", ""].map((title) => el("th", {}, title)))),
    el("tbody", {}, link.lookups.map((lookup) => el("tr", {},
      el("td", {}, lookup.lookup),
      el("td", {}, lookup.summary,
        lookup.built_in ? null : el("div", { class: "hint" },
          `Added by ${lookup.added_by || "an agent"}, ${when(lookup.added_at)}` +
          (lookup.changed_by && lookup.rev > 1 ? `; changed by ${lookup.changed_by}, ${when(lookup.changed_at)}` : "")),
        // What it actually sends and shows: the summary is the agent's own words.
        lookup.question ? el("details", { class: "hint" }, el("summary", {}, "What it asks"),
          el("div", {}, `GET ${lookup.question.path}`),
          el("div", {}, `Shows: ${Object.keys(lookup.question.fields || {}).join(", ")}`)) : null),
      el("td", {}, el("span", { class: `pill ${lookup.runs ? "ok" : "warn"}` }, lookup.runs ? "Works" : "Off"),
        el("div", { class: "hint" }, sentence(lookup.why))),
      el("td", { class: "actions" },
        el("button", { type: "button", class: "button quiet", onclick: () => act(lookup, lookup.off ? "on" : "off") },
          lookup.off ? "Turn on" : "Turn off"),
        lookup.exception_kept ? el("button", { type: "button", class: "button quiet",
          onclick: () => act(lookup, "disallow") }, "Stop allowing")
          : !readOnly && !lookup.off ? el("button", { type: "button", class: "button quiet",
            onclick: () => act(lookup, "allow") }, "Allow anyway") : null,
        lookup.built_in ? null : el("button", { type: "button", class: "button quiet", onclick: () => act(lookup, "remove") },
          "Remove"))))))), box);
}

function readRows(entries) {
  return entries.map((read) => el("tr", {},
    el("td", { title: read.at }, when(read.at)),
    el("td", {}, [read.connection || read.agent || "—", read.computer ? ` · ${read.computer}` : ""].join("")),
    el("td", {}, read.lookup || "—"),
    el("td", {}, read.outcome === "ok" ? `${read.items ?? 0} found` : `${read.outcome}${read.stage ? ` (${read.stage})` : ""}`),
    el("td", {}, read.ms != null ? `${(read.ms / 1000).toFixed(1)} s` : "—")));
}

function readsTable(link) {
  state.shownReads = state.shownReads || {};
  const reads = link.reads || [];
  if (!reads.length) return el("p", { class: "empty" }, "No live reads yet.");
  const body = el("tbody", {}, readRows(reads));
  const counts = Object.entries(link.read_counts || {}).map(([outcome, count]) => `${count} ${outcome}`).join(", ");
  // Shown so far is reloaded whole, newest first: a read that arrived meanwhile never pushes one out or repeats one.
  const load = async (count) => {
    const found = await api("GET", `sources/reads?link=${encodeURIComponent(link.id)}&skip=0&limit=${count}`);
    body.replaceChildren(...readRows(found.reads));
    state.shownReads[link.id] = found.reads.length;
    more.hidden = found.reads.length < count;
  };
  const more = el("button", { type: "button", class: "button quiet", onclick: async () => {
    try { await load(Math.min(200, body.children.length + 50)); }
    catch (error) { toast(error.message || "Could not load older reads."); }
  } }, "Show older");
  if ((state.shownReads[link.id] || 0) > reads.length) {
    load(state.shownReads[link.id]).catch(() => {});
  }
  return el("div", {},
    el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, ["When", "Who", "Question", "Result", "Took"].map((title) => el("th", {}, title)))),
      body)),
    el("p", { class: "hint" }, `Kept 30 days: ${counts}. What was asked and answered is never kept.`),
    more);
}

function accountCard() {
  const passwordBox = errorBox();
  const passwordForm = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    passwordBox.hidden = true;
    try {
      const data = samePassword(passwordForm);
      await api("POST", "password", { current: data.current, new_password: data.password });
      passwordForm.reset();
      toast("Password changed. Other sign-ins were signed out.");
    } catch (error) { fail(passwordBox, error); }
  } },
  el("h3", {}, "Change password"),
  field("Current password", "current", "password", { autocomplete: "current-password" }),
  field("New password", "password", "password", { autocomplete: "new-password", minlength: 10 }),
  field("New password again", "confirm", "password", { autocomplete: "new-password", minlength: 10 }),
  passwordBox,
  el("div", {}, el("button", { class: "button quiet", type: "submit" }, "Change password")));

  const codeBoxError = errorBox();
  const recovery = el("form", { onsubmit: async (event) => {
    event.preventDefault();
    try {
      const answer = await api("POST", "recovery-code", values(recovery));
      recoveryView(answer.recovery_code, "Your old recovery code no longer works.");
    } catch (error) { fail(codeBoxError, error); }
  } },
  el("h3", {}, "New recovery code"),
  el("p", { class: "hint" }, "Lost your recovery code, or think someone saw it? Make a new one; the old one stops working."),
  field("Password", "password", "password", { autocomplete: "current-password" }),
  codeBoxError,
  el("div", {}, el("button", { class: "button quiet", type: "submit" }, "Make a new recovery code")));

  return el("section", { class: "card" }, el("header", {}, el("h2", {}, "Account")), passwordForm, recovery);
}

function overviewView(data) {
  const notice = data.reset_reminder ? el("div", { class: "notice", role: "note" },
    "The server was started with ", el("code", {}, "KNOWITALL2_RESET_ADMIN"), " in its compose file. "
    + "Empty that setting and restart the server, so it is not left in place.") : null;
  show(...[notice, agentsCard(data), programsCard(data), sourcesCard(data), serverCard(data), accountCard()].filter(Boolean));
  startRefresh();
}

async function refresh(whole) {
  try {
    const data = await api("GET", "overview");
    if (whole) { overviewView(data); return; }
    const card = agentsCard(data);
    document.getElementById("codes")?.replaceWith(card.querySelector("#codes"));
    document.getElementById("agents")?.replaceWith(card.querySelector("#agents"));
    const others = programsCard(data);
    document.getElementById("programs")?.replaceWith(others.querySelector("#programs"));
    // Keep unsaved choices through the periodic refresh.
    const shared = others.querySelector("#shared");
    for (const row of document.querySelectorAll("#shared [data-edited]")) {
      shared.querySelector(`[data-memory="${CSS.escape(row.dataset.memory)}"]`)?.replaceWith(row);
    }
    document.getElementById("shared")?.replaceWith(shared);
    document.getElementById("sources")?.replaceWith(sourcesCard(data).querySelector("#sources"));
  } catch (error) {
    if (error.status === 401) start();
  }
}

function startRefresh() {
  stopRefresh();
  state.refresh = setInterval(() => { if (!document.hidden) refresh(false); }, 30000);
}

function stopRefresh() {
  if (state.refresh) clearInterval(state.refresh);
  state.refresh = null;
}

// --- Start ---

async function start() {
  try {
    const current = await api("GET", "state");
    document.getElementById("version").textContent = `KnowItAll2 ${current.version}`;
    const who = document.getElementById("who");
    who.hidden = !current.signed_in;
    document.getElementById("who-name").textContent = current.username || "";
    state.form = current.form || null;
    if (current.setup_needed) setupView();
    else if (!current.signed_in) signInView();
    else refresh(true);
  } catch (error) {
    show(el("section", { class: "card narrow" }, el("h1", {}, "The server did not answer"),
      el("p", { class: "lead" }, sentence(error.message)),
      el("div", {}, el("button", { class: "button", type: "button", onclick: start }, "Try again"))));
  }
}

document.getElementById("sign-out").addEventListener("click", async () => {
  try { await api("POST", "sign-out", {}); } catch (_) { /* signed out either way */ }
  state.form = null;
  start();
});

start();
