import { $, $$, copy, el } from "./shared.js";

// ------------------------------------------------------------------- the proof

let proof = null;

function drawRounds() {
  for (const side of ["before", "after"]) {
    const rounds = proof[side];
    const twice = rounds.filter((round) => round.sold > 1).length;
    $(`[data-fill="${side}"]`).textContent = `${twice} of ${rounds.length}`;
    const box = $(`[data-rounds="${side}"]`);
    box.setAttribute("role", "img");
    box.setAttribute("aria-label", `Units sold per round: ${rounds.map((round) => round.sold).join(", ")}`);
    box.replaceChildren(...rounds.map((round) => el("i", { className: round.sold > 1 ? "twice" : "" })));
  }
}

function drawCase(tab) {
  for (const other of $$(".lanes [role=tab]")) {
    other.setAttribute("aria-selected", other === tab);
    other.tabIndex = other === tab ? 0 : -1;
  }
  const finding = proof.agent.scan.findings.find((f) => f.id === tab.dataset.finding);
  const fix = proof.agent.fixes[finding.id];
  const site = (name, { start_line, snippet }) =>
    el("li", {}, el("span", { textContent: `${name}, line ${start_line}` }), el("code", { textContent: snippet.replace(/\s+/g, " ") }));
  const steps = el("ol", {}, site("Reads", finding.read_site), site("Decides", finding.decision_site), site("Writes", finding.write_site));

  let patch;
  if (fix.diff) {
    const lines = fix.diff.trimEnd().split("\n").slice(2);
    const kind = { "+": "add", "-": "cut" };
    patch = el("pre", { className: "diff", tabIndex: 0 }, el("code", {}, ...lines.map((line) => el("span", { className: kind[line[0]] ?? "", textContent: line }))));
    patch.setAttribute("aria-label", `Patch for ${finding.route}`);
  } else {
    patch = el("div", { className: "none" }, el("p", { textContent: "No patch here. This count sits inside a helper function, and RaceGuard would rather propose nothing than something approximate. It still tells your agent what kind of lock the handler needs." }));
  }
  const strategies = {
    atomic_update: "The check moves into the UPDATE, so the database decides and writes in one step.",
    advisory_lock: "The limit covers many rows, so requests for the same group queue behind one lock.",
    insert_on_conflict: "Needs a unique index too. RaceGuard writes that migration and says the code change does nothing without it.",
  };
  $("#case").setAttribute("aria-labelledby", tab.id);
  $("#case").replaceChildren(
    el("h3", { textContent: `${finding.route} in ${finding.read_site.file}` }),
    steps, patch, el("p", { className: "fine", textContent: strategies[fix.strategy] }),
  );
  // Open the diff on the change itself, past the import hunk.
  const hunk = [...patch.querySelectorAll("span")].findLast((line) => line.textContent.startsWith("@@"));
  if (hunk) patch.scrollTop = hunk.offsetTop - patch.offsetTop - 18;
}

function drawGate() {
  const rows = proof.ci.summary.split("\n").filter((line) => /^\| (gated|unchanged)/.test(line));
  const cells = rows.map((row) => row.split("|").slice(1, -1).map((cell) => cell.trim().replaceAll("`", "")));
  cells.sort((a, b) => (b[0] === "gated") - (a[0] === "gated"));
  $("#gate").replaceChildren(
    ...cells.map(([status, , pattern, route]) =>
      el("li", { className: status },
        el("span", { textContent: route }),
        el("b", { textContent: pattern }),
        el("em", { textContent: status === "gated" ? "Blocks the build" : "Reported" }),
      ),
    ),
  );
}

const tabs = $$(".lanes [role=tab]");
tabs.forEach((tab, i) => {
  tab.addEventListener("click", () => proof && drawCase(tab));
  tab.addEventListener("keydown", (event) => {
    const move = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[event.key];
    if (!move || !proof) return;
    event.preventDefault();
    const next = tabs[(i + move + tabs.length) % tabs.length];
    next.focus();
    drawCase(next);
  });
});

try {
  proof = await (await fetch("proof.json")).json();
  drawRounds();
  drawCase(tabs[0]);
  drawGate();
  // What was just drawn pushed the sections down, so a link to one has to land again.
  if (location.hash) document.getElementById(location.hash.slice(1))?.scrollIntoView({ behavior: "instant" });
} catch (error) {
  console.error("The recorded proof did not load; the page still reads without it.", error);
}

// --------------------------------------------------------------------- the nav

const links = new Map($$(".top nav a[href^='#']").map((link) => [link.hash.slice(1), link]));
const watcher = new IntersectionObserver(
  (entries) => {
    for (const { target, isIntersecting } of entries) {
      if (!isIntersecting) links.get(target.id)?.removeAttribute("aria-current");
      else links.get(target.id)?.setAttribute("aria-current", "true");
    }
  },
  { rootMargin: "-45% 0px -54% 0px" },
);
for (const id of links.keys()) watcher.observe(document.getElementById(id));

// --------------------------------------------------------------------- install

$("#editor").addEventListener("change", (event) => {
  const uvx = `uvx --from "raceguard-cli[harness,mcp] @ git+https://github.com/Yadnyesh8/ReceGuard" raceguard mcp`;
  const claude = event.target.value === "claude-code";
  $("#editor-command").textContent = claude
    ? `claude mcp add -s user raceguard -- ${uvx} serve`
    : `${uvx} install ${event.target.value} --write`;
  $("#editor-note").textContent = claude
    ? "Run it once and it works in every project."
    : "Run it in your project folder, then restart the editor.";
});

// --------------------------------------------------- accounts and hosted access

const endpoint = `${location.origin}/mcp`;
let token = null; // held in memory only: the server keeps a hash and cannot show it again
let creating = true;

async function api(path, body) {
  const options = body && { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) };
  let response;
  try {
    response = await fetch(`/api/${path}`, options);
  } catch {
    throw new Error("Can't reach the server. Check your connection and try again.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error ?? "Something went wrong on our side. Try again.");
  return data;
}

function drawClient() {
  const bearer = `Bearer ${token ?? "YOUR-TOKEN"}`;
  const json = (value) => JSON.stringify(value, null, 2);
  const headers = { Authorization: bearer };
  const [where, text] = {
    claude: ["Run this in your project folder.", `claude mcp add --transport http raceguard ${endpoint} --header "Authorization: ${bearer}"`],
    cursor: ["Add this to .cursor/mcp.json. Keep that file out of git.", json({ mcpServers: { raceguard: { url: endpoint, headers } } })],
    vscode: ["Add this to .vscode/mcp.json. Keep that file out of git.", json({ servers: { raceguard: { type: "http", url: endpoint, headers } } })],
  }[$("#client").value];
  $("#client-where").textContent = where;
  $("#client-config").textContent = text;
}
$("#client").addEventListener("change", drawClient);

function drawAccount(account) {
  const entered = Boolean(account?.number);
  $("#entry").hidden = entered;
  $("#runner").hidden = !entered;
  $("#stub-empty").hidden = entered;
  $("#stub-token").hidden = !entered;
  $("#try").hidden = !token;
  if (entered) {
    $("#email").textContent = account.email;
    $("#token").textContent = token ?? `rg_…${account.hint}`;
    $("#token-copy").hidden = !token;
    $("#token-note").textContent = token
      ? "Copy it now. It isn't shown again after you leave this page."
      : "We only keep a hash of your token. Lost it? Replace it, and the old one stops working.";
  }
  drawClient();
}

function setMode(create) {
  creating = create;
  $("#entry-title").textContent = create ? "Create an account" : "Sign in";
  $("#entry-submit").textContent = create ? "Create account" : "Sign in";
  $("#entry-switch").textContent = create ? "I already have an account" : "I need an account";
  $("#password-help").hidden = !create;
  $("#entry-error").textContent = "";
  $("#entry").elements.password.autocomplete = create ? "new-password" : "current-password";
}
$("#entry-switch").addEventListener("click", () => setMode(!creating));

$("#entry").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = $("#entry-submit");
  $("#entry-error").textContent = "";
  button.disabled = true;
  try {
    const fields = Object.fromEntries(new FormData(form));
    token = (await api(creating ? "register" : "login", fields)).token ?? null;
    drawAccount(await api("me"));
    form.reset();
    $(token ? "#token-copy" : "#rotate").focus({ preventScroll: true });
  } catch (error) {
    $("#entry-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

$("#token-copy").addEventListener("click", (event) => {
  if (event.target.textContent === "Copy token") copy(token, event.target);
});

$("#rotate").addEventListener("click", async () => {
  try {
    token = (await api("token", {})).token;
    $("#result").replaceChildren();
    drawAccount(await api("me"));
  } catch (error) {
    $("#token-note").textContent = error.message;
  }
});

$("#logout").addEventListener("click", async () => {
  try {
    await api("logout", {});
    token = null;
    $("#result").replaceChildren();
    setMode(false);
    drawAccount(null);
    $("#entry").elements.email.focus({ preventScroll: true });
  } catch (error) {
    $("#token-note").textContent = error.message;
  }
});

$("#call").addEventListener("click", async (event) => {
  const button = event.target;
  button.disabled = true;
  try {
    const began = performance.now();
    const response = await fetch("/mcp", {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json, text/event-stream", authorization: `Bearer ${token}` },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "analyze_handler", arguments: {} } }),
    });
    const took = Math.round(performance.now() - began);
    if (!response.ok) throw new Error(response.status === 401 ? "That token was refused. Replace it and try again." : "The server is busy. Wait a minute and try again.");
    const { structuredContent } = (await response.json()).result;
    const { findings, files_scanned } = structuredContent.result ?? structuredContent;
    $("#result").replaceChildren(
      el("p", { textContent: `It works. Your token called analyze_handler and found ${findings.length} races in ${files_scanned} files, in ${took} ms.` }),
      el("ul", {}, ...findings.map((f) => el("li", {}, el("span", { textContent: f.route }), el("span", { textContent: f.pattern })))),
    );
  } catch (error) {
    $("#result").replaceChildren(el("p", { textContent: error.message }));
  } finally {
    button.disabled = false;
  }
});

drawAccount(null);
api("me").then(drawAccount, () => {}); // signed out is a fine default if this fails
