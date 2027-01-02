const CFG = document.body.dataset;
const STATE = CFG.state;
const MEMORY = CFG.memory;
const EVERY = Number(CFG.every) || 3000;
const EXPIRED_TEXT = "Session expired: close and reopen the dashboard";
let TIMER = 0;
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
};
const num = (value) => (value === null || value === undefined) ? "?" : String(value);
const compact = (value) => {
  if (value === null || value === undefined) return "?";
  if (value >= 1e6) return (value / 1e6).toFixed(1) + "M";
  if (value >= 1e3) return (value / 1e3).toFixed(1) + "k";
  return String(Math.round(value));
};
const ago = (seconds) => {
  if (seconds === null || seconds === undefined) return "?";
  const s = Math.max(0, seconds);
  if (s < 90) return Math.round(s) + "s";
  if (s < 5400) return Math.round(s / 60) + "m";
  if (s < 172800) return (s / 3600).toFixed(1) + "h";
  return (s / 86400).toFixed(1) + "d";
};
const money = (value) => (value === null || value === undefined)
  ? "?" : "$" + Number(value).toFixed(2);

// One chip: a quiet label and its value in the ink colour.
function pill(label, value, cls) {
  const node = el("span", "pill" + (cls ? " " + cls : ""));
  if (label) node.append(el("span", "", label + " "));
  node.append(el("b", "", value));
  return node;
}

function health(state) {
  const box = document.getElementById("health");
  box.replaceChildren();
  box.append(pill("round", state.round
    ? (state.round.name || "?") + " " + state.round.done + "/" + state.round.total
    : "none"));
  box.append(pill("coordinator", state.coordinator || "none"));
  box.append(state.lease && state.lease.term
    ? pill("lease", "term " + state.lease.term +
        (state.lease.expires_in === null || state.lease.expires_in === undefined
          ? "" : ", " + ago(state.lease.expires_in) + " left"))
    : pill("lease", "no term"));
  const counts = {};
  (state.bots || []).forEach((bot) => {
    counts[bot.badge] = (counts[bot.badge] || 0) + 1;
  });
  const stand = ["working", "idle", "paused", "frozen", "stuck", "down"]
    .filter((name) => counts[name]).map((name) => name + " " + counts[name]);
  box.append(pill("bots", stand.length ? stand.join(" · ") : "none",
    counts.down ? "bad" : ""));
  const total = state.total || {};
  box.append(pill("today", num(total.turns) + " turns · " +
    compact(total.tokens_in) + "/" + compact(total.tokens_out) + " tok · " +
    money(total.cost)));
}

function card(bot, state) {
  const box = el("article", "card");
  const top = el("div", "top");
  top.append(el("span", "alias", bot.alias));
  top.append(el("span", "badge " + bot.badge, bot.badge));
  if (bot.role) top.append(el("span", "sub", bot.role));
  box.append(top);
  // A busy bot's state is "busy" and its badge "working" (BADGES): the badge is the test.
  const working = bot.badge === "working" || bot.state === "stuck";
  if (working) {
    const cap = bot.turn_timeout === null ? "" : " / " + ago(bot.turn_timeout);
    // #488: a row per running turn; an older record without the list draws its single one.
    const turns = (bot.running && bot.running.length) ? bot.running
      : [{topic: bot.topic, seconds: bot.turn_seconds, silent: null}];
    turns.forEach((turn) => {
      const took = turn.seconds === null || turn.seconds === undefined ? "?" : ago(turn.seconds);
      const quiet = turn.silent ? " · silent " + ago(turn.silent) : "";
      box.append(el("div", "doing",
        "working on " + (turn.topic || "?") + " for " + took + cap + quiet));
    });
    if (bot.queue) box.append(el("div", "doing", bot.queue + " queued behind them"));
  } else {
    box.append(el("div", "doing", bot.badge + " for " + ago(bot.since)));
  }
  const meta = el("div", "meta");
  const model = bot.model ? (bot.model + (bot.effort ? "/" + bot.effort : "")) : "?";
  meta.append(el("span", "", "runtime " + model));
  if (bot.max_parallel_turns) meta.append(el("span", "", "parallel " + bot.max_parallel_turns));
  if (bot.rev) meta.append(el("span", "", "rev " + bot.rev));
  meta.append(el("span", "", "pulse " + ago(bot.pulse_age) + " ago"));
  meta.append(el("span", "", "today " + num(bot.turns) + " turns"));
  meta.append(el("span", "", compact(bot.tokens_in) + "/" + compact(bot.tokens_out) + " tok"));
  meta.append(el("span", "", money(bot.cost)));
  // The queue sits right under the turn rows while working (#488), in the meta otherwise.
  if (bot.queue && !working) meta.append(el("span", "", "queue " + bot.queue));
  box.append(meta);
  const own = controlsFor(state, "bot", bot.alias);
  if (own.children.length) box.append(own);
  return box;
}

// #596: the user's own expand/collapse choices, kept in this tab (never swarm state). A
// redraw every three seconds rebuilds the cards, so the choice has to outlive the element.
const openStore = (name) => {
  try {
    const raw = sessionStorage.getItem("dashboard-open:" + name);
    return raw ? new Map(JSON.parse(raw)) : new Map();
  } catch (err) {
    return new Map();                        // storage blocked: this tab's memory still works
  }
};
const rememberOpen = (name, map) => {
  try {
    sessionStorage.setItem("dashboard-open:" + name, JSON.stringify(Array.from(map.entries())));
  } catch (err) {
    // A private window or a policy: the Map still holds the choice for this visit.
  }
};
const TOPIC_OPEN = openStore("topics");
const PROJECT_OPEN = openStore("projects");

function topicCard(topic) {
  // A stale topic is a closed <details> by default -- still on the page, its summary and
  // counts visible -- and one with owed or open assigned work is open. The server decides
  // `collapsed`; the reader's own tap wins from then on.
  const key = (topic.project || "-") + "/" + (topic.topic || "?");
  const box = el("details", "card topic");
  box.dataset.project = topic.project || "";
  box.open = TOPIC_OPEN.has(key) ? TOPIC_OPEN.get(key) : !topic.collapsed;
  // A click on the summary is the reader's choice; a programmatic `open` is the default
  // and must not be remembered, or a topic that later gains active work could stay closed.
  const top = el("summary", "top");
  top.addEventListener("click", () => {
    TOPIC_OPEN.set(key, !box.open); rememberOpen("topics", TOPIC_OPEN);
  });
  top.append(el("span", "alias", topic.topic || "?"));
  // A closed record is only on the page when `state=closed` (or `all`) asked for it, and it
  // must not draw as open (#438 review): the badge says what the record is.
  const archived = Boolean(topic.archived) || topic.status === "archived";
  const closed = topic.status === "closed";
  top.append(el("span", "badge " + (archived || closed ? "paused" : (topic.stalled ? "stuck" : "idle")),
    archived ? "archived" : (closed ? "closed" : (topic.stalled ? "stalled" : "open"))));
  if (topic.state) {
    const stateClass = topic.state === "needs you" ? "due"
      : (topic.state === "working" ? "working"
        : (topic.state === "waiting" ? "due"
          : (topic.state === "finished" ? "idle" : "idle")));
    top.append(el("span", "badge " + stateClass, topic.state));
  }
  if ((topic.open_issues || []).length)
    top.append(el("span", "sub", "open " + topic.open_issues.join(", ")));
  else if (topic.state === "finished")
    top.append(el("span", "sub", "no open issues"));
  if (topic.stale) top.append(el("span", "badge stuck", "stale"));
  if (topic.active_work) top.append(el("span", "sub", "active work"));
  if (topic.updated !== null && topic.updated !== undefined)
    top.append(el("span", "sub", (topic.stale ? ago(topic.updated) + " inactive"
                                             : "active " + ago(topic.updated) + " ago")));
  else
    top.append(el("span", "sub", "age unknown"));
  box.append(top);
  const body = el("div", "topic-body");
  (topic.links || []).forEach((link) => {
    const line = el("div", "line");
    line.append(el("span", "ref", link.ref || link.name || link.id || "?"));
    // The title is shown beside a ref, but never twice: a link titled "#342" and reffed
    // "#342" is one thing, not two.
    if (link.name && link.name !== link.ref && link.name !== link.id)
      line.append(el("span", "sub", link.name));
    if (link.kind) line.append(el("span", "sub", link.kind));
    // A work item's status is on the card beside its phase: closed work must not read open.
    if (link.status) line.append(el("span", "badge " + (link.status === "open"
      ? "idle" : "paused"), link.status));
    if (link.phase) line.append(el("span", "badge " + (link.stalled ? "stuck" : "idle"),
      link.phase));
    if (link.stalled) line.append(el("span", "sub",
      "no phase change for " + ago(link.phase_age)));
    const who = [...(link.assignees || []), ...(link.reviewers || [])]
      .filter((a) => a.agent)
      .map((a) => {
        let text = a.agent + (a.as ? " " + a.as : "");
        if (a.effort) text += " effort " + a.effort;
        else if (a.effort_note && a.effort_note.toLowerCase().indexOf("ignored") >= 0)
          text += " effort ignored";
        return text;
      });
    if (who.length) line.append(el("span", "sub", who.join(", ")));
    body.append(line);
  });
  const bindings = topic.bindings || [];
  if (bindings.length) {
    const diag = el("details", "diagnostics");
    const diagKey = (topic.project || "-") + "/" + (topic.topic || "");
    if (DIAGNOSTICS_OPEN.has(diagKey)) diag.open = true;
    diag.addEventListener("toggle", () => {
      if (diag.open) DIAGNOSTICS_OPEN.add(diagKey); else DIAGNOSTICS_OPEN.delete(diagKey);
    });
    diag.append(el("summary", "", "Diagnostics"));
    const diagBody = el("div", "diagnostics-body");
    bindings.forEach((binding) => {
      const line = el("div", "binding");
      line.append(el("span", "", binding.agent + (binding.role ? " " + binding.role : "")));
      if (binding.role_differs) line.append(el("span", "badge due", "differs from project"));
      line.append(el("span", "", "turns " + num(binding.turns)));
      if (binding.drift !== null && binding.drift !== undefined)
        line.append(el("span", "", "drift " + binding.drift));
      if (binding.rotation_due)
        line.append(el("span", "badge due", "rotation due: " + binding.rotation_due));
      diagBody.append(line);
    });
    diag.append(diagBody);
    body.append(diag);
  }
  box.append(body);
  return box;
}

// One project: its header (name, state, counts) and its topics inside. Active and paused
// projects start open, archived ones closed; the reader's choice is remembered per project.
function projectGroup(project, pageState) {
  const key = project.key || "?";
  const state = project.state || "active";
  const box = el("details", "project-group");
  box.dataset.state = state;
  box.open = PROJECT_OPEN.has(key) ? PROJECT_OPEN.get(key) : state !== "archived";
  // Only the reader's click is remembered; the redraw sets `open` from that memory.
  const head = el("summary", "project-head");
  head.addEventListener("click", () => {
    PROJECT_OPEN.set(key, !box.open); rememberOpen("projects", PROJECT_OPEN);
  });
  head.append(el("span", "project-name", key));
  head.append(el("span", "badge " + (state === "active" ? "idle" : "paused"), state));
  const topics = project.topics || [];
  const parts = [topics.length + (topics.length === 1 ? " topic" : " topics")];
  if (project.stale) parts.push(project.stale + " stale");
  if (project.monitoring !== undefined) {
    parts.push("monitoring " + (project.monitoring ? "on" : "off"));
  }
  if (project.home_coordination !== undefined) {
    parts.push("coordination " + (project.home_coordination ? "on" : "off"));
  }
  if (project.clean_names === false) parts.push("clean names off");
  if (project.placement_guard === false) parts.push("placement guard off");
  if (project.home_placement !== undefined) {
    parts.push("placement " + (project.home_placement ? "on" : "off"));
  }
  if (project.speaker_icons === false) parts.push("speaker icons off");
  if (project.approval_queue === false) parts.push("approval queue off");
  if (project.effort_max) parts.push("max effort " + project.effort_max);
  if (project.home_topic) parts.push("home " + project.home_topic);
  if (project.archive_closed_hours !== undefined && project.archive_closed_hours !== null) {
    parts.push("archive " + project.archive_closed_hours + "h/" +
               project.archive_inactive_days + "d");
  }
  head.append(el("span", "sub", parts.join(" · ")));
  box.append(head);
  const body = el("div", "project-topics");
  topics.forEach((topic) => body.append(topicCard(topic)));
  if (!topics.length) body.append(el("p", "note", "no open topics in this project"));
  // 4.6: the project's own actions, from the desk's controls (assign/unassign/order; the
  // read-only worker page has none, so this draws nothing there).
  const actions = controlsFor(pageState, "project", key);
  if (actions.childNodes.length) body.append(actions);
  box.append(body);
  return box;
}

// Topics that no effective project binds: one group, last, never a project of their own.
function unassignedGroup(cards) {
  const box = el("details", "project-group");
  box.dataset.state = "unassigned";
  box.open = PROJECT_OPEN.has("other:unassigned") ? PROJECT_OPEN.get("other:unassigned") : true;
  // Only the reader's click is remembered.
  const head = el("summary", "project-head");
  head.addEventListener("click", () => {
    PROJECT_OPEN.set("other:unassigned", !box.open);
    rememberOpen("projects", PROJECT_OPEN);
  });
  head.append(el("span", "project-name", "Other / unassigned"));
  head.append(el("span", "sub", cards.length + (cards.length === 1 ? " topic" : " topics")));
  box.append(head);
  const body = el("div", "project-topics");
  cards.forEach((topic) => body.append(topicCard(topic)));
  box.append(body);
  return box;
}

// What the swarm spent today, a row per bot and a total: the /usage answer, on the page.
function usage(state) {
  const box = document.getElementById("usage-rows");
  box.replaceChildren();
  const bots = state.bots || [];
  if (!bots.length) {
    box.append(el("p", "note", "no bot has reported yet"));
    return;
  }
  const table = el("table", "");
  const head = el("thead", "");
  const headRow = el("tr", "");
  ["Bot", "Turns", "Tokens in", "Tokens out", "Cost"].forEach((name) => {
    headRow.append(el("th", "", name));
  });
  head.append(headRow);
  table.append(head);
  const body = el("tbody", "");
  bots.forEach((bot) => {
    const row = el("tr", "");
    row.append(el("td", "", bot.alias));
    row.append(el("td", "", num(bot.turns)));
    row.append(el("td", "", compact(bot.tokens_in)));
    row.append(el("td", "", compact(bot.tokens_out)));
    row.append(el("td", "", money(bot.cost)));
    body.append(row);
  });
  table.append(body);
  const total = state.total || {};
  const foot = el("tfoot", "");
  const footRow = el("tr", "");
  footRow.append(el("td", "", "swarm"));
  footRow.append(el("td", "", num(total.turns)));
  footRow.append(el("td", "", compact(total.tokens_in)));
  footRow.append(el("td", "", compact(total.tokens_out)));
  footRow.append(el("td", "", money(total.cost)));
  foot.append(footRow);
  table.append(foot);
  box.append(table);
}

function roundBoard(state) {
  const row = document.getElementById("round-strip");
  row.replaceChildren();
  if (state.round) {
    row.append(pill("round", (state.round.name || "?") + ": " +
      state.round.done + "/" + state.round.total + " done"));
    const nudge = control(state, "item.nudge");
    (state.round.items || []).forEach((item) => {
      row.append(pill(item.item, (item.state || "?") +
        (item.owner ? " · " + item.owner : "")));
      // The nudge belongs under the item it nudges, and the item's own key is its target.
      if (nudge) row.append(controlNode(nudge, item.item));
    });
  } else {
    row.append(el("span", "note", "no round in flight"));
  }
  const rows = document.getElementById("owed-rows");
  rows.replaceChildren();
  if (!(state.owed || []).length) {
    rows.append(el("p", "note", "nothing owed"));
    return;
  }
  state.owed.forEach((debt) => {
    const line = el("div", "line");
    line.textContent = (debt.debtor || "?") + " owes " + (debt.owes || "?") +
      (debt.item ? " on " + debt.item : "") +
      (debt.waiting_on ? " (waiting: " + debt.waiting_on + ")" : "") +
      " · open " + ago(debt.open_seconds) +
      (debt.stalls ? " · stall " + debt.stalls : "");
    rows.append(line);
  });
}

// /model, /reasoning and /role: what each bot runs, and what a topic overrides (slice 3).
function settings(state) {
  const box = document.getElementById("settings-rows");
  box.replaceChildren();
  const view = state.settings;
  if (!view || !view.ready) {
    box.append(el("p", "note", "settings are not being read on this bot"));
    return;
  }
  (view.bots || []).forEach((bot) => {
    const line = el("div", "line");
    line.append(el("span", "ref", bot.alias || "?"));
    if (bot.role) line.append(el("span", "sub", bot.role));
    line.append(el("span", "sub", "model " + (bot.model || "?")));
    line.append(el("span", "sub", "effort " + (bot.effort || "?")));
    box.append(line);
  });
  if (view.topics === null || view.topics === undefined)
    box.append(el("p", "note", "the registry is not read here, so no topic override is known"));
  (view.topics || []).forEach((row) => {
    const line = el("div", "line");
    line.append(el("span", "ref", row.topic || "?"));
    line.append(el("span", "sub", (row.agent || "?") + (row.role ? " " + row.role : "")));
    line.append(el("span", "sub", "model " + (row.model || "?")));
    line.append(el("span", "sub", "effort " + (row.effort || "?")));
    line.append(el("span", "sub", "in this topic"));
    box.append(line);
  });
  if (!(view.bots || []).length && !(view.topics || []).length)
    box.append(el("p", "note", "no bot has reported a setting yet"));
}

// /drift: a table of all bots -- score, hard, resets today, standing, newest violation kind and age (#452).
function drift(state) {
  const box = document.getElementById("drift-table");
  box.replaceChildren();
  const view = state.drift;
  if (!view || !view.ready) {
    box.append(el("p", "note", (view && view.text) || "the drift ledger is not read here"));
    return;
  }
  let bots = view.bots || [];
  if (!bots.length && view.score !== undefined) {
    bots = [{
      alias: view.alias || "serving",
      reported: true,
      score: view.score,
      hard: view.hard,
      resets_today: view.resets_today,
      standing: view.reset ? "a reset is due"
        : (view.remind ? "a reminder rides the next turn" : "nothing due"),
      newest_kind: (view.recent && view.recent.length ? view.recent[view.recent.length - 1].kind : null),
      newest_age: (view.recent && view.recent.length ? view.recent[view.recent.length - 1].age : null),
    }];
  }
  if (!bots.length) {
    box.append(el("p", "note", "no bot has reported drift yet"));
    return;
  }
  const table = el("table", "");
  const head = el("thead", "");
  const headRow = el("tr", "");
  ["Bot", "Score", "Hard", "Resets today", "Standing", "Newest violation"].forEach((name) => {
    headRow.append(el("th", "", name));
  });
  head.append(headRow);
  table.append(head);
  const body = el("tbody", "");
  bots.forEach((bot) => {
    const row = el("tr", "");
    row.append(el("td", "", bot.alias || "?"));
    if (!bot.reported) {
      const cell = el("td", "sub", "not reported");
      cell.colSpan = 5;
      row.append(cell);
    } else {
      row.append(el("td", "", bot.score !== null && bot.score !== undefined ? num(bot.score) : "not reported"));
      row.append(el("td", "", bot.hard !== null && bot.hard !== undefined ? num(bot.hard) : "not reported"));
      row.append(el("td", "", bot.resets_today !== null && bot.resets_today !== undefined ? num(bot.resets_today) : "not reported"));
      row.append(el("td", "", bot.standing || "nothing due"));
      let newest = "none";
      if (bot.newest_kind) {
        newest = bot.newest_kind + (bot.newest_age !== null && bot.newest_age !== undefined
          ? " (" + ago(bot.newest_age) + " ago)" : "");
      }
      row.append(el("td", "", newest));
    }
    body.append(row);
  });
  table.append(body);
  box.append(table);
}

// #1160: the read-only problem summary per project, with its newest example per cause.
function problemsBoard(state) {
  const box = document.getElementById("problems-rows");
  if (!box) return;
  box.replaceChildren();
  const view = state.problems;
  if (!view) {
    box.append(el("p", "note", "the problem summary is not read here"));
    return;
  }
  if (!view.ready) {
    box.append(el("p", "note", view.text || "the problem summary is not ready"));
    return;
  }
  const rows = (view.projects || []).slice();
  if (view.general && view.general.total) rows.push(view.general);
  if (!rows.length) {
    box.append(el("p", "note", "no problems recorded in the last 24 hours"));
    return;
  }
  rows.forEach((project) => {
    const card = el("article", "card");
    const top = el("div", "top");
    top.append(el("span", "alias", project.project || "transport-wide"));
    top.append(el("span", "sub", num(project.total) + " in the last 24 hours"));
    card.append(top);
    (project.kinds || []).forEach((kind) => {
      if (!kind.total) return;
      card.append(el("div", "doing", (kind.label || kind.kind) + ": " + num(kind.total)));
      (kind.causes || []).forEach((item) => {
        const line = el("div", "line");
        line.append(el("span", "ref", num(item.count) + "× " + (item.cause || "other")));
        if (item.example) line.append(el("span", "", " — " + item.example));
        if (item.age_seconds !== null && item.age_seconds !== undefined)
          line.append(el("span", "sub", " (newest " + ago(item.age_seconds) + " ago)"));
        card.append(line);
      });
      if (kind.more) card.append(el("div", "note", "+" + kind.more + " more cause(s)"));
    });
    box.append(card);
  });
}

// /state: which backend, which mode, and whether it is readable.
function storeState(state) {
  const box = document.getElementById("state-rows");
  box.replaceChildren();
  const view = state.store;
  if (!view) {
    box.append(el("p", "note", "the state store is not read here"));
    return;
  }
  const head = el("div", "health");
  head.append(pill("backend", view.backend || "off"));
  head.append(pill("mode", view.mode || "?"));
  head.append(pill("store", view.enabled ? (view.ready ? "ready" : "not ready") : "off",
    view.enabled && !view.ready ? "bad" : ""));
  box.append(head);
  if (view.note) box.append(el("p", "note", view.note));
}

// /memory: this bot's own notes. It is a separate, admin-only request -- opened without the
// Mini App's login it says so instead of showing anything.
async function memory() {
  const box = document.getElementById("memory-rows");
  box.replaceChildren();
  if (!INIT) {
    box.append(el("p", "note", "the admin's login is needed to read a bot's memory"));
    return;
  }
  try {
    const response = await fetch(MEMORY, {cache: "no-store",
                                          headers: {"X-Telegram-Init-Data": INIT}});
    if (!response.ok) throw new Error("status " + response.status);
    const view = await response.json();
    if (!view.ready) {
      box.append(el("p", "note", "this bot keeps no memory yet"));
      return;
    }
    const pre = el("pre", "memory", view.text);
    box.append(pre);
    box.append(el("p", "note", num(view.bytes) + " bytes"));
  } catch (err) {
    box.append(el("p", "note", "memory unavailable: " + err.message));
  }
}

// ---- The control centre (#345) -----------------------------------------------------
// One POST is one press, and the server runs the same policy a Telegram button does: a
// control that stops or changes something answers `confirm` with a one-use code, and only
// that code runs it. Nothing here decides what a control may do -- it draws what the bot
// says is wired, and shows what the policy answered.
function control(state, action) {
  const view = state.controls;
  if (!view || !view.ready) return null;
  return (view.controls || []).find((row) => row.action === action) || null;
}

// A half-done press belongs to its control, not to the drawing (#449). The page redraws every
// few seconds, so a value chosen but not yet sent would be wiped before Set could be pressed.
// It is kept here instead -- keyed by the card's target and the control's `data-for`, so two
// cards' picks never mix -- and put back by picker() and the typed input on the next render.
// It goes when it is pressed, when it is cleared, or when the choice stops being offered.
const PENDING = {};
//: Where the caret was in each typed control, by its key: the value is kept across a redraw
//: (#449), and so is the place in it, so editing in the middle does not jump to the end.
const CARET = {};
//: The control that had the keyboard, so a re-render does not take it away mid-typing.
let FOCUS = "";
//: The dropdown the admin is picking in (#481). A native `<select>` cannot be replaced without
//: closing its list, so while one is open the page holds the redraw instead of dropping it.
let PICKING = "";
//: The state a held redraw was fetched with: drawn as soon as the pick is done, so a refresh
//: that was held back is late at worst, never lost.
let HELD = null;
//: Set while the page puts the keyboard back itself: that focus is not the admin opening a list.
let SILENT = false;

function pendingKey(target, forAction) {
  return (target || "") + "|" + forAction;
}

function pendingGet(key) {
  return Object.prototype.hasOwnProperty.call(PENDING, key) ? PENDING[key] : null;
}

function pendingSet(key, value) {
  if (value) PENDING[key] = value;
  else delete PENDING[key];
}

// The one control the keyboard was in, remembered by its own key rather than by node: the
// node it was in does not survive the redraw.
function rememberFocus(key) {
  FOCUS = key || "";
}

function restoreFocus() {
  if (!FOCUS) return;
  // Only when the page itself lost the keyboard -- which is what a redraw does, by replacing
  // the node that had it. If something else holds it now -- the Set button, the memory box,
  // anywhere a *keyboard* user tabbed to -- that is their choice, and a page that pulled the
  // keyboard back every 3 s would be a trap (review, #449).
  const active = document.activeElement;
  if (active && active !== document.body
      && !(active.closest && active.closest("[data-pending]"))) {
    FOCUS = "";
    return;
  }
  const nodes = document.querySelectorAll("[data-pending]");
  for (let at = 0; at < nodes.length; at += 1) {
    if (nodes[at].dataset.pending !== FOCUS) continue;
    SILENT = true;                 // the page's own focus, not the admin opening a list (#481)
    try { nodes[at].focus(); } catch (err) { /* a disabled control cannot take it back */ }
    SILENT = false;
    // And where the caret was, when it takes one: a redraw that keeps the text and moves the
    // caret to the end still edits the wrong place (review, #451).
    const caret = CARET[FOCUS];
    if (caret !== undefined && typeof nodes[at].setSelectionRange === "function") {
      try { nodes[at].setSelectionRange(caret, caret); } catch (err) { /* not a text field */ }
    }
    return;
  }
  FOCUS = "";                        // the control is gone: nothing to give the keyboard to
}

// A dropdown is the one control a redraw cannot simply replace: the browser owns its open list,
// and it closes the moment the node goes. So while one is being picked in the page holds the
// picture -- the stamp says it is holding -- and draws the state that arrived meanwhile once
// the pick is done (#481).
function holdFor(select) {
  if (!select || select.tagName !== "SELECT") return;
  PICKING = select.dataset.pending || "";
}

function heldStamp() {
  const stamp = document.getElementById("stamp");
  const text = stamp.textContent || "";
  // Only the time of a picture is marked as held: an "unavailable" line is already honest
  // about why nothing was drawn, and a picker's marker on it would be a lie (review, #481).
  if (text.indexOf("refreshed ") !== 0) return;
  // The stamp keeps the time of the picture on screen, which is now older than the poll: it is
  // marked as held rather than made to read as current.
  if (text.indexOf(" · held while you pick") < 0)
    stamp.textContent = text + " · held while you pick";
}

// The pick is done, or the list was dismissed: draw what the held ticks fetched. On the next
// task, so the tap that ended it has moved the keyboard first, and only if nothing is open now.
// `from` is the dropdown the event belongs to: a tap that moves the keyboard from one dropdown
// to another ends the first one's hold, never the second one's.
function releaseHold(from) {
  if (from && PICKING && PICKING !== (from.dataset.pending || "")) return;
  PICKING = "";
  const state = HELD;
  HELD = null;
  if (!state) return;
  setTimeout(() => { if (!PICKING) render(state); }, 0);
}

// A dropdown's own events: the pick is kept (#449), the keyboard is remembered, and while the
// list is open the redraw is held (#481) -- by the mouse, or from the keyboard on a select that
// already had the keyboard and so never fires another `focus`.
function watchPick(select, key) {
  select.addEventListener("change", () => {
    pendingSet(key, select.value);
    rememberFocus(key);
    releaseHold(select);
  });
  select.addEventListener("focus", () => {
    rememberFocus(key);
    if (!SILENT) holdFor(select);
  });
  select.addEventListener("pointerdown", () => holdFor(select));
  select.addEventListener("keydown", (event) => {
    // Escape closes a list nobody picked from, as a tap elsewhere does; every other key may
    // have opened one or moved inside it, so the redraw keeps waiting.
    if (event.key === "Escape") releaseHold(select);
    else holdFor(select);
  });
  select.addEventListener("blur", () => releaseHold(select));
}

function picker(forAction, choices, first, key) {
  const select = el("select", "");
  select.dataset.for = forAction;
  select.dataset.pending = key;
  select.disabled = !ADMIN;
  const blank = el("option", "", first);
  blank.value = "";
  select.append(blank);
  (choices || []).forEach((choice) => {
    const option = el("option", "", choice.label);
    option.value = choice.value;
    select.append(option);
  });
  // A kept pick is put back only while it is still one of the choices: a bot that stopped
  // offering an effort does not get it pressed with a stale value.
  const kept = pendingGet(key);
  if (kept !== null) {
    if ((choices || []).some((choice) => choice.value === kept)) select.value = kept;
    else pendingSet(key, "");
  }
  watchPick(select, key);
  return select;
}

// One control, drawn where the thing it changes is: what it needs to know, then its button.
// One bot's settings as one press (#451): a dropdown per setting, prefilled with what that bot
// runs right now, and one Apply. Only the fields the admin changed are sent -- re-sending a
// value that is already set is the press that used to answer "done" and change nothing (#450).
// A kept pick (#449) survives the 3 s redraw here too, and goes once the bot reports it.
function settingsForm(button, target, fields, box) {
  const reads = fields.map((field) => {
    const key = pendingKey(target, button.action + ":" + field.key);
    box.append(el("span", "sub", field.label));
    if (!(field.choices || []).length) {
      // A bot that has not reported what it can run gets no dropdown for it (#461): a select
      // with only its own value in it looks usable and cannot be used. Said plainly, the way
      // the Drift table says "not reported", rather than drawn as a choice that is not there.
      // What it *runs* is still shown, because that is a fact its beat did report: it is the
      // list of choices that is missing, not the setting (review, #461).
      box.append(el("span", "note", "not reported yet"));
      if (field.value) box.append(el("span", "sub", "runs " + field.value));
      return null;
    }
    const select = el("select", "");
    select.dataset.for = button.action + ":" + field.key;
    select.dataset.pending = key;
    select.setAttribute("aria-label", field.label + " for " + (target || "this bot"));
    select.disabled = !ADMIN;
    // The bot's own value stands first, and it is not a choice: a dropdown that opened on the
    // first available model looked like a pick nobody made -- and Apply on an untouched form
    // then sent it (review, #451). The blank carries what the bot runs now.
    const now = el("option", "", field.value || "not set");
    now.value = "";
    select.append(now);
    (field.choices || []).forEach((choice) => {
      const option = el("option", "", choice.label);
      option.value = choice.value;
      select.append(option);
    });
    let kept = pendingGet(key);
    if (kept !== null && kept === field.value) kept = null;
    if (kept !== null) pendingSet(key, kept);
    else pendingSet(key, "");            // the bot runs it now: nothing left to send
    if (kept !== null) select.value = kept;
    watchPick(select, key);
    box.append(select);
    return {field, key, select};
  }).filter((read) => read);        // a field with nothing to pick from drew no dropdown
  const go = el("button", "", button.label || "Apply");
  go.type = "button";
  go.disabled = !ADMIN;
  if (button.note) go.title = button.note;
  go.addEventListener("click", () => {
    // Only a field the admin actually picked a new value for is sent: what the dropdown shows
    // untouched is the bot's own value, not a choice (#451).
    const changed = [];
    reads.forEach((read) => {
      const kept = pendingGet(read.key);
      if (kept && kept !== read.field.value) changed.push(read.field.key + "=" + kept);
    });
    if (!changed.length) {
      toast("nothing changed: pick a new value first", "bad");
      return;
    }
    press(button.action, target || "", changed.join(";"));
  });
  box.append(go);
  return box;
}

function controlNode(button, target) {
  const box = el("span", "control");
  box.dataset.action = button.action;
  // One form for one bot's settings (#451): its own dropdowns, prefilled with what that bot
  // says it runs, and one Apply. Drawn instead of a picker, never beside one.
  const fields = (button.settings || {})[target || ""];
  if (fields && fields.length) return settingsForm(button, target, fields, box);
  let pick = null, then = null, typed = null;
  // A pick for *this* card's bot uses that bot's own list (#373): the page never offers one
  // bot's models or efforts for another, and a bot that has not reported any offers none.
  const mine = button.per_bot && target ? (button.per_bot[target] || []) : null;
  const choices = mine === null ? (button.choices || []) : mine;
  const empty = mine !== null && !mine.length;
  if (choices.length) {
    pick = picker(button.action + ":pick", choices,
      button.then ? "which bot: pick one" : button.label + ": pick one",
      pendingKey(target, button.action + ":pick"));
    box.append(pick);
  }
  if ((button.then || []).length) {
    then = picker(button.action + ":then", button.then, "which role: pick one",
      pendingKey(target, button.action + ":then"));
    box.append(then);
  }
  if (button.typed) {
    typed = el("input", "");
    typed.type = "text";
    typed.placeholder = button.typed;
    typed.setAttribute("aria-label", button.label + ": " + button.typed);
    typed.dataset.pending = pendingKey(target, button.action + ":typed");
    typed.disabled = !ADMIN;
    typed.value = pendingGet(typed.dataset.pending) || "";
    typed.addEventListener("input", () => {
      // Kept raw, trimmed only when the press reads it: a trailing space eaten every 3 s, or a
      // caret that jumps to the end mid-edit, is the redraw showing through (review, #449).
      pendingSet(typed.dataset.pending, typed.value);
      CARET[typed.dataset.pending] = typed.selectionStart;
      rememberFocus(typed.dataset.pending);
    });
    typed.addEventListener("focus", () => rememberFocus(typed.dataset.pending));
    box.append(typed);
  }
  const go = el("button", button.confirm ? "danger" : "", button.label);
  go.type = "button";
  go.disabled = !ADMIN || empty;
  if (empty) {
    // Nothing to pick from is said, not hidden: the card still says the control exists.
    go.title = "it has not reported what it can run yet";
  } else if (button.note) {
    go.title = button.note;
  }
  go.addEventListener("click", () => {
    let who = target || "";
    let value = "";
    if (then) { who = pick ? pick.value : ""; value = then.value; }
    else if (pick) value = pick.value;
    else if (typed) value = typed.value.trim();
    if (pick && !pick.value) {
      toast((button.then ? "a bot" : button.label) + " is needed first", "bad");
      return;
    }
    if (then && !then.value) { toast("a role is needed first", "bad"); return; }
    if (typed && !value) { toast(button.typed + " is needed first", "bad"); return; }
    // The value is in this press now, so the control goes back to blank (#449): a kept pick
    // that has been sent must not be pressed a second time by the next redraw.
    [pick, then, typed].forEach((node) => {
      if (!node) return;
      pendingSet(node.dataset.pending, "");
      node.value = "";
    });
    press(button.action, who, value);
  });
  box.append(go);
  return box;
}

// Every control the bot offers for one place: on a bot's card, on its round item, or in the
// panel for the swarm.
function controlsFor(state, where, target) {
  const box = el("div", "controls");
  const view = state.controls;
  if (view && view.ready) {
    const mine = !target || target === view.self;
    // What the card's one form already carries is not drawn beside it (#451): a Model picker
    // next to a Model dropdown is the two-step the admin asked to be rid of.
    const form = (view.controls || []).find((row) => row.settings);
    // A form field is not always "bot." + key: max_parallel_turns is carried by bot.parallel
    // (#491), and the old push-after-the-map left a dead bot.max_parallel_turns entry.
    const carriedFor = { model: "bot.model", effort: "bot.effort", max_parallel_turns: "bot.parallel" };
    const carried = form
      ? (form.settings[target || ""] || []).map((field) => carriedFor[field.key] || ("bot." + field.key))
      : [];

    (view.controls || [])
      // Model, effort, CLI and memory are this bot's own: drawn on its card, never on a
      // peer's, because a pick is applied by the bot the press lands on (review, #345).
      .filter((row) => row.where === where && (mine || !row.self_only))
      .filter((row) => !carried.includes(row.action))
      .forEach((row) => box.append(controlNode(row, target)));
  }
  return box;
}

function controlsPanel(state) {
  const box = document.getElementById("controls-rows");
  const reason = document.getElementById("controls-reason");
  const where = document.getElementById("controls-where");
  box.replaceChildren();
  reason.hidden = ADMIN;
  // Without the admin's verified login there is nothing to press, and the page says so
  // instead of drawing a button that answers 403.
  if (!ADMIN) {
    reason.textContent = "the controls are disabled: this page needs the admin's verified " +
      "Mini App login and this request did not carry one (open the dashboard from Telegram " +
      "as the admin).";
  }
  const view = state.controls;
  if (!view || !view.ready) {
    box.append(el("p", "note", (view && view.text) || "the controls are not read on this bot"));
    where.textContent = "";
    return;
  }
  const row = el("div", "controls");
  (view.controls || []).filter((item) => item.where === "swarm")
    .forEach((item) => row.append(controlNode(item, "")));
  if (row.children.length) box.append(row);
  else box.append(el("p", "note", "no swarm control is wired on this bot"));
  where.textContent = "the per-bot controls sit on each card -- a model or an effort " +
    "offered there is that bot's own list, and the card shows the new value once its next " +
    "beat reports it -- and the nudge on its round item";
}

function toast(text, cls) {
  const box = document.getElementById("toast");
  box.textContent = text || "done";
  box.className = cls || "";
  box.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { box.hidden = true; }, 15000);
}

// One press, one POST. The answer is the policy's own words, which are what a Telegram
// presser reads for the same control.
async function post(body) {
  try {
    const headers = Object.assign({"Content-Type": "application/json"}, authHeaders());
    const response = await fetch(ACTION, {method: "POST", cache: "no-store", headers,
                                          body: JSON.stringify(body)});
    const answer = await response.json().catch(() => ({}));
    if (!response.ok) {
      return {ok: false,
              text: answer.text || answer.error ||
                ("the press was refused (status " + response.status + ")")};
    }
    return answer;
  } catch (err) {
    return {ok: false, text: "the press failed: " + err.message};
  }
}

async function press(action, target, value) {
  if (!ADMIN) { toast("the admin's verified Mini App login is needed", "bad"); return; }
  const body = {action};
  if (target) body.target = target;
  if (value) body.value = value;
  const answer = await post(body);
  if (answer.verdict === "confirm") { askSecond(answer); return; }
  showAnswer(answer);
  if (answer.ok) tick();                     // the card that changed is redrawn at once
}

// What a press answered: its words in the toast, and the expired banner when the login the
// write was checked against is too old (#445) -- the same reason a read would be refused.
function showAnswer(answer) {
  toast(answer.text, answer.ok ? "ok" : "bad");
  if (!answer.ok && answer.refused === "expired") expiredBanner(answer.text);
}

// The second tap: exactly what it will do, and the only two answers to it.
function askSecond(answer) {
  const veil = document.getElementById("veil");
  document.getElementById("veil-text").textContent =
    answer.text || "Tap Confirm to carry it out.";
  veil.dataset.code = answer.confirm || "";
  veil.hidden = false;
  document.getElementById("veil-go").focus();
}

async function confirmPress() {
  const veil = document.getElementById("veil");
  const code = veil.dataset.code || "";
  veil.dataset.code = "";
  veil.hidden = true;
  if (!code) { toast("that confirmation expired", "bad"); return; }
  const answer = await post({code});
  showAnswer(answer);
  if (answer.ok) tick();
}

// #581: the desk is the page's home. When it is down a worker serves this copy read-only --
// say so, and who is serving, so the address is not mistaken for the desk's own.
function deskBanner(desk) {
  const box = document.getElementById("desk-down");
  const down = Boolean(desk && desk.configured && !desk.up);
  box.hidden = !down;
  if (!down) { box.textContent = ""; return; }
  box.textContent = "Desk is down: read-only view" +
    (desk.served_by ? " from " + desk.served_by : "") + ".";
}

function inboxBoard(inbox) {
  const panel = document.getElementById("inbox");
  const box = document.getElementById("inbox-rows");
  if (!panel || !box) return;
  box.replaceChildren();
  if (!inbox) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  const cards = inbox.cards || [];
  const quar = inbox.quarantined || [];
  const owed = inbox.admin_owed || [];
  const bots = inbox.bot_statuses || {};
  const hidden = Number(inbox.hidden || 0);
  const unknownBots = Object.keys(bots).filter((b) => bots[b] === "unknown");
  if (!cards.length && !quar.length && !owed.length && !unknownBots.length && !hidden) {
    box.append(el("p", "note", "no pending admin inbox items"));
    return;
  }
  if (unknownBots.length) {
    box.append(el("p", "note", "summary unknown: " + unknownBots.join(", ")));
  }
  const knownBots = Object.keys(bots).filter((b) => typeof bots[b] === "number");
  if (knownBots.length) {
    box.append(el("p", "note", "pending cards: " +
      knownBots.map((b) => b + " " + bots[b]).join(" · ")));
  }
  if (hidden > 0) {
    box.append(el("p", "note", hidden + " more pending card(s) not listed in the pulse"));
  }
  cards.forEach((c) => {
    const row = el("div", "row");
    const label = [c.bot, c.poster_status, c.kind, c.binding, c.short_head, c.status, c.summary]
      .filter(Boolean).join(" · ");
    row.append(el("span", "", label));
    if (c.link) {
      let okLink = false;
      try {
        const u = new URL(c.link);
        okLink = u.protocol === "https:" && u.hostname === "t.me";
      } catch (_) {}
      if (okLink) {
        const a = el("a", "", "Open in Telegram");
        a.href = c.link;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        row.append(el("span", "", " "), a);
      }
    }
    box.append(row);
  });
  quar.forEach((q) => {
    const text = "Quarantined: " + (q.aliases || []).join(", ")
      + " · " + (q.reason || "honeytoken")
      + (q.reporters && q.reporters.length ? " · reported by " + q.reporters.join(", ") : "")
      + (q.event_token ? " · " + q.event_token : "");
    box.append(el("div", "row", text));
  });
  owed.forEach((r) => {
    const text = "Admin owed: " + [r.item, r.owes, r.topic].filter(Boolean).join(" · ");
    box.append(el("div", "row", text));
  });
}


function scheduleValue() {
  const action = document.getElementById("schedule-action").value;
  const target = (document.getElementById("schedule-target").value || "").trim() || "*";
  const when = document.getElementById("schedule-when").value;
  const time = (document.getElementById("schedule-time").value || "").trim();
  const until = (document.getElementById("schedule-until").value || "").trim();
  const maxRuns = (document.getElementById("schedule-max-runs").value || "").trim();
  const parts = ["action=bot." + action, "target=" + target];
  parts.push((when === "once" ? "fire_at=" : "at=") + time);
  if (until) parts.push("until=" + until);
  if (maxRuns) parts.push("max_runs=" + maxRuns);
  return parts.join(";");
}

function bindScheduleForm() {
  const button = document.getElementById("schedule-add");
  if (!button || button.dataset.bound) return;
  button.dataset.bound = "1";
  button.addEventListener("click", () => {
    const time = (document.getElementById("schedule-time").value || "").trim();
    if (!time) { toast("a schedule needs a time", "bad"); return; }
    press("schedule.add", "", scheduleValue());
  });
}

function scheduleBoard(state) {
  const box = document.getElementById("schedule-rows");
  if (!box) return;
  box.replaceChildren();
  const addControl = control(state, "schedule.add");
  const cancelControl = control(state, "schedule.cancel");
  const canWrite = Boolean(ADMIN && addControl && cancelControl);
  const form = document.getElementById("schedule-form");
  if (form) {
    form.hidden = !canWrite;
    bindScheduleForm();
  }
  const rows = state.schedules;
  if (rows === null || rows === undefined) {
    box.append(el("p", "note", "schedules are not read on this bot"));
    return;
  }
  if (!rows.length) {
    box.append(el("p", "note", "no schedules"));
    return;
  }
  rows.forEach((job) => {
    const when = job.fire_at ? "once at " + job.fire_at : "daily at " + job.at + " UTC";
    const parts = [job.id, job.action, "\u2192 " + job.target, when];
    if (job.until) parts.push("until " + job.until);
    if (job.max_runs !== null && job.max_runs !== undefined) {
      parts.push("max " + job.max_runs + " runs");
    }
    if (job.runs) parts.push(job.runs + " run(s)");
    if (job.last_status) {
      parts.push(job.last_status + (job.last_run ? " @ " + job.last_run : ""));
    }
    const row = el("div", "row", parts.join(" \u00b7 "));
    if (canWrite) {
      const cancel = el("button", "", "Cancel");
      cancel.type = "button";
      cancel.addEventListener("click", () => {
        press("schedule.cancel", "", "id=" + job.id);
      });
      row.append(" ", cancel);
    }
    box.append(row);
  });
}

function render(state) {
  // #481: an open dropdown cannot be redrawn without closing it, so the redraw waits for the
  // pick. The state the tick fetched is kept and drawn on release: held, not skipped.
  if (PICKING) {
    HELD = state;
    heldStamp();
    return;
  }
  HELD = null;
  deskBanner(state.desk);
  ADMIN = Boolean(state.admin);
  document.body.dataset.admin = ADMIN ? "1" : "0";
  document.getElementById("stamp").textContent =
    "refreshed " + state.refreshed +
    (state.coordinator ? " · coordinator " + state.coordinator : " · no coordinator");
  health(state);
  inboxBoard(state.inbox);

  const bots = document.getElementById("bots");
  bots.replaceChildren();
  (state.bots || []).forEach((bot) => bots.append(card(bot, state)));

  roundBoard(state);
  scheduleBoard(state);

  const cards = document.getElementById("topic-cards");
  cards.replaceChildren();
  if (!state.registry) {
    cards.append(el("p", "note", "the registry is not read on this bot"));
  } else if (!state.registry.ready) {
    cards.append(el("p", "note", "registry not ready"));
  } else if (Array.isArray(state.registry.projects)) {
    // #596: projects first, their topics inside; Other / unassigned last. A project with no
    // visible topic keeps its section (the filter may have hidden them), which is why the
    // old "nothing matches" note is drawn beside the sections rather than instead of them.
    const projects = state.registry.projects;
    const unassigned = state.registry.unassigned || [];
    const visible = projects.reduce((n, p) => n + (p.topics || []).length, 0)
      + unassigned.length;
    if (!visible) {
      const hidden = (state.registry.hidden || 0);
      cards.append(el("p", "note", hidden
        ? "nothing matches these filters (" + hidden + " hidden)"
        : "no open topics yet"));
    }
    // 4.6: adding a project is drawn once, above the groups; its key is the repo unless
    // the admin types one after the URL.
    const add = controlsFor(state, "projects", "");
    if (add.childNodes.length) cards.append(add);
    const newTopic = controlsFor(state, "topic", "");
    if (newTopic.childNodes.length) cards.append(newTopic);
    projects.forEach((project) => cards.append(projectGroup(project, state)));
    if (unassigned.length) cards.append(unassignedGroup(unassigned));
  } else if (!(state.registry.topics || []).length) {
    const hidden = (state.registry.hidden || 0);
    cards.append(el("p", "note", hidden
      ? "nothing matches these filters (" + hidden + " hidden)"
      : "no open topics yet"));
  } else {
    state.registry.topics.forEach((topic) => cards.append(topicCard(topic)));
  }
  filterBar(state.registry || {});

  usage(state);
  settings(state);
  drift(state);
  problemsBoard(state);
  storeState(state);
  controlsPanel(state);
  // Last, once the controls are all drawn: give the keyboard back to the control that had it,
  // so a redraw in the middle of a pick does not take the focus away (#449).
  restoreFocus();
}

// A tap anywhere that is not a control is the page's own: the keyboard went there on purpose,
// and the next redraw must not pull it back. It is also how a list is dismissed when the select
// itself never hears it -- Android Back, a Mini App overlay that swallows the blur -- so the
// hold ends here too, or one dismissed picker would freeze the page for good (review, #481).
// The select's own handler sees the tap first (it bubbles up from the target), so opening a
// list is not cut short by this.
document.addEventListener("pointerdown", (event) => {
  const target = event.target;
  if (!target || !target.closest || !target.closest("[data-pending]")) {
    FOCUS = "";
    releaseHold();
  }
});

// And a page that went away in the middle of a pick comes back with no list open: the hold
// ends there too, rather than waiting for a tap that may not come (review, #481).
document.addEventListener("visibilitychange", () => {
  if (document.hidden) releaseHold();
});

// And the same for the keyboard: a focus that moved to something that is not a control -- the
// Set button, the memory box, the page around them -- is the reader's move, not a redraw's
// loss, so the next render must not take the keyboard back (review, #449).
document.addEventListener("focusin", (event) => {
  const target = event.target;
  if (!target || !target.closest || !target.closest("[data-pending]")) FOCUS = "";
});

// Opened as a Telegram Mini App, the page arrives with initData in its URL hash. It is sent
// back on every poll so the server can check it; opened locally there is none, and none is
// asked for. Nothing here loads Telegram's script: the page stays self-contained (#242).
const INIT = (() => {
  const match = location.hash.match(/tgWebAppData=([^&]*)/);
  return match ? decodeURIComponent(match[1]) : "";
})();

// The desk's local token (§9) arrives in the URL hash too: `desk url` prints the loopback
// page with `#t=<token>`. It is kept for this tab only (never localStorage), the hash is
// dropped from the address bar, and every request carries it as a Bearer. A browser that
// refuses sessionStorage still works for the visit the link was opened in.
const LOCAL = (() => {
  const match = location.hash.match(/(?:^|[#&])t=([^&]*)/);
  let token = "";
  try {
    if (match) token = decodeURIComponent(match[1]);
  } catch (err) {
    token = "";                          // a malformed #t=% is no token, not a broken page
  }
  try {
    if (token) sessionStorage.setItem("dashboard-token", token);
    else token = sessionStorage.getItem("dashboard-token") || "";
  } catch (err) {
    // Storage blocked (a private window, a policy): the hash's token still works this visit.
  }
  // Whatever happened above, the fragment goes: a token must not stay in the history.
  if (match) history.replaceState(null, "", location.pathname + location.search);
  return token;
})();

const authHeaders = () => {
  const headers = {};
  if (INIT) headers["X-Telegram-Init-Data"] = INIT;
  if (LOCAL) headers["Authorization"] = "Bearer " + LOCAL;
  return headers;
};

// The write path, and whether this page has the admin's verified login to use it. That is
// the server's answer (`state.admin`), not the mere presence of some initData in the URL: a
// member's login is a valid one and still not the admin's. A page opened locally has none
// either way, so its controls are drawn disabled -- and the server refuses the POST anyway.
const ACTION = CFG.action;
let ADMIN = false;

// A Mini App also hands its chat's theme in the hash: which scheme it is, and some of its
// colours. Nothing is loaded to read them.
//
// The scheme becomes the data-theme attribute, which is a *whole* palette in the stylesheet --
// the six tokens the chat does not send (line, ok, warn, bad, frozen, shadow) come from that
// palette, so a status badge never ends up in the other scheme's colours (review, #347). The
// colours the chat does send are set on top, as inline overrides.
const THEME_PARAMS = (() => {
  const match = location.hash.match(/tgWebAppThemeParams=([^&]*)/);
  if (!match) return {};
  try {
    return JSON.parse(decodeURIComponent(match[1])) || {};
  } catch (err) {
    return {};
  }
})();

// #rrggbb -> how light it is, so a chat that sends colours but no scheme still gets the right
// palette. A colour that is not 6-digit hex says nothing, and the system's preference stands.
function luma(color) {
  const hex = String(color || "").trim().replace("#", "");
  if (hex.length !== 6) return null;
  const parts = [0, 2, 4].map((at) => parseInt(hex.slice(at, at + 2), 16) / 255);
  if (parts.some((part) => Number.isNaN(part))) return null;
  return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2];
}

const SCHEME = (() => {
  const named = (location.hash.match(/tgWebAppColorScheme=(dark|light)/) || [])[1];
  if (named) return named;
  const light = luma(THEME_PARAMS.bg_color);
  return light === null ? "" : (light < 0.45 ? "dark" : "light");
})();
document.documentElement.dataset.theme = SCHEME;
[["bg_color", "--bg"], ["secondary_bg_color", "--card"], ["text_color", "--ink"],
 ["hint_color", "--dim"], ["button_color", "--accent"]].forEach(([key, token]) => {
  if (THEME_PARAMS[key]) document.documentElement.style.setProperty(token, THEME_PARAMS[key]);
});

// -- the Topics filters (#438) -------------------------------------------------------
// The page keeps them in its own URL query (`?type=issue&state=open&stage=review`), so a
// view can be bookmarked, reloaded and shared, and the server reads the same words the
// transport's `/topics` arguments parse -- one filter function, two readers.
let ADVANCED_OPEN = false;
const DIAGNOSTICS_OPEN = new Set();
let SEARCH_TIMER = 0;

function filterQuery() {
  const query = location.search.replace(/^[?]/, "");
  return query ? "?" + query : "";
}

function filterSearch(value) {
  const params = new URLSearchParams(location.search);
  const trimmed = String(value || "").trim();
  if (trimmed) params.set("q", trimmed); else params.delete("q");
  const text = params.toString();
  history.replaceState(null, "", text ? "?" + text : location.pathname);
  if (SEARCH_TIMER) clearTimeout(SEARCH_TIMER);
  SEARCH_TIMER = setTimeout(() => { SEARCH_TIMER = 0; tick(); }, 150);
}

function filterSet(key, value) {
  // The open state chip is the default view (#512): it is drawn selected with no query at
  // all, so pressing it there would write state=open and quietly stop hiding the finished
  // items. "all" is how the first view is widened, so the press does nothing.
  if (key === "state" && value === "open" && !location.search) return;
  const params = new URLSearchParams(location.search);
  const now = (params.get(key) || "").split(",").filter(Boolean);
  const next = now.includes(value) ? now.filter((word) => word !== value)
                                   : now.concat([value]);
  if (next.length) params.set(key, next.join(",")); else params.delete(key);
  const text = params.toString();
  history.replaceState(null, "", text ? "?" + text : location.pathname);
  tick();
}

function filterAll() {
  const params = new URLSearchParams(location.search);
  if (params.get("all")) params.delete("all"); else params.set("all", "1");
  const text = params.toString();
  history.replaceState(null, "", text ? "?" + text : location.pathname);
  tick();
}

function filterChip(label, active, press) {
  const chip = el("button", "chip" + (active ? " on" : ""), label);
  chip.type = "button";
  chip.addEventListener("click", press);
  return chip;
}

function filterBar(registry) {
  const bar = document.getElementById("topic-filters");
  bar.replaceChildren();
  const view = registry.filters;
  if (!view || !view.choices) return;
  const selected = (key) => (view.selected || {})[key] || "";
  // The default view reads as state=open on purpose (#512): no query at all *is* the open
  // filter, so the chip is drawn selected and the first screen never looks unfiltered.
  const chosen = (key, word) => selected(key).split(",").filter(Boolean).includes(word)
    || (Boolean(view.default) && key === "state" && word === "open");
  const topRow = el("div", "filters-main");
  const search = el("input", "topic-search");
  search.type = "search";
  search.id = "topic-search";
  search.placeholder = "Search topics...";
  search.value = selected("q");
  search.dataset.pending = "topic-search";
  search.addEventListener("focus", () => rememberFocus("topic-search"));
  search.addEventListener("input", () => {
    rememberFocus("topic-search");
    CARET["topic-search"] = search.selectionStart;
    filterSearch(search.value);
  });
  search.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      if (SEARCH_TIMER) { clearTimeout(SEARCH_TIMER); SEARCH_TIMER = 0; }
      tick();
    }
  });
  topRow.append(search);
  topRow.append(filterChip("Include closed/archived", Boolean(selected("all")), filterAll));
  if (view.asked || Object.keys(view.selected || {}).length)
    topRow.append(filterChip("Reset", false, () => {
      if (SEARCH_TIMER) { clearTimeout(SEARCH_TIMER); SEARCH_TIMER = 0; }
      history.replaceState(null, "", location.pathname);
      tick();
    }));
  bar.append(topRow);
  const advanced = el("details", "advanced-filters");
  if (ADVANCED_OPEN) advanced.open = true;
  advanced.addEventListener("toggle", () => { ADVANCED_OPEN = advanced.open; });
  advanced.append(el("summary", "", "Advanced filters"));
  const advancedBody = el("div", "advanced-body");
  (view.choices.type || []).forEach((word) =>
    advancedBody.append(filterChip(word, chosen("type", word), () => filterSet("type", word))));
  (view.choices.state || []).forEach((word) =>
    advancedBody.append(filterChip(word, chosen("state", word), () => filterSet("state", word))));
  (view.choices.stage || []).forEach((word) =>
    advancedBody.append(filterChip(word, chosen("stage", word), () => filterSet("stage", word))));
  advanced.append(advancedBody);
  bar.append(advanced);
  if ((view.unknown || []).length)
    bar.append(el("span", "note", "unknown filter: " + view.unknown.join(" ")));
}

async function tick() {
  try {
    const headers = authHeaders();
    const response = await fetch(STATE + filterQuery(), {cache: "no-store", headers});
    if (!response.ok) {
      const answer = await response.json().catch(() => ({}));
      if (answer.refused === "expired") { expiredBanner(answer.text); return; }
      // The server's own words when it has them: a local page without its token says why.
      throw new Error(answer.text || ("status " + response.status));
    }
    render(await response.json());
  } catch (err) {
    document.getElementById("stamp").textContent = "dashboard unavailable: " + err.message;
  }
}

// #445: the login Telegram stamped when the app opened is older than the read window. The
// page cannot get a new one, so say so and stop polling; reopening the dashboard does.
function expiredBanner(text) {
  const box = document.getElementById("expired");
  box.textContent = text || EXPIRED_TEXT;
  box.hidden = false;
  if (TIMER) { clearInterval(TIMER); TIMER = 0; }
}

document.getElementById("veil-cancel").addEventListener("click", () => {
  const veil = document.getElementById("veil");
  veil.dataset.code = "";
  veil.hidden = true;
  toast("cancelled: nothing ran", "");
});
document.getElementById("veil-go").addEventListener("click", confirmPress);
document.getElementById("veil").addEventListener("click", (event) => {
  if (event.target.id === "veil") {                 // a tap on the veil cancels too
    document.getElementById("veil").dataset.code = "";
    document.getElementById("veil").hidden = true;
  }
});

document.getElementById("every").textContent = String(EVERY / 1000);
tick();
TIMER = setInterval(tick, EVERY);
// The memory is read once, and again only when its section is opened: it never changes on a
// 3 s beat, and a large memory.md must not be fetched forty times a heartbeat (review, #349).
memory();
window.addEventListener("hashchange", () => {
  if (location.hash === "#memory") memory();
});
