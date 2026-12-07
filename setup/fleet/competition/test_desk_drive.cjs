const test = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const topic = "/teleop/cmd_vel";
const clockSource = readFileSync(path.join(__dirname, "../../ros_robot/teleop_patch.js"), "utf8");
const setupSource = clockSource.slice(clockSource.indexOf("function rtkSetup(context)"),
  clockSource.indexOf("function rtkKeyboard("));
const driveSource = readFileSync(path.join(__dirname, "drive.js"), "utf8");
const fieldSource = readFileSync(path.join(__dirname, "field-map.js"), "utf8");

test("the manual panel renders and passes the board role to its task controls", () => {
  const jsx = (type, props) => ({type, props});
  const taskControls = () => {};
  const render = vm.runInNewContext(driveSource + "\nrtkControls", {
    t:{jsx,jsxs:jsx}, a:{useState:value=>[value],useEffect(){}},
    document:{documentElement:{dataset:{role:"snow"}}}, rtkTaskControls:taskControls,
  });
  const panel = render({context:{rtkSpeed:.2}});
  const taskPanel = panel.props.children.find(child => child?.type === taskControls);
  assert.equal(taskPanel.props.role,"snow");
});

class Target {
  listeners = new Map();
  children = [];

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }

  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }

  emit(type, properties = {}) {
    const event = {target: this, preventDefault() { this.defaultPrevented = true; }, ...properties};
    for (const fn of this.listeners.get(type) ?? []) fn(event);
    return event;
  }

  dispatchEvent(event) { this.emit(event.type, {detail:event.detail}); }

  setAttribute() {}

  focus() {}

  contains(other) { return this === other || this.children.includes(other); }
}

function bus() {
  let now = 0, next = 0;
  const timers = new Map(), publishers = new Map();
  const events = [], messages = [];
  const setTimeout = (fn, delay) => {
    timers.set(++next, {fn, at: now + delay});
    return next;
  };
  return {
    now: () => now, setTimeout, clearTimeout: id => timers.delete(id),
    events, messages, publishers, routeRequests:[],
    tick(ms) {
      const stopAt = now + ms;
      for (;;) {
        let earliest;
        for (const [id, timer] of timers) {
          if (timer.at <= stopAt && (!earliest || timer.at < earliest[1].at)) earliest = [id, timer];
        }
        if (!earliest) break;
        timers.delete(earliest[0]);
        now = earliest[1].at;
        earliest[1].fn();
      }
      now = stopAt;
    },
  };
}

function deskEnvironment(wire) {
  const window = new Target(), document = new Target();
  document.hasFocus = () => true;
  document.querySelector = () => document.modal ?? null;
  const sandbox = vm.createContext({
    window, document, AbortSignal, CustomEvent, crypto, console,
    setTimeout: wire.setTimeout, clearTimeout: wire.clearTimeout,
    performance: {now: wire.now},
    fetch: async (url,options) => {
      if (!url.startsWith("pi-route/"))
        return {ok:true, json: async () => ({unix:1_790_000_000 + wire.now()/1000})};
      const action = url.slice("pi-route/".length);
      const request = {action, method:options.method ?? "GET", data:JSON.parse(options.body ?? "null")};
      wire.routeRequests.push(request);
      const response = await wire.piReply?.(request) ?? {state:"idle",message:"Готов"};
      const {httpStatus = 200, ...result} = response;
      return {ok:httpStatus >= 200 && httpStatus < 300,status:httpStatus,json:async () => result};
    },
  });
  const api = vm.runInContext(setupSource + fieldSource + driveSource +
    "\n;({rtkDeskSetup,rtkKeyboard,rtkNavigationKeyboard,rtkTwist,rtkNeutralTwist})", sandbox);
  window.rtkBoardReady = true;
  return {api, window, document};
}

test("snow arrow keys work from the lidar panel and release sends zero", async () => {
  const wire = bus();
  const environment = deskEnvironment(wire);
  environment.document.documentElement = {dataset:{role:"snow", board:"rdk-x5"}};
  const one = await desk(wire, "snow", environment);
  const lidar = new Target();
  const press = one.document.emit("keydown", {code:"ArrowLeft", target:lidar});
  assert.equal(press.defaultPrevented, true);
  wire.tick(400);
  assert.ok(wire.messages.some(msg => msg.accepted && msg.angular > 0));
  one.release("ArrowLeft");
  assert.equal(wire.messages.at(-1).angular, 0);
  assert.equal(wire.publishers.size, 1);
  one.teardown();
});

async function desk(wire, id, environment = deskEnvironment(wire)) {
  const {api, window, document} = environment;
  const root = new Target();
  let socketOpen = true;
  const context = {
    initialState: {rtkMaxSpeed: 0.4},
    advertise(name, type, options) {
      wire.events.push({op:"advertise", id, name, type, options, at:wire.now()});
      if (name !== topic) return;
      if (!socketOpen) throw Error("socket disconnected");
      wire.publishers.set(id, wire.now() + 170);
    },
    unadvertise(name) {
      wire.events.push({op:"unadvertise", id, name, at:wire.now()});
      if (name === topic) wire.publishers.delete(id);
    },
    publish(name, message) {
      if (name !== topic) return "passed through";
      if (!socketOpen || !wire.publishers.has(id)) throw Error("publisher lost");
      assert.ok(message.header.stamp, "send TwistStamped from the real clock wrapper");
      assert.equal(message.header.frame_id, "base_link");
      const discovered = wire.now() >= wire.publishers.get(id);
      const accepted = discovered && [...wire.publishers.values()].filter(at => at <= wire.now()).length === 1;
      wire.messages.push({id, at:wire.now(), accepted, speed:message.twist.linear.x,
        ...(message.twist.linear.y ? {sideways:message.twist.linear.y} : {}), angular:message.twist.angular.z});
    },
  };
  await api.rtkDeskSetup(context);
  const register = () => context.advertise(topic, "geometry_msgs/Twist", {});
  register();

  // Approximate Lichtblick's 20 Hz Teleop effect, including a queued cleanup send.
  let timer, revision = 0, active = false;
  const action = value => {
    const turn = ++revision;
    wire.clearTimeout(timer);
    if (value === undefined) {
      if (active) wire.setTimeout(() => context.publish(topic, structuredClone(api.rtkNeutralTwist)), 0);
      active = false;
      return;
    }
    active = true;
    const publish = () => {
      try { context.publish(topic, api.rtkTwist(value)); } catch {}
      if (revision === turn) timer = wire.setTimeout(publish, 50);
    };
    publish();
  };
  const cleanKeyboard = api.rtkKeyboard(root, action, context);
  const cleanStop = api.rtkNavigationKeyboard(context);
  return {
    context, root, window, document,
    press: (code = "KeyW", repeat = false) => document.emit("keydown", {code, repeat, target: root}),
    release: (code = "KeyW") => window.emit("keyup", {code}),
    disconnect() { window.emit("rtk-disconnect"); window.rtkBoardReady = false; },
    reconnect() { window.rtkBoardReady = true; socketOpen = true; },
    dropSocket() { socketOpen = false; wire.publishers.delete(id); },
    teardown() { cleanStop(); cleanKeyboard(); },
  };
}

test("the RDK assigned to the city streams with canonical axes and stops on release", async () => {
  const wire = bus();
  const environment = deskEnvironment(wire);
  environment.document.documentElement = {dataset:{role:"city", board:"rdk-x5"}};
  const one = await desk(wire, "rdk-city", environment);
  for (const [key, axis, sign] of [["KeyW","speed",1],["KeyS","speed",-1],
    ["KeyA","sideways",1],["KeyD","sideways",-1],["ArrowLeft","angular",1],["ArrowRight","angular",-1]]) {
    const before = wire.messages.length, at = wire.now();
    one.press(key);
    wire.tick(400);
    assert.equal(Math.sign(wire.messages.at(-1)[axis]), sign, key);
    assert.deepEqual(wire.messages.slice(before + 1).slice(0, 3).map(msg => msg.at - wire.messages[before].at), [100,140,180]);
    assert.equal(wire.messages[before].at - at, before === 0 ? 220 : 0);
    one.release(key);
    assert.equal(wire.messages.at(-1).speed, 0);
    assert.equal(wire.messages.at(-1).sideways ?? 0, 0);
    assert.equal(wire.messages.at(-1).angular, 0);
    const stopped = wire.messages.length;
    wire.tick(200);
    assert.equal(wire.messages.length, stopped);
  }
  one.teardown();
});

test("manual panel click prepares discovery and Pi taps go immediately in the snow desk", async () => {
  const wire = bus();
  const environment = deskEnvironment(wire);
  environment.document.documentElement = {dataset:{role:"snow", board:"pi-1"}};
  const one = await desk(wire, "pi-snow", environment);
  assert.equal(wire.publishers.size, 0);
  one.root.emit("pointerdown");
  assert.equal(wire.publishers.size, 1);
  wire.tick(450);
  assert.deepEqual(wire.messages, [], "focus must not interrupt a running route");
  one.press();
  assert.deepEqual(wire.messages.map(m => [m.at, m.accepted, m.speed]), [
    [450, true, 0], [450, true, 0.4],
  ]);
  wire.tick(30);
  one.release();
  assert.equal(wire.messages.at(-1).speed, 0);
  wire.tick(4000);
  one.press("KeyS");
  assert.equal(wire.messages.at(-1).speed, -0.4);
  assert.equal(wire.messages.at(-1).at, wire.now());
  one.release("KeyS");
  wire.tick(10000);
  assert.equal(wire.messages.at(-1).speed, 0);
  assert.equal(wire.publishers.size, 0);
  one.teardown();
});

test("short cold tap never starts later and a prepared snow press still requires fresh neutral", async () => {
  const wire = bus();
  const environment = deskEnvironment(wire);
  environment.document.documentElement = {dataset:{role:"snow", board:"rdk-x5"}};
  const one = await desk(wire, "snow", environment);
  one.press();
  wire.tick(50);
  one.release();
  wire.tick(300);
  assert.deepEqual(wire.messages, []);
  one.press("KeyA");
  assert.deepEqual(wire.messages.map(m => m.sideways ?? 0), [0]);
  wire.tick(99);
  assert.equal(wire.messages.length, 1);
  wire.tick(1);
  assert.equal(wire.messages.at(-1).sideways, 0.4);
  one.window.emit("blur");
  assert.equal(wire.messages.at(-1).sideways ?? 0, 0);
  assert.equal(wire.publishers.size, 0);
  one.teardown();
});

test("advertises only on a fresh gesture, waits for discovery and one neutral, and detaches on release", async () => {
  const wire = bus();
  const one = await desk(wire, "one");
  assert.deepEqual(wire.events, []);
  one.context.advertise("/other", "std_msgs/String", {schema: 1});
  assert.equal(one.context.publish("/other", {}), "passed through");
  one.context.unadvertise("/other");
  assert.deepEqual(wire.events.map(e => e.name), ["/other", "/other"]);

  one.press();
  const advertisement = wire.events.at(-1);
  assert.equal(advertisement.type, "geometry_msgs/msg/TwistStamped");
  assert.ok(advertisement.options.datatypes.has(advertisement.type));
  wire.tick(219);
  one.context.publish(topic, {linear:{x:1,y:0,z:0}, angular:{x:0,y:0,z:0}});
  assert.deepEqual(wire.messages, [], "a stale React motion callback cannot skip discovery");
  wire.tick(1);
  assert.deepEqual(wire.messages.map(m => [m.at, m.accepted, m.speed]), [[220, true, 0]]);
  wire.tick(99);
  assert.equal(wire.messages.length, 1);
  wire.tick(101);
  assert.deepEqual(wire.messages.map(m => [m.at, m.accepted, m.speed]),
    [[220, true, 0], [320, true, 0.4], [370, true, 0.4], [420, true, 0.4]]);

  one.release();
  wire.tick(500);
  assert.deepEqual(wire.messages.at(-1), {id:"one", at:420, accepted:true, speed:0, angular:0});
  assert.equal(wire.messages.length, 5);
  assert.equal(wire.publishers.size, 0);
  assert.equal(wire.events.at(-1).op, "unadvertise");
  one.teardown();
});

test("cancelled handoffs send no nonzero command and detach after either wait", async () => {
  for (const [at, interrupt] of [
    [100, one => one.release()],
    [240, one => one.window.emit("blur")],
    [240, one => one.document.emit("keydown", {code:"Space"})],
    [240, one => one.disconnect()],
  ]) {
    const wire = bus();
    const one = await desk(wire, "one");
    one.press();
    wire.tick(at);
    interrupt(one);
    one.reconnect();
    one.press("KeyW", true);
    wire.tick(1000);
    assert.deepEqual(wire.messages.map(m => m.speed), at < 220 ? [] : [0]);
    assert.equal(wire.publishers.size, 0);
    one.teardown();
  }
});

test("idle tabs never compete, and a fresh gesture after focus switch takes its own publisher", async () => {
  const wire = bus();
  const one = await desk(wire, "one"), two = await desk(wire, "two");
  assert.equal(wire.publishers.size, 0);
  one.press();
  wire.tick(400);
  assert.equal(wire.publishers.size, 1);
  one.window.emit("blur");
  two.press("KeyS");
  wire.tick(400);
  assert.equal(wire.publishers.size, 1);
  assert.ok(wire.messages.every(send => send.accepted));
  assert.equal(wire.messages.find(m => m.speed === 0.4).id, "one");
  assert.equal(wire.messages.find(m => m.speed === -0.4).id, "two");
  two.teardown();
  one.teardown();
  assert.equal(wire.publishers.size, 0);
});

test("disconnect clears active input before reconnect and requires a newly pressed key", async () => {
  for (const loss of ["status event", "socket publish error"]) {
    const wire = bus();
    const one = await desk(wire, "one");
    one.press();
    wire.tick(400);
    const sent = wire.messages.length;
    if (loss === "status event") one.disconnect();
    else one.dropSocket();
    wire.tick(100);
    assert.equal(wire.publishers.size, 0);
    assert.equal(wire.messages.length, sent);
    one.reconnect();
    one.press("KeyW", true);
    wire.tick(400);
    assert.equal(wire.messages.length, sent);
    one.release();
    one.press("KeyW");
    wire.tick(319);
    assert.equal(wire.messages.length, sent + 1);
    assert.equal(wire.messages.at(-1).speed, 0);
    wire.tick(1);
    assert.equal(wire.messages.at(-1).speed, 0.4);
    one.teardown();
  }
});

test("explicit STOP clears active input and a clock timeout cannot replay held input", async () => {
  for (const stop of ["button", "space", "clock timeout"]) {
    const wire = bus();
    const one = await desk(wire, "one");
    one.context.rtkTaskStop = () => one.context.rtkClear();
    one.press();
    wire.tick(400);
    const first = wire.messages.find(m => m.speed !== 0);
    assert.equal(first.speed, 0.4);
    if (stop === "button") one.context.rtkTaskStop();
    else if (stop === "space") one.document.emit("keydown", {code:"Space"});
    else wire.tick(15000);
    assert.equal(wire.publishers.size, 0);
    const sent = wire.messages.length;
    if (stop === "clock timeout") await one.context.rtkSyncClock();
    one.press("KeyW", true);
    wire.tick(1000);
    assert.equal(wire.messages.length, sent);
    one.teardown();
  }
});

test("WASD use the same hold and release from the map, while arrow controls stay inside the chassis", async () => {
  const wire = bus();
  const one = await desk(wire, "one");
  const map = new Target();
  const down = (code, target) => one.document.emit("keydown", {code, target});
  assert.equal(down("ArrowLeft", map).defaultPrevented, undefined);
  assert.equal(down("ArrowUp", map).defaultPrevented, undefined);
  assert.equal(one.context.rtkSpeed, 0.4);
  assert.equal(down("KeyW", map).defaultPrevented, true);
  wire.tick(420);
  assert.equal(wire.messages.at(-1).speed, 0.4);

  // Keyup may arrive after focus changed to another element.
  one.window.emit("keyup", {code: "KeyW", target: new Target()});
  assert.equal(wire.messages.at(-1).speed, 0);
  assert.equal(wire.publishers.size, 0);
  assert.equal(down("ArrowLeft", one.root).defaultPrevented, true);
  wire.tick(420);
  assert.ok(wire.messages.at(-1).angular > 0);
  const editor = new Target();
  editor.closest = selector => selector.includes("textarea") ? editor : null;
  one.document.emit("focusin", {target: editor});
  assert.equal(wire.messages.at(-1).angular, 0);
  assert.equal(wire.publishers.size, 0);
  one.teardown();
});

test("held speed keys repeat and keep the selected speed after release or disconnect", async () => {
  const wire = bus();
  const one = await desk(wire, "one");
  one.press("ArrowUp");
  one.press("ArrowUp", true);
  assert.equal(one.context.rtkSpeed, 0.6);
  assert.equal(wire.messages.length, 0);
  one.release("ArrowUp");
  assert.equal(one.context.rtkSpeed, 0.6);
  one.press("ArrowDown");
  one.press("ArrowDown", true);
  assert.equal(one.context.rtkSpeed, 0.4);
  one.disconnect();
  assert.equal(one.context.rtkSpeed, 0.4);
  one.press("ArrowDown", true);
  assert.equal(one.context.rtkSpeed, 0.4);
  one.teardown();
});

test("page keyboard leaves editors and modifiers alone and only one panel owns movement and STOP", async () => {
  const wire = bus(), shared = deskEnvironment(wire);
  const one = await desk(wire, "one", shared), two = await desk(wire, "two", shared);
  const map = new Target(), input = new Target();
  input.closest = selector => selector.includes("[role=\"slider\"]") ? input : null;
  for (const extra of [{target: input}, {ctrlKey: true}, {shiftKey: true}, {isComposing: true}, {repeat: true}]) {
    const event = one.document.emit("keydown", {code: "KeyW", target: map, ...extra});
    assert.equal(event.defaultPrevented, undefined);
  }
  one.document.modal = {};
  const modalKey = one.document.emit("keydown", {code: "KeyW", target: map});
  assert.equal(modalKey.defaultPrevented, undefined);
  one.document.modal = null;
  assert.equal(wire.publishers.size, 0);

  one.document.emit("keydown", {code: "KeyW", target: map});
  wire.tick(420);
  assert.deepEqual([...wire.publishers.keys()], ["one"]);
  two.root.emit("focusin");
  assert.equal(wire.messages.at(-1).speed, 0);
  assert.equal(wire.publishers.size, 0);
  one.document.emit("keydown", {code: "KeyW", target: map, repeat: true});
  assert.equal(wire.publishers.size, 0);
  one.window.emit("keyup", {code: "KeyW", target: map});
  one.document.emit("keydown", {code: "KeyS", target: map});
  wire.tick(420);
  assert.deepEqual([...wire.publishers.keys()], ["two"]);
  assert.equal(wire.messages.at(-1).speed, -0.4);
  let stops = 0;
  one.context.rtkTaskStop = () => { stops++; };
  two.context.rtkTaskStop = () => { stops++; };
  one.document.emit("keydown", {code: "Space", target: map});
  assert.equal(stops, 1);
  assert.equal(wire.publishers.size, 0);
  two.teardown();
  one.teardown();
});

const flushRoute = () => new Promise(resolve => setImmediate(resolve));

async function snowDesk(wire) {
  const environment = deskEnvironment(wire);
  environment.document.documentElement = {dataset:{role:"snow",board:"pi-1"}};
  const deskUi = await desk(wire,"snow",environment);
  await flushRoute();
  return deskUi;
}

test("Pi route starts through HTTP after releasing manual publisher and leaves the browser on blur", async () => {
  const wire = bus();
  let state = "idle";
  wire.piReply = ({action}) => {
    if (action === "start") {
      assert.equal(wire.publishers.size,0);
      state = "moving";
    }
    return {httpStatus:action === "start" ? 202 : 200,state,message:"Маршрут Pi",step:1};
  };
  const deskUi = await snowDesk(wire);
  const notices = [];
  let started = 0;
  deskUi.window.addEventListener("rtk-snow-result",event => notices.push(event.detail));
  const start = () => deskUi.window.emit("rtk-snow-start",{detail:{speed:.24,preset:"route2",straight:"encoders",onStart:() => started++}});
  deskUi.press();
  wire.tick(400);
  deskUi.root.emit("focusout");
  start();
  assert.match(notices.at(-1).message,/Отпусти клавиши/);
  assert.equal(wire.routeRequests.filter(({action})=>action==="start").length,0);
  deskUi.release();
  deskUi.root.emit("pointerdown");
  assert.equal(wire.publishers.size,1);
  start();
  await flushRoute();
  assert.equal(started,1);
  assert.deepEqual(wire.routeRequests.at(-1),{action:"start",method:"POST",data:{speed:.24,preset:"route2",straight:"encoders"}});
  assert.equal(notices.at(-1).state,"moving");
  assert.equal(notices.at(-1).step,1);
  const stoppedAt = wire.messages.length;
  deskUi.window.emit("blur");
  deskUi.document.hidden = true;
  deskUi.document.emit("visibilitychange");
  deskUi.window.emit("pagehide");
  deskUi.teardown();
  wire.tick(5000);
  assert.equal(wire.routeRequests.filter(({action})=>action==="stop").length,0);
  assert.equal(wire.messages.length,stoppedAt);
});

test("a paused cleaning step and a stopping Pi route require a new manual gesture once the board confirms stop", async () => {
  const wire = bus();
  let state = "waiting";
  wire.piReply = ({action}) => {
    if (action === "stop") state = "stopping";
    return {state,message:"Маршрут Pi"};
  };
  const deskUi = await snowDesk(wire);
  const notices = [];
  deskUi.window.addEventListener("rtk-snow-result",event => notices.push(event.detail));
  deskUi.press();
  await flushRoute();
  assert.deepEqual(wire.routeRequests.at(-1),{action:"stop",method:"POST",data:{}});
  assert.equal(wire.publishers.size,0);
  deskUi.press("KeyW",true);
  deskUi.press("KeyS");
  assert.equal(wire.routeRequests.filter(({action})=>action==="stop").length,1);
  assert.equal(wire.publishers.size,0);
  state = "stopped";
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.at(-1).state,"stopped");
  assert.match(notices.at(-1).message,/нажми клавишу заново/);
  deskUi.press("KeyW",true);
  assert.equal(wire.publishers.size,0);
  deskUi.release();
  deskUi.release("KeyS");
  deskUi.press();
  wire.tick(350);
  assert.ok(wire.messages.some(msg=>msg.speed>0));
  deskUi.teardown();
});

test("Pi Space and stop button post even when the start API reports conflict", async () => {
  const wire = bus();
  wire.piReply = ({action}) => action === "start"
    ? {httpStatus:409,state:"paused",message:"Маршрут уже есть"}
    : {state:action === "stop" ? "stopped" : "idle",message:"Pi"};
  const deskUi = await snowDesk(wire);
  const notices = [];
  deskUi.window.addEventListener("rtk-snow-result",event => notices.push(event.detail));
  let anchored = false;
  deskUi.window.emit("rtk-snow-start",{detail:{speed:.19,onStart:()=>{anchored=true;}}});
  await flushRoute();
  assert.equal(anchored,false);
  assert.equal(notices.at(-1).message,"Маршрут уже есть");
  const space = deskUi.document.emit("keydown",{code:"Space",target:{closest:()=>true}});
  assert.equal(space.defaultPrevented,true);
  await flushRoute();
  deskUi.window.emit("rtk-snow-stop");
  await flushRoute();
  assert.deepEqual(wire.routeRequests.filter(({action})=>action==="stop"),[
    {action:"stop",method:"POST",data:{}},{action:"stop",method:"POST",data:{}},
  ]);
  assert.equal(wire.publishers.size,0);
  deskUi.teardown();
});

test("Space during Pi start queues the stop and does not let manual input claim the publisher", async () => {
  const wire = bus();
  let resolveStart;
  wire.piReply = ({action}) => {
    if (action === "start") return new Promise(resolve => {resolveStart = resolve;});
    return {state:action === "stop" ? "stopping" : "idle",message:"Pi"};
  };
  const deskUi = await snowDesk(wire);
  deskUi.window.emit("rtk-snow-start",{detail:{speed:.19}});
  deskUi.press("Space");
  assert.deepEqual(wire.routeRequests.map(request=>request.action),["status","start"]);
  resolveStart({httpStatus:202,state:"starting",message:"Pi"});
  await flushRoute();
  assert.deepEqual(wire.routeRequests.map(request=>request.action),["status","start","stop"]);
  assert.equal(wire.publishers.size,0);
  deskUi.teardown();
});

test("a rejected start or transport error stays visible across unchanged Pi status polls", async () => {
  const wire = bus();
  let state = "idle", transportFailure = false;
  wire.piReply = ({action}) => {
    if (action !== "start") return {state,message:"Ответ опроса Pi"};
    if (transportFailure) throw Error("Нет связи с Pi");
    return {httpStatus:409,state:"idle",message:"Нужна подтверждённая остановка"};
  };
  const deskUi = await snowDesk(wire);
  const notices = [];
  deskUi.window.addEventListener("rtk-snow-result",event=>notices.push(event.detail.message));
  const start = () => deskUi.window.emit("rtk-snow-start",{detail:{speed:.19}});
  start();
  await flushRoute();
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.at(-1),"Нужна подтверждённая остановка");
  transportFailure = true;
  start();
  await flushRoute();
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.at(-1),"Нет связи с Pi");
  state = "moving";
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.at(-1),"Ответ опроса Pi");
  deskUi.teardown();
});

test("losing the start reply waits for Pi status without sending a second start", async () => {
  const wire = bus();
  let piStatus = {state:"idle",run_id:null,message:"Pi"};
  let silence = false;
  wire.piReply = ({action}) => {
    if (action === "start") {
      silence = true;
      throw new Error("Нет ответа на запуск");
    }
    if (silence) throw new Error("Нет статуса");
    return piStatus;
  };
  const deskUi = await snowDesk(wire);
  const notices = [];
  let anchored = 0;
  deskUi.window.addEventListener("rtk-snow-result",event=>notices.push(event.detail));
  const start = () => deskUi.window.emit("rtk-snow-start",{
    detail:{speed:.5,preset:"route5",straight:"gyro",onStart:()=>anchored++}});
  start();
  await flushRoute();
  for (let poll=0;poll<3;poll++) {
    wire.tick(750);
    await flushRoute();
  }
  assert.match(notices.at(-1).message,/Ответ Pi задержался/);
  assert.equal(anchored,0);
  start();
  assert.equal(wire.routeRequests.filter(request=>request.action==="start").length,1);
  silence = false;
  piStatus = {state:"starting",run_id:"run-1",message:"Pi ждёт датчики"};
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.at(-1).run_id,"run-1");
  assert.equal(anchored,1);
  assert.equal(wire.routeRequests.filter(request=>request.action==="start").length,1);
  deskUi.teardown();
});

test("an updated inspection reading reaches the panel without changing the route step", async () => {
  const wire = bus();
  let label = null;
  wire.piReply = () => ({
    state:"inspecting",message:"Осмотр",step:2,run_id:"run-1",inspection:{target:"А2",index:1},
    inspections:[{target:"А2",index:1,plate:label}],
  });
  const deskUi = await snowDesk(wire);
  const notices = [];
  deskUi.window.addEventListener("rtk-snow-result",event=>notices.push(event.detail));
  label = "В";
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.at(-1).inspections[0].plate,"В");
  wire.tick(750);
  await flushRoute();
  assert.equal(notices.length,1,"identical result only delivered once");
  deskUi.teardown();
});
