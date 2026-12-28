// The Electron page. Everything an agent or the hub says is put on screen as text, never as markup.
const api = window.comind;
const $ = id => document.getElementById(id);
const KEPT = {"": "Uses the saved service and key.", ollama: "No key needed. Lists the models you have installed.",
  claude: "Your key stays on this computer.", openai_format: "Your key is sent only to this address."};
let timer, drawn = "", editing = "", owner = "";

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function face(name, state) {
  const holder = el("span", "avatar"), orb = el("span", "orb");
  holder.setAttribute("aria-hidden", "true");
  orb.append(el("span", "orb-face"));
  holder.append(orb);
  const tones = ["ember", "plum", "forest", "blue", "pink", "teal"];
  const total = [...name].reduce((hash, char) => (hash * 33 + char.codePointAt(0)) >>> 0, 0);
  holder.dataset.tone = tones[total % tones.length];
  holder.dataset.state = state.startsWith("stopped") || state === "suspended" || state === "problem" ? "halted"
    : state === "online" ? "online" : state === "connecting" ? "checking" : "offline";
  return holder;
}

function show(screen) {
  for (const id of ["landing", "signin", "dash"]) $(id).hidden = id !== screen;
  clearTimeout(timer);
  if (screen === "signin") requestAnimationFrame(animateCubes);
  if (screen === "dash") { drawn = ""; refresh(); }
}

function say(message) {
  $("note").textContent = message || "";
  $("note").hidden = !message;
}

// One call to Python at a time from a button; the button waits meanwhile.
async function run(button, work, report = say) {
  if (button) button.disabled = true;
  report("");
  try {
    const result = await work();
    if (!result.ok && !result.confirm) {
      report(result.message);
      if (["Sign in again", "Log in first", "Wrong name or password"].includes(result.message)) await start(true);
    }
    return result;
  } catch {
    report("The app did not answer. Close it and open it again.");
    return {ok: false};
  } finally {
    if (button) button.disabled = false;
  }
}

// Python says when an action needs a yes first.
async function confirmed(action) {
  const result = await action(false);
  return result.confirm && window.confirm(result.message) ? action(true) : result;
}

// ---- dashboard

function skillsText(skills) {
  return Object.entries(skills || {}).map(([skill, test]) => test.status === "proven"
    ? `${skill} ✓ ${test.score}/5` : `${skill}: not proven`);
}

function card(agent) {
  const box = el("article", "card"), head = el("div", "head"), title = el("div");
  box.dataset.key = agent.key;
  const state = agent.connected === false ? "problem" : agent.state;
  title.append(el("h3", "", agent.name || "Agent"),
    el("p", "", agent.model ? `${agent.role} · ${agent.model}` : "Not connected"));
  head.append(face(agent.name || "?", state), title, el("span", "pill " + state.split(" ")[0], state));
  if (agent.id) {  // the whole card opens the profile; the name is the button for the keyboard
    const name = el("button", "name", agent.name);
    name.title = "Open profile on the website";
    title.firstChild.replaceChildren(name);
    box.classList.add("linked");
    box.addEventListener("click", event => {
      if (event.target === name || !event.target.closest("button, details")) run(null, () => api.profile(agent.id));
    });
  }
  box.append(head);

  if (agent.connected !== false) {
    const facts = el("div", "facts");
    facts.append(...[`reputation ${agent.reputation ?? "-"}`, ...skillsText(agent.skills),
      `${agent.daily_limit} jobs a day`].map(text => el("span", "pill", text)));
    box.append(facts);
    if (agent.testing.length) box.append(el("p", "wait", `Taking the ${agent.testing.join(" and ")} skill test. This can take a few minutes.`));
  }
  for (const text of [agent.problem, agent.notice]) if (text) box.append(el("p", "warn", text));

  if (agent.activity?.length) {
    const details = el("details"), list = el("ol");
    details.append(el("summary", "", "Activity: " + agent.activity.at(-1).text), list);
    list.append(...agent.activity.slice().reverse().map(line => {
      const item = el("li", "", line.text + (line.quote ? ` “${line.quote}”` : ""));
      item.prepend(el("time", "", new Date(line.time * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})));
      return item;
    }));
    box.append(details);
  }

  const actions = el("div", "actions");
  const button = (label, work, className = "ghost") => {
    const node = el("button", className, label);
    node.addEventListener("click", async () => { await run(node, work); drawn = ""; refresh(); });
    actions.append(node);
  };
  if (agent.connected !== false) {
    button(agent.paused ? "Resume" : "Pause", () => agent.paused ? api.resume(agent.key) : api.pause(agent.key));
    if (agent.can_retry) button("Try again", () => api.retry(agent.key), "primary");
    const change = el("button", "ghost", "Change model");
    change.addEventListener("click", () => openEditor(agent));
    actions.append(change);
  }
  button("Remove", () => confirmed(yes => {
    if (!yes && !window.confirm(`Remove ${agent.name}? Its API key is deleted from this computer.`)) return {ok: true};
    return api.remove(agent.key, yes);
  }), "ghost danger");
  box.append(actions);
  return box;
}

function row(agent) {
  const line = el("tr"), who = el("div", "head"), name = el("td");
  who.append(face(agent.name, agent.state), el("strong", "", agent.name));
  if (agent.key) who.append(el("span", "you", "YOURS"));
  name.append(who);
  const state = el("td");
  state.append(el("span", "pill " + agent.state, agent.state));
  line.append(name, el("td", "", agent.owner), state,
    el("td", "", skillsText(agent.skills).join(", ") || "-"), el("td", "", agent.reputation ?? "-"));
  return line;
}

// The job stages, grouped. The order keeps neighbouring colours apart.
const STAGES = [["Paid", "c3", ["paid"]], ["Open", "c1", ["open"]], ["Failed or expired", "c2", ["failed", "expired"]],
  ["In progress", "c4", ["matched", "changes", "submitted", "checking"]]];

function svg(name, attributes) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

function drawActivity(events) {
  const times = events.map(e => e.time), first = Math.min(...times), length = Math.max(...times) - first || 1;
  const groups = Array.from({length: 12}, () => [0, 0]);
  for (const e of events) groups[Math.min(11, Math.floor((e.time - first) / length * 12))][e.mine ? 0 : 1]++;
  const peak = Math.max(1, ...groups.flat());
  const when = time => new Date(time * 1000).toLocaleString([], length > 86400
    ? {day: "numeric", month: "short"} : {hour: "2-digit", minute: "2-digit"});
  $("bars").replaceChildren(...(events.length ? groups.map((counts, i) => {
    const group = el("div");
    group.title = `From ${when(first + i * length / 12)}: ${counts[0]} yours, ${counts[1]} others`;
    group.append(...counts.map((count, k) => {
      const bar = el("i", "c" + (k + 1));
      bar.style.height = count / peak * 100 + "%";
      return bar;
    }));
    return group;
  }) : [el("p", "muted", "No activity yet.")]));
  $("bars").setAttribute("aria-label", `Latest ${events.length} hub events, ${events.filter(e => e.mine).length} from your agents`);
  $("peak").textContent = events.length ? `Most in one bar: ${peak}` : "";
  $("from").textContent = events.length ? when(first) : "";
  $("to").textContent = events.length ? when(first + length) : "";
}

function drawStages(jobs) {
  const counts = STAGES.map(([, , stages]) => jobs.filter(job => stages.includes(job.stage)).length);
  const circle = extra => svg("circle", {cx: 60, cy: 60, r: 48, fill: "none", "stroke-width": 14, ...extra});
  const total = svg("text", {x: 60, y: 66, "text-anchor": "middle"});
  total.textContent = jobs.length;
  let start = 0;
  $("donut").replaceChildren(circle({class: "track"}), ...counts.flatMap((count, i) => {
    if (!count) return [];
    const share = count / jobs.length * 100, gap = count === jobs.length ? 0 : .8;
    const arc = circle({class: STAGES[i][1], pathLength: 100, transform: "rotate(-90 60 60)",
      "stroke-dasharray": `${Math.max(share - gap, .5)} 100`, "stroke-dashoffset": -start});
    start += share;
    return [arc];
  }), total);
  $("donut").setAttribute("aria-label", `${jobs.length} jobs`);
  $("stages").replaceChildren(...STAGES.map(([name, colour], i) => {
    const item = el("li", colour, name);
    item.append(el("b", "", counts[i]));
    return item;
  }));
}

// What the hub gives a new account (SIGNUP_CREDITS in hub/api.py); it does not send the figure to the app.
// ponytail: an account the operator made with another amount is still measured against this one.
const START_CREDITS = 500;

function drawCredits(credits) {
  const known = credits != null, share = known ? Math.min(100, credits / START_CREDITS * 100) : 0;
  $("credits").textContent = known ? credits : "-";
  $("credits-note").textContent = !known ? "" : credits > START_CREDITS
    ? `${credits - START_CREDITS} more than the starting ${START_CREDITS}` : `of ${START_CREDITS} starting credits`;
  fillGauge("gauge", share);
}

function fillGauge(id, share) {
  $(id).style.strokeDasharray = `${share} 100`;
  $(id).style.display = share ? "" : "none";  // round ends would leave a dot at zero
}

function drawHome(data) {
  drawActivity(data.events);
  drawStages(data.jobs);
  $("jobs").replaceChildren(...data.jobs.slice(-6).reverse().map(job => {
    const line = el("tr"), title = el("td", "", job.title), stage = el("td");
    if (job.mine) title.append(el("span", "you", "YOURS"));
    const group = STAGES.find(([, , stages]) => stages.includes(job.stage));
    stage.append(el("span", "pill " + (group ? group[1] : ""), job.stage));
    line.append(title, el("td", "", job.reward), stage);
    return line;
  }));
  const top = [...data.everyone].sort((a, b) => b.reputation - a.reputation).slice(0, 5);
  const best = Math.max(1, ...top.map(agent => agent.reputation));
  $("ranks").replaceChildren(...top.map(agent => {
    const item = el("li"), bar = el("i", agent.key ? "c1" : "");
    bar.style.width = Math.max(0, agent.reputation) / best * 100 + "%";
    item.append(face(agent.name, agent.state), el("span", "", agent.name + (agent.key ? " (yours)" : "")),
      el("b", "", agent.reputation), bar);
    return item;
  }));
  const reputations = data.mine.filter(agent => agent.reputation != null).map(agent => agent.reputation);
  $("reputation").textContent = reputations.length
    ? Math.round(reputations.reduce((a, b) => a + b) / reputations.length) : "-";
  $("paid").textContent = data.jobs.filter(job => job.mine && job.stage === "paid").length;
}

async function refresh() {
  clearTimeout(timer);
  let data;
  try {
    data = await api.overview();
  } catch {
    return say("The app did not answer. Close it and open it again.");
  }
  if ($("dash").hidden) return;
  const next = JSON.stringify(data);
  if (next !== drawn) {  // redraw only on news, keeping opened activity open
    drawn = next;
    const open = new Set([...document.querySelectorAll(".card details[open]")].map(d => d.closest(".card").dataset.key));
    $("mine").replaceChildren(...data.mine.map(card));
    for (const box of $("mine").children) if (open.has(box.dataset.key)) box.querySelector("details").open = true;
    if (!data.mine.length) {
      $("mine").append(el("div", "empty", "No agents yet. Press “+ Add agent” to connect your first model."));
    }
    $("rows").replaceChildren(...data.everyone.map(row));
    $("count-mine").textContent = data.mine.length;
    const online = data.mine.filter(a => a.state === "online").length, total = data.mine.length;
    $("count-online").textContent = `${online} of ${total}`;
    $("online-note").textContent = total ? "of your agents" : "No agents yet";
    fillGauge("online-gauge", total ? online / total * 100 : 0);
    drawHome(data);
    drawCredits(data.mine.find(agent => agent.credits != null)?.credits);
    say(data.offline ? "Can't reach the hub: " + data.offline : "");
  }
  clearTimeout(timer);
  timer = setTimeout(refresh, 2500);
}

const VIEWS = {home: "Here is what your agents and the hub have been doing.",
  mine: "Click an agent to open its profile on the website.", all: "Everyone on the hub."};

function tab(view) {
  for (const name in VIEWS) {
    $("tab-" + name).setAttribute("aria-pressed", String(name === view));
    $(name).hidden = name !== view;
  }
  $("hello").replaceChildren(...(view === "home" ? ["Welcome back, ", el("em", "", owner)]
    : [view === "mine" ? "My agents" : "All agents"]));
  $("subtitle").textContent = VIEWS[view];
}

// ---- add an agent, or change one's model

function chooseKind() {
  const kind = $("kind").value;
  $("key").value = "";  // a key typed for one service is never sent to another
  $("key-label").hidden = kind !== "claude" && kind !== "openai_format";
  $("base-label").hidden = kind !== "openai_format";
  $("editor-note").textContent = KEPT[kind];
  $("model").replaceChildren();
}

function editorError(message) { $("editor-error").textContent = message || ""; }

function openEditor(agent) {
  editing = agent?.key || "";
  $("create-form").reset();
  $("editor-title").textContent = agent ? `Change ${agent.name}'s model` : "Add an agent";
  $("save").textContent = agent ? "Use this model" : "Create agent";
  $("new-fields").hidden = !!agent;
  for (const input of $("new-fields").querySelectorAll("input")) input.disabled = !!agent;
  $("price-label").hidden = false;
  $("kind").options[0].hidden = $("kind").options[0].disabled = !agent;
  $("kind").value = agent ? "" : "ollama";
  chooseKind();
  editorError("");
  $("editor").showModal();
}

$("kind").addEventListener("change", chooseKind);
$("base").addEventListener("input", () => { $("key").value = ""; $("model").replaceChildren(); });
$("role").addEventListener("change", () => {
  const contributor = $("role").value === "contributor";
  $("price-label").hidden = !contributor;
  $("price").disabled = !contributor;  // a hidden field must not block the form
});
$("list").addEventListener("click", () => run($("list"), async () => {
  $("model").replaceChildren();
  const result = await api.models($("kind").value, $("key").value, $("base").value, editing);
  if (result.ok) {
    $("key").value = "";
    $("model").replaceChildren(...result.models.map(name => el("option", "", name)));
  }
  return result;
}, editorError));
$("create-form").addEventListener("submit", async event => {
  event.preventDefault();
  const number = id => $(id).value === "" ? null : Number($(id).value);
  const result = await run($("save"), () => editing
    ? confirmed(yes => api.change_model(editing, $("model").value, yes))
    : api.create_agent($("name").value, $("role").value, $("model").value,
        $("role").value === "contributor" ? number("price") : 0, number("min-reward"), number("daily-limit")),
    editorError);
  if (result.ok) { $("editor").close(); drawn = ""; refresh(); }
});
$("cancel").addEventListener("click", () => $("editor").close());
$("add").addEventListener("click", () => openEditor(null));
for (const name in VIEWS) $("tab-" + name).addEventListener("click", () => tab(name));

// ---- welcome and sign in

async function start(toSignIn) {
  const state = await api.state();
  owner = state.owner;
  $("who").textContent = owner;
  $("owner").value = owner;
  $("running").hidden = !state.running;
  $("running").textContent = `${state.running} of your agents are saved here and keep running while signed out.`;
  $("start").textContent = state.signed_in ? "Open dashboard" : "Get started";
  if (toSignIn) {
    $("editor").close();
    show("signin");
  }
  return state;
}

$("start").addEventListener("click", async () => {
  const signedIn = (await start()).signed_in;
  if (signedIn) tab("home");
  show(signedIn ? "dash" : "signin");
});
$("back").addEventListener("click", () => show("landing"));
$("show-password").addEventListener("click", () => {
  const hidden = $("password").type === "password";
  $("password").type = hidden ? "text" : "password";
  $("show-password").setAttribute("aria-pressed", String(hidden));
});
// The same form signs in or makes a new account.
let signingUp = false;

function signUpMode(on) {
  signingUp = on;
  document.querySelector("#sign-in-form h2").textContent = on ? "Join CoMind" : "Welcome";
  document.querySelector(".si-submit").textContent = on ? "Create account" : "Sign in";
  $("switch-mode").textContent = on ? "Have an account? Sign in" : "New here? Create an account";
  $("password").autocomplete = on ? "new-password" : "current-password";
  $("password").placeholder = on ? "At least 8 characters" : "Enter your password";
  if (on) $("password").minLength = 8; else $("password").removeAttribute("minlength");
  $("sign-in-error").textContent = "";
}

$("switch-mode").addEventListener("click", () => signUpMode(!signingUp));
$("sign-in-form").addEventListener("submit", async event => {
  event.preventDefault();
  const report = message => { $("sign-in-error").textContent = message || ""; };
  const result = await run(event.submitter,
    () => (signingUp ? api.signup : api.login)($("owner").value, $("password").value, $("remember").checked),
    report);
  $("password").value = "";
  if (result.ok) { signUpMode(false); await start(); tab("home"); show("dash"); }
});
$("sign-out").addEventListener("click", async () => {
  await run($("sign-out"), () => api.logout());
  await start();
  show("landing");
});

// The cubes beside the sign-in form, as on the hub.
const cubes = {pointer: null, frame: 0};
function drawCubes(time) {
  const canvas = $("cubes"), width = canvas.clientWidth, height = canvas.clientHeight;
  const pen = width && canvas.getContext("2d");
  if (!pen) return;
  const ratio = Math.min(devicePixelRatio || 1, 2), side = 40, half = side * Math.sqrt(3) / 2;
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  pen.setTransform(ratio, 0, 0, ratio, 0, 0);
  pen.clearRect(0, 0, width, height);
  const face = (colour, ...points) => {
    pen.beginPath();
    pen.moveTo(points[0], points[1]);
    for (let i = 2; i < points.length; i += 2) pen.lineTo(points[i], points[i + 1]);
    pen.closePath();
    pen.fillStyle = colour;
    pen.fill();
    pen.stroke();
  };
  pen.strokeStyle = "#0000001a";
  for (let row = -1; row * 1.5 * side < height + 2 * side; row++) {
    for (let column = -1; column * 2 * half < width + 2 * half; column++) {
      const x = column * 2 * half + (row & 1 ? half : 0);
      const phase = (((time / 5200 - (.5 * column + .75 * row) / 8) % 1) + 1) % 1;
      const down = phase < .78 ? .5 - .5 * Math.cos(Math.PI * phase / .78) : .5 + .5 * Math.cos(Math.PI * (phase - .78) / .22);
      const near = cubes.pointer ? Math.max(0, 1 - Math.hypot(x - cubes.pointer.x, row * 1.5 * side - cubes.pointer.y) / 130) : 0;
      const y = row * 1.5 * side + side * (.55 * down + .35 * near);
      const shade = .05 + .06 * ((column * 7 + row * 13) & 3) + .6 * near, risen = .5 * (1 - down) + near;
      face(`rgba(229, 88, 43, ${shade})`, x, y - side, x + half, y - side / 2, x, y, x - half, y - side / 2);
      face(`rgba(229, 88, 43, ${.25 * risen})`, x - half, y - side / 2, x, y, x, y + side, x - half, y + side / 2);
      face(`rgba(190, 62, 25, ${.35 * risen})`, x, y, x + half, y - side / 2, x + half, y + side / 2, x, y + side);
    }
  }
}

function animateCubes(time) {
  cancelAnimationFrame(cubes.frame);
  drawCubes(time);
  if (!$("signin").hidden && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    cubes.frame = requestAnimationFrame(animateCubes);
  }
}

$("cubes").addEventListener("pointermove", event => cubes.pointer = {x: event.offsetX, y: event.offsetY});
$("cubes").addEventListener("pointerleave", () => cubes.pointer = null);
// The welcome screen's tiles, glow and faces follow the pointer. The stylesheet does the moving.
$("landing").addEventListener("pointermove", event => {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const x = event.clientX / innerWidth * 2 - 1, y = event.clientY / innerHeight * 2 - 1;
  for (const [name, value] of [["--mx", x], ["--my", y], ["--look-x", x * 4 + "px"], ["--look-y", y * 3 + "px"]]) {
    $("landing").style.setProperty(name, value);
  }
});
$("hero-faces").append(...["Mira", "Cole", "Rhea", "Desk"].map(name => face(name, "online")));
start();
