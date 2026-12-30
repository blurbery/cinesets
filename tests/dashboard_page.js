/* CineSets by blurbery (https://github.com/blurbery/cinesets). SPDX-License-Identifier: AGPL-3.0-or-later.
   Additional terms under AGPL-3.0 section 7 apply: see NOTICE. */
// The dashboard page's own state and form logic, run in Node with stand-in fields and delayed replies. It draws nothing
// and asks no server anything. tests/test_dashboard_page.py runs it; by hand: node tests/dashboard_page.js
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

function dashboard() {
  const source = fs.readFileSync(path.join(__dirname, "../cinesets/static/app.js"), "utf8");
  const start = source.lastIndexOf("  if (document.readyState");
  assert.ok(start > 0, "couldn't find where the page starts itself");
  const fields = new Map();
  const field = (id) => {
    if (!fields.has(id)) {
      fields.set(id, { id, value: "", children: [], classList: { add() {}, remove() {}, toggle() {} }, focus() {}, setAttribute() {} });
    }
    return fields.get(id);
  };
  const lists = [];
  const document = {
    getElementById: field,
    querySelectorAll: (q) => (q.includes(".nc-input") ? lists : []),
    querySelector: () => null,
  };
  const requests = [];
  const request = (url, opts) => new Promise((respond, refuse) => requests.push({ url, body: (opts || {}).body, respond, refuse }));
  const app = vm.runInNewContext(source.slice(0, start) + `
    const said = [];
    api = request;
    toast = (msg, kind, ms, action) => said.push({ msg, kind, action });
    let reloads = async () => {};
    reloadCollections = (...a) => reloads(...a);
    showNcDone = syncDirty = syncLists = schedulePreview = syncNcMode = fillExisting = showNcResult = syncNcWarn = () => {};
    return { S, said, renderLibrary, syncRunButtons, ncCheck, ncListsChanged, ncCreate, ncAddExisting, onTextInput, saveText, resetText, leaveText,
      buildCollections, derivePicks, subsOf, keptSubs, setSubscribed, setSubscribedAll, sendOrder, moveList, matchKeys, dayText,
      onReload: (f) => { reloads = f; } };
  })();`, { document, request, console });
  return { ...app, field, requests, lists };
}
const plain = (v) => JSON.parse(JSON.stringify(v));

/** Sections "one" (m-a, m-b, m-c) and "two" (m-d, m-e), with these picks saved. */
function picker(saved) {
  const app = dashboard();
  const secs = { one: ["m-a", "m-b", "m-c"], two: ["m-d", "m-e"] };
  app.S.sections = Object.entries(secs).map(([key, keys]) => ({ key, collections: keys.map((k) => ({ key: k, name: k })) }));
  app.S.order = Object.values(secs).flat();
  for (const sec of app.S.sections) for (const c of sec.collections) app.S.byKey.set(c.key, c);
  app.S.saved.collections = { sections: [], include: [], exclude: [], ...saved };
  app.S.picks = app.derivePicks(app.S.saved.collections);
  app.S.subs = app.subsOf(app.S.saved.collections);
  return app;
}
const built = (app) => plain(app.buildCollections(app.S.picks));

// ---- what's turned on, now and later
test("collections turned on one by one never choose their section", () => {
  const app = picker({ include: ["m-a"] });
  for (const k of app.S.order) app.S.picks.add(k);
  assert.deepEqual(built(app), { sections: [], include: ["m-a", "m-b", "m-c", "m-d", "m-e"], exclude: [] });
});

test("a chosen section stays chosen through other edits", () => {
  const app = picker({ sections: ["one", "gone"], include: ["m-old"], exclude: ["m-b"] });
  app.S.picks.add("m-d");
  app.S.picks.delete("m-c");
  assert.deepEqual(built(app), { sections: ["one", "gone"], include: ["m-old", "m-d"], exclude: ["m-b", "m-c"] });
  app.S.picks.add("m-b");
  assert.deepEqual(built(app).exclude, ["m-c"]);
});

test("everything stays everything until a whole section is turned off", () => {
  const app = picker({ sections: "all" });
  app.S.picks.delete("m-a");
  assert.deepEqual(built(app), { sections: "all", include: [], exclude: ["m-a"] });
  for (const k of ["m-d", "m-e"]) app.S.picks.delete(k);
  assert.deepEqual(built(app), { sections: ["one"], include: [], exclude: ["m-a"] });
  for (const k of ["m-a", "m-d", "m-e"]) app.S.picks.add(k);  // changed their mind before saving
  assert.deepEqual(built(app), { sections: "all", include: [], exclude: [] });
});

test("a section already empty in the saved settings is left as it was", () => {
  const app = picker({ sections: "all", exclude: ["m-d", "m-e"] });
  app.S.picks.delete("m-a");
  assert.deepEqual(built(app), { sections: "all", include: [], exclude: ["m-d", "m-e", "m-a"] });
});

test("later additions are turned on only by asking for them", () => {
  const app = picker({ include: ["m-a", "m-d"] });
  app.setSubscribed("one", true);
  assert.deepEqual(built(app), { sections: ["one"], include: ["m-a", "m-d"], exclude: ["m-b", "m-c"] });
  app.setSubscribedAll(true);
  assert.equal(built(app).sections, "all");
  app.setSubscribed("two", false);
  assert.deepEqual(built(app).sections, ["one"]);
  app.setSubscribedAll(false);
  assert.deepEqual(built(app).sections, ["one", "two"]);
});

// ---- words typed while something is on its way
function typing() {
  const app = dashboard();
  app.S.selected = "m-abc";
  app.S.mode = "poster";
  app.S.byKey.set("m-abc", { key: "m-abc", title: "Original", label: "Movies", edited_text: ["title"] });
  app.field("tx-label").value = "Movies";
  app.type = (title) => {
    app.field("tx-title").value = title;
    app.onTextInput();
  };
  app.onReload(async () => { app.S.byKey.get("m-abc").title = app.saved; });
  return app;
}

test("a save shows what was saved when nothing else was typed", async () => {
  const app = typing();
  app.type("First");
  const saving = app.saveText();
  app.saved = "First";
  app.requests[0].respond({ message: "Saved" });
  assert.equal(await saving, true);
  assert.equal(app.S.textDraft, null);
  assert.equal(app.field("tx-title").value, "First");
});

test("typing the old words back during a save is kept as a change", async () => {
  const app = typing();
  app.type("First");
  const saving = app.saveText();
  app.type("Original");
  app.saved = "First";
  app.requests[0].respond({});
  await saving;
  assert.equal(app.S.textDraft.text.title, "Original");
  assert.equal(app.field("tx-title").value, "Original");
});

test("a save that fails keeps the words", async () => {
  const app = typing();
  app.type("First");
  const saving = app.saveText();
  app.requests[0].refuse(Object.assign(new Error("taken"), { status: 400 }));
  assert.equal(await saving, false);
  assert.equal(app.S.textDraft.text.title, "First");
});

test("moving to another poster waits for a save on its way", async () => {
  const app = typing();
  app.type("First");
  const saving = app.saveText();
  let left = null;
  const leaving = app.leaveText("m-other").then((ok) => { left = ok; });
  await new Promise((r) => setImmediate(r));
  assert.equal(left, null);
  app.saved = "First";
  app.requests[0].respond({});
  await Promise.all([saving, leaving]);
  assert.equal(left, true);
});

// ---- list checks
const reply = (list) => ({ list, movies: 10, shows: 0, in_library: { movie: 10, show: 0 } });

test("an earlier check's answer doesn't replace a later one's", async () => {
  const app = dashboard();
  app.lists.push({ value: "user/first", focus() {} });
  const first = app.ncCheck();
  app.lists[0].value = "user/second";
  app.ncListsChanged();
  const second = app.ncCheck();
  app.requests[1].respond(reply("user/second"));
  await second;
  app.requests[0].respond(reply("user/first"));
  await first;
  assert.deepEqual(plain(app.S.nc.checked.map((r) => r.list)), ["user/second"]);
});

test("only the lists in the fields are sent", async () => {
  const app = dashboard();
  app.lists.push({ value: "user/first", focus() {} });
  const checking = app.ncCheck();
  app.requests[0].respond(reply("user/first"));
  await checking;
  app.lists[0].value = "user/second";  // changed without an input event
  app.field("nc-title").value = "T";
  app.field("nc-limit").value = "20";
  await app.ncCreate({ preventDefault() {} });
  await app.ncAddExisting();
  assert.equal(app.requests.length, 1);
  app.lists[0].value = " user/first ";
  app.field("nc-section").value = "genres";
  app.ncCreate({ preventDefault() {} });
  assert.deepEqual(plain(app.requests[1].body.collection.lists), ["user/first"]);
});

// ---- the order of a collection's lists
test("moving a list sends the order it was in, and Undo sends it back", async () => {
  const app = dashboard();
  const c = { key: "m-x", name: "X", movable_lists: ["u/one", "u/two", "u/three"] };
  const moving = app.moveList(c, "u/three", -1);
  assert.deepEqual(plain(app.requests[0].body), { key: "m-x", order: ["u/one", "u/three", "u/two"], expected: ["u/one", "u/two", "u/three"] });
  app.requests[0].respond({});
  await moving;
  const { msg, action } = app.said[0];
  assert.match(msg, /to 2 of 3 in X\. Saved immediately\.$/);
  action.run();
  assert.deepEqual(plain(app.requests[1].body), { key: "m-x", order: ["u/one", "u/two", "u/three"], expected: ["u/one", "u/three", "u/two"] });
});

// ---- the Show menu
test("the filters and the search narrow what the buttons change", () => {
  const app = picker({ sections: "all" });
  const c = (k) => app.S.byKey.get(k);
  c("m-a").on_server = true;
  c("m-b").latest = { status: "below" };
  c("m-c").latest = { status: "failed" };
  c("m-d").latest = { status: "blocked" };
  c("m-d").season = { from: "2026-10-01", to: "2026-11-01", now: false };
  c("m-e").season = { from: "2026-11-20", to: "2027-01-06", now: true };
  c("m-e").custom = true;
  const shown = (filter, search = "") => {
    app.S.colFilter = filter;
    app.S.colSearch = search;
    return plain(app.matchKeys());
  };
  assert.deepEqual(shown("all"), app.S.order);
  assert.deepEqual(shown("server"), ["m-a"]);
  assert.deepEqual(shown("below"), ["m-b"]);
  assert.deepEqual(shown("attention"), ["m-c", "m-d"]);
  assert.deepEqual(shown("season"), ["m-d"]);
  assert.deepEqual(shown("custom"), ["m-e"]);
  assert.deepEqual(shown("attention", "m-d"), ["m-d"]);
});

test("a library problem pauses runs while Lists, history and setup stay usable", () => {
  const { S, field, renderLibrary, syncRunButtons } = dashboard();
  S.info = { can_apply: true };
  S.library = { problem: "A run is in progress." };
  renderLibrary();
  syncRunButtons();
  assert.equal(field("library-warning").hidden, false);
  assert.equal(field("library-problem").textContent, S.library.problem);
  assert.equal(field("lib-row").hidden, false);
  assert.equal(field("library-retry").hidden, false);
  for (const id of ["checks-btn", "history-btn"]) assert.equal(field(id).disabled, false);
  for (const id of ["plan-btn", "apply-btn", "m-apply"]) assert.equal(field(id).disabled, true);
  S.library = { built: Date.now() / 1000, titles: 3 };
  renderLibrary();
  syncRunButtons();
  assert.equal(field("library-warning").hidden, true);
  assert.match(field("lib-status").textContent, /3 titles/);
  for (const id of ["plan-btn", "apply-btn", "m-apply"]) assert.equal(field(id).disabled, false);
});
