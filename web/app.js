"use strict";

/* DreamCompiler demo — labelled simulation mirroring CONTRACT.md rules:
   hot_threshold 50, branch pruning >=95% over >=20 observations,
   type specialisation >=95% over >=20 calls, deopt on guard failure,
   rollback after 8 deopts, generic until reset. Zero external resources. */

var HOT_THRESHOLD = 50;
var MIN_OBSERVATIONS = 20;
var PRUNE_RATIO = 0.95;
var DEOPT_LIMIT = 8;

var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

/* Deterministic PRNG (mulberry32) so a reset replays the same profile. */
var rngState = 0;
function seedRng() { rngState = 20261212; }
function rand() {
  rngState |= 0;
  rngState = (rngState + 0x6d2b79f5) | 0;
  var t = Math.imul(rngState ^ (rngState >>> 15), 1 | rngState);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}

function freshState() {
  return {
    calls: 0,
    genericCalls: 0,
    specialisedCalls: 0,
    deopts: 0,
    rollbacks: 0,
    state: "generic", /* generic | specialised | rolled_back */
    profile: {
      memberTrue: 0,
      qtyOver10: 0,
      qtyInt: 0,
      memberBool: 0
    },
    guards: [],       /* {id, text, test(qty, member)} */
    transforms: [],
    pruned: { member: null, qty: null }, /* hot side kept: true/false/null */
    lastCall: "—"
  };
}

var sim = freshState();
seedRng();

function el(id) { return document.getElementById(id); }

function checkoutGeneric(qty, member) {
  var total = qty * 12;
  if (member) { total = total - 5; } else { total = total + 2; }
  if (qty > 10) { total = total - 10; }
  return total;
}

function logEvent(message) {
  var list = el("event-log");
  var item = document.createElement("li");
  item.textContent = message;
  list.insertBefore(item, list.firstChild);
  while (list.children.length > 9) {
    list.removeChild(list.lastChild);
  }
}

function pct(part, whole) {
  if (!whole) { return "—"; }
  return Math.round((part / whole) * 100) + "%";
}

function branchDecision(takenCount, total) {
  /* Returns true (taken side hot), false (not-taken side hot), or null. */
  if (total < MIN_OBSERVATIONS) { return null; }
  if (takenCount / total >= PRUNE_RATIO) { return true; }
  if ((total - takenCount) / total >= PRUNE_RATIO) { return false; }
  return null;
}

function specialise(force) {
  if (sim.state === "rolled_back") {
    logEvent("specialise() is a no-op: rolled back, generic until reset().");
    render();
    return { applied: [], guards: [], state: sim.state, reason: "rolled back" };
  }
  if (sim.state === "specialised") {
    logEvent("Already specialised; nothing to do.");
    render();
    return { applied: sim.transforms.slice(), guards: guardTexts(), state: sim.state, reason: "already specialised" };
  }
  if (!force && sim.calls < HOT_THRESHOLD) {
    return { applied: [], guards: [], state: sim.state, reason: "not hot yet" };
  }

  var applied = ["constant-folding"];
  var guards = [];

  /* type-specialisation: single type >=95%, min 20 calls */
  var typeOk = sim.calls >= MIN_OBSERVATIONS &&
    sim.profile.qtyInt / sim.calls >= PRUNE_RATIO &&
    sim.profile.memberBool / sim.calls >= PRUNE_RATIO;
  if (typeOk) {
    applied.push("type-specialisation");
    guards.push({
      id: "type-qty", text: "type(qty) is int",
      test: function (qty) { return Number.isInteger(qty); }
    });
    guards.push({
      id: "type-member", text: "type(member) is bool",
      test: function (qty, member) { return typeof member === "boolean"; }
    });
  }

  /* branch-pruning: >=95% one way, min 20 observations, guard re-checks */
  var memberHot = branchDecision(sim.profile.memberTrue, sim.calls);
  var qtyHot = branchDecision(sim.profile.qtyOver10, sim.calls);
  if (memberHot !== null || qtyHot !== null) {
    applied.push("branch-pruning");
  }
  if (memberHot !== null) {
    (function (hot) {
      guards.push({
        id: "branch-member",
        text: "member == " + (hot ? "True" : "False") + "  (pruned the other side)",
        test: function (qty, member) { return member === hot; }
      });
    })(memberHot);
  }
  if (qtyHot !== null) {
    (function (hot) {
      guards.push({
        id: "branch-qty",
        text: hot ? "qty > 10  (pruned the fall-through)" : "qty <= 10  (pruned the qty > 10 body)",
        test: function (qty) { return (qty > 10) === hot; }
      });
    })(qtyHot);
  }

  sim.transforms = applied;
  sim.guards = guards;
  sim.pruned = { member: memberHot, qty: qtyHot };
  sim.state = "specialised";
  logEvent("Specialised after " + sim.calls + " calls. Transforms: " +
    applied.join(", ") + ". Guards: " + guards.length + ".");
  render();
  return { applied: applied, guards: guardTexts(), state: sim.state, reason: "hot" };
}

function guardTexts() {
  return sim.guards.map(function (g) { return g.text; });
}

function flashDeopt(message) {
  var banner = el("deopt-flash");
  banner.textContent = message;
  banner.hidden = false;
  if (!reducedMotion.matches) {
    banner.classList.remove("flash");
    /* restart the animation */
    void banner.offsetWidth;
    banner.classList.add("flash");
  }
}

function hideDeopt() {
  var banner = el("deopt-flash");
  banner.hidden = true;
  banner.classList.remove("flash");
}

function rollback() {
  sim.state = "rolled_back";
  sim.rollbacks += 1;
  sim.guards = [];
  sim.transforms = [];
  sim.pruned = { member: null, qty: null };
  logEvent("ROLLBACK: " + DEOPT_LIMIT + " deopts reached. Specialised code " +
    "discarded; generic until reset().");
  flashDeopt("ROLLBACK — repeated deopts. Specialised code discarded; " +
    "the function stays generic until you reset.");
}

function runCall(qty, member, label) {
  sim.calls += 1;
  sim.profile.memberTrue += member ? 1 : 0;
  sim.profile.qtyOver10 += qty > 10 ? 1 : 0;
  sim.profile.qtyInt += Number.isInteger(qty) ? 1 : 0;
  sim.profile.memberBool += typeof member === "boolean" ? 1 : 0;

  var result = checkoutGeneric(qty, member);
  var mode;

  if (sim.state === "specialised") {
    var failed = null;
    for (var i = 0; i < sim.guards.length; i += 1) {
      if (!sim.guards[i].test(qty, member)) { failed = sim.guards[i]; break; }
    }
    if (failed) {
      sim.deopts += 1;
      sim.genericCalls += 1;
      mode = "DEOPT — guard failed (" + failed.text + "), ran generic";
      logEvent("Call " + sim.calls + ": DEOPT, guard failed: " + failed.text +
        ". Result " + result + " still correct via generic path. Deopts: " +
        sim.deopts + "/" + DEOPT_LIMIT + ".");
      flashDeopt("DEOPT — guard failed: " + failed.text +
        ". That call ran generically; result stays correct. Deopts: " +
        sim.deopts + " of " + DEOPT_LIMIT + " before rollback.");
      if (sim.deopts >= DEOPT_LIMIT) { rollback(); }
    } else {
      sim.specialisedCalls += 1;
      mode = "SPECIALISED — all guards passed";
    }
  } else {
    sim.genericCalls += 1;
    mode = sim.state === "rolled_back" ? "GENERIC (rolled back)" : "GENERIC (profiling)";
  }

  sim.lastCall = "checkout(" + qty + ", " + (member ? "True" : "False") + ") = " +
    result + " — " + mode + (label ? " [" + label + "]" : "");

  /* hot check after the call, as in the real contract */
  if (sim.state === "generic" && sim.calls >= HOT_THRESHOLD) {
    specialise(false);
  }
  render();
  return result;
}

function skewedInput() {
  var skew = Number(el("skew-slider").value) / 100;
  if (rand() < skew) {
    return { qty: 1 + Math.floor(rand() * 8), member: true };   /* hot profile */
  }
  return { qty: 11 + Math.floor(rand() * 10), member: false }; /* cold profile */
}

function runBatch(count) {
  hideDeopt();
  for (var i = 0; i < count; i += 1) {
    var input = skewedInput();
    runCall(input.qty, input.member);
  }
  logEvent("Ran " + count + " call(s) at " + el("skew-slider").value +
    "% skew. State: " + sim.state.toUpperCase() + ", calls: " + sim.calls + ".");
  render();
}

function guardBreakingInput() {
  hideDeopt();
  if (sim.state !== "specialised") {
    /* No guards exist yet: send a cold input generically and say so. */
    logEvent("No guard to break yet (state: " + sim.state +
      "). Sending a cold input; it runs generically. Specialise first " +
      "(50 calls or Force) with a skewed profile.");
    runCall(15, false, "cold input, no guard yet");
    return;
  }
  if (sim.pruned.member === null && sim.pruned.qty === null) {
    logEvent("Specialised, but no branch was pruned (profile too even), so " +
      "only type guards exist. A cold input still passes them and runs " +
      "specialised — that is the honest outcome.");
    runCall(15, false, "cold input, no branch guard to break");
    return;
  }
  /* Opposite of whichever branch(es) were pruned. */
  var member = sim.pruned.member === null ? true : !sim.pruned.member;
  var qty = sim.pruned.qty === null ? 3 : (sim.pruned.qty ? 3 : 15);
  runCall(qty, member, "guard-breaking input");
}

function reset() {
  var rollbacksNote = sim.rollbacks;
  sim = freshState();
  seedRng();
  hideDeopt();
  el("event-log").innerHTML = "";
  logEvent("reset(): profile cleared, back to GENERIC." +
    (rollbacksNote ? " (Previous rollbacks: " + rollbacksNote + ".)" : ""));
  render();
}

function setBranchTag(tagId, lineIds, hot, takenCount, total, takenWord, notTakenWord) {
  var tag = el(tagId);
  var share = pct(takenCount, total);
  var i;
  for (i = 0; i < lineIds.length; i += 1) {
    el(lineIds[i]).classList.remove("hot", "pruned", "cold");
  }
  if (sim.state === "specialised" && hot !== null) {
    tag.textContent = "[PRUNED — kept " + (hot ? takenWord : notTakenWord) +
      " side, " + share + " taken; guard re-checks the condition]";
  } else if (total >= MIN_OBSERVATIONS && hot !== null) {
    tag.textContent = "[HOT — " + (hot ? takenWord : notTakenWord) +
      " side ≥95% (" + share + " taken); prunable when hot]";
  } else if (total > 0) {
    tag.textContent = "[branch: " + share + " taken over " + total +
      " calls — below the 95% / 20-observation pruning bar]";
  } else {
    tag.textContent = "[branch: no profile yet]";
  }
}

function paintBranches() {
  var memberHot = branchDecision(sim.profile.memberTrue, sim.calls);
  var qtyHot = branchDecision(sim.profile.qtyOver10, sim.calls);
  setBranchTag("branch-member-tag",
    ["branch-member", "branch-member-then", "branch-member-else", "branch-member-else-body"],
    sim.state === "specialised" ? sim.pruned.member : memberHot,
    sim.profile.memberTrue, sim.calls, "member=True", "member=False");
  setBranchTag("branch-qty-tag",
    ["branch-qty", "branch-qty-then"],
    sim.state === "specialised" ? sim.pruned.qty : qtyHot,
    sim.profile.qtyOver10, sim.calls, "qty>10", "qty<=10");

  function paint(keptIds, prunedIds, hot) {
    if (hot === null) { return; }
    var kept = hot ? keptIds : prunedIds;
    var pruned = hot ? prunedIds : keptIds;
    kept.forEach(function (id) { el(id).classList.add("hot"); });
    pruned.forEach(function (id) {
      el(id).classList.add(sim.state === "specialised" ? "pruned" : "cold");
    });
  }
  paint(["branch-member-then"], ["branch-member-else", "branch-member-else-body"],
    sim.state === "specialised" ? sim.pruned.member : memberHot);
  paint(["branch-qty-then"], [], sim.state === "specialised" ? sim.pruned.qty : qtyHot);
  if (sim.state === "specialised" && sim.pruned.qty === false) {
    el("branch-qty-then").classList.add("pruned");
  }
}

function render() {
  el("skew-value").textContent = el("skew-slider").value + "%";

  var stateWord = sim.state === "specialised" ? "SPECIALISED"
    : sim.state === "rolled_back" ? "ROLLED BACK" : "GENERIC";
  var status;
  if (sim.state === "specialised") {
    status = "State: SPECIALISED — guards checked on every call; a failure deopts that call.";
  } else if (sim.state === "rolled_back") {
    status = "State: ROLLED BACK — specialised code discarded after " + DEOPT_LIMIT +
      " deopts; generic until reset. Specialise is a no-op.";
  } else if (sim.calls >= HOT_THRESHOLD) {
    status = "State: GENERIC — hot threshold reached.";
  } else {
    status = "State: GENERIC — profiling (" + sim.calls + " of " + HOT_THRESHOLD +
      " calls to the hot threshold).";
  }
  el("status-line").textContent = status;

  el("stat-state").textContent = stateWord;
  el("stat-calls").textContent = String(sim.calls);
  el("stat-generic").textContent = String(sim.genericCalls);
  el("stat-specialised").textContent = String(sim.specialisedCalls);
  el("stat-deopts").textContent = sim.deopts + " / " + DEOPT_LIMIT + " before rollback";
  el("stat-rollbacks").textContent = String(sim.rollbacks);
  el("stat-last").textContent = sim.lastCall;

  el("profile-member").textContent = "member is True: " + sim.profile.memberTrue +
    " of " + sim.calls + " calls (" + pct(sim.profile.memberTrue, sim.calls) + ")";
  el("profile-qty").textContent = "qty > 10: " + sim.profile.qtyOver10 +
    " of " + sim.calls + " calls (" + pct(sim.profile.qtyOver10, sim.calls) + ")";
  el("profile-types").textContent = "types observed: qty int " + sim.profile.qtyInt +
    "/" + sim.calls + ", member bool " + sim.profile.memberBool + "/" + sim.calls;

  var transformNotes = {
    "constant-folding": "constant-folding",
    "branch-pruning": "branch-pruning",
    "type-specialisation": "type-specialisation"
  };
  var items = Object.keys(transformNotes).map(function (name) {
    var applied = sim.transforms.indexOf(name) !== -1;
    return "<li>" + name + ": " + (applied ? "APPLIED" : "not applied") + "</li>";
  });
  items.push("<li>inline-cache: not applied — this function has no subscript " +
    "site, so it is honestly not claimed</li>");
  el("transforms-list").innerHTML = items.join("");

  var guardsList = el("guards-list");
  if (sim.guards.length === 0) {
    guardsList.innerHTML = "<li id=\"guards-empty\">No guards — " +
      (sim.state === "rolled_back"
        ? "specialised code was discarded on rollback."
        : "nothing has been specialised yet.") + "</li>";
  } else {
    guardsList.innerHTML = sim.guards.map(function (g) {
      return "<li>guard: <code>" + g.text + "</code> — failure = deopt</li>";
    }).join("");
  }

  paintBranches();
}

function init() {
  el("skew-slider").addEventListener("input", render);
  el("run-batch").addEventListener("click", function () { runBatch(10); });
  el("run-one").addEventListener("click", function () { runBatch(1); });
  el("specialise").addEventListener("click", function () {
    hideDeopt();
    if (sim.calls < MIN_OBSERVATIONS && sim.state === "generic") {
      logEvent("Force-specialise with only " + sim.calls + " calls: below the " +
        MIN_OBSERVATIONS + "-observation minimum, so only constant-folding " +
        "applies — no branch or type guards can be justified yet.");
    }
    specialise(true);
  });
  el("guard-break").addEventListener("click", guardBreakingInput);
  el("reset").addEventListener("click", reset);

  document.addEventListener("keydown", function (event) {
    if (event.metaKey || event.ctrlKey || event.altKey) { return; }
    var target = event.target;
    var tag = target && target.tagName;
    if (tag === "TEXTAREA" || tag === "SELECT" ||
        (tag === "INPUT" && target.type !== "range")) { return; }
    var key = event.key.toLowerCase();
    if (key === "b") { runBatch(10); }
    else if (key === "g") { guardBreakingInput(); }
    else if (key === "r") { reset(); }
  });

  render();
  logEvent("Simulation ready. Default skew 98%: run batches to pass 50 calls " +
    "and watch branches prune behind guards.");

  /* Loading state first, then reveal (instantly under reduced motion). */
  var reveal = function () {
    el("loading").hidden = true;
    el("app").setAttribute("aria-busy", "false");
  };
  if (reducedMotion.matches) {
    reveal();
  } else {
    window.setTimeout(reveal, 450);
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
