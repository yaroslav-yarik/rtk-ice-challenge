"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {runInNewContext} = require("node:vm");

const html = readFileSync(join(__dirname, "index.html"), "utf8");
const code = readFileSync(join(__dirname, "fleet.js"), "utf8");
const tick = () => new Promise(setImmediate);
const url = "http://127.0.0.1:17900/";

class Element {
    children = [];
    dataset = {};
    listeners = new Map();
    value = "";
    disabled = false;
    hidden = false;
    open = false;

    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    contains(node) { return this === node || this.children.some((child) => child.contains(node)); }
    setAttribute(key, value) { this[key] = value; }
    removeAttribute(key) { delete this[key]; }
    addEventListener(event, handler) { this.listeners.set(event, handler); }
    emit(event) { this.listeners.get(event)?.(); }
    click() { if (!this.disabled && !this.hidden) this.emit("click"); }
    showModal() { this.open = true; }
    close(value) {
        if (value !== undefined) this.returnValue = value;
        this.open = false;
        this.emit("close");
    }
    focus() {}
}

function fixture(storage = new Map(), onlineId = "field-2") {
    const boards = ["field-1", "field-2", "hotel", "rdk"].map((id, index) => ({
        id, label: index === 3 ? "RDK" : "Raspberry Pi " + (index + 1),
        hostname: "rtk-" + id, user: "rtk", hosts: index === 3 ? [] : ["10.0.0." + (index + 1)],
        configured: index !== 3, online: id === onlineId, host_key_alias: "pin-" + id,
    }));
    const slots = ["Робот 1", "Робот 2", "Робот 3"].map((label, index) => ({
        label, location: index < 2 ? "Площадка" : "Гостиница",
    }));
    const units = ["rtk-s1-driver.service", "rtk-s1-telemetry.service"];
    const payload = {
        boards, slots,
        assignments: boards.slice(0, 3).map(({id}) => id),
        robots: boards.slice(0, 3).map((board, index) => ({
            ...slots[index], id: board.id, board: board.label, configured: board.configured,
            online: board.online, web: board.online, manual_url: "http://127.0.0.1:1809" + (index + 1) + "/",
            restart_groups: {dji: {state: "active", units}, camera: {state: "inactive", units: []}},
        })),
        components: {"rtk-s1-driver.service": "Драйвер DJI", "rtk-s1-telemetry.service": "Телеметрия DJI"},
        restart_groups: {
            dji: {label: "DJI и связь с шасси", description: "Драйвер шасси и телеметрия."},
            camera: {label: "Камера и запись", description: "Видеопоток, распознавание и запись."},
        },
        token: "fixture-token",
    };
    const nodes = new Map([...html.matchAll(/\sid="([^"]+)"/g)].map((match) => [match[1], new Element()]));
    const node = (id) => {
        assert(nodes.has(id), "Missing element " + id);
        return nodes.get(id);
    };
    const requests = [];
    const timers = new Map();
    const lifecycle = new Map();
    const navigations = [];
    const confirmations = [];
    let nextTimer = 1;
    const window = {
        location: {href: url},
        open: (...args) => navigations.push(args),
        confirm: (message) => { confirmations.push(message); return wire.confirm; },
        sessionStorage: {
            getItem: (key) => storage.get(key) ?? null,
            setItem: (key, value) => storage.set(key, value),
            removeItem: (key) => storage.delete(key),
        },
        addEventListener: (event, handler) => lifecycle.set(event, handler),
        setTimeout: (handler) => {
            const id = nextTimer++;
            timers.set(id, handler);
            return id;
        },
        clearTimeout: (id) => timers.delete(id),
    };
    const wire = {
        get: () => structuredClone(payload),
        confirm: true,
        post: () => ({ok: true, json: async () => ({ok: true})}),
    };
    runInNewContext(code, {window, URL, AbortSignal, AbortController,
        document: {getElementById: node, createElement: () => new Element(), activeElement: new Element()},
        fetch: async (path, options) => {
            requests.push({path, options});
            if (path === "/api/fleet") return {ok: true, json: async () => wire.get()};
            return wire.post(path, options);
        },
    });
    return {payload, node, timers, requests, navigations, confirmations, wire,
        input(id, value) { node(id).value = value; node(id).emit("input"); },
        select(id, value) { node(id).value = value; node(id).emit("change"); },
        posts: () => requests.filter(({options}) => options.method === "POST"),
        showBack: () => lifecycle.get("pageshow")({persisted: true}),
        async poll() {
            assert.equal(timers.size, 1);
            const [id, callback] = timers.entries().next().value;
            timers.delete(id);
            await callback();
        },
    };
}

test("selection survives navigation and a fresh page load", async () => {
    const storage = new Map();
    const original = fixture(storage);
    await tick();
    original.node("robots").children[1].click();
    original.node("manual").click();
    assert.deepEqual(original.navigations, [["http://127.0.0.1:18092/", "_blank", "noopener,noreferrer"]]);
    const reloaded = fixture(storage);
    await tick();
    assert.equal(reloaded.node("robots").children[1]["aria-pressed"], "true");
    reloaded.showBack();
    await tick();
    assert.equal(reloaded.node("robots").children[1]["aria-pressed"], "true");
    assert.equal(reloaded.timers.size, 1);
});

test("poweroff asks for confirmation by board and submits only the selected board", async () => {
    const ui = fixture();
    await tick();
    ui.wire.confirm = false;
    ui.node("poweroff").click();
    assert.match(ui.confirmations[0], /Робот 2 · Raspberry Pi 2/);
    assert.equal(ui.posts().length, 0);
    ui.wire.confirm = true;
    ui.node("poweroff").click();
    await tick();
    assert.equal(ui.posts().length, 1);
    assert.equal(ui.posts()[0].path, "/api/robots/field-2/poweroff");
    assert.equal(ui.posts()[0].options.body, "{}");
});

test("first connected board takes focus once, while a deliberate offline choice persists", async () => {
    const storage = new Map();
    const ui = fixture(storage, null);
    const selected = (index) => ui.node("robots").children[index]["aria-pressed"] === "true";
    await tick();
    assert(selected(0));
    assert.equal(storage.size, 0);
    ui.payload.robots[1].online = true;
    await ui.poll();
    assert(selected(1));
    ui.payload.robots[0].online = true;
    ui.payload.robots[1].online = false;
    await ui.poll();
    assert(selected(1));
    ui.node("robots").children[1].click();
    const reloaded = fixture(storage, "field-1");
    await tick();
    assert.equal(reloaded.node("robots").children[1]["aria-pressed"], "true");
    reloaded.showBack();
    await tick();
    assert.equal(reloaded.node("robots").children[1]["aria-pressed"], "true");
});

test("selected board shows SSH, DJI USB, time gate and systemd independently", async () => {
    const ui = fixture();
    const hardware = {dji_usb: "absent", clock: "waiting", driver: "active"};
    ui.payload.robots[1].hardware = hardware;
    const text = (id) => ui.node(id).children[0].textContent;
    await tick();
    assert.match(ui.node("robot-detail").textContent, /SSH/);
    assert.equal(ui.node("hardware-panel").hidden, false);
    assert.equal(text("dji-usb-status"), "DJI не обнаружен");
    assert.equal(text("clock-status"), "Ожидается синхронизация");
    assert.equal(text("driver-status"), "Активна");
    hardware.dji_usb = "serial";
    hardware.clock = "failed";
    hardware.driver = "failed";
    await ui.poll();
    assert.equal(text("dji-usb-status"), "Последовательный порт (VCP)");
    assert.equal(text("clock-status"), "Ошибка синхронизации");
    assert.equal(text("driver-status"), "Ошибка");
    hardware.dji_usb = "rndis";
    hardware.clock = "ready";
    hardware.driver = "inactive";
    await ui.poll();
    assert.equal(text("dji-usb-status"), "RNDIS · сетевой интерфейс");
    assert.equal(text("clock-status"), "Пройдена");
    assert.equal(text("driver-status"), "Остановлена");
    ui.payload.robots[1].online = false;
    await ui.poll();
    assert.equal(text("dji-usb-status"), "Нет данных");
    ui.node("robots").children[2].click();
    assert.equal(ui.node("hardware-panel").hidden, true);
});

test("maintenance shows restart groups and confirms the affected services on the selected board", async () => {
    const ui = fixture();
    await tick();
    assert.doesNotMatch(html, /Навигация Архангельска/);
    assert.equal(ui.node("services").children.length, 2);
    const [dji, camera] = ui.node("services").children.map((row) => row.children[1]);
    assert.equal(dji.disabled, false);
    assert.equal(camera.disabled, true);
    dji.click();
    assert.equal(ui.node("restart-dialog").open, true);
    assert.equal(ui.node("restart-target").textContent, "Робот 2 · Raspberry Pi 2 · DJI и связь с шасси");
    assert.equal(ui.node("restart-components").textContent, "Драйвер DJI · Телеметрия DJI");
    assert.match(ui.node("restart-impact").textContent, /Останови робота/);
    ui.node("cancel-restart").click();
    assert.equal(ui.posts().length, 0);

    ui.wire.post = () => ({ok: true, json: async () => ({ok: true, message: "Группа перезапущена."})});
    dji.click();
    ui.node("confirm-restart").click();
    await tick();
    const [post] = ui.posts();
    assert.equal(post.path, "/api/robots/field-2/restart");
    assert.deepEqual(JSON.parse(post.options.body), {
        group: "dji", expected_units: ["rtk-s1-driver.service", "rtk-s1-telemetry.service"],
    });
    assert.equal(ui.node("action-message").textContent,
        "Робот 2 · Raspberry Pi 2 · DJI и связь с шасси. Группа перезапущена.");
});

test("maintenance requires fresh confirmation when the group changes and disables restart offline", async () => {
    const ui = fixture();
    await tick();
    const firstRestart = () => ui.node("services").children[0].children[1];
    firstRestart().click();
    ui.payload.robots[1].restart_groups.dji.units = ["rtk-s1-driver.service"];
    await ui.poll();
    ui.node("confirm-restart").click();
    await tick();
    assert.equal(ui.posts().length, 0);
    assert.match(ui.node("action-message").textContent, /Состав группы изменился/);
    ui.payload.robots[1].online = false;
    await ui.poll();
    assert.equal(firstRestart().disabled, true);
    assert.match(ui.node("component-note").textContent, /после подключения/);
});

test("online board allows only address changes, and success refreshes fleet", async () => {
    const ui = fixture();
    await tick();
    ui.node("robots").children[1].click();
    ui.node("open-connection").click();
    assert.equal(ui.node("board-choice").value, "field-2");
    assert.equal(ui.node("board-choice").children.length, 4);
    assert.match(ui.node("board-choice").children[3].textContent, /резерв/);
    assert.match(ui.node("board-pin").textContent, /pin-field-2/);
    assert.equal(ui.node("board-hostname").disabled, true);
    assert.equal(ui.node("board-user").disabled, true);
    assert.equal(ui.node("board-hosts").disabled, false);
    ui.input("board-hosts", " robot.local\r\n\r\n2001:db8::4 ");
    ui.node("save-board").click();
    await tick();
    const [post] = ui.posts();
    assert.equal(post.path, "/api/boards/field-2/connection");
    assert.equal(post.options.headers["X-RTK-Token"], "fixture-token");
    assert.deepEqual(JSON.parse(post.options.body), {
        hostname: "rtk-field-2", user: "rtk", hosts: ["robot.local", "2001:db8::4"],
        previous: {hostname: "rtk-field-2", user: "rtk", hosts: ["192.0.2.2"]},
    });
    assert.equal(ui.node("board-dialog").open, false);
    assert.equal(ui.requests.filter(({path}) => path === "/api/fleet").length, 2);
    assert.equal(ui.timers.size, 1);
});

test("reserve board edits and conflicts use the last confirmed profile", async () => {
    const ui = fixture();
    await tick();
    ui.node("open-connection").click();
    ui.select("board-choice", "rdk");
    assert.equal(ui.node("board-hostname").disabled, false);
    ui.input("board-hostname", "reserve-rdk");
    ui.input("board-user", "operator");
    ui.input("board-hosts", "rdk.local");
    ui.payload.boards[3].hosts = ["reserve.local"];
    await ui.poll();
    assert.match(ui.node("board-error").textContent, /изменились/);
    ui.node("save-board").click();
    assert.equal(ui.posts().length, 0);
    ui.select("board-choice", "field-1");
    ui.select("board-choice", "rdk");
    ui.input("board-hostname", "reserve-rdk");
    ui.input("board-user", "operator");
    ui.input("board-hosts", "rdk.local");
    ui.wire.post = () => ({
        ok: false, json: async () => ({ok: false, message: "Профиль уже изменился."}),
    });
    ui.node("save-board").click();
    await tick();
    const [post] = ui.posts();
    assert.equal(post.path, "/api/boards/rdk/connection");
    assert.deepEqual(JSON.parse(post.options.body), {
        hostname: "reserve-rdk", user: "operator", hosts: ["rdk.local"],
        previous: {hostname: "rtk-rdk", user: "rtk", hosts: ["reserve.local"]},
    });
    assert.equal(ui.node("board-dialog").open, true);
    assert.equal(ui.node("board-error").textContent, "Профиль уже изменился.");
    ui.node("cancel-board").click();
    assert.equal(ui.node("board-dialog").open, false);
});

test("Back abandons a pending mutation and refreshes once without replay", async () => {
    const ui = fixture();
    await tick();
    ui.node("open-connection").click();
    ui.input("board-hosts", "new.local");
    let respond;
    ui.wire.post = () => new Promise((resolve) => { respond = resolve; });
    ui.node("save-board").click();
    const [post] = ui.posts();
    assert.equal(post.options.signal.aborted, false);
    assert.equal(ui.node("cancel-board").disabled, true);
    ui.showBack();
    assert.equal(post.options.signal.aborted, true);
    assert.equal(ui.node("board-dialog").open, false);
    assert.equal(ui.node("open-connection").disabled, true);
    respond({ok: true, json: async () => ({ok: true, message: "Stale response"})});
    await tick();
    assert.equal(ui.node("action-message").hidden, true);
    assert.equal(ui.posts().length, 1);
    assert.equal(ui.timers.size, 1);

    ui.node("robots").children[1].click();
    ui.node("services").children[0].children[1].click();
    assert.equal(ui.node("restart-dialog").open, true);
    ui.showBack();
    await tick();
    assert.equal(ui.node("restart-dialog").open, false);
    assert.equal(ui.posts().length, 1);
    assert.equal(ui.timers.size, 1);
});

test("links on the existing fleet hub open the assigned field desk", async () => {
    const ui = fixture();
    ui.payload.robots[1].desks = {snow: url + "competition/field-2/snow/"};
    await tick();
    await ui.poll();
    assert.equal(ui.node("desk-snow").href, "http://127.0.0.1:18083/competition/field-2/snow/");
});
