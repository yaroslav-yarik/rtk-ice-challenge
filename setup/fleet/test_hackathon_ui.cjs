"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const test = require("node:test");
const {runInNewContext} = require("node:vm");

const html = readFileSync(join(__dirname, "index.html"), "utf8");
const code = readFileSync(join(__dirname, "hackathon.js"), "utf8");
const tick = () => new Promise(setImmediate);

class Element {
    value = "";
    checked = false;
    open = false;
    hidden = false;
    complete = true;
    assigned = [];
    listeners = new Map();
    set src(value) { this.address = value; this.assigned.push(value); }
    get src() { return this.address; }
    removeAttribute(key) { if (key === "src") delete this.address; }
    replaceChildren(...children) { this.children = children; }
    addEventListener(name, callback) { this.listeners.set(name, callback); }
    emit(name) { return this.listeners.get(name)?.(); }
}

function fixture(hash = "", startError = null) {
    const nodes = new Map([...html.matchAll(/\sid="([^"]+)"/g)].map((match) => [match[1], new Element()]));
    const node = id => nodes.get(id ? `hackathon-${id}` : "hackathon");
    const network = [];
    const timers = new Map();
    let timerId = 0;
    const browser = new Element();
    browser.location = {hash};
    browser.setTimeout = handler => { timers.set(++timerId, handler); return timerId; };
    browser.clearTimeout = id => timers.delete(id);
    const document = new Element();
    document.getElementById = id => nodes.get(id);
    document.createElement = () => new Element();
    const base = {mode: "city", mirrored: false, start_index: 0, progress: "Остановки 0/2", message: "Заезд открыт"};
    const settings = {city: [["Запад"], ["Восток"]], snow: [["Зарядка"], ["Зеркальная зарядка"]]};
    const response = (data, ok = true) => ({ok, json: async () => data});
    runInNewContext(code, {window: browser, document, AbortSignal, Date,
        fetch: async (route, init) => {
            const path = route.slice("/api/hackathon/".length);
            const body = init.body ? JSON.parse(init.body) : undefined;
            network.push({path, method: init.method || "GET", body});
            if (path === "start") return startError ? response({message: startError}, false) : response({ok: true});
            if (path === "options") return response(settings);
            if (path === "state") return response(base);
            if (path === "reset") return response({...base, ...body, progress: "Выемки 0/4"});
            throw new Error(`Unexpected fetch ${route}`);
        },
    });
    return {node, network, document, timers};
}

test("the offline-independent section loads no sim assets and never starts before a click", async () => {
    const {node, network} = fixture("#hackathon");
    assert.equal(node().open, true);
    assert.equal(node("camera").src, undefined);
    assert.equal(node("console").src, undefined);
    node().emit("toggle");
    assert.deepEqual(network, []);
    await node("start").emit("click");
    assert.deepEqual(network.map(item => item.path), ["start", "options", "state"]);
    assert.match(node("camera").src, /^\/api\/hackathon\/camera\.jpg\?v=/);
    assert.match(node("map").src, /^\/api\/hackathon\/map\.jpg\?v=/);
    assert.equal(node("progress").textContent, "Остановки 0/2");
    assert.equal(node("message").textContent, "Заезд открыт");
});

test("choosing and resetting a field still uses the home view, then embeds and closes Lichtblick", async () => {
    const {node, network, timers, document} = fixture("#hackathon");
    await node("start").emit("click");
    node("mode").value = "snow";
    node("mode").emit("change");
    node("mirrored").checked = true;
    node("mirrored").emit("change");
    assert.equal(node("position").children[0].textContent, "Зеркальная зарядка");
    await node("reset").emit("click");
    assert.deepEqual(network.at(-1), {path: "reset", method: "POST", body: {mode: "snow", mirrored: true, start_index: 0}});
    assert.equal(node("progress").textContent, "Выемки 0/4");
    node("drive").emit("click");
    assert.equal(node("console").src, "http://127.0.0.1:17935/lichtblick/");
    assert.equal(node("preview").hidden, true);
    assert.equal(timers.size, 0);
    node("back").emit("click");
    assert.equal(node("console").src, undefined);
    assert.equal(node("preview").hidden, false);
    await tick();
    assert.equal(timers.size, 1);
    document.hidden = true;
    document.emit("visibilitychange");
    assert.equal(timers.size, 0);
});

test("a port conflict is reported on the page and the launcher stays available", async () => {
    const {node, network} = fixture("#hackathon", "Порт 17935 занят другой службой.");
    await node("start").emit("click");
    assert.equal(node("status").textContent, "Порт 17935 занят другой службой.");
    assert.equal(node("start").disabled, false);
    assert.equal(node("console").src, undefined);
    assert.deepEqual(network.map(item => item.path), ["start"]);
});
