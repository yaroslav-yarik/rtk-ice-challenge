const test = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = readFileSync(path.join(__dirname, "inspection.js"), "utf8");
const fieldMap = readFileSync(path.join(__dirname, "field-map.js"), "utf8");
const telemetry = readFileSync(path.join(__dirname, "telemetry.js"), "utf8");
const topic = "/inspection/state";
const waiting = "Показания пока не получены";
const snapshot = records => ({topic, message:{data:JSON.stringify({session_id:"current", records})}});

function panel({component = "rtkInspectionPanel", withReset = false, showField = false} = {}) {
  let records = [], mounted = false, cleanup, writes = 0, renders = 0, doneCalls = 0;
  let now = 0, next = 0;
  const timers = new Map(), listeners = new Map();
  const watches = [], subscriptions = [], events = [];
  let unsubscribeCalls = 0;
  let fieldRef;
  const a = {
    useRef(initial) { fieldRef ??= {current:initial}; return fieldRef; },
    useState(initial) {
      if (!mounted) records = initial;
      return [records, value => {
        const updated = typeof value === "function" ? value(records) : value;
        if (updated !== records) { records = updated; writes++; }
      }];
    },
    useLayoutEffect(fn) {
      if (!mounted) {
        mounted = true;
        cleanup = fn();
      }
    },
  };
  const element = (type, options) => ({type, ...options});
  const window = {
    rtkBoardReady: true,
    dispatchEvent(event) { events.push(event); },
    addEventListener(name, callback) { listeners.set(name, callback); },
    removeEventListener(name, callback) {
      if (listeners.get(name) === callback) listeners.delete(name);
    },
  };
  const context = {
    watch(field) { watches.push(field); },
    subscribe(input) { subscriptions.push(JSON.parse(JSON.stringify(input))); },
    unsubscribeAll() { unsubscribeCalls++; },
  };
  for (const name of ["advertise", "publish", "callService", "saveState", "updatePanelSettingsEditor"]) {
    Object.defineProperty(context, name, {get() { throw Error("Read-only panel must not access " + name); }});
  }
  const sandbox = vm.createContext({a, t:{jsx:element, jsxs:element}, window, CustomEvent,
    performance: {now: () => now}, rtkTaskControls: "reset",
    setInterval(callback) { timers.set(++next, {callback, at:0, recurring:true}); return next; },
    clearInterval(id) { timers.delete(id); },
    setTimeout(callback, ms) { timers.set(++next, {callback, at:now+ms}); return next; },
    clearTimeout(id) { timers.delete(id); },
  });
  const render = vm.runInContext(source + "\n" + telemetry + "\n" + fieldMap + "\n" + component, sandbox);
  const view = () => render({context,withReset,showField});
  view();
  const collect = (view, list) => {
    if (typeof view === "string") list.push(view);
    else if (Array.isArray(view)) view.forEach(part => collect(part, list));
    else if (view?.children) collect(view.children, list);
  };
  return {
    watches, subscriptions, timers, context, events,
    samples: () => fieldRef.current,
    toggleSensors(open) {
      view().children.find(child => child.type === "details").onToggle({currentTarget:{open}});
    },
    doneChecks: () => [renders, doneCalls],
    writes: () => writes,
    text() { const list = []; collect(view(), list); return list; },
    feed(frame) {
      renders++;
      context.onRender(frame, () => { doneCalls++; });
    },
    disconnect() { listeners.get("rtk-disconnect")?.(); window.rtkBoardReady = false; },
    reconnect() { window.rtkBoardReady = true; },
    tick(ms) {
      now += ms;
      for (const [id, timer] of timers) {
        if (timer.at <= now) {
          if (!timer.recurring) timers.delete(id);
          timer.callback();
        }
      }
    },
    close() {
      cleanup();
      return {unsubscribeCalls, render:context.onRender, listeners:listeners.size, timers:timers.size};
    },
  };
}

test("snow task panel forwards discovery for inspection reset", () => {
  const ui = panel({withReset:true});
  const services = ["/inspection/reset"];
  let forwarded;
  ui.context.rtkOnServices = value => { forwarded = value; };
  ui.feed({services});
  assert.deepEqual(ui.watches,["currentFrame","services"]);
  assert.equal(forwarded,services);
});

test("city sensor panel shows live RPM and IMU and expires repeated frames", () => {
  const ui = panel({component:"rtkCitySensorsPanel"});
  const frame = {
    currentFrame: [
      {topic:"/s1/esc/rpm",message:{data:new Float64Array([10,-20,30,40])}},
      {topic:"/s1/sdk/imu_raw",message:{data:[1,2,3,4,5,6]}},
    ],
  };
  assert.deepEqual(ui.subscriptions,[]);
  assert.equal(ui.context.onRender,undefined);
  assert.equal(ui.timers.size,0);
  ui.toggleSensors(true);
  assert.deepEqual(ui.subscriptions,[[{topic:"/s1/esc/rpm"},{topic:"/s1/sdk/imu_raw"}]]);
  ui.feed(frame);
  ui.tick(250);
  assert.deepEqual(ui.text(),["Датчики и телеметрия","Обороты колёс","10 / -20 / 30 / 40 об/мин","IMU DJI",
    "a [1.00 / 2.00 / 3.00] · ω [4.00 / 5.00 / 6.00]"]);
  ui.feed(frame);
  ui.tick(800);
  assert.equal(ui.text().filter(value => value === "Ждём данные").length,2);
  ui.toggleSensors(false);
  assert.equal(ui.context.onRender,undefined);
  assert.equal(ui.timers.size,0);
  assert.deepEqual(ui.close(),{unsubscribeCalls:1,render:undefined,listeners:0,timers:0});
});

test("city sign reference lists the eight signs in regulation order", () => {
  const ui = panel({component:"rtkCitySignsReference"});
  const labels = ui.text();
  assert.equal(labels[0],"Справочник знаков");
  assert.deepEqual(labels.filter((_,index) => index % 2 === 1),
    ["Б.1","Б.2","Б.3","Б.4","Б.5","Б.6","Б.7","Б.8"]);
  assert.equal(labels.at(-1).trim(),"Опасный объект");
  assert.deepEqual(ui.subscriptions,[]);
});

test("view subscribes without a publisher and shows one initial line", () => {
  const ui = panel();
  assert.deepEqual(ui.watches, ["currentFrame"]);
  assert.deepEqual(ui.subscriptions, [[{topic}]]);
  assert.deepEqual(ui.text(), [waiting]);
  ui.feed({});
  ui.feed({currentFrame: [{topic:"/other", message:{data:"bad"}}, {topic, message:{data:"{"}}]});
  assert.deepEqual(ui.doneChecks(), [2, 2]);
  assert.deepEqual(ui.text(), [waiting]);
  assert.equal(ui.writes(), 0);
  assert.deepEqual(ui.close(), {unsubscribeCalls:1, render:undefined, listeners:0, timers:0});
});

test("shows only valid measured fields in numbered inspection rows", () => {
  const ui = panel();
  ui.feed({currentFrame:[snapshot([
    {inspection_id:"auto-2", number:2, gauge:null, animal:"лиса", plate:"not shown", age_ms:1},
    {inspection_id:"auto-1", number:1, gauge:"0", animal:"нет", marker:"not shown"},
    {inspection_id:"pending-3", number:3, gauge:null, animal:null},
    {number:4, gauge:123, animal:{name:"invalid"}},
    {number:5, gauge:"98"},
    null,
  ])]});
  assert.deepEqual(ui.text(), ["Арматура №1", "Манометр: 0", "Животное: нет",
    "Арматура №2", "Животное: лиса"]);
  assert.deepEqual(ui.doneChecks(), [1, 1]);
  ui.close();
});

test("uses latest valid complete frame, diffs repeat readings, and replaces after reset", () => {
  const ui = panel();
  const reading = {number:1, gauge:"71", field_age_ms:{gauge:5}};
  ui.feed({currentFrame:[snapshot([{number:2, animal:"лисица"}]), snapshot([reading])]});
  assert.deepEqual(ui.text(), ["Арматура №1", "Манометр: 71"]);
  assert.equal(ui.writes(), 1);
  ui.tick(2000);
  ui.feed({currentFrame:[snapshot([{...reading, field_age_ms:{gauge:3000}}]),
    {topic, message:{data:"invalid"}}]});
  assert.equal(ui.writes(), 1);
  ui.tick(2000);
  assert.deepEqual(ui.text(), ["Арматура №1", "Манометр: 71"]);
  ui.feed({currentFrame:[snapshot([])]});
  assert.deepEqual(ui.text(), [waiting]);
  assert.equal(ui.writes(), 2);
  assert.deepEqual(ui.doneChecks(), [3, 3]);
  ui.close();
});

test("disconnect clears data and cached events cannot repopulate the new view", () => {
  const ui = panel();
  const old = snapshot([{number:1, gauge:"42"}]);
  ui.feed({currentFrame:[old]});
  ui.disconnect();
  assert.deepEqual(ui.text(), [waiting]);
  assert.equal(ui.timers.size, 0);
  const inFlight = snapshot([{number:2, animal:"заяц"}]);
  ui.feed({currentFrame:[inFlight]});
  ui.reconnect();
  ui.feed({currentFrame:[old, inFlight]});
  assert.deepEqual(ui.text(), [waiting]);
  ui.feed({currentFrame:[snapshot([{number:3, animal:"лиса"}])]});
  assert.deepEqual(ui.text(), ["Арматура №3", "Животное: лиса"]);
  assert.deepEqual(ui.close(), {unsubscribeCalls:1, render:undefined, listeners:0, timers:0});
});

test("no incoming heartbeat clears stale data even if the fleet itself still shows online", () => {
  const ui = panel();
  const repeated = snapshot([{number:2, animal:"кабан"}]);
  ui.feed({currentFrame:[repeated]});
  ui.tick(3000);
  ui.feed({currentFrame:[repeated]});
  ui.tick(500);
  assert.deepEqual(ui.text(), [waiting]);
  assert.equal(ui.timers.size, 0);
  ui.close();
});

test("snow map shares a scan with camera once and receives both SDK vectors", () => {
  const ui = panel({showField:true});
  assert.deepEqual(ui.subscriptions[0].map(({topic}) => topic),
    ["/scan", "/s1/sdk/position_m", "/s1/sdk/attitude_deg", "/s1/esc/rpm"]);
  const scan = {topic:"/scan",message:{header:{frame_id:"laser"},
    angle_min:0,angle_increment:.1,range_min:.1,range_max:8,ranges:[1]}};
  const frame = {currentFrame:[scan, {topic:"/s1/sdk/position_m",message:{vector:{x:1,y:2}}},
    {topic:"/s1/sdk/attitude_deg",message:{vector:{x:90}}}]};
  ui.feed(frame);
  ui.feed(frame);
  assert.equal(ui.events.length, 1);
  assert.equal(ui.events[0].type, "rtk-snow-scan");
  assert.equal(ui.events[0].detail, scan.message);
  assert.equal(ui.samples().position.x, 1);
  assert.equal(ui.samples().position.y, -2);
  assert.equal(ui.samples().attitude.yaw, -Math.PI / 2);
  ui.disconnect();
  assert.equal(ui.samples().scan, undefined);
});

test("А1 is at lower right and each valve faces column three", () => {
  const sandbox = vm.createContext({});
  const result = vm.runInContext(fieldMap + `
    JSON.stringify({
      start: rtkFieldCell(15),
      vents: Array.from({length:16}, (_, i) => rtkFieldCell(i))
        .filter(cell => cell.vent).map(cell => [cell.name,cell.facing]),
      pose: rtkFieldPose({x:1,y:0},{yaw:Math.PI/2},
        {position:{x:0,y:0},heading:Math.PI/2,yaw:0,cell:{x:.4,y:.4}}),
    })
  `, sandbox);
  const {start,vents,pose} = JSON.parse(result);
  assert.equal(start.name, "А1");
  assert.ok(Math.abs(start.x-2.8) < .001 && Math.abs(start.y-.4) < .001);
  assert.deepEqual(vents,[["Г4","→"],["Г2","←"],["А4","→"],["А2","←"]]);
  assert.ok(Math.abs(pose.x-.4) < .001 && Math.abs(pose.y-1.4) < .001);
  assert.equal(pose.yaw, Math.PI);
});
test("the chassis moves on the field while a fixed wall return stays in place", () => {
  const draw = vm.runInNewContext(fieldMap + "\nrtkFieldDraw");
  const hits = [], robot = [];
  const pen = new Proxy({}, {get(target, key) {
    if (key === "fillRect") return (x, y) => hits.push([x, y]);
    if (key === "translate") return (x, y) => robot.push([x, y]);
    return () => {};
  }});
  const canvas = {width:480,height:480,getContext:() => pen};
  const scan = {angle_min:Math.PI,angle_increment:1,range_min:.1,range_max:8,ranges:[1]};
  draw(canvas, undefined, scan);
  draw(canvas, {x:1,y:1,yaw:0}, scan);
  draw(canvas, {x:1.5,y:1,yaw:0}, {...scan,ranges:[.5]});
  draw(canvas, {x:1.5,y:1,yaw:0}, undefined);
  assert.deepEqual(hits, [[316,328],[316,328]]);
  assert.deepEqual(robot, [[150,330],[225,330],[225,330]]);
});

test("the field draws odometry as a trail and leaves gaps where samples were missing", () => {
  const {rtkFieldTrace,rtkFieldDraw} = vm.runInNewContext(fieldMap + "\n;({rtkFieldTrace,rtkFieldDraw})");
  const trail = {points:[],gap:false};
  for (const pose of [{x:2.8,y:.4},{x:2.8,y:.41},{x:2.8,y:1.2},null,{x:2,y:1.2},{x:1.2,y:1.2}])
    rtkFieldTrace(trail,pose);
  const strokes = [];
  const pen = new Proxy({}, {get(_target,key) {
    if (key === "moveTo" || key === "lineTo") return (x,y) => strokes.push([key,Math.round(x),Math.round(y)]);
    return () => {};
  }});
  rtkFieldDraw({width:480,height:480,getContext:()=>pen},undefined,undefined,trail.points);
  assert.deepEqual(strokes,[["moveTo",420,420],["lineTo",420,300],["moveTo",300,300],["lineTo",180,300]]);
});

test("the field starts route 5 with gyro, field turns and cleaning depths", () => {
  const jsx = (type, props) => ({type, props});
  const events = [];
  const sandbox = {t:{jsx,jsxs:jsx}, a:{useEffect(){},useRef:current=>({current}),useState:value=>[value,()=>{}]},
    rtkPiRouteSnapshot:{state:"idle",message:""}, rtkPiRouteActive:()=>false,
    CustomEvent:class {constructor(type,{detail}) {this.type=type;this.detail=detail;}},
    window:{dispatchEvent:event=>events.push(event)}};
  const samples = {current:{}};
  const tree = vm.runInNewContext(fieldMap + "\nrtkFieldMap",sandbox)({samples});
  const [mode,start,stop,speed] = tree.props.children[0].props.children[0].props.children;
  assert.equal(mode.props.children,"Симулятор");
  assert.equal(stop.props.children,"Стоп");
  assert.equal(speed.props.children[1].props.type,"range");
  assert.equal(start.props.children,"Выполнить на роботе");
  start.props.onClick();
  assert.equal(events.length,1);
  assert.equal(events[0].type,"rtk-snow-start");
  assert.deepEqual(Object.keys(events[0].detail),["speed","straight","turning","preset","approaches","onStart"]);
  assert.equal(events[0].detail.speed,.5);
  assert.equal(events[0].detail.preset,"route5");
  assert.equal(events[0].detail.turning,"field");
  assert.equal(events[0].detail.straight,"gyro");
  assert.equal(speed.props.children[1].props.max,1.5);
  assert.equal(typeof events[0].detail.onStart,"function");
});

test("field heading is selectable and is sent independently of straight mode", () => {
  const jsx = (type, props) => ({type, props});
  const events = [];
  let selected = "field";
  const sandbox = {t:{jsx,jsxs:jsx}, a:{useEffect(){},useRef:current=>({current}),
    useState:value=>value === "field" ? [selected,next=>selected=next] : [value,()=>{}]},
    rtkPiRouteSnapshot:{state:"idle"},rtkPiRouteActive:()=>false,CustomEvent:class {
      constructor(type,{detail}) {this.type=type;this.detail=detail;}
    }, window:{dispatchEvent:event=>events.push(event)}};
  const field = vm.runInNewContext(fieldMap + "\nrtkFieldMap",sandbox);
  const controls = () => field({samples:{current:{}}}).props.children[0].props.children;
  const selector = controls()[1].props.children.find(item=>item?.props["aria-label"]==="Режим поворота");
  assert.equal(selector.props.value,"field");
  selector.props.onChange({target:{value:"relative"}});
  controls()[0].props.children[1].props.onClick();
  assert.equal(Object.hasOwn(events[0].detail,"turning"),false);
  assert.equal(events[0].detail.straight,"gyro");
});

test("the simulator follows transferable commands and waits for an observation", () => {
  const {rtkSnowCommands,rtkSnowSimPose,rtkFieldAdvanceSimulation} = vm.runInNewContext(fieldMap +
    "\n;({rtkSnowCommands,rtkSnowSimPose,rtkFieldAdvanceSimulation})");
  const commands = rtkSnowCommands("вперёд 0,8; налево 90\nосмотр A2\nназад 0,4");
  assert.equal(JSON.stringify(commands), '[{"drive":0.8},{"turn":90},{"inspect":"А2"},{"drive":-0.4}]');
  const run = {commands,pose:rtkSnowSimPose("2,8 0,4 90"),trail:{points:[],gap:false},index:0,progress:0};
  rtkFieldAdvanceSimulation(run,100,.5);
  assert.equal(run.index,2);
  assert.ok(Math.abs(run.pose.y - 1.2) < 1e-8);
  assert.ok(Math.abs(run.pose.yaw - Math.PI) < 1e-8);
  run.index++;
  rtkFieldAdvanceSimulation(run,1,.5);
  assert.equal(run.index,4);
  assert.ok(Math.abs(run.pose.x - 3.2) < 1e-8);
});

test("route two holds the chassis heading for camera inspections and returns to A1 by diagonal", () => {
  const {rtkSnowPresets,rtkSnowSimPose,rtkFieldAdvanceSimulation} = vm.runInNewContext(fieldMap +
    "\n;({rtkSnowPresets,rtkSnowSimPose,rtkFieldAdvanceSimulation})");
  const commands = rtkSnowPresets.route2;
  const run = {commands,pose:rtkSnowSimPose("2,8 0,4 90"),trail:{points:[],gap:false},index:0,progress:0};
  const close = (actual,expected) => assert.ok(Math.abs(actual-expected) < 1e-8);
  for (const [target,y,angle] of [["А2",.4,90],["А4",.4,-90],["Г2",2.8,90],["Г4",2.8,-90]]) {
    rtkFieldAdvanceSimulation(run,100,.5);
    assert.equal(commands[run.index].inspect,target);
    assert.equal(commands[run.index].cameraAngle,angle);
    close(run.pose.x,1.2);
    close(run.pose.y,y);
    close(run.pose.yaw,3*Math.PI/2);
    run.index++;
  }
  rtkFieldAdvanceSimulation(run,100,.5);
  assert.equal(run.index,commands.length);
  close(run.pose.x,2.8);
  close(run.pose.y,.4);
});

test("route three aligns, scans and sweeps two passes in each cell before returning to A1", () => {
  const {rtkSnowCleaningRoute,rtkSnowDefaultApproaches,rtkSnowSimPose,rtkFieldAdvanceSimulation,rtkSnowInspectionPreview} = vm.runInNewContext(fieldMap +
    "\n;({rtkSnowCleaningRoute,rtkSnowDefaultApproaches,rtkSnowSimPose,rtkFieldAdvanceSimulation,rtkSnowInspectionPreview})");
  const commands = rtkSnowCleaningRoute("route3",rtkSnowDefaultApproaches);
  assert.deepEqual(Array.from(commands.filter(step=>step.align).map(step=>step.clean)),["Г2","Г4","А2","А4"]);
  assert.deepEqual(Array.from(commands.filter(step=>step.scan).map(step=>step.clean)),["Г2","Г4","А2","А4"]);
  const preview = rtkSnowInspectionPreview(commands);
  for (const cell of ["Г2","Г4","А2","А4"]) {
    assert.deepEqual(Array.from(preview.filter(step=>step.preview===cell).map(step=>step.cameraAngle)),[0,-15,15]);
    const returnToCenter = preview.findIndex(step=>step.restore===cell);
    assert.equal(preview[returnToCenter].cameraAngle,0);
    assert.equal(preview[returnToCenter+1].clean,cell);
    assert.equal(preview[returnToCenter+1].strafe,.25);
  }
  const run = {commands,pose:rtkSnowSimPose("2,8 0,4 90"),trail:{points:[],gap:false},
    sweepTrail:{points:[],gap:true},index:0,progress:0};
  const close = (actual,expected) => assert.ok(Math.abs(actual-expected) < 1e-8);
  const centers = [["Г2",1.50,2.8],["Г4",.90,2.8],["А2",1.50,.4],["А4",.90,.4]];
  const seen = new Set();
  for (let tick = 0; tick < 1000 && run.index < commands.length; tick++) {
    const {pause,clean} = commands[run.index];
    if (pause && !seen.has(clean)) {
      const [cell,x,y] = centers[seen.size];
      assert.equal(clean,cell);
      close(run.pose.x,x);
      close(run.pose.y,y);
      const step = run.index;
      rtkFieldAdvanceSimulation(run,.5,1.5);
      assert.equal(run.index,step);
      close(run.pose.x,x);
      close(run.pose.y,y);
      seen.add(clean);
    }
    rtkFieldAdvanceSimulation(run,.1,1.5);
  }
  assert.equal(seen.size,4);
  assert.equal(run.index,commands.length);
  assert.equal(run.sweepTrail.points.filter(point=>point.start).length,4);
  assert.equal(commands.filter(command=>command.inspect).length,0);
  assert.deepEqual(Array.from(commands.filter(command=>command.clean==="Г2" && command.strafe)
    .map(command=>command.strafe)),[.25,-.50,.50,-.50,.25]);
  close(run.pose.x,2.8);
  close(run.pose.y,.4);
});

test("cleaning marks show all four 30 cm stops beyond the previous depth", () => {
  const stops = vm.runInNewContext(fieldMap + "\nrtkSnowSweepStops(rtkSnowDefaultApproaches)");
  assert.equal(stops.length,4);
  for (const stop of stops) {
    assert.equal(stop.label,"30 см");
    assert.ok(Math.abs(Math.abs(stop.x-stop.previousX)-.06)<1e-8);
    assert.ok(Math.abs(Math.abs(stop.x-stop.corridorX)-.30)<1e-8);
  }
});

test("new approach defaults migrate old defaults and preserve custom depths", () => {
  const values = new Map();
  const read = vm.runInNewContext(fieldMap + "\nrtkSnowSavedApproaches",{
    window:{localStorage:{getItem:key=>values.get(key) ?? null}},
  });
  const old = {"А2":24,"А4":24,"Г2":24,"Г4":24};
  assert.deepEqual(Object.values(read()),[30,30,30,30]);
  values.set("rtk-snow-approaches",JSON.stringify(old));
  assert.deepEqual(Object.values(read()),[30,30,30,30]);
  values.set("rtk-snow-approaches",JSON.stringify({...old,"Г2":38}));
  assert.deepEqual(Object.values(read()),[24,24,38,24]);
  values.set("rtk-snow-approaches-v2",JSON.stringify(old));
  assert.deepEqual(Object.values(read()),[24,24,24,24]);
});

test("lateral cleaning and visual alignment obey their own speed limits and cruise", () => {
  const advance = vm.runInNewContext(fieldMap + "\nrtkFieldAdvanceSimulation");
  for (const [command, cruise, expected] of [
    [{strafe:.5},.6,.35],
    [{strafe:.5},.25,.25],
    [{drive:.3,align:true},.6,.12],
    [{drive:.3,align:true},.10,.10],
  ]) {
    const run = {commands:[command],pose:{x:0,y:0,yaw:0},trail:{points:[],gap:false},
      sweepTrail:{points:[],gap:false},index:0,progress:0};
    advance(run,.04,cruise);
    assert.equal(run.motionSpeed,expected);
  }
});

test("cleaning turns inward in Г3 and returns via Б3 and Б1", () => {
  const route = vm.runInNewContext(fieldMap + '\nrtkSnowCleaningRoute("route3",rtkSnowDefaultApproaches)');
  const g4 = route.findIndex(step=>step.clean === "Г4");
  assert.equal(route[g4-1].turn,-180);
  assert.deepEqual(JSON.parse(JSON.stringify(route.slice(-6))),
    [{turn:-90},{drive:.8},{turn:-90},{drive:1.6},{turn:-90},{drive:.8}]);
});

test("route five takes four distinct depths, scans in order, and goes directly to A1", () => {
  const {rtkSnowReadApproaches,rtkSnowCleaningRoute,rtkSnowSweepStops,rtkFieldAdvanceSimulation}
    = vm.runInNewContext(fieldMap + "\n;({rtkSnowReadApproaches,rtkSnowCleaningRoute,rtkSnowSweepStops,rtkFieldAdvanceSimulation})");
  const depths = rtkSnowReadApproaches({"А2":"12","А4":"0","Г2":"33","Г4":"40"});
  assert.equal(rtkSnowReadApproaches({...depths,"А4":"41"}),null);
  assert.equal(rtkSnowReadApproaches({...depths,"Г4":""}),null);
  const commands = rtkSnowCleaningRoute("route5",depths);
  assert.deepEqual(Array.from(commands.filter(step=>step.scan).map(step=>step.clean)),["А2","А4","Г2","Г4"]);
  assert.ok(commands.filter(step=>step.scan).every(step=>step.pause===2));
  assert.ok(!commands.some(step=>step.clean==="А4" && step.drive!==undefined));
  for (const cell of ["А2","Г2","Г4"]) {
    const approach = commands.find(step=>step.clean===cell);
    assert.equal(approach.drive,depths[cell]/100);
    assert.equal(approach.align,true);
  }
  assert.deepEqual(Array.from(rtkSnowSweepStops(depths).map(stop=>stop.label)),["40 см","33 см","0 см","12 см"]);
  const run = {commands,pose:{x:2.8,y:.4,yaw:Math.PI/2},trail:{points:[],gap:false},
    sweepTrail:{points:[],gap:true},index:0,progress:0};
  rtkFieldAdvanceSimulation(run,100,1.5);
  assert.equal(run.index,commands.length);
  assert.ok(Math.abs(run.pose.x-2.8)<1e-8 && Math.abs(run.pose.y-.4)<1e-8);
});

test("inspection preview shows all three angles without moving the chassis", () => {
  const {rtkSnowInspectionPreview,rtkFieldAdvanceSimulation} = vm.runInNewContext(fieldMap +
    "\n;({rtkSnowInspectionPreview,rtkFieldAdvanceSimulation})");
  for (const [command,angles,manual] of [
    [{inspect:"А2",cameraAngle:90},[90,75,60],true],
    [{inspect:"А4",cameraAngle:-90},[-90,-75,-60],true],
    [{pause:2,clean:"Г2",scan:true},[0,-15,15],false],
  ]) {
    const commands = rtkSnowInspectionPreview([command]);
    assert.deepEqual(Array.from(commands.filter(step=>step.preview).map(step=>step.cameraAngle)),angles);
    const run = {commands,pose:{x:1.2,y:.4,yaw:0},trail:{points:[],gap:false},index:0,progress:0};
    rtkFieldAdvanceSimulation(run,10,.5);
    assert.deepEqual(run.pose,{x:1.2,y:.4,yaw:0});
    assert.equal(run.index,manual ? commands.length-1 : commands.length);
  }
});

test("fast route keeps route two geometry and accelerates then brakes on the diagonal", () => {
  const {rtkSnowPresets,rtkFieldAdvanceSimulation} = vm.runInNewContext(fieldMap +
    "\n;({rtkSnowPresets,rtkFieldAdvanceSimulation})");
  assert.equal(rtkSnowPresets.route4,rtkSnowPresets.route2);
  const commands = [rtkSnowPresets.route4.at(-1)];
  const run = {commands,fast:true,pose:{x:0,y:0,yaw:0},trail:{points:[],gap:false},index:0,progress:0};
  const speeds = [];
  for (let tick = 0; tick < 200 && run.index === 0; tick++) {
    rtkFieldAdvanceSimulation(run,.04,2);
    speeds.push(run.motionSpeed);
  }
  assert.equal(run.index,1);
  assert.equal(Math.max(...speeds),1.5);
  assert.ok(speeds[0] < speeds[5]);
  assert.ok(speeds.at(-2) < .6);
  assert.equal(speeds.at(-1),0);
  assert.ok(Math.abs(run.pose.x - Math.hypot(1.6,2.4)) < 1e-8);
});

test("the four valve rows show only readings explicitly linked to their route station", () => {
  const view = vm.runInNewContext(source + "\nrtkRouteValveRows");
  const actual = JSON.parse(JSON.stringify(view({
    state:"inspecting", inspection:{target:"Г4",index:3},
    inspections:[
      {target:"А2",index:1,plate:"Б",marker:"0",gauge:null,animal:"олень"},
      {target:"А2",index:2,plate:"Неверная клетка"},
      {target:"Г4",index:3,plate:"В",gauge:"красный",animal:"не\nпоказывать"},
      {target:"Г2",index:0,plate:"Неверный номер"},
    ],
  })));
  assert.deepEqual(actual.map(row=>[row.index,row.target,row.live]),[
    [1,"А2",false],[2,"А4",false],[3,"Г4",true],[4,"Г2",false],
  ]);
  assert.deepEqual(actual[0].fields,[{label:"Табличка",text:"Б"},{label:"ArUco",text:"0"},
    {label:"Манометр"},{label:"Животное",text:"олень"}]);
  assert.ok(actual[1].fields.every(field=>field.text === undefined));
  assert.deepEqual(actual[2].fields,[{label:"Табличка",text:"В"},{label:"ArUco"},
    {label:"Манометр",text:"красный"},{label:"Животное"}]);
});

test("the route inspection panel renders four plain text sections", () => {
  const jsx = (type, options) => ({type,...options});
  const first = {target:"А2",index:1,marker:"12",animal:"волк"};
  const render = vm.runInNewContext(source + "\nrtkRouteInspections",{
    t:{jsx,jsxs:jsx}, a:{useLayoutEffect(){},useState:value=>[value,()=>{}]},
    rtkPiRouteSnapshot:{state:"inspecting",inspection:first,inspections:[first]},
  });
  const result = render();
  assert.equal(result.className,"inspection-list");
  assert.deepEqual(Array.from(result.children, item=>item.children[0].children),
    ["Вентиль 1 · А2","Вентиль 2 · А4","Вентиль 3 · Г4","Вентиль 4 · Г2"]);
  assert.deepEqual(Array.from(result.children[0].children.slice(1), item=>[item.type,item.children]),
    [["p","Идёт осмотр"],["p","Табличка: —"],["p","ArUco: 12"],["p","Манометр: —"],["p","Животное: волк"]]);
});
