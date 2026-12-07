const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {runInNewContext} = require("node:vm");
const test = require("node:test");

const commonBundle = join(__dirname, "../../../recordings/2026-10-31/pi/var/www/rtk-lichtblick/8.ebb1fbdfcb9d4e556712.js");
const source = readFileSync(join(__dirname, "control-link.js"), "utf8");
const common = readFileSync(commonBundle, "utf8");
const support = readFileSync(join(commonBundle,"../6809.25d7ba3e2b28ef981bc5.js"), "utf8");
const stopType = "std_srvs/srv/Trigger";
const stop = {id:26, name:"/teleop/stop", type:stopType};
for (const name of ["request", "response"]) {
  const suffix = name[0].toUpperCase() + name.slice(1);
  stop[name] = {encoding:"cdr", schemaEncoding:"ros2msg", schemaName:stopType + "_" + suffix,
    schema:name === "request" ? "" : "bool success\nstring message"};
}

function fixture() {
  const sockets = [], timers = new Map(), self = {};
  const WebSocket = class {
    static OPEN = 1;
    protocol = "foxglove.sdk.v1";
    readyState = WebSocket.OPEN;
    bufferedAmount = 0;
    sent = [];
    constructor(url) {this.url = url; sockets.push(this);}
    send(data) {this.sent.push(typeof data === "string" ? JSON.parse(data) : data);}
    close() {this.readyState = 3; this.onclose?.();}
    inject(data) {this.onmessage({data: typeof data === "object" && !ArrayBuffer.isView(data)
      ? JSON.stringify(data) : data});}
  };
  const env = {self, WebSocket, TextEncoder, TextDecoder, Uint8Array, ArrayBuffer, DataView, console,
    setTimeout(fn, ms) {const token = Symbol(); timers.set(token, {fn, ms}); return token;},
    clearTimeout(token) {timers.delete(token);}};
  runInNewContext(common, env);
  runInNewContext(support, env);
  const factories = Object.assign({}, ...self.webpackChunk.map(chunk => chunk[1]));
  const cache = new Map();
  const module = id => {
    if (id === 20124) return () => () => {};
    if (cache.has(id)) return cache.get(id).exports;
    assert.equal(typeof factories[id], "function", "Webpack module " + id);
    const entry = {exports:{}};
    cache.set(id, entry);
    factories[id](entry, entry.exports, module);
    return entry.exports;
  };
  module.d = (target, values) => Object.defineProperties(target,
    Object.fromEntries(Object.entries(values).map(([name,get]) => [name,{get}])));
  module.n = target => () => target;
  const codecs = {Client:module(38066).MJ, ...module(54423), parse:module(84876).parse};
  const create = runInNewContext(source + "\nrtkControlLink", env);
  let lost = 0;
  const link = create("ws://127.0.0.1:18114/", "lyrical", () => lost++, codecs);
  const info = (socket = sockets.at(-1), distro = "lyrical") => socket.inject({
    op:"serverInfo", metadata:{ROS_DISTRO:distro}, sessionId:"pi",
    capabilities:["clientPublish","services"], supportedEncodings:["cdr","json"],
  });
  const advertise = (socket = sockets.at(-1), service = stop) =>
    socket.inject({op:"advertiseServices",services:[service]});
  const fire = ms => {
    const [key, timer] = [...timers.entries()].find(([, value]) => value.ms === ms);
    timers.delete(key);
    timer.fn();
  };
  return {link, info, advertise, fire, sockets, codecs, lost:() => lost};
}

const twistType = "geometry_msgs/msg/TwistStamped";
const schema = `std_msgs/Header header
geometry_msgs/Twist twist
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
================================================================================
MSG: geometry_msgs/Twist
geometry_msgs/Vector3 linear
geometry_msgs/Vector3 angular
================================================================================
MSG: geometry_msgs/Vector3
float64 x
float64 y
float64 z`;

test("publishes CDR TwistStamped and verifies the actual dedicated STOP response", async () => {
  const {link, info, advertise, sockets, codecs} = fixture();
  const socket = sockets[0];
  assert.equal(link.ready(), false);
  await assert.rejects(link.stop(), /не готов/);
  info();
  assert.equal(link.ready(), false);
  advertise();
  assert.equal(link.ready(), true);
  const definitions = codecs.parse(schema, {ros2:true});
  const datatypes = new Map(definitions.map(type => [type.name ?? twistType,{...type,name:type.name ?? twistType}]));
  link.advertise(twistType, {datatypes});
  const channel = socket.sent[0].channels[0];
  assert.equal(channel.encoding, "cdr");
  assert.equal(channel.topic, "/teleop/cmd_vel");
  const command = {header:{stamp:{sec:10,nanosec:20},frame_id:"base_link"},
    twist:{linear:{x:1,y:0,z:0},angular:{x:0,y:0,z:0}}};
  link.publish(command);
  const frame = socket.sent[1];
  assert.equal(frame[0], 1);
  assert.equal(new DataView(frame.buffer).getUint32(1,true), channel.id);
  const decoded = new codecs.MessageReader(definitions).readMessage(frame.subarray(5));
  assert.equal(decoded.header.frame_id, "base_link");
  assert.equal(decoded.twist.linear.x, 1);
  link.unadvertise();
  assert.equal(socket.sent[2].op, "unadvertise");
  assert.throws(() => link.publish(command), /не готов/);
  const request = link.stop();
  const requestFrame = new DataView(socket.sent[3].buffer);
  assert.equal(requestFrame.getUint8(0), 2);
  assert.equal(requestFrame.getUint32(1,true), stop.id);
  assert.deepEqual([...socket.sent[3].subarray(16)], [0,1,0,0,0]);
  const body = new codecs.MessageWriter(codecs.parse(stop.response.schema,{ros2:true}))
    .writeMessage({success:true,message:"STOP verified"});
  const response = new Uint8Array(16 + body.length);
  const view = new DataView(response.buffer);
  view.setUint8(0,3);
  view.setUint32(1,stop.id,true);
  view.setUint32(5,requestFrame.getUint32(5,true),true);
  view.setUint32(9,3,true);
  response.set(new TextEncoder().encode("cdr"),13);
  response.set(body,16);
  socket.inject(response);
  assert.equal((await request).message, "STOP verified");
  link.close();
});

test("wrong plate and disconnected sessions reject commands and never replay", async () => {
  const {link, info, advertise, sockets, fire, lost} = fixture();
  info(sockets[0], "humble");
  advertise(sockets[0]);
  assert.equal(link.ready(), false);
  assert.equal(lost(), 1);
  fire(1000);
  info();
  advertise();
  const request = link.stop();
  sockets[1].close();
  await assert.rejects(request, /прерван/);
  fire(1000);
  info();
  advertise();
  assert.equal(link.ready(), true);
  assert.deepEqual(sockets[2].sent, []);
  assert.throws(() => link.publish({}), /не готов/);
  link.close();
});

test("snow routing advertises only the two expected channels on the control connection", () => {
  const {link, info, advertise, sockets, codecs} = fixture();
  info();
  advertise();
  const socket = sockets[0];
  const defs = codecs.parse(schema, {ros2:true});
  const datatypes = new Map(defs.map(type => [type.name ?? twistType,{...type,name:type.name ?? twistType}]));
  link.advertise(twistType, {datatypes});
  assert.throws(() => link.openSnowRoute(), /СТОП/);
  advertise(socket, {...stop,id:27,name:"/navigation/stop"});
  const route = link.openSnowRoute();
  const [leaseChannel, routeChannel] = socket.sent.slice(1,3).map(message => message.channels[0]);
  assert.equal(leaseChannel.topic, "/navigation/lease");
  assert.equal(routeChannel.topic, "/navigation/snow_route");
  assert.equal(socket.sent.length, 3);
  route.pulse("test-lease");
  route.start("test-route");
  const reader = new codecs.MessageReader(codecs.parse("string data",{ros2:true}));
  assert.equal(reader.readMessage(socket.sent[3].subarray(5)).data, "test-lease");
  assert.equal(reader.readMessage(socket.sent[4].subarray(5)).data, "test-route");
  route.close();
  assert.throws(() => route.start("late-route"), /канал прервался/);
  link.close();
});
