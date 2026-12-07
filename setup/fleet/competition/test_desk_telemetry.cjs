"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {runInNewContext} = require("node:vm");

const source = readFileSync(join(__dirname,"telemetry.js"),"utf8");
const time = (ms, nanosecondKey = "nanosec") => ({sec:Math.floor(ms/1000),[nanosecondKey]:(ms%1000)*1000000});
const battery = (percentage, ms, extra) => ({
  topic:"/s1/battery", message:{percentage,header:{stamp:ms === undefined ? undefined : time(ms)},...extra},
});
const diagnostic = (flags, ms, name = "S1 / real wheel driver") => ({
  topic:"/diagnostics", message:{
    header:{stamp:ms === undefined ? undefined : time(ms)},
    status:[{name,message:"READY",values:Object.entries(flags).map(([key,value]) => ({key,value}))}],
  },
});

function fixture() {
  let now = 0;
  let robotNow;
  const header = {textContent:""};
  const window = {rtkBoardReady:true};
  const context = {rtkRobotNowMs:() => robotNow};
  const api = runInNewContext(source+"\n({rtkDeskTelemetry,rtkTelemetryLabel})",{
    performance:{now:() => now}, window,
    document:{getElementById:id => id === "desk-telemetry" ? header : null},
  });
  return {
    window,context,header,
    advance(ms) {now += ms; if(robotNow !== undefined) robotNow += ms;},
    clock(ms) {robotNow = ms;},
    frame(messages) {return api.rtkDeskTelemetry(context,messages);},
    label() {return api.rtkTelemetryLabel(context);},
  };
}

test("only battery is shown even when wheel flags are received", () => {
  const ui = fixture();
  assert.equal(ui.label(),"");
  ui.frame([battery(0.567),diagnostic({armed:"True",teleop_session:"True",stop_verified:"False"})]);
  assert.equal(ui.header.textContent,"Заряд 57%");
  ui.frame([battery(0),diagnostic({armed:"False",teleop_session:"False",stop_verified:"True"})]);
  assert.equal(ui.label(),"Заряд 0%");
});

test("diagnostics alone leave the header empty", () => {
  const ui = fixture();
  ui.frame([diagnostic({},undefined),diagnostic({stop_verified:"True"},undefined,"S1 / SDK odometry inputs")]);
  assert.equal(ui.header.textContent,"");
  ui.frame([diagnostic({armed:"True",teleop_session:"False",stop_verified:"unknown"})]);
  assert.equal(ui.label(),"");
});

test("blank frames do not refresh the battery timeout", () => {
  const ui = fixture();
  ui.frame([battery(0.55),diagnostic({stop_verified:true})]);
  ui.advance(2999);
  ui.frame([]);
  assert.equal(ui.header.textContent,"Заряд 55%");
  ui.advance(3);
  assert.equal(ui.frame([]),"Заряд 55%");
  ui.advance(2000);
  assert.equal(ui.frame(),"");
  assert.equal(ui.header.textContent,"");
});

test("cloned stamped samples and cached unstamped frames do not extend expiry", () => {
  const ui = fixture();
  const ms = 1000000;
  const old = [battery(0.55,ms),diagnostic({stop_verified:true}),diagnostic({stop_verified:false})];
  ui.frame(old);
  ui.advance(3001);
  assert.equal(ui.frame(old),"Заряд 55%");
  ui.advance(2000);
  assert.equal(ui.frame([battery(0.55,ms)]),"");
  ui.frame([battery(0.93,ms+5100)]);
  assert.equal(ui.header.textContent,"Заряд 93%");
});

test("synchronized robot wall age suppresses stale and future samples", () => {
  const ui = fixture();
  const ms = 1765000000000;
  ui.clock(ms);
  ui.frame([battery(0.10,ms-5100),diagnostic({stop_verified:true},ms+1000)]);
  assert.equal(ui.label(),"");
  ui.frame([battery(0.3,ms-4000),diagnostic({stop_verified:false},ms-2900)]);
  assert.equal(ui.label(),"Заряд 30%");
  ui.advance(101);
  assert.equal(ui.frame(),"Заряд 30%");
  ui.advance(1000);
  assert.equal(ui.frame(),"");
});

test("out of order robot stamps are ignored across frames; a corrected epoch can recover", () => {
  const ui = fixture();
  const ms = 1765000000000;
  ui.clock(ms);
  ui.frame([battery(0.89,ms),battery(0.01,ms-1000)]);
  assert.equal(ui.label(),"Заряд 89%");
  ui.clock(ms-30000);
  ui.frame([battery(0.78,ms-30000)]);
  assert.equal(ui.label(),"Заряд 78%");
});

test("loss of connection clears the label and old packets cannot repopulate it", () => {
  const ui = fixture();
  const packet = battery(0.65,1000000);
  ui.frame([packet,diagnostic({stop_verified:"True"})]);
  ui.window.rtkBoardReady = false;
  assert.equal(ui.label(),"");
  assert.equal(ui.frame(),"");
  ui.window.rtkBoardReady = true;
  assert.equal(ui.frame([packet,battery(0.65,1000000)]),"");
  ui.frame([battery(0.70,1000010)]);
  assert.equal(ui.label(),"Заряд 70%");
});

test("invalid percentages are rejected and bridge receive markers reject stamped duplicates", () => {
  const ui = fixture();
  ui.frame([battery(-0.2),battery(2),battery(NaN),battery("0.50"),battery(0.78,undefined,{present:false})]);
  assert.equal(ui.label(),"");
  const packet = {...battery(0.71),receiveTime:time(1000000,"nsec")};
  ui.frame([packet]);
  assert.equal(ui.label(),"Заряд 71%");
  ui.advance(5001);
  assert.equal(ui.frame([structuredClone(packet)]),"");
});
