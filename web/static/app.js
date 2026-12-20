const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};
const svg = (tag, attrs = {}, parent) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  parent?.append(node);
  return node;
};
const still = matchMedia("(prefers-reduced-motion: reduce)");

// ---------------------------------------------------------------- copy buttons

async function copy(text, button) {
  const label = button.textContent;
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "Copied";
  } catch {
    button.textContent = "Press ⌘C";
    getSelection().selectAllChildren(button.parentElement.querySelector("code") ?? $("#token"));
  }
  setTimeout(() => (button.textContent = label), 1600);
}
for (const box of $$(".copy")) {
  const button = el("button", { type: "button", textContent: "Copy" });
  button.addEventListener("click", () => {
    if (button.textContent === "Copy") copy(box.querySelector("code").textContent, button);
  });
  box.append(button);
}

// ------------------------------------------------------------------- the track

const SLOWDOWN = 150;
const track = $("#track");
let proof = null;
let run = "before";
let lanes = [];
let frame = 0;

function drawTrack() {
  if (!proof) return;
  const hero = $(".hero");
  const width = hero.clientWidth;
  const narrow = width <= 760;
  const lane = narrow ? 25 : Math.min(38, hero.clientHeight * 0.031);
  const bed = lane * 10;
  const margin = narrow ? 0 : 26;
  const radius = narrow ? 0 : lane * 3.4;
  const right = narrow ? 0 : Math.max(26, width * 0.03);
  // The copy is laid out inside the bend, from the same numbers as the lanes.
  hero.style.setProperty("--straight", `${bed + margin}px`);
  hero.style.setProperty("--bend", `${narrow ? 0 : bed + right}px`);

  const height = hero.clientHeight;
  const top = height - margin - bed;
  const turn = width - right - bed - radius;
  const path = (offset) => {
    const y = top + offset;
    if (narrow) return `M-60 ${y}H${width + 60}`;
    const r = radius + offset;
    return `M-60 ${y}H${turn}A${r} ${r} 0 0 0 ${turn + r} ${top - radius}V-60`;
  };
  const finish = narrow ? width * 0.62 : turn - lane;

  track.replaceChildren();
  track.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const grain = svg("pattern", { id: "grain", width: 200, height: 200, patternUnits: "userSpaceOnUse" }, svg("defs", {}, track));
  svg("image", { href: "grain.png", width: 200, height: 200, opacity: 0.5 }, grain);
  svg("path", { class: "bed", d: path(bed / 2), "stroke-width": bed }, track);
  svg("path", { class: "speckle", d: path(bed / 2), "stroke-width": bed }, track);
  for (let i = 0; i <= 10; i++) svg("path", { class: "line", d: path(i * lane) }, track);
  svg("rect", { class: "finish", x: finish, y: top, width: 7, height: bed }, track);

  const gutter = parseFloat(getComputedStyle($(".infield")).paddingLeft);
  const smears = svg("g", {}, track);
  const bibs = svg("g", { class: "bibs" }, track);
  const size = lane * 0.62;
  lanes = Array.from({ length: 10 }, (_, i) => {
    const d = path((i + 0.5) * lane);
    const guide = svg("path", { d, fill: "none" }, smears);
    const y = top + (i + 0.5) * lane;
    const painted = svg("text", { class: "painted", x: gutter + size * 0.5, y, dy: "0.36em", "font-size": size }, track);
    painted.textContent = i + 1;
    const trail = Array(16).fill(0.055).map((opacity) =>
      svg("path", { class: "smear", d, "stroke-width": lane * 0.6, "stroke-opacity": opacity }, smears),
    );
    const bib = svg("g", {}, bibs);
    const w = lane * 1.9;
    const h = lane * 0.74;
    svg("rect", { x: -w / 2, y: -h / 2, width: w, height: h, rx: 4 }, bib);
    const label = svg("text", { dy: "0.36em", "font-size": size * 0.86 }, bib);
    const bent = guide.getTotalLength();
    return {
      guide, trail, bib, label, total: bent,
      start: 60 + gutter + size + w * 0.9,
      line: 60 + finish - w / 2 - 5,
      // Winners settle past the line: round the bend, or near the edge on a phone.
      rest: narrow ? 60 + width - w / 2 - 10 : bent - 60 - height * 0.17,
    };
  });
  // Bibs go last so paint and smears stay underneath them.
  track.append(bibs);
  show(Infinity);
}

function show(ms) {
  const requests = [...proof[run][0].requests].sort((a, b) => a.start_ms - b.start_ms);
  let sold = 0;
  requests.forEach((request, i) => {
    const lane = lanes[i];
    const done = ms >= request.end_ms;
    const won = request.status === 200;
    const pace = (lane.line - lane.start) / (request.end_ms - request.start_ms);
    let at = lane.start + Math.max(0, ms - request.start_ms) * pace;
    let smear = ms > request.start_ms ? 150 : 0;
    if (done && !won) {
      at = lane.line;
      smear = Math.max(0, 150 - (ms - request.end_ms) * pace);
    } else if (done) {
      const past = ms === Infinity ? 1 : 1 - Math.exp((-(ms - request.end_ms) * pace) / (lane.rest - lane.line));
      at = lane.line + past * (lane.rest - lane.line);
      sold += 1;
    }
    const point = lane.guide.getPointAtLength(at);
    const ahead = lane.guide.getPointAtLength(at + 1);
    const turn = (Math.atan2(ahead.y - point.y, ahead.x - point.x) * 180) / Math.PI;
    lane.bib.setAttribute("transform", `translate(${point.x} ${point.y}) rotate(${turn})`);
    lane.bib.classList.toggle("out", done && !won);
    lane.label.textContent = done ? request.status : i + 1;
    lane.trail.forEach((part, n) => {
      const length = Math.min((smear * (n + 1)) / 16, at - lane.start + 40);
      part.setAttribute("stroke-dasharray", `${Math.max(0, length)} ${lane.total * 2}`);
      part.setAttribute("stroke-dashoffset", -(at - length));
    });
  });
  const last = Math.max(...requests.map((request) => request.end_ms));
  $("#clock").textContent = `${Math.min(ms, last).toFixed(1)} ms`;
  $("#sold").textContent = `Sold ${sold} of 1`;
  return last;
}

function replay() {
  cancelAnimationFrame(frame);
  if (still.matches) return void show(Infinity);
  const began = performance.now();
  const step = (now) => {
    const ms = Math.max(0, now - began) / SLOWDOWN;
    const last = show(ms);
    // Winners keep rolling for a while after the last answer is in.
    if (ms < last + 24) frame = requestAnimationFrame(step);
    else show(Infinity);
  };
  frame = requestAnimationFrame(step);
}

for (const button of $$("[data-run]")) {
  button.addEventListener("click", () => {
    run = button.dataset.run;
    for (const other of $$("[data-run]")) other.setAttribute("aria-pressed", other === button);
    if (proof) replay();
  });
}

// ------------------------------------------------------------------- the proof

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
  await document.fonts.load("900 20px Ribes");
  drawTrack();
  drawRounds();
  drawCase(tabs[0]);
  drawGate();
  replay();
  let drawn = innerWidth + "x" + $(".hero").clientHeight;
  new ResizeObserver(() => {
    const size = innerWidth + "x" + $(".hero").clientHeight;
    if (size === drawn) return; // it also fires once on observe, mid-replay
    drawn = size;
    cancelAnimationFrame(frame);
    drawTrack();
  }).observe($(".hero"));
} catch (error) {
  console.error("The recorded proof did not load; the page still reads without it.", error);
}

// --------------------------------------------------------------------- the nav

const links = new Map($$(".gantry nav a").map((link) => [link.hash.slice(1), link]));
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
  $("#editor-command").textContent = `raceguard mcp install ${event.target.value} --write`;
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
  $("#bib").classList.toggle("entered", entered);
  $("#entry").hidden = entered;
  $("#runner").hidden = !entered;
  $("#stub-empty").hidden = entered;
  $("#stub-token").hidden = !entered;
  $("#try").hidden = !token;
  if (entered) {
    $("#number").textContent = account.number;
    $("#number").classList.toggle("long", String(account.number).length > 3);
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
